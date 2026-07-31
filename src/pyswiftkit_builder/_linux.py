"""pyswiftkit_builder._linux — ensure a usable Swift toolchain on Linux.

manylinux/cibuildwheel containers carry no Swift at all, and once installed
its compiler's runtime objects (crtbeginS.o, libgcc) sit somewhere clang's own
installation probe never checks. Doing this once here — rather than every
consuming project pasting a near-identical `before-all` shell blob — is the
whole point of this module: it runs as part of the actual build step (which,
same as `before-all`, executes as root inside these containers), so a project
with a working `swift` already on PATH (a host dev machine, an image that
already carries one) pays no cost at all.
"""
from __future__ import annotations

import platform
import shutil
import subprocess
from pathlib import Path

_SWIFT_VERSION = "6.3.3"
_INSTALL_ROOT = Path("/opt/swift")

# Foundation/Dispatch's own runtime link dependencies on Linux — needed simply
# to run `swift build` at all, not anything specific to a particular project.
_RUNTIME_PACKAGES = ["libcurl-devel", "libxml2-devel", "libedit", "libuuid-devel"]


def _swift_platform_tag() -> str:
    arch = platform.machine()
    if arch == "x86_64":
        return "ubi9"
    if arch in ("aarch64", "arm64"):
        return "ubi9-aarch64"
    raise RuntimeError(f"pyswiftkit-builder: no known Swift toolchain for Linux/{arch}")


def _install_runtime_packages() -> None:
    if shutil.which("dnf") is None:
        # Not an RPM-based image (e.g. an apt-based dev machine that already
        # has its own Swift on PATH, so this function was never reached).
        return
    subprocess.check_call(["dnf", "install", "-y", *_RUNTIME_PACKAGES])


def _fix_gcc_toolchain_symlink() -> None:
    """manylinux_2_34 ships its compiler as gcc-toolset-N under the Red Hat
    SCL path /opt/rh/gcc-toolset-N/root/usr/lib/gcc/<triple>/<ver>/, not the
    conventional /usr/lib/gcc/<triple>/<ver>/ that clang's own
    GCC-installation probe checks. Left alone, the Swift linker step fails:

        error: cannot open crtbeginS.o: No such file or directory
        error: cannot find -lgcc

    --gcc-toolchain and LIBRARY_PATH do not fix this — verified directly
    against a trivial `swift build` in this exact image: those affect -l
    searches, not the implicit startup-object lookup that only consults
    clang's own probed paths. A symlink from the conventional location to the
    real one is what actually works. Idempotent and harmless everywhere the
    conventional path already resolves (a normal dev machine, a non-RHEL
    image) — `gcc --print-file-name` just returns something already correct
    there, and the `dest.exists()` check below turns this into a no-op.
    """
    if shutil.which("gcc") is None:
        return
    crtbegin = subprocess.check_output(
        ["gcc", "--print-file-name=crtbeginS.o"], text=True
    ).strip()
    gcc_libdir = Path(crtbegin).parent
    if not gcc_libdir.is_absolute() or not gcc_libdir.is_dir():
        return
    triple = gcc_libdir.parent.name
    version = gcc_libdir.name
    dest = Path("/usr/lib/gcc") / triple / version
    if dest.exists():
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.symlink_to(gcc_libdir)
    print(f"[pyswiftkit-builder] gcc-toolchain fix: {dest} -> {gcc_libdir}")


def ensure_swift(env: dict[str, str]) -> None:
    """Make sure `swift` is runnable, installing a pinned toolchain if not.

    Mutates `env["PATH"]` in place so the caller's subsequent `swift build`
    subprocess calls find it. A no-op (besides the gcc-toolchain check) when
    `swift` is already on PATH.
    """
    _fix_gcc_toolchain_symlink()

    if shutil.which("swift", path=env.get("PATH")):
        return

    bin_dir = _INSTALL_ROOT / "usr" / "bin"
    if not (bin_dir / "swift").exists():
        _install_runtime_packages()

        tag = _swift_platform_tag()
        swift_tag = f"swift-{_SWIFT_VERSION}-RELEASE"
        url = (
            f"https://download.swift.org/swift-{_SWIFT_VERSION}-release/{tag}/"
            f"{swift_tag}/{swift_tag}-{tag}.tar.gz"
        )
        print(f"[pyswiftkit-builder] no swift on PATH — installing {swift_tag} ({tag})")
        archive = Path("/tmp/pyswiftkit-builder-swift.tar.gz")
        subprocess.check_call(["curl", "-fsSL", "-o", str(archive), url])
        _INSTALL_ROOT.mkdir(parents=True, exist_ok=True)
        subprocess.check_call(
            ["tar", "-xzf", str(archive), "-C", str(_INSTALL_ROOT), "--strip-components=1"]
        )
        archive.unlink()

        # The toolchain's own crt/libgcc discovery only matters for the swift
        # *compiler* driver; re-run now that it's actually on disk in case
        # nothing needed gcc directly until this point.
        _fix_gcc_toolchain_symlink()
        subprocess.check_call([str(bin_dir / "swift"), "--version"])

    env["PATH"] = f"{bin_dir}:{env['PATH']}"
