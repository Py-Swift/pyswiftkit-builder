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


def _reject_bundling(config: PSKConfig, platform: str) -> None:
    """Fail loudly rather than silently ignoring bundle-libs off Mach-O.

    The vendoring in `_bundle` is Mach-O only: it reads load commands with
    `otool` and rewrites rpaths with `install_name_tool`.  ELF targets would
    need `patchelf` and `$ORIGIN`, and Windows has no rpath concept at all —
    DLLs resolve from the loading module's directory or an explicit
    `os.add_dll_directory` call.  None of that is implemented yet, and quietly
    producing a wheel with nothing bundled is the worst possible outcome.
    """
    if not config.bundle_libs:
        return
    raise NotImplementedError(
        f"[tool.pyswiftkit] bundle-libs is set but bundling is not implemented "
        f"for {platform} — it is macOS/iOS only (Mach-O, install_name_tool).\n"
        f"Scope it to the platforms that support it:\n\n"
        f"    [tool.pyswiftkit.macos]\n"
        f"    bundle-libs = [...]\n"
    )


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
        _reject_bundling(config, "android")
        _build_android(project_dir, config, products, plat)
    elif "ios" in plat:
        _build_ios(project_dir, config, products, plat)
    else:
        if not (plat.startswith("macos") or plat.startswith("darwin")):
            _reject_bundling(config, plat)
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

    # Determine target arch(es). cibuildwheel sets ARCHFLAGS="-arch <arch>".
    archflags = os.environ.get("ARCHFLAGS", "")
    target_arches = re.findall(r"-arch\s+(\S+)", archflags)
    if not target_arches:
        plat_arch = sysconfig.get_platform().split("-")[-1]
        if plat_arch == "universal2":
            import platform as _platform
            # On Intel host the arm64 cross-compile breaks macro plugins (host-only);
            # fall back to native x86_64 only.
            target_arches = ["arm64", "x86_64"] if _platform.machine() == "arm64" else ["x86_64"]
        elif plat_arch in ("arm64", "x86_64"):
            target_arches = [plat_arch]
        else:
            target_arches = []

    rpath = _pyswiftkit_rpath(config.source_dir)

    def _swift_build(arch: str | None) -> Path:
        arch_flags = ["--arch", arch] if arch else []
        build_cmd = [
            "swift", "build",
            "-c", config.build_config,
            "--enable-experimental-prebuilts",
            *arch_flags,
            # Resolve Python symbols from the running interpreter at load time.
            "-Xlinker", "-undefined", "-Xlinker", "dynamic_lookup",
            *config.extra_swift_flags,
        ]
        print(f"[pyswiftkit-builder] swift build  products={names}  config={config.build_config}"
              f"  arch={arch or 'host'}  CPATH={include_dir}")
        subprocess.check_call(build_cmd, cwd=project_dir, env=env)
        bin_path = subprocess.check_output(
            ["swift", "build", "-c", config.build_config, "--show-bin-path", *arch_flags],
            cwd=project_dir, env=env, text=True,
        ).strip()
        print(f"[pyswiftkit-builder] bin path: {bin_path}")
        return Path(bin_path)

    installed: list[Path] = []
    if len(target_arches) <= 1:
        build_dir = _swift_build(target_arches[0] if target_arches else None)
        bin_dirs = [build_dir]
        for product in products:
            src = build_dir / f"lib{product.name}.dylib"
            dst = _install(project_dir, src, product, config.source_dir)
            _add_rpath_macos(dst, rpath)
            installed.append(dst)
    else:
        # universal2: build each arch slice then lipo together.
        slice_dirs = [(arch, _swift_build(arch)) for arch in target_arches]
        bin_dirs = [d for _, d in slice_dirs]
        base = project_dir / config.source_dir if config.source_dir else project_dir
        base.mkdir(parents=True, exist_ok=True)
        for product in products:
            slices = [d / f"lib{product.name}.dylib" for _, d in slice_dirs]
            dst = base / product.install_as
            subprocess.check_call(["lipo", "-create", *[str(s) for s in slices], "-output", str(dst)])
            print(f"[pyswiftkit-builder] lipo {[s.name for s in slices]} → {dst.relative_to(project_dir)}")
            _add_rpath_macos(dst, rpath)
            installed.append(dst)

    if config.bundle_libs:
        from ._bundle import DEFAULT_EXCLUDE, bundle
        package_dir = project_dir / config.source_dir if config.source_dir else project_dir
        # Relative search paths are anchored at the project root, so a sibling
        # checkout can be reached as "../Other/.build/release".
        search_paths = [
            Path(p) if Path(p).is_absolute() else project_dir / p
            for p in config.bundle_search_paths
        ]
        bundle(
            installed,
            package_dir,
            bin_dirs,
            libs=config.bundle_libs,
            search_paths=search_paths,
            exclude=frozenset(DEFAULT_EXCLUDE) | frozenset(config.bundle_exclude),
        )


# ---------------------------------------------------------------------------
# iOS
# ---------------------------------------------------------------------------

