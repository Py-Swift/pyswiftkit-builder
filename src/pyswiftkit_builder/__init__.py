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
    # swift-sdk is AUTO-DETECTED from the newest *_android.artifactbundle in
    # ~/Library/org.swift.swiftpm/swift-sdks/ — only set this to pin a version:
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
    """Build a platform wheel: swift build → copy artifact → setuptools wheel."""
    _swift_step()
    from setuptools.build_meta import build_wheel as _st
    return _st(wheel_directory, config_settings, metadata_directory)


def build_editable(
    wheel_directory: str,
    config_settings: dict | None = None,
    metadata_directory: str | None = None,
) -> str:
    """Editable install (PEP 660): swift build → copy artifact → setuptools editable."""
    _swift_step()
    from setuptools.build_meta import build_editable as _st
    return _st(wheel_directory, config_settings, metadata_directory)


# ---------------------------------------------------------------------------
# Internal
# ---------------------------------------------------------------------------

def _swift_step() -> None:
    from ._config import read_config
    from ._swift_build import build_swift

    project_dir = Path.cwd()
    config = read_config(project_dir)
    build_swift(project_dir, config)
