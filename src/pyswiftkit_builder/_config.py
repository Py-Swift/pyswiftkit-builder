"""pyswiftkit_builder._config — reads [tool.pyswiftkit] from pyproject.toml."""
from __future__ import annotations

import os
import sysconfig
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from ._paths import swift_sdks_dir

# Platform keys that may appear as sub-tables inside [tool.pyswiftkit].
# Any key not in this set is treated as a scalar config value.
_PLATFORM_KEYS = {"android", "macos", "ios", "windows", "linux"}


def _detect_android_sdk() -> str:
    """Return the name of the newest installed *_android.artifactbundle.

    Bundles are date-stamped (e.g. swift-6.3-DEVELOPMENT-SNAPSHOT-2026-03-05-a_android),
    so lexicographic sort gives newest-last.  Raises if none are found.
    """
    sdks_dir = swift_sdks_dir()
    if sdks_dir is None:
        raise FileNotFoundError(
            "No SwiftPM swift-sdks directory found on this machine.\n"
            "Install an Android Swift SDK with: swift sdk install <bundle-url>\n"
            "Or point SWIFT_SDKS_PATH at the directory holding the bundles."
        )
    bundles = sorted(sdks_dir.glob("*_android.artifactbundle"))
    if not bundles:
        raise FileNotFoundError(
            f"No Android Swift SDK bundles found in {sdks_dir}.\n"
            "Install one with: swift sdk install <bundle-url>\n"
            "Or set swift-sdk explicitly in [tool.pyswiftkit.android]."
        )
    # Strip the .artifactbundle suffix — SPM wants just the bundle name
    return bundles[-1].name.removesuffix(".artifactbundle")


@dataclass
class PSKConfig:
    # Lowercase Swift product names.  Each name doubles as the Python package
    # directory and the installed filename base ({name}.so / {name}.dylib),
    # matching the CPython PyInit_<name> symbol convention.
    products: list[str]
    # Optional src-layout prefix.  Artifacts are installed to
    #   <source_dir>/<name>/<name>.so  →  site-packages/<name>/<name>.so
    source_dir: str
    # swift build -c debug|release
    build_config: str
    # Android Swift SDK artifact bundle name (no .artifactbundle suffix)
    swift_sdk: str
    # Minimum Android API level
    android_api_min: int = 28
    # Extra flags appended verbatim to `swift build`
    extra_swift_flags: list[str] = field(default_factory=list)
    # Vendor dylibs/frameworks into <package>/.dylibs.  True walks the link
    # graph; a list names exactly what to copy (filenames or globs).
    bundle_libs: bool | list[str] = False
    # Extra directories searched for explicitly listed entries
    bundle_search_paths: list[str] = field(default_factory=list)
    # Library filenames never vendored — they ship in a sibling wheel
    bundle_exclude: list[str] = field(default_factory=list)


def _detect_platform() -> str:
    """Return one of: android | macos | ios | windows | linux."""
    plat = sysconfig.get_platform()
    if "android" in plat:
        return "android"
    if "macos" in plat or "darwin" in plat:
        return "macos"
    if "ios" in plat:
        return "ios"
    if "win" in plat:
        return "windows"
    return "linux"


def read_config(project_dir: Path) -> PSKConfig:
    """Parse pyproject.toml, merge platform overrides, and return a PSKConfig."""
    pyproject_path = project_dir / "pyproject.toml"
    with open(pyproject_path, "rb") as fh:
        data = tomllib.load(fh)

    psk_root = data.get("tool", {}).get("pyswiftkit", {})
    platform  = _detect_platform()

    # Base = top-level scalar keys only (strip nested platform tables).
    # Platform section overrides the base — same merge strategy as cibuildwheel.
    base     = {k: v for k, v in psk_root.items() if k not in _PLATFORM_KEYS}
    override = psk_root.get(platform, {})
    psk      = {**base, **override}

    products: list[str] = psk.get("products", [])
    if not products:
        raise ValueError(
            "[tool.pyswiftkit] 'products' is required.\n"
            "  Example: products = [\"mymodule\"]"
        )

    source_dir: str   = psk.get("source-dir", "")
    build_config: str = os.environ.get("SWIFT_BUILD_CONFIG", psk.get("build-config", "release"))
    # swift-sdk: env > pyproject > auto-detect installed bundle (android only)
    swift_sdk: str    = os.environ.get("SWIFT_SDK") or psk.get("swift-sdk") or (
        _detect_android_sdk() if platform == "android" else ""
    )
    extra_flags: list[str] = psk.get("extra-swift-flags", [])
    android_api_min: int   = int(psk.get("android-api-min", 28))
    # bundle-libs is either a bool (walk the link graph, or don't bundle at all)
    # or an explicit list of filenames/globs to copy.
    bundle_libs_raw = psk.get("bundle-libs", False)
    bundle_libs: bool | list[str]
    if isinstance(bundle_libs_raw, list):
        bundle_libs = [str(entry) for entry in bundle_libs_raw]
    else:
        bundle_libs = bool(bundle_libs_raw)
    bundle_search_paths: list[str] = psk.get("bundle-search-paths", [])
    # Adds to the built-in exclusions rather than replacing them — libPySwiftKit
    # must never be vendored, so it is not up for negotiation here.
    bundle_exclude: list[str] = psk.get("bundle-exclude", [])

    return PSKConfig(
        products=products,
        source_dir=source_dir,
        build_config=build_config,
        swift_sdk=swift_sdk,
        extra_swift_flags=extra_flags,
        android_api_min=android_api_min,
        bundle_libs=bundle_libs,
        bundle_search_paths=bundle_search_paths,
        bundle_exclude=bundle_exclude,
    )
