"""pyswiftkit_builder._bundle — vendor transitively-linked libraries into the wheel.

When a Swift package builds its dependencies as dynamic libraries, each product
links them through `@rpath`.  That resolves against the SwiftPM build directory
at build time, but nothing in an installed wheel sits there — so the extension
fails to import on the user's machine.

This module walks the link graph of the installed `.so` files, copies every
reachable library into `<package>/.dylibs/`, and adds a matching
`@loader_path/.dylibs` rpath to each `.so`.  The copied libraries need no
rewriting of their own: SwiftPM gives them `@rpath/lib<name>.dylib` install
names and an `@loader_path` rpath, so once they share a directory they resolve
each other.

Libraries that ship in a *sibling* wheel are excluded — libPySwiftKit.dylib
above all, which `_swift_build` already wires up through the
`@loader_path/../pyswiftkit` rpath.  Vendoring a second copy would load two
instances of the same Swift runtime into one process.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

# Subdirectory the vendored libraries land in — same convention delocate uses.
LIB_SUBDIR = ".dylibs"

# Linked from the OS, never bundled.
_SYSTEM_PREFIXES = ("/usr/lib/", "/System/")

# Provided by the pyswiftkit wheel, reached via @loader_path/../pyswiftkit.
DEFAULT_EXCLUDE = ("libPySwiftKit.dylib",)


def _install_name(binary: Path) -> str | None:
    """The binary's own LC_ID_DYLIB, or None if it has none."""
    out = subprocess.check_output(["otool", "-D", str(binary)], text=True).splitlines()
    return out[1].strip() if len(out) > 1 else None


def _dependencies(binary: Path) -> list[str]:
    """Paths this binary links against, excluding its own install name.

    `otool -L` prints the file path first, then LC_ID_DYLIB (for a dylib),
    then the LC_LOAD_DYLIB entries — so the install name has to be filtered
    out by value rather than by position.
    """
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
    for part in Path(dep).parts:
        if part.endswith(".framework"):
            return part
    return None


def _resolve(dep: str, search_dir: Path) -> Path | None:
    """Locate an @rpath dependency inside the SwiftPM build directory."""
    if not dep.startswith("@rpath/"):
        return None
    candidate = search_dir / dep[len("@rpath/"):]
    return candidate if candidate.exists() else None


def collect(
    roots: list[Path], search_dir: Path, exclude: frozenset[str]
) -> tuple[dict[str, Path], list[str]]:
    """Transitive closure of the roots' @rpath dependencies.

    Returns ``(to_copy, unresolved)`` where ``to_copy`` maps the name that will
    appear in ``.dylibs/`` to its source path — a plain file for a dylib, a
    directory for a framework.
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
            if dep.startswith(_SYSTEM_PREFIXES):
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
    # libraries themselves already carry @loader_path, so co-locating them is
    # enough for them to find each other.
    for extension in installed:
        _add_rpath(extension, f"@loader_path/{LIB_SUBDIR}")

    return copied


def _add_rpath(lib: Path, rpath: str) -> None:
    subprocess.check_call(
        ["install_name_tool", "-add_rpath", rpath, str(lib)],
        # suppress "already exists" warning on incremental rebuilds
        stderr=subprocess.DEVNULL,
    )
    print(f"[pyswiftkit-builder] rpath {rpath} → {lib.name}")
