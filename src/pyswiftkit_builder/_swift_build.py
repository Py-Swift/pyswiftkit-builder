"""pyswiftkit_builder._swift_build — invoke `swift build` and install artifacts."""
from __future__ import annotations

import dataclasses
import os
import re
import shutil
import subprocess
import sysconfig
from pathlib import Path

from ._android import patch_sdk_toolset
from ._config import PSKConfig


@dataclasses.dataclass
class _Product:
    """Resolved per-product paths derived from a lowercase product name."""
    name: str

    @property
    def package_dir(self) -> str:
        return self.name

    @property
    def install_as(self) -> str:
        return f"{self.name}.so"


def build_swift(project_dir: Path, config: PSKConfig) -> None:
    """Run `swift build` for the current platform and copy all artifacts."""
    products = [_Product(n) for n in config.products]
    plat = sysconfig.get_platform()
    if "android" in plat:
        _build_android(project_dir, config, products, plat)
    else:
        _build_macos(project_dir, config, products)
        # .pyi stubs only make sense for desktop installs (venv autocomplete).
        # Skip when DISABLE_PYI is set (any non-empty value) or on non-mac targets.
        if not os.environ.get("DISABLE_PYI"):
            _maybe_run_pyi_plugin(project_dir, config)


# ---------------------------------------------------------------------------
# macOS
# ---------------------------------------------------------------------------

def _build_macos(project_dir: Path, config: PSKConfig, products: list[_Product]) -> None:
    include_dir = os.environ.get("CPATH") or sysconfig.get_path("include")
    env = {
        **os.environ,
        "PIP_MODE": "1",
        "CPATH": include_dir,
    }
    names = [p.name for p in products]

    # Determine target arch(es). cibuildwheel sets ARCHFLAGS="-arch <arch>"
    # (or two -arch entries for universal2). Fall back to the sysconfig platform
    # tag when building outside cibuildwheel.
    archflags = os.environ.get("ARCHFLAGS", "")
    target_arches = re.findall(r"-arch\s+(\S+)", archflags)
    if not target_arches:
        plat_arch = sysconfig.get_platform().split("-")[-1]
        if plat_arch == "universal2":
            target_arches = ["arm64", "x86_64"]
        elif plat_arch in ("arm64", "x86_64"):
            target_arches = [plat_arch]
        else:
            target_arches = []

    # Compute rpath: depth = how many dirs deep the .so will sit in site-packages.
    # "src"             → depth 0 → @loader_path/pyswiftkit
    # "src/macos_demos" → depth 1 → @loader_path/../pyswiftkit
    rpath = _pyswiftkit_rpath(config.source_dir)

    if len(target_arches) <= 1:
        # Single arch (or host arch when target_arches is empty).
        # Build the whole package (no --product filter) so SPM produces all
        # library dylibs even when its incremental-build cache has stale state.
        build_cmd = [
            "swift", "build",
            "-c", config.build_config,
            *config.extra_swift_flags,
        ]
        if target_arches:
            build_cmd += ["--arch", target_arches[0]]
        print(f"[pyswiftkit-builder] swift build  products={names}  config={config.build_config}  arch={target_arches or 'host'}  CPATH={include_dir}")
        subprocess.check_call(build_cmd, cwd=project_dir, env=env)

        # Ask SPM for the real bin path — avoids relying on the .build/release
        # symlink which may not exist when targeting a different arch on macOS.
        show_bin_cmd = ["swift", "build", "-c", config.build_config, "--show-bin-path"]
        if target_arches:
            show_bin_cmd += ["--arch", target_arches[0]]
        bin_path_raw = subprocess.check_output(
            show_bin_cmd, cwd=project_dir, env=env, text=True,
        ).strip()
        build_dir = Path(bin_path_raw)
        print(f"[pyswiftkit-builder] bin path: {build_dir}")

        for product in products:
            src = build_dir / f"lib{product.name}.dylib"
            dst = _install(project_dir, src, product, config.source_dir)
            _add_rpath_macos(dst, rpath)
    else:
        # universal2: build each slice then lipo together.
        slice_dirs: list[Path] = []
        for arch in target_arches:
            build_cmd = [
                "swift", "build",
                "-c", config.build_config,
                "--arch", arch,
                *config.extra_swift_flags,
            ]
            print(f"[pyswiftkit-builder] swift build  products={names}  config={config.build_config}  arch={arch}  CPATH={include_dir}")
            subprocess.check_call(build_cmd, cwd=project_dir, env=env)

            bin_path_raw = subprocess.check_output(
                ["swift", "build", "-c", config.build_config, "--arch", arch, "--show-bin-path"],
                cwd=project_dir, env=env, text=True,
            ).strip()
            slice_dirs.append(Path(bin_path_raw))
            print(f"[pyswiftkit-builder] bin path ({arch}): {bin_path_raw}")

        base = project_dir / config.source_dir if config.source_dir else project_dir
        base.mkdir(parents=True, exist_ok=True)
        for product in products:
            slices = [d / f"lib{product.name}.dylib" for d in slice_dirs]
            dst = base / product.install_as
            subprocess.check_call(
                ["lipo", "-create", *[str(s) for s in slices], "-output", str(dst)]
            )
            print(f"[pyswiftkit-builder] lipo {[s.name for s in slices]} → {dst.relative_to(project_dir)}")
            _add_rpath_macos(dst, rpath)


