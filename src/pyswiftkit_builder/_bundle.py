"""pyswiftkit_builder._bundle — vendor transitively-linked libraries into the wheel.

When a Swift package builds its dependencies as dynamic libraries, each product
links them through `@rpath` (Mach-O) or a bare `DT_NEEDED` soname resolved via
`RUNPATH` (ELF).  Either way that resolves against the SwiftPM build directory
at build time, but nothing in an installed wheel sits there — so the extension
fails to import on the user's machine.

This module walks the link graph of the installed `.so` files, copies every
reachable library next to them, and adds a loader-relative rpath so they are
found once installed:

    Mach-O   <package>/.dylibs/   @loader_path/.dylibs   install_name_tool
    ELF      <package>/.libs/     $ORIGIN/.libs          patchelf

(The two subdirectory names are the conventions delocate and auditwheel use on
their respective platforms.)  The copied libraries need no rewriting of their
own: SwiftPM gives them `@rpath/lib<name>.dylib` install names / an `$ORIGIN`
RUNPATH, so once they share a directory they resolve each other.

Libraries that ship in a *sibling* wheel are excluded — libPySwiftKit above
all, which `_swift_build` already wires up through the `../pyswiftkit` rpath.
Vendoring a second copy would load two instances of the same Swift runtime into
one process.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

# Mach-O on Apple, ELF everywhere else this backend runs (Linux, Android).
_MACHO = sys.platform == "darwin"

# Subdirectory the vendored libraries land in — delocate's name on Mach-O,
# auditwheel's on ELF.
LIB_SUBDIR = ".dylibs" if _MACHO else ".libs"

# Linked from the OS, never bundled.  Mach-O install names carry a full path,
# so a prefix match is enough.
_SYSTEM_PREFIXES = ("/usr/lib/", "/System/")

# The ELF equivalent.  A DT_NEEDED entry is a bare soname with no path to match
# a prefix against, so the core C library and compiler runtime are listed by
# name instead.  Bundling any of these is actively harmful — a wheel must use
# the host's libc — and without this they would be reported as unresolved and
# draw a warning suggesting exactly that.  Anything outside this set that fails
# to resolve is still reported, which is what surfaces a genuinely missing
# dependency (e.g. the Swift runtime, which lives in the toolchain directory
# and has to be reached through bundle-search-paths).
_ELF_SYSTEM_SONAMES = frozenset({
    "libc", "libm", "libdl", "libpthread", "librt", "libutil",
    "libresolv", "libnsl", "libcrypt", "libstdc++", "libgcc_s",
})


def _is_elf_system_lib(soname: str) -> bool:
    """True for a soname the OS must always provide, e.g. 'libc.so.6'."""
    if soname.startswith("ld-linux") or soname.startswith("ld64.so"):
        return True
    return soname.split(".so")[0] in _ELF_SYSTEM_SONAMES

# Provided by the pyswiftkit wheel, reached via the ../pyswiftkit rpath.  Both
# spellings are listed so the constant is platform-independent.
DEFAULT_EXCLUDE = ("libPySwiftKit.dylib", "libPySwiftKit.so")


def _install_name(binary: Path) -> str | None:
    """The binary's own LC_ID_DYLIB, or None if it has none."""
    out = subprocess.check_output(["otool", "-D", str(binary)], text=True).splitlines()
    return out[1].strip() if len(out) > 1 else None


def _dependencies(binary: Path) -> list[str]:
    """The libraries this binary links against.

    Mach-O: `otool -L` prints the file path first, then LC_ID_DYLIB (for a
    dylib), then the LC_LOAD_DYLIB entries — so the install name has to be
    filtered out by value rather than by position.

    ELF: `patchelf --print-needed` lists the DT_NEEDED sonames one per line and
    never includes the binary itself, so no such filtering is needed.
    """
    if not _MACHO:
        out = subprocess.check_output(
            ["patchelf", "--print-needed", str(binary)], text=True
        )
        return [line.strip() for line in out.splitlines() if line.strip()]

    lines = subprocess.check_output(["otool", "-L", str(binary)], text=True).splitlines()[1:]
    own = _install_name(binary)
    deps = []
    for line in lines:
        path = line.split(" (compatibility")[0].strip()
        if path and path != own:
            deps.append(path)
    return deps