def _build_ios(project_dir: Path, config: PSKConfig, products: list[_Product], plat: str) -> None:
    # plat: ios-<version>-<arch>-<environment>
    # e.g.  ios-17.0-arm64-iphoneos  /  ios-17.0-arm64-iphonesimulator
    parts = plat.split("-")
    version = parts[1] if len(parts) > 1 else "13.0"
    arch    = parts[2] if len(parts) > 2 else "arm64"
    env_tag = parts[3] if len(parts) > 3 else "iphoneos"

    triple = f"{arch}-apple-ios{version}" + ("-simulator" if "simulator" in env_tag else "")

    include_dir = os.environ.get("CPATH") or sysconfig.get_path("include")
    env = {
        **os.environ,
        "PIP_MODE": "1",
        "CPATH": include_dir,
    }
    names = [p.name for p in products]

    cmd = [
        "swift", "build",
        "-c", config.build_config,
        "--swift-sdk", triple,
        "--disable-sandbox",
        "-Xlinker", "-undefined", "-Xlinker", "dynamic_lookup",
        "-Xcc", f"-isystem{include_dir}",
        *config.extra_swift_flags,
    ]
    print(f"[pyswiftkit-builder] swift build  products={names}  triple={triple}  CPATH={include_dir}")
    subprocess.check_call(cmd, cwd=project_dir, env=env)

    bin_path_raw = subprocess.check_output(
        ["swift", "build", "-c", config.build_config, "--swift-sdk", triple, "--show-bin-path"],
        cwd=project_dir, env=env, text=True,
    ).strip()
    build_dir = Path(bin_path_raw)
    print(f"[pyswiftkit-builder] bin path: {build_dir}")

    installed: list[Path] = []
    for product in products:
        src = build_dir / f"lib{product.name}.dylib"
        dst = _install(project_dir, src, product, config.source_dir)
        _add_rpath_macos(dst, "@rpath/Frameworks/libPySwiftKit.framework")
        installed.append(dst)

    # Same Mach-O mechanics as macOS — otool/install_name_tool/@loader_path all
    # apply.  Note iOS additionally requires every Mach-O in the app bundle to
    # be signed, which is the host app's build step, not this one.
    if config.bundle_libs:
        from ._bundle import DEFAULT_EXCLUDE, bundle
        package_dir = project_dir / config.source_dir if config.source_dir else project_dir
        search_paths = [
            Path(p) if Path(p).is_absolute() else project_dir / p
            for p in config.bundle_search_paths
        ]
        bundle(
            installed,
            package_dir,
            [build_dir],
            libs=config.bundle_libs,
            search_paths=search_paths,
            exclude=frozenset(DEFAULT_EXCLUDE) | frozenset(config.bundle_exclude),
        )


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
    """Generate .pyi stubs using the pyswift2python binary.

    Locates the binary via PATH or the PYSWIFT2PYTHON env var, then passes all
    .swift source files under Sources/ to it.  Silently skips if the binary is
    not found, so packages that don't need stubs are unaffected.
    """
    binary = os.environ.get("PYSWIFT2PYTHON") or shutil.which("pyswift2python")
    if not binary:
        return

    sources_dir = project_dir / "Sources"
    if not sources_dir.is_dir():
        return

    swift_files = sorted(sources_dir.rglob("*.swift"))
    if not swift_files:
        return

    out_dir_path = project_dir / config.source_dir if config.source_dir else project_dir / "src"
    out_dir_path.mkdir(parents=True, exist_ok=True)

    # Remove stale .pyi files before regenerating.
    for stale in out_dir_path.glob("*.pyi"):
        stale.unlink()

    print(f"[pyswiftkit-builder] running pyswift2python → {out_dir_path}")
    subprocess.check_call(
        [binary, str(out_dir_path)] + [str(f) for f in swift_files],
    )


# ---------------------------------------------------------------------------
# Wheel injection
# ---------------------------------------------------------------------------

# Mach-O magic numbers: 32/64-bit, both endiannesses, and fat binaries.
_MACHO_MAGIC = {
    b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf", b"\xfe\xed\xfa\xce",
    b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca",
}


def _is_macho(path: Path) -> bool:
    with open(path, "rb") as fh:
        return fh.read(4) in _MACHO_MAGIC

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

    from ._bundle import LIB_SUBDIR

    artifacts = sorted(source_dir.glob("*.so")) + sorted(source_dir.glob("*.pyi"))
    # Vendored libraries keep their path relative to the package directory so
    # the @loader_path/.dylibs rpath still resolves once installed.
    vendored = sorted(p for p in source_dir.glob(f"{LIB_SUBDIR}/**/*") if p.is_file())
    if not artifacts and not vendored:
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

        # Inject binary artifacts, then anything vendored into .dylibs/.
        # Vendored entries keep their subdirectory; artifacts sit flat.
        to_inject = [(wheel_prefix + f.name, f) for f in artifacts]
        to_inject += [
            (wheel_prefix + str(f.relative_to(source_dir)), f) for f in vendored
        ]

        for arc_name, fpath in to_inject:
            if arc_name in existing_names:
                continue  # already present from setuptools package-data pickup
            data = fpath.read_bytes()
            # Mach-O files need the executable bit to survive the round trip;
            # writestr() alone would store mode 0.
            info = zipfile.ZipInfo(arc_name)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (0o755 if _is_macho(fpath) else 0o644) << 16
            zout.writestr(info, data)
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