# ---------------------------------------------------------------------------
# Android cross-compilation
# ---------------------------------------------------------------------------

def _build_android(project_dir: Path, config: PSKConfig, products: list[_Product], plat: str) -> None:
    parts = plat.split("-")
    arch = parts[-1]                                         # x86_64 | aarch64 | ...
    api  = int(parts[1]) if len(parts) >= 3 else 24
    api  = max(api, config.android_api_min)

    triple    = os.environ.get("SWIFT_TRIPLE", f"{arch}-unknown-linux-android{api}")
    swift_sdk = config.swift_sdk

    # Auto-detect the matching xctoolchain so we use the right swift version
    toolchain_bin = os.environ.get("SWIFT_SDK_TOOLCHAIN_BIN", "")
    if not toolchain_bin:
        sdk_base = swift_sdk.replace("_android", "")
        tc_search = Path.home() / "Library/Developer/Toolchains"
        for tc in sorted(tc_search.glob("*.xctoolchain")):
            if sdk_base in tc.name:
                candidate = tc / "usr" / "bin"
                if (candidate / "swift").exists():
                    toolchain_bin = str(candidate)
                    break

    base_path = os.environ.get("PATH", "")
    path = f"{toolchain_bin}:{base_path}" if toolchain_bin else base_path

    # Patch the SDK bundle so the correct -resource-dir is used for this arch
    swift_sdks_base = Path.home() / "Library/org.swift.swiftpm/swift-sdks"
    swift_bundle    = swift_sdks_base / f"{swift_sdk}.artifactbundle" / "swift-android"
    resource_dir    = swift_bundle / "swift-resources" / "usr" / "lib" / f"swift-{arch}"
    if resource_dir.exists():
        patch_sdk_toolset(swift_bundle, arch, resource_dir)

    include_dir = os.environ.get("CPATH") or sysconfig.get_path("include")

    env = {
        **os.environ,
        "PIP_MODE": "1",
        "PATH": path,
        # Strip cibuildwheel's Android NDK env vars — SwiftPM with --swift-sdk
        # already configures the correct cross-compiling clang internally.
        "CPATH":    "",
        "CFLAGS":   "",
        "CXXFLAGS": "",
        "LDFLAGS":  "",
        "CC":       "",
        "CXX":      "",
        "SWIFT_ANDROID_HOME": os.environ.get(
            "ANDROID_HOME", str(Path.home() / "Library/Android/sdk")
        ),
    }

    names = [p.name for p in products]
    cmd = [
        "swift", "build",
        "-c", config.build_config,
        *[arg for name in names for arg in ("--product", name)],
        # Pass full triple as SDK identifier — SPM resolves both the bundle and
        # target arch from this single argument, picking up the per-arch toolset
        # (with the correct -resource-dir) automatically.
        "--swift-sdk", triple,
        "--disable-sandbox",
        # Workaround: swift-6.3-DEVELOPMENT-SNAPSHOT-2026-03-05-a crashes in
        # PerformanceSILLinker during cross-module optimization (-O).
        # TODO: remove once a snapshot ships with the fix.
        "-Xswiftc", "-Onone",
        # Mark Python headers as system includes so NDK sysroot headers
        # (stdint.h etc.) take priority over Python's cross-compiled copies.
        "-Xcc", f"-isystem{include_dir}",
        *config.extra_swift_flags,
    ]
    print(
        f"[pyswiftkit-builder] swift build  products={names}"
        f"  triple={triple}  sdk={swift_sdk}  toolchain={toolchain_bin or '(system)'}"
    )
    subprocess.check_call(cmd, cwd=project_dir, env=env)

    build_dir = project_dir / ".build" / triple / config.build_config
    for product in products:
        src = build_dir / f"lib{product.name}.so"
        _install(project_dir, src, product, config.source_dir)
    # No rpath manipulation needed on Android — the runtime linker resolves
    # libPySwiftKit.so from jniLibs, which is already in the search path.


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _install(project_dir: Path, src: Path, product: _Product, source_dir: str) -> Path:
    """Copy artifact flat into <source_dir>/<install_as> and return the path."""
    base = project_dir / source_dir if source_dir else project_dir
    base.mkdir(parents=True, exist_ok=True)
    dst = base / product.install_as
    shutil.copy2(src, dst)
    print(f"[pyswiftkit-builder] copied {src.name} → {dst.relative_to(project_dir)}")
    return dst


