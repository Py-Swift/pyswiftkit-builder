"""pyswiftkit_builder._swift_build — invoke `swift build` and install artifacts."""
from __future__ import annotations

import dataclasses
import os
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
    build_cmd = [
        "swift", "build",
        "-c", config.build_config,
        *[arg for name in names for arg in ("--product", name)],
        *config.extra_swift_flags,
    ]
    print(f"[pyswiftkit-builder] swift build  products={names}  config={config.build_config}  CPATH={include_dir}")
    subprocess.check_call(build_cmd, cwd=project_dir, env=env)

    # Ask SPM for the real bin path — avoids relying on the .build/release symlink
    # which may not exist when cross-compiling for a different arch on macOS.
    bin_path_raw = subprocess.check_output(
        ["swift", "build", "-c", config.build_config, "--show-bin-path"],
        cwd=project_dir, env=env, text=True,
    ).strip()
    build_dir = Path(bin_path_raw)
    print(f"[pyswiftkit-builder] bin path: {build_dir}")

    for product in products:
        src = build_dir / f"lib{product.name}.dylib"
        dst = _install(project_dir, src, product, config.source_dir)
        _add_rpath_macos(dst)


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
    """Copy artifact into <source_dir>/<package_dir>/<install_as> and return the path."""
    base = project_dir / source_dir if source_dir else project_dir
    pkg_dir = base / product.package_dir
    pkg_dir.mkdir(parents=True, exist_ok=True)
    dst = pkg_dir / product.install_as
    shutil.copy2(src, dst)
    print(f"[pyswiftkit-builder] copied {src.name} → {dst.relative_to(project_dir)}")
    return dst


def _add_rpath_macos(lib: Path) -> None:
    """Add @loader_path/../pyswiftkit rpath so the .dylib finds libPySwiftKit.dylib
    in the pyswiftkit package directory at runtime:
      site-packages/demomodule/demomodule.so
      @loader_path  =  site-packages/demomodule/
      @loader_path/../pyswiftkit  =  site-packages/pyswiftkit/  ✓
    """
    rpath = "@loader_path/../pyswiftkit"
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
    out_dir = str(project_dir / config.source_dir) if config.source_dir else str(project_dir / "src")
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
