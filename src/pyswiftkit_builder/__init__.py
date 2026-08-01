"""pyswiftkit_builder — PEP 517 build backend for Swift/PySwiftKit packages.

Wraps setuptools for all wheel/sdist packaging machinery and injects a
`swift build` step before the wheel is assembled.

Consumer pyproject.toml example
--------------------------------
::

    [build-system]
    requires = ["pyswiftkit-builder"]
    build-backend = "pyswiftkit_builder"

    [project]
    name = "mypackage"
    dependencies = ["pyswiftkit"]

    [tool.pyswiftkit]
    source-dir = "src"           # packages live under src/<name>/  (omit for flat layout)
    products   = [               # lowercase names match PyInit_<name> & Swift product name
        "engine_core",
        "engine_ui",
    ]
    # build-config = "release"   # or "debug"  (env SWIFT_BUILD_CONFIG overrides)
    # extra-swift-flags = []

    # Per-platform overrides — same merge strategy as cibuildwheel.
    # Any key from the top-level section can be overridden here.
    [tool.pyswiftkit.android]
    # swift-sdk is AUTO-DETECTED as the newest *_android.artifactbundle in
    # SwiftPM's swift-sdks directory (see _paths.swift_sdks_dir; override with
    # SWIFT_SDKS_PATH) — only set this to pin a version:
    # swift-sdk = "swift-6.3-DEVELOPMENT-SNAPSHOT-2026-03-05-a_android"
    extra-swift-flags = ["-Xswiftc", "-Onone"]

    [tool.pyswiftkit.macos]
    build-config = "debug"

Product names drive everything — name == Swift product == Python pkg dir ==
installed filename ({name}.so).  All products are built in one `swift build`.

Hooks
-----
This module exposes the full PEP 517 surface.  All hooks except
``build_wheel`` / ``build_editable`` are passed straight through to
``setuptools.build_meta`` unchanged.
"""
from __future__ import annotations

from pathlib import Path

# ---------------------------------------------------------------------------
# Pass-through hooks — delegate everything setuptools handles unchanged
# ---------------------------------------------------------------------------
from setuptools.build_meta import (  # noqa: F401
    get_requires_for_build_wheel,
    get_requires_for_build_sdist,
    prepare_metadata_for_build_wheel,
    build_sdist,
)

try:
    from setuptools.build_meta import (  # noqa: F401  (PEP 660, setuptools ≥ 64)
        get_requires_for_build_editable,
        prepare_metadata_for_build_editable,
    )
except ImportError:
    pass


# ---------------------------------------------------------------------------
# build_wheel — run `swift build` then delegate to setuptools
# ---------------------------------------------------------------------------

def build_wheel(
    wheel_directory: str,
    config_settings: dict | None = None,
    metadata_directory: str | None = None,
) -> str:
    """Build a platform wheel: swift build → copy artifact → setuptools wheel → inject."""
    project_dir, config = _swift_step()
    _force_platform_wheel()
    from setuptools.build_meta import build_wheel as _st
    wheel_name = _st(wheel_directory, config_settings, metadata_directory)
    from ._swift_build import inject_artifacts
    inject_artifacts(Path(wheel_directory) / wheel_name, config, project_dir)
    return wheel_name


def build_editable(
    wheel_directory: str,
    config_settings: dict | None = None,
    metadata_directory: str | None = None,
) -> str:
    """Editable install (PEP 660): swift build → copy artifact → setuptools editable → inject."""
    project_dir, config = _swift_step()
    _force_platform_wheel()
    from setuptools.build_meta import build_editable as _st
    wheel_name = _st(wheel_directory, config_settings, metadata_directory)
    from ._swift_build import inject_artifacts
    inject_artifacts(Path(wheel_directory) / wheel_name, config, project_dir)
    return wheel_name


# ---------------------------------------------------------------------------
# Internal
# ---------------------------------------------------------------------------

def _swift_step() -> tuple:
    from ._config import read_config
    from ._swift_build import build_swift

    project_dir = Path.cwd()
    config = read_config(project_dir)

    # Wipe setuptools' incremental build cache so stale .pyi files copied from
    # a previous run don't end up re-packaged into the wheel.
    build_lib = project_dir / "build"
    if build_lib.exists():
        import shutil
        shutil.rmtree(build_lib)

    build_swift(project_dir, config)
    return project_dir, config


def _force_platform_wheel() -> None:
    """Patch setuptools so bdist_wheel emits a platform-specific wheel.

    Swift extensions are compiled native dylibs — not pure Python — but
    setuptools has no Extension objects to inspect, so it would default to a
    ``py3-none-any`` tag.  Reporting ``has_ext_modules() → True`` is the
    minimal, non-invasive way to flip bdist_wheel into binary-wheel mode.
    """
    import setuptools
    setuptools.Distribution.has_ext_modules = lambda self: True  # type: ignore[method-assign]