_SRC_ROOTS = {"src", "lib", "source", "sources"}


def _pyswiftkit_rpath(source_dir: str) -> str:
    """Compute the @loader_path-relative rpath to pyswiftkit/ based on how deep
    the .so files will sit inside site-packages.

    source_dir depth examples (after stripping the source root):
      "src"              → depth 0 → @loader_path/pyswiftkit
      "src/macos_demos"  → depth 1 → @loader_path/../pyswiftkit
    """
    sd_parts = Path(source_dir).parts if source_dir else ()
    prefix_parts = sd_parts[1:] if sd_parts and sd_parts[0] in _SRC_ROOTS else sd_parts
    ups = "../" * len(prefix_parts)
    return f"@loader_path/{ups}pyswiftkit"


def _add_rpath_macos(lib: Path, rpath: str) -> None:
    """Add rpath to lib so it can find libPySwiftKit.dylib at runtime."""
    subprocess.check_call(
        ["install_name_tool", "-add_rpath", rpath, str(lib)],
        # suppress "already exists" warning on incremental rebuilds
        stderr=subprocess.DEVNULL,
    )
    print(f"[pyswiftkit-builder] rpath {rpath} → {lib.name}")


def _maybe_run_pyi_plugin(project_dir: Path, config: PSKConfig) -> None:
    """Run the PyiFileGenerator SPM plugin if the package exposes it.

    Checks via `swift package plugin --list` so we silently skip packages
    that don't have PyFileGenerator in their dependency graph — no error, no
    noise.  Real invocation failures (bad generator output etc.) still raise.
    """
    result = subprocess.run(
        ["swift", "package", "plugin", "--list"],
        cwd=project_dir,
        capture_output=True,
        text=True,
    )
    if "PyiFileGenerator" not in result.stdout:
        return

    # The plugin's default output dir is src/ but we use source_dir if set.
    out_dir_path = project_dir / config.source_dir if config.source_dir else project_dir / "src"
    out_dir = str(out_dir_path)

    # Remove stale .pyi files flat — no per-product subdirs in new layout.
    for stale in out_dir_path.glob("*.pyi"):
        stale.unlink()

    print(f"[pyswiftkit-builder] running PyiFileGenerator → {out_dir}")
    subprocess.check_call(
        [
            "swift", "package", "plugin",
            "--allow-writing-to-package-directory",
            "PyiFileGenerator",
            out_dir,
        ],
        cwd=project_dir,
    )


# ---------------------------------------------------------------------------
# Wheel injection
# ---------------------------------------------------------------------------

def inject_artifacts(wheel_path: Path, config: PSKConfig, project_dir: Path) -> None:
    """Open the already-built wheel and inject .so / .pyi files at the correct paths.

    Wheel install prefix is derived from source_dir:
      "src"             → ""            (files at wheel root)
      "src/macos_demos" → "macos_demos" (files under macos_demos/)
    """
    import base64
    import hashlib
    import zipfile

    source_dir = project_dir / config.source_dir if config.source_dir else project_dir

    sd_parts = Path(config.source_dir).parts if config.source_dir else ()
    prefix_parts = sd_parts[1:] if sd_parts and sd_parts[0] in _SRC_ROOTS else sd_parts
    wheel_prefix = "/".join(prefix_parts) + "/" if prefix_parts else ""

    artifacts = sorted(source_dir.glob("*.so")) + sorted(source_dir.glob("*.pyi"))
    if not artifacts:
        return

    tmp = wheel_path.with_suffix(".tmp.whl")
    with zipfile.ZipFile(wheel_path, "r") as zin, \
         zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:

        record_name = None
        records: list[str] = []

        # Copy existing entries (skip RECORD — we'll rewrite it)
        for item in zin.infolist():
            if item.filename.endswith("/RECORD"):
                record_name = item.filename
                continue
            data = zin.read(item.filename)
            zout.writestr(item, data)
            digest = base64.urlsafe_b64encode(
                hashlib.sha256(data).digest()
            ).rstrip(b"=").decode()
            records.append(f"{item.filename},sha256={digest},{len(data)}")

        existing_names = {r.split(",")[0] for r in records}

        # Inject binary artifacts
        for fpath in artifacts:
            arc_name = wheel_prefix + fpath.name
            if arc_name in existing_names:
                continue  # already present from setuptools package-data pickup
            data = fpath.read_bytes()
            zout.writestr(arc_name, data)
            digest = base64.urlsafe_b64encode(
                hashlib.sha256(data).digest()
            ).rstrip(b"=").decode()
            records.append(f"{arc_name},sha256={digest},{len(data)}")
            print(f"[pyswiftkit-builder] wheel inject: {arc_name}")

        # Write updated RECORD
        if record_name:
            record_content = "".join(f"{r}\n" for r in records) + f"{record_name},,\n"
            zout.writestr(record_name, record_content)

    tmp.replace(wheel_path)
