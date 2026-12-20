"""pyswiftkit_builder._swift_build — invoke `swift build` and install artifacts."""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import shutil
import subprocess
import sysconfig
from pathlib import Path

from ._android import patch_sdk_toolset
from ._config import PSKConfig
from ._paths import android_sdk_dir, swift_sdks_dir, swift_toolchains_dirs


def _reject_bundling(config: PSKConfig, platform: str) -> None:
    """Fail loudly rather than silently ignoring bundle-libs where it can't run.

    `_bundle` handles Mach-O (otool / install_name_tool) and ELF (patchelf /
    $ORIGIN).  Windows is the remaining gap: it has no rpath concept at all —
    DLLs resolve from the loading module's directory or an explicit
    `os.add_dll_directory` call — so nothing here would apply.

    Android is *not* rejected: its shared libraries do travel inside the wheel,
    staged at the wheel root as `.libs/<abi>/` by _stage_android_libs() and
    moved into jniLibs by ksproject. It just does not use `_bundle`, because
    there is no rpath to rewrite.

    Quietly producing a wheel with nothing bundled is the worst outcome, so
    say so instead.
    """
    if not config.bundle_libs:
        return
    raise NotImplementedError(
        f"[tool.pyswiftkit] bundle-libs is set but bundling is not implemented "
        f"for {platform} — it is macOS/iOS (Mach-O) and Linux (ELF) only.\n"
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


def _python_header_flags(include_dir: str) -> list[str]:
    """Flags that make every compile read Python.h from the interpreter the
    wheel is being built for, and from no other.

    Three things go wrong without them, and none of them shows on Python 3.13:

    * CPython.h (the CPython Swift package) includes the interpreter's own
      "Python.h" only when PIP_MODE is defined for the compile. That package
      defines it for its own C file. Swift code importing the module does not
      get the define, so it read the Python 3.13 headers bundled with the
      package, whichever Python the wheel was for. The layout of Python's
      structures is not the same in every version, so a module built that way
      for 3.14 or 3.15 has the wrong one.

    * The include directory reached the compiler through the environment
      (CPATH) only. SwiftPM does not notice that an environment variable
      changed: build for one Python version, then for another in the same
      checkout (which is what cibuildwheel does), and it reports the first
      build "up to date" and hands back its objects. A flag is part of the
      command, and a command that changed is run again.

    * Running again is not enough. Clang keeps the compiled CPython module in
      a cache inside .build and finds it by the macros on the command line,
      not by the header search path. The module cached by a 3.13 build was
      still "valid" for the 3.14 and 3.15 builds (the 3.13 headers it was made
      from had not changed), so their Swift code was compiled against 3.13
      all the same. PYSWIFTKIT_BUILDER_PYTHON_HEADERS is a macro nothing reads:
      it names the include directory, so each one gets its own cache entry.

    -isystem rather than -I, so that when cross-compiling the SDK's own
    headers (stdint.h and friends) still come before Python's copies.
    """
    headers_key = hashlib.sha256(include_dir.encode()).hexdigest()[:16]
    return [
        "-Xcc", "-DPIP_MODE",
        "-Xcc", f"-isystem{include_dir}",
        "-Xcc", f"-DPYSWIFTKIT_BUILDER_PYTHON_HEADERS={headers_key}",
    ]


def build_swift(project_dir: Path, config: PSKConfig) -> None:
    """Run `swift build` for the current platform and copy all artifacts."""
    products = [_Product(n) for n in config.products]
    plat = sysconfig.get_platform()
    if "android" in plat:
        _build_android(project_dir, config, products, plat)
    elif "ios" in plat:
        _build_ios(project_dir, config, products, plat)
    elif plat.startswith("linux"):
        # startswith, not `in`: an Android platform tag also contains "linux",
        # and it has already been routed above.
        _build_linux(project_dir, config, products)
        if not os.environ.get("DISABLE_PYI"):
            _maybe_run_pyi_plugin(project_dir, config)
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
            *_python_header_flags(include_dir),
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
# Linux
# ---------------------------------------------------------------------------

# glibc's <sys/select.h> names the fd_set member `fds_bits` when __USE_XOPEN is
# set and `__fds_bits` when it is not.  Python's pyconfig.h defines
# _XOPEN_SOURCE 700, so the CPython clang module sees the first spelling, while
# CDispatch — compiled without it — sees the second.  Clang then rejects the two
# incompatible definitions of the same type across modules:
#
#   error: '(anonymous struct)::fds_bits' from module 'CPython' is not present
#          in definition of 'fd_set' in module 'CDispatch'
#
# Defining the macro for every C compilation unit makes them agree.
# _DEFAULT_SOURCE comes along because _XOPEN_SOURCE on its own switches off
# __USE_MISC, hiding the GNU/BSD extensions dispatch and Foundation use.
#
# _FILE_OFFSET_BITS=64 is the same story for `struct stat` on aarch64, where
# glibc declares st_ino as __ino64_t with it and __ino_t without. pyconfig.h
# defines it, so again the CPython module and the rest disagree:
#
#   error: 'stat' has different definitions in different modules; first
#          difference is definition in module 'CPython' found field 'st_ino'
#          with type '__ino64_t'
_GLIBC_FEATURE_MACROS = [
    "-Xcc", "-D_XOPEN_SOURCE=700",
    "-Xcc", "-D_DEFAULT_SOURCE",
    "-Xcc", "-D_FILE_OFFSET_BITS=64",
]


def _build_linux(project_dir: Path, config: PSKConfig, products: list[_Product]) -> None:
    """Native ELF build.  cibuildwheel runs one container per arch, so there is
    no ARCHFLAGS/lipo equivalent to the macOS path.

    Two things the macOS path needs and this one does not:

    * `-undefined dynamic_lookup` — ELF permits undefined symbols in a shared
      library by default, so the Python symbols simply stay unresolved until
      the interpreter dlopen's the extension.
    * an explicit `-rpath $ORIGIN` — SwiftPM already emits a RUNPATH of
      "<toolchain>/usr/lib/swift/linux:$ORIGIN" for a dynamic product.

    Note that the toolchain entry SwiftPM leaves in RUNPATH is what lets
    auditwheel find the Swift runtime and vendor it during cibuildwheel's
    repair step.  `bundle-libs` here covers the *other* case — a plain
    `pip install .` / `uv run` against a path dependency, where no repair step
    ever runs.
    """
    include_dir = os.environ.get("CPATH") or sysconfig.get_path("include")
    env = {
        **os.environ,
        "PIP_MODE": "1",
        "CPATH": include_dir,
    }
    from ._linux import ensure_swift
    ensure_swift(env)
    names = [p.name for p in products]

    build_cmd = [
        "swift", "build",
        "-c", config.build_config,
        "--enable-experimental-prebuilts",
        *_GLIBC_FEATURE_MACROS,
        *_python_header_flags(include_dir),
        *config.extra_swift_flags,
    ]
    print(f"[pyswiftkit-builder] swift build  products={names}  config={config.build_config}"
          f"  LINUX  CPATH={include_dir}")
    subprocess.check_call(build_cmd, cwd=project_dir, env=env)

    build_dir = Path(subprocess.check_output(
        ["swift", "build", "-c", config.build_config, "--show-bin-path"],
        cwd=project_dir, env=env, text=True,
    ).strip())
    print(f"[pyswiftkit-builder] bin path: {build_dir}")

    rpath = _pyswiftkit_rpath(config.source_dir, macho=False)

    installed: list[Path] = []
    for product in products:
        src = build_dir / f"lib{product.name}.so"
        dst = _install(project_dir, src, product, config.source_dir)
        _add_rpath_linux(dst, rpath)
        installed.append(dst)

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
        *_python_header_flags(include_dir),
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

# Android ABI names (as they appear in wheel/platform tags, underscored) ->
# the LLVM arch Swift target triples use.
_ABI_TO_ARCH = {
    "arm64_v8a": "aarch64",
    "arm64-v8a": "aarch64",
    "armeabi_v7a": "armv7",
    "armeabi-v7a": "armv7",
    "x86_64": "x86_64",
}

# Swift/LLVM arch names -> the ABI directory names Android (and Gradle) use.
_ANDROID_ABIS = {
    "aarch64": "arm64-v8a",
    "x86_64": "x86_64",
    "armv7": "armeabi-v7a",
    "arm": "armeabi-v7a",
}


def _android_libpython_toolset(project_dir: Path, include_dir: str) -> Path:
    """Write a build-local toolset carrying the libpython link, and return it.

    Build-local, and passed with `--toolset`, because the alternatives both
    misfire.  `-Xlinker` reaches the host-side build tools as well as the
    cross-compiled target, and the host ld rejects an Android .so.  Writing the
    flags into the Swift SDK bundle's own toolset scopes them correctly but the
    bundle is *shared*: the flags outlive the build and are inherited by every
    later `swift build` against that SDK — including unrelated ones — pointing
    at a `-L` that by then is a deleted temporary directory.
    """
    lib_dir, lib_name = _android_libpython(include_dir)
    toolset = {
        "schemaVersion": "1.0",
        "linker": {"extraCLIOptions": [f"-L{lib_dir}", f"-l{lib_name}"]},
    }
    path = project_dir / ".build" / "pyswiftkit-libpython-toolset.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(toolset, indent=2))
    return path


def _android_libpython(include_dir: str) -> tuple[Path, str]:
    """Directory holding the target libpython, and the name to pass to `-l`.

    cibuildwheel points `PYO3_CROSS_LIB_DIR` at the cross-compiled prefix's lib
    directory for exactly this purpose; outside it, derive the sibling `lib` of
    the include directory the headers already come from, so both paths describe
    the same prefix.

    The `-l` name is read off the file that is actually there rather than built
    from the running interpreter's version, which is the *host* Python and free
    to differ from the target's.
    """
    lib_dir = os.environ.get("PYO3_CROSS_LIB_DIR")
    lib_path = Path(lib_dir) if lib_dir else Path(include_dir).parent.parent / "lib"

    # libpython3.13.so, not the versionless libpython3.so symlink: that is the
    # SONAME the interpreter image carries, so it is the name every other
    # Android extension module resolves against at load time.
    candidates = sorted(lib_path.glob("libpython3.*.so"))
    if not candidates:
        raise RuntimeError(
            f"no libpython3.*.so in {lib_path} — an Android extension module has "
            f"to link libpython (PEP 738), and it cannot be found. Set "
            f"PYO3_CROSS_LIB_DIR to the target prefix's lib directory."
        )
    return lib_path, candidates[0].name[len("lib"):-len(".so")]


def _build_android(project_dir: Path, config: PSKConfig, products: list[_Product], plat: str) -> None:
    parts = plat.split("-")
    # The platform tag's last segment is Android's *ABI* name, not the LLVM
    # arch: cibuildwheel produces android-28-arm64_v8a, which would otherwise
    # yield the nonexistent triple arm64_v8a-unknown-linux-android28. x86_64 is
    # spelled the same either way, which is why this only ever showed up on ARM.
    arch = _ABI_TO_ARCH.get(parts[-1], parts[-1])
    api  = int(parts[1]) if len(parts) >= 3 else 24
    api  = max(api, config.android_api_min)

    triple    = os.environ.get("SWIFT_TRIPLE", f"{arch}-unknown-linux-android{api}")
    swift_sdk = config.swift_sdk

    # Auto-detect the toolchain matching the SDK, so the compiler version and
    # the SDK's resources agree. Layouts differ per installer: Xcode/swift.org
    # .pkg give <name>.xctoolchain, swiftly gives a plain <name>/ directory.
    toolchain_bin = os.environ.get("SWIFT_SDK_TOOLCHAIN_BIN", "")
    if not toolchain_bin:
        sdk_base = swift_sdk.replace("_android", "")
        for tc_search in swift_toolchains_dirs():
            for tc in sorted(tc_search.iterdir()):
                if not tc.is_dir() or sdk_base not in tc.name:
                    continue
                candidate = tc / "usr" / "bin"
                if (candidate / "swift").exists():
                    toolchain_bin = str(candidate)
                    break
            if toolchain_bin:
                break

    base_path = os.environ.get("PATH", "")
    path = f"{toolchain_bin}{os.pathsep}{base_path}" if toolchain_bin else base_path

    # Patch the SDK bundle so the correct -resource-dir is used for this arch
    swift_sdks_base = swift_sdks_dir()
    if swift_sdks_base is None:
        raise FileNotFoundError(
            "No SwiftPM swift-sdks directory found on this machine.\n"
            "Install an Android Swift SDK with: swift sdk install <bundle-url>\n"
            "Or point SWIFT_SDKS_PATH at the directory holding the bundles."
        )
    swift_bundle    = swift_sdks_base / f"{swift_sdk}.artifactbundle" / "swift-android"
    resource_dir    = swift_bundle / "swift-resources" / "usr" / "lib" / f"swift-{arch}"
    include_dir = os.environ.get("CPATH") or sysconfig.get_path("include")
    if resource_dir.exists():
        patch_sdk_toolset(swift_bundle, arch, resource_dir)

    py_toolset = _android_libpython_toolset(project_dir, include_dir)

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
        # Every Package.swift in this stack tests SWIFT_ANDROID_HOME for
        # *presence* only ("are we cross-compiling to Android?") and never
        # reads a path out of it — so it must always be set here, or those
        # packages silently configure themselves for the host instead. The
        # Swift SDK bundle carries its own ndk-sysroot, so a real Android SDK
        # is genuinely optional for `swift build`; it's the fallback, not the
        # flag.
        "SWIFT_ANDROID_HOME": str(android_sdk_dir() or swift_bundle),
        # Android builds one architecture per invocation, and vendored
        # artifacts are laid out per ABI (Dependencies/android/<abi>/lib in
        # NucleantVulkan/Skia/ThorVG). Those Package.swift files can only see
        # the environment, so the ABI has to be handed to them explicitly —
        # without this they fall back to a default and every arch would link
        # arm64-v8a's binaries.
        "SWIFT_ANDROID_ABI": _ANDROID_ABIS.get(arch, arch),
        "SWIFT_TRIPLE": triple,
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
        *_python_header_flags(include_dir),
        # Carries the libpython link PEP 738 requires. Not -Xlinker: that
        # reaches the host-side build tools too, and the host ld rejects an
        # Android .so ("unknown file type").
        "--toolset", str(py_toolset),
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

    _stage_android_libs(project_dir, config, abi=_ANDROID_ABIS.get(arch, arch),
                        build_dir=build_dir)


def _stage_android_libs(project_dir: Path, config: PSKConfig, abi: str,
                        build_dir: Path) -> None:
    """Stage shared libraries into a wheel-root ``.libs/<abi>/``.

    Android wheels carrying shared libs (wgpu-native, thorvg, ...) put them at
    the *wheel root*, not beside the extension: every such wheel contributes to
    one merged ``site-packages/.libs/<abi>/``, which ksproject then moves into
    jniLibs. Same convention thorvg-cython's tools/add_android_libs.py already
    writes, and the layout the Gradle copySitePackagesNativeLibs task reads.

    Sources come from ``bundle-search-paths``; ``{abi}`` in an entry is
    substituted, since vendored deps are laid out per ABI (e.g.
    NucleantVulkan/Dependencies/android/<abi>/lib).
    """
    if not config.bundle_libs:
        return
    patterns = (
        config.bundle_libs if isinstance(config.bundle_libs, list)
        else []
    )
    if not patterns:
        # True means "walk the link graph", which needs ELF introspection this
        # path does not do — be explicit rather than silently ship nothing.
        sys.exit(
            "[pyswiftkit-builder] android bundle-libs must be an explicit list "
            "of filenames/globs (walking the link graph is not supported here)."
        )

    search: list[Path] = [build_dir]
    for entry in config.bundle_search_paths:
        resolved = entry.replace("{abi}", abi)
        path = Path(resolved)
        if not path.is_absolute():
            path = (project_dir / path).resolve()
        search.append(path)

    # Wipe the whole tree, not just this ABI's directory: one wheel is one
    # ABI, and .libs persists between builds in the source checkout — without
    # this, an arm64 wheel ends up carrying the x86_64 staging from the
    # previous run (inject_artifacts globs the entire .libs tree).
    root = project_dir / ".libs"
    if root.exists():
        shutil.rmtree(root)
    dest = root / abi
    dest.mkdir(parents=True, exist_ok=True)

    for pattern in patterns:
        hits = [m for d in search if d.is_dir() for m in sorted(d.glob(pattern))]
        if not hits:
            sys.exit(
                f"[pyswiftkit-builder] bundle-libs entry {pattern!r} matched "
                f"nothing for {abi}. Searched: "
                + ", ".join(str(d) for d in search)
            )
        for hit in hits:
            shutil.copy2(hit, dest / hit.name)
            print(f"[pyswiftkit-builder] .libs/{abi}/{hit.name}")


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


def _pyswiftkit_rpath(source_dir: str, macho: bool = True) -> str:
    """Compute the loader-relative rpath to pyswiftkit/ based on how deep the
    .so files will sit inside site-packages.

    The loader token differs by format — @loader_path on Mach-O, $ORIGIN on
    ELF — but the depth arithmetic is identical.

    source_dir depth examples (after stripping the source root):
      "src"              → depth 0 → @loader_path/pyswiftkit
      "src/macos_demos"  → depth 1 → @loader_path/../pyswiftkit
    """
    sd_parts = Path(source_dir).parts if source_dir else ()
    prefix_parts = sd_parts[1:] if sd_parts and sd_parts[0] in _SRC_ROOTS else sd_parts
    ups = "../" * len(prefix_parts)
    origin = "@loader_path" if macho else "$ORIGIN"
    return f"{origin}/{ups}pyswiftkit"


def _add_rpath_macos(lib: Path, rpath: str) -> None:
    """Add rpath to lib so it can find libPySwiftKit.dylib at runtime."""
    subprocess.check_call(
        ["install_name_tool", "-add_rpath", rpath, str(lib)],
        # suppress "already exists" warning on incremental rebuilds
        stderr=subprocess.DEVNULL,
    )
    print(f"[pyswiftkit-builder] rpath {rpath} → {lib.name}")


def _add_rpath_linux(lib: Path, rpath: str) -> None:
    """Add rpath to lib so it can find libPySwiftKit.so at runtime.

    patchelf has no idempotent "append one entry" mode, so read the current
    RUNPATH and rewrite it with the entry added.  Preserving what is already
    there matters: SwiftPM puts the toolchain's Swift runtime directory in
    RUNPATH, and that entry is what auditwheel follows to vendor the runtime.
    """
    current = subprocess.check_output(
        ["patchelf", "--print-rpath", str(lib)], text=True
    ).strip()
    entries = [e for e in current.split(":") if e]
    if rpath not in entries:
        entries.append(rpath)
    subprocess.check_call(["patchelf", "--set-rpath", ":".join(entries), str(lib)])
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

# ELF: 0x7F 'E' 'L' 'F'.
_ELF_MAGIC = b"\x7fELF"


def _is_native_binary(path: Path) -> bool:
    """True for a compiled shared library, which must keep its executable bit
    through the zip round trip — writestr() alone would store mode 0."""
    with open(path, "rb") as fh:
        head = fh.read(4)
    return head in _MACHO_MAGIC or head == _ELF_MAGIC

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
    # the loader-relative rpath (@loader_path/.dylibs, $ORIGIN/.libs) still
    # resolves once installed.
    vendored = sorted(p for p in source_dir.glob(f"{LIB_SUBDIR}/**/*") if p.is_file())
    # Android's shared libs live at the wheel *root* rather than beside the
    # extension, so several wheels merge into one site-packages/.libs/<abi>/.
    # Staged by _stage_android_libs(); empty on every other platform.
    root_libs_dir = project_dir / LIB_SUBDIR
    root_libs = sorted(p for p in root_libs_dir.glob("**/*") if p.is_file())
    if not artifacts and not vendored and not root_libs:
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
        # No wheel_prefix: these land at the wheel root so every Android wheel
        # merges into one site-packages/.libs/<abi>/.
        to_inject += [
            (str(f.relative_to(project_dir)), f) for f in root_libs
        ]

        for arc_name, fpath in to_inject:
            if arc_name in existing_names:
                continue  # already present from setuptools package-data pickup
            data = fpath.read_bytes()
            info = zipfile.ZipInfo(arc_name)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (0o755 if _is_native_binary(fpath) else 0o644) << 16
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
