"""pyswiftkit_builder._paths — locate host toolchain directories.

Every location here differs by host OS and by how the toolchain was installed
(swiftly, a distro package, Xcode, a CI image), so none of them can be a
literal.  Each resolver takes the same shape:

    explicit env var  ->  probe the known locations  ->  first one that exists

and each returns ``None`` rather than a path that isn't there, so callers fail
with a message naming the env var to set instead of silently building against
nothing.

How much probing is appropriate depends on who owns the thing:

  * The Swift toolchain and its SDKs are installed by the developer, out of
    band, wherever their installer put them — so those are probed.
  * The Android SDK/NDK is provisioned *by ksproject* per the project's
    ``[tool.kivy-school.android]`` config.  That one is env-only: guessing
    would mean building against a different NDK than the rest of the project.

These are *host* paths — where this machine keeps its SDKs and toolchains.
Container install roots (``_linux.py``) are a different thing: those are
locations this package creates, not ones it has to find.
"""
from __future__ import annotations

import os
import platform
from pathlib import Path

_IS_MACOS = platform.system() == "Darwin"


def _first_existing(candidates: list[Path]) -> Path | None:
    for path in candidates:
        if path.is_dir():
            return path
    return None


def _xdg_config_home() -> Path:
    configured = os.environ.get("XDG_CONFIG_HOME")
    if configured:
        return Path(configured)
    return Path.home() / ".config"


def swift_sdks_dir() -> Path | None:
    """Directory holding installed ``*.artifactbundle`` Swift SDKs.

    SwiftPM's own location differs per platform, and it kept the pre-6.0
    ``~/.swiftpm`` path working, so all three are live in the wild:

      * macOS — ``~/Library/org.swift.swiftpm/swift-sdks``
      * Linux — ``$XDG_CONFIG_HOME/swiftpm/swift-sdks`` (``~/.config/...``)
      * either — ``~/.swiftpm/swift-sdks`` (legacy)

    Override with ``SWIFT_SDKS_PATH``.
    """
    configured = os.environ.get("SWIFT_SDKS_PATH")
    if configured:
        return Path(configured).expanduser()

    home = Path.home()
    apple = home / "Library" / "org.swift.swiftpm" / "swift-sdks"
    xdg = _xdg_config_home() / "swiftpm" / "swift-sdks"
    legacy = home / ".swiftpm" / "swift-sdks"

    order = [apple, xdg, legacy] if _IS_MACOS else [xdg, legacy, apple]
    return _first_existing(order)


def swift_toolchains_dirs() -> list[Path]:
    """Directories that may hold alternate Swift toolchains, most-specific first.

    Unlike the SDK directory there is no single answer to prefer — a machine can
    have swiftly-managed toolchains *and* Xcode-installed ones — so callers
    search all of them.  ``SWIFT_TOOLCHAINS_PATH`` (os.pathsep-separated) wins.
    """
    configured = os.environ.get("SWIFT_TOOLCHAINS_PATH")
    if configured:
        return [Path(p).expanduser() for p in configured.split(os.pathsep) if p]

    home = Path.home()
    candidates = [
        # swiftly, the toolchain manager the Swift project ships. Its data dir
        # follows XDG on Linux and ~/.swiftly on macOS.
        Path(os.environ["SWIFTLY_HOME_DIR"]) / "toolchains"
        if "SWIFTLY_HOME_DIR" in os.environ
        else None,
        Path(os.environ.get("XDG_DATA_HOME", home / ".local" / "share"))
        / "swiftly"
        / "toolchains",
        home / ".swiftly" / "toolchains",
        # Xcode / swift.org .pkg installers (macOS only).
        home / "Library" / "Developer" / "Toolchains",
        Path("/Library/Developer/Toolchains"),
    ]
    # SWIFTLY_HOME_DIR usually points at the XDG location, so the first two
    # candidates collide on most machines; dict preserves insertion order.
    found = [c for c in candidates if c is not None and c.is_dir()]
    return list(dict.fromkeys(p.resolve() for p in found))


def android_sdk_dir() -> Path | None:
    """The Android SDK root, if the caller told us about one.

    Deliberately env-only — no probing of Android Studio's default install
    locations.  ksproject owns Android toolchain provisioning (it resolves or
    downloads the SDK/NDK per ``[tool.kivy-school.android]``, into
    ``.kivyschool/`` or ``~/.kivyschool``) and exports it when it drives a
    wheel build.  Falling back to whatever SDK happens to be sitting in a
    developer's home directory would quietly build against a different NDK
    than the rest of the project, which is worse than finding nothing:
    ``swift build --swift-sdk`` doesn't need this at all, because the Swift
    Android SDK bundle carries its own ndk-sysroot.

    ``ANDROID_HOME`` is deprecated in favour of ``ANDROID_SDK_ROOT``, but
    different tools still set each, so both are honoured.
    """
    for var in ("ANDROID_SDK_ROOT", "ANDROID_HOME"):
        configured = os.environ.get(var)
        if configured:
            return Path(configured).expanduser()
    return None