def _framework_name(dep: str) -> str | None:
    """'@rpath/MoltenVK.framework/MoltenVK' → 'MoltenVK.framework'."""
    if not _MACHO:
        return None  # ELF has no framework bundles.
    for part in Path(dep).parts:
        if part.endswith(".framework"):
            return part
    return None


def _resolve(dep: str, search_dir: Path) -> Path | None:
    """Locate a dependency inside the SwiftPM build directory.

    ELF DT_NEEDED entries are bare sonames carrying no path, so "did this come
    out of our own build?" is answered by whether the build directory contains
    a file by that name.  That doubles as the system-library filter: libc.so.6
    and the Swift runtime live elsewhere and simply do not resolve here, which
    is why ELF needs no `_SYSTEM_PREFIXES` equivalent.
    """
    if not _MACHO:
        candidate = search_dir / dep
        return candidate if candidate.exists() else None
    if not dep.startswith("@rpath/"):
        return None
    candidate = search_dir / dep[len("@rpath/"):]
    return candidate if candidate.exists() else None


def collect(
    roots: list[Path], search_dir: Path, exclude: frozenset[str]
) -> tuple[dict[str, Path], list[str]]:
    """Transitive closure of the roots' bundleable dependencies.

    Returns ``(to_copy, unresolved)`` where ``to_copy`` maps the name that will
    appear in the vendor subdirectory to its source path — a plain file for a
    library, a directory for a Mach-O framework.
    """
    queue = list(roots)
    visited: set[str] = set()
    to_copy: dict[str, Path] = {}
    unresolved: list[str] = []

    while queue:
        for dep in _dependencies(queue.pop()):
            if dep in visited:
                continue
            visited.add(dep)
            if _MACHO:
                if dep.startswith(_SYSTEM_PREFIXES):
                    continue
            elif _is_elf_system_lib(dep):
                continue

            framework = _framework_name(dep)
            top_level = framework or Path(dep).name
            if top_level in exclude or Path(dep).name in exclude:
                continue

            resolved = _resolve(dep, search_dir)
            if resolved is None:
                unresolved.append(dep)
                continue

            to_copy.setdefault(top_level, search_dir / top_level)
            # Keep walking through the dependency's own link graph.
            queue.append(resolved)

    return to_copy, unresolved


def _lipo_into(dest: Path, extra: Path) -> None:
    """Fatten an already-copied Mach-O in place with another arch slice."""
    subprocess.check_call(
        ["lipo", "-create", str(dest), str(extra), "-output", str(dest)]
    )


def _merge_slice(dest_root: Path, name: str, slice_dir: Path) -> None:
    """Merge one additional arch slice into the copy already in dest_root."""
    source = slice_dir / name
    target = dest_root / name
    if not source.exists():
        return
    if source.is_dir():
        # Framework: only the Mach-O binary inside needs fattening.
        for binary in target.iterdir():
            counterpart = source / binary.name
            if binary.is_file() and counterpart.is_file():
                _lipo_into(binary, counterpart)
    else:
        _lipo_into(target, source)


def resolve_explicit(
    patterns: list[str], search_dirs: list[Path]
) -> dict[str, Path]:
    """Locate an explicitly listed set of libraries across the search paths.

    Each entry is a filename or glob — ``libFoo.dylib``, ``Bar.framework``,
    ``libNucleant*.dylib``.  Directories are searched in order and the first
    match for a given name wins, so an earlier path can shadow a later one.

    A pattern that matches nothing is an error: the point of listing libraries
    by hand is that the build fails loudly instead of shipping a wheel that is
    quietly missing one.
    """
    found: dict[str, Path] = {}
    missing: list[str] = []

    for pattern in patterns:
        hits = [hit for directory in search_dirs for hit in sorted(directory.glob(pattern))]
        if not hits:
            missing.append(pattern)
            continue
        for hit in hits:
            found.setdefault(hit.name, hit)

    if missing:
        searched = "\n  ".join(str(d) for d in search_dirs)
        raise FileNotFoundError(
            "[tool.pyswiftkit] bundle-libs lists entries that matched nothing:\n  "
            + "\n  ".join(missing)
            + "\n\nSearched:\n  "
            + searched
            + "\n\nAdd the containing directory to bundle-search-paths, or drop the entry."
        )
    return found


def bundle(
    installed: list[Path],
    package_dir: Path,
    slice_dirs: list[Path],
    libs: bool | list[str] = True,
    search_paths: list[Path] | None = None,
    exclude: frozenset[str] = frozenset(DEFAULT_EXCLUDE),
) -> list[Path]:
    """Copy dependencies next to the installed extensions.

    ``libs`` is either ``True`` — walk the link graph and take whatever it
    reaches — or an explicit list of filenames/globs to copy verbatim.  The
    explicit form is the one to use when a library is loaded at runtime, lives
    outside the build directory, or otherwise cannot be seen in a load command.

    ``slice_dirs`` holds one SwiftPM bin directory per architecture; the first
    is the copy source and any others are lipo'd in.  ``search_paths`` are
    additional directories consulted for explicitly listed entries.  Returns
    the copied top-level paths inside ``.dylibs/``.
    """
    if not installed or not slice_dirs or not libs:
        return []

    primary = slice_dirs[0]
    search_dirs = [primary, *(search_paths or [])]

    if libs is True:
        to_copy, unresolved = collect(installed, primary, exclude)
        for dep in unresolved:
            print(
                f"[pyswiftkit-builder] warning: cannot bundle {dep} — not found in {primary}."
                "  List it in bundle-libs with bundle-search-paths if it is needed."
            )
    else:
        to_copy = resolve_explicit(list(libs), search_dirs)
        to_copy = {n: p for n, p in to_copy.items() if n not in exclude}

    if not to_copy:
        return []

    dest_root = package_dir / LIB_SUBDIR
    dest_root.mkdir(parents=True, exist_ok=True)

    copied: list[Path] = []
    for name, source in sorted(to_copy.items()):
        target = dest_root / name
        if source.is_dir():
            shutil.copytree(source, target, symlinks=True, dirs_exist_ok=True)
        else:
            shutil.copy2(source, target)
        for extra in slice_dirs[1:]:
            _merge_slice(dest_root, name, extra)
        copied.append(target)
        print(f"[pyswiftkit-builder] bundled {name} → {LIB_SUBDIR}/")

    # The extensions look one level down for what we just vendored.  The
    # libraries themselves already carry @loader_path / $ORIGIN, so co-locating
    # them is enough for them to find each other.
    origin = "@loader_path" if _MACHO else "$ORIGIN"
    for extension in installed:
        _add_rpath(extension, f"{origin}/{LIB_SUBDIR}")

    return copied


def _add_rpath(lib: Path, rpath: str) -> None:
    if _MACHO:
        subprocess.check_call(
            ["install_name_tool", "-add_rpath", rpath, str(lib)],
            # suppress "already exists" warning on incremental rebuilds
            stderr=subprocess.DEVNULL,
        )
    else:
        # patchelf has no "add one entry" mode that is safe to repeat, so read
        # the current RUNPATH and rewrite it with the new entry appended. The
        # existing entries matter: SwiftPM puts the toolchain's Swift runtime
        # directory there, and dropping it would break the build-tree layout
        # that `uv run` against a path dependency relies on.
        current = subprocess.check_output(
            ["patchelf", "--print-rpath", str(lib)], text=True
        ).strip()
        entries = [e for e in current.split(":") if e]
        if rpath not in entries:
            entries.append(rpath)
        subprocess.check_call(
            ["patchelf", "--set-rpath", ":".join(entries), str(lib)]
        )
    print(f"[pyswiftkit-builder] rpath {rpath} → {lib.name}")
