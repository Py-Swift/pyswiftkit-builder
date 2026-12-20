# pyswiftkit-builder

A [PEP 517](https://peps.python.org/pep-0517/) build backend for Python packages backed by [PySwiftKit](https://github.com/Py-Swift/PySwiftKit) Swift libraries.

Wraps `setuptools` for all standard wheel/sdist packaging and injects a `swift build` step before the wheel is assembled — so consumers only need a `pyproject.toml`, no `setup.py`.

Supports **macOS** and **Android** cross-compilation (via cibuildwheel).  
Automatically runs `.pyi` stub generation if [PyFileGenerator](https://github.com/Py-Swift/PyFileGenerator) is in the Swift package's dependency graph.

---

## Installation

```toml
[build-system]
requires = ["pyswiftkit-builder"]
build-backend = "pyswiftkit_builder"
```

That's the only change needed to your `pyproject.toml`. No `setup.py`.

---

## Minimal example

```toml
[build-system]
requires = ["pyswiftkit-builder"]
build-backend = "pyswiftkit_builder"

[project]
name = "greeter"
version = "0.1.0"
requires-python = ">=3.13"
dependencies = ["pyswiftkit"]

[tool.pyswiftkit]
products = ["greeter"]
```

The `products` list contains lowercase Swift dynamic library product names.  
Each name drives everything automatically:

| What                      | Value              |
|---------------------------|--------------------|
| Swift product built       | `greeter`          |
| Python package directory  | `greeter/`         |
| Installed native library  | `greeter/greeter.so` |
| CPython init symbol        | `PyInit_greeter`   |

---

## Multiple products with `src/` layout

```toml
[build-system]
requires = ["pyswiftkit-builder"]
build-backend = "pyswiftkit_builder"

[project]
name = "macos-demos"
version = "0.1.0"
requires-python = ">=3.13"
dependencies = ["pyswiftkit"]

[tool.setuptools.packages.find]
where = ["src"]
include = ["greeter*", "modals*", "py_filemanager*"]

[tool.setuptools.package-data]
"*" = ["*.so", "*.dylib", "*.pyi", "py.typed"]

[tool.pyswiftkit]
source-dir = "src"           # Python packages live under src/<name>/
products = [
    "greeter",
    "modals",
    "py_filemanager",
]
```

All products are built in a **single** `swift build` invocation (SPM resolves the graph once). Artifacts are then copied into their respective package directories.

---

## Platform overrides

Any top-level key can be overridden per-platform using sub-tables — the same merge strategy as cibuildwheel:

```toml
[tool.pyswiftkit]
source-dir = "src"
products = ["greeter", "modals"]
build-config = "release"

[tool.pyswiftkit.android]
# swift-sdk is auto-detected from the newest *_android.artifactbundle in
# ~/Library/org.swift.swiftpm/swift-sdks/ — only set this to pin a version:
# swift-sdk = "swift-6.3-DEVELOPMENT-SNAPSHOT-2026-03-05-a_android"
extra-swift-flags = ["-Xswiftc", "-Onone"]

[tool.pyswiftkit.macos]
build-config = "debug"
```

Supported platform keys: `android`, `macos`, `ios`, `windows`, `linux`.

---

## Python versions

One checkout can be built for several Python versions in turn, which is what
cibuildwheel does with `build = "cp313-* cp314-* cp315-*"`. Nothing has to be
set for that. Every `swift build` is told to read `Python.h` from the
interpreter the wheel is being built for, and no build reuses what another
Python version compiled. Each version is a full Swift build.

---

## All `[tool.pyswiftkit]` options

| Key                  | Default                        | Description |
|----------------------|--------------------------------|-------------|
| `products`           | *(required)*                   | List of lowercase Swift product names |
| `source-dir`         | `""` (flat layout)             | Prefix directory — e.g. `"src"` |
| `build-config`       | `"release"`                    | `swift build -c` value. Env: `SWIFT_BUILD_CONFIG` |
| `swift-sdk`          | auto-detected (Android only)   | Android SDK bundle name. Env: `SWIFT_SDK` |
| `android-api-min`    | `28`                           | Minimum Android API level |
| `extra-swift-flags`  | `[]`                           | Flags appended verbatim to `swift build` |
| `bundle-libs`        | `false`                        | `true` to vendor the computed closure, or a list of filenames/globs. macOS, iOS & Linux |
| `bundle-search-paths`| `[]`                           | Extra directories searched for explicitly listed entries |
| `bundle-exclude`     | `[]`                           | Extra library filenames never vendored — adds to the built-in list |

---

## Bundling dynamic dependencies (`bundle-libs`)

If your Swift package builds its dependencies as **dynamic** libraries, each
product links them through `@rpath` — which resolves inside the SwiftPM build
directory, but nowhere in an installed wheel. Set `bundle-libs` to vendor them:

```toml
[tool.pyswiftkit]
products = ["greeter"]
bundle-libs = true
```

The builder walks the link graph of the built `.so` files, copies every
reachable library into a vendor subdirectory next to them, and adds a
loader-relative rpath to each extension:

| Format | Vendor dir | rpath added | Tooling |
|---|---|---|---|
| Mach-O (macOS, iOS) | `<package>/.dylibs/` | `@loader_path/.dylibs` | `otool`, `install_name_tool` |
| ELF (Linux) | `<package>/.libs/` | `$ORIGIN/.libs` | `patchelf` |

The copies need no rewriting of their own: SwiftPM gives them
`@rpath/lib<name>.dylib` install names / an `$ORIGIN` RUNPATH, so sharing a
directory is enough for them to find each other. On Mach-O the closure also
picks up `.framework` bundles; ELF has no equivalent.

### Listing libraries explicitly

`bundle-libs` also takes a list, which is the form to use when a library is
opened at runtime with `dlopen`, lives outside the SwiftPM build directory, or
otherwise never appears in a load command — none of which graph-walking can see:

```toml
[tool.pyswiftkit.macos]
bundle-libs = [
    "libNucleant*.dylib",        # globs are fine
    "MoltenVK.framework",
    "ThorVG.framework",
]
bundle-search-paths = ["../NucleantVulkan/.build/release"]
```

Entries are filenames or globs. `bundle-search-paths` adds directories to look
in beyond the SwiftPM bin dir, relative to the project root; earlier paths
shadow later ones. An entry matching nothing **fails the build** — the reason to
list libraries by hand is to find out at build time rather than ship a wheel
that is quietly missing one.

Put the list in a **platform table**, not at the top level — filenames are
platform-specific (`.dylib` vs `.so`, and frameworks exist only on Apple):

```toml
[tool.pyswiftkit.linux]
bundle-libs = ["libNucleant*.so"]
bundle-search-paths = ["../NucleantVulkan/.build/release"]
```

Windows is the remaining gap: it has no rpath concept at all, so setting
`bundle-libs` there raises rather than silently producing a wheel with nothing
bundled. Android raises too, for a different reason — its libraries load from
`jniLibs`, placed by the app build, so there is nothing for the wheel to carry.

On Linux, `bundle-libs` matters for `pip install .` and `uv run` against a path
dependency, where no repair step ever runs. Under cibuildwheel `auditwheel`
already does this job (it follows the toolchain entry SwiftPM leaves in
RUNPATH), so the two overlap — see *cibuildwheel* below.

When `bundle-libs = true`, the closure is computed rather than configured —
nothing to keep in sync, and libraries statically linked into another product
never appear. The list form wins where the two disagree.

**`libPySwiftKit.dylib` is never bundled.** It ships in the `pyswiftkit` wheel
and is reached through the `@loader_path/../pyswiftkit` rpath the builder
already adds; a second copy would load two instances of the same Swift runtime
into one process. Add your own exclusions with `bundle-exclude = [...]`, which
extends that built-in list rather than replacing it.

### Turn cibuildwheel's repair step off

`bundle-libs` does delocate's job, so leave delocate out of it:

```toml
[tool.cibuildwheel.macos]
repair-wheel-command = ""
```

This is not just redundancy. delocate resolves the bundled libraries through the
`@loader_path/.dylibs` rpath, then rewrites each `@rpath/libFoo.dylib` install
name to the longer `@loader_path/.dylibs/libFoo.dylib` — and `install_name_tool`
fails outright, because SwiftPM does not link with `-headerpad_max_install_names`
and the load commands have no room to grow:

```
error: changing install names or rpaths can't be redone for: nucleant/app.so
(for architecture x86_64) because larger updated load commands do not fit
```

Without `bundle-libs`, the repair step needs the opposite treatment — it has to
be told not to chase the dependencies that are missing on purpose:

```toml
[tool.cibuildwheel.macos]
repair-wheel-command = "delocate-wheel --ignore-missing-dependencies -w {dest_dir} {wheel}"
```

### Linux: pick `bundle-libs` **or** auditwheel, not both

Linux has no equivalent of the load-command problem above, so `auditwheel` works
fine and is the better default under cibuildwheel — it also rewrites the ELF
`e_ident` / glibc tags needed for a valid `manylinux` wheel, which `bundle-libs`
does not. It does need telling what *not* to graft in:

```toml
[tool.cibuildwheel.linux]
repair-wheel-command = """
auditwheel repair --exclude libPySwiftKit.so \
                  --exclude 'libvulkan.so.*' \
                  --exclude 'libwayland-client.so.*' \
                  --exclude 'libfontconfig.so.*' \
                  -w {dest_dir} {wheel}
"""
```

`--exclude libPySwiftKit.so` is not optional. auditwheel knows nothing about the
sibling-wheel convention, so without it the repair aborts outright:

```
ValueError: Cannot repair wheel, because required library
"libPySwiftKit.so" could not be located
```

and if it *could* find it, it would vendor a second copy — the duplicate Swift
runtime this whole section exists to avoid. The rest are libraries that must
come from the host rather than the wheel: the Vulkan loader resolves the host's
ICD files, `libwayland-client` has to match the running compositor, and
fontconfig owns the system font cache. Everything genuinely ours — the Swift
runtime, `libwgpu_native`, `libthorvg`, `libshaderc`, `libspirv-cross` — is
still vendored.

Running both double-vendors. `bundle-libs` copies the Swift runtime into
`<package>/.libs/` and adds `$ORIGIN/.libs`; auditwheel then resolves through
that rpath, copies the same libraries *again* into `<package>.libs/` under
hash-mangled names, and points the extension at those. Two copies of
`libswiftCore.so` in one process means two Swift runtimes — the exact failure
mode the exclusion of `libPySwiftKit` above exists to prevent. So on Linux:

* **cibuildwheel** — leave `bundle-libs` unset, let auditwheel do it.
* **`pip install .` / `uv run` on a path dependency** — no repair step runs, so
  `bundle-libs` is what makes the build tree's Swift runtime reachable.

---

## `.pyi` stub generation

If your Swift package depends on [PyFileGenerator](https://github.com/Py-Swift/PyFileGenerator), `pyswiftkit-builder` will automatically invoke the `PyiFileGenerator` SPM command plugin after the build, writing `.pyi` type stubs alongside each product's `.so` — no extra configuration needed.

```toml
# Package.swift (consumer)
.package(url: "https://github.com/Py-Swift/PyFileGenerator", from: "0.1.0")
```

The builder detects the plugin via `swift package plugin --list` and silently skips stub generation if it is not present.

---

## cibuildwheel (Android)

```toml
[tool.cibuildwheel]
build = "cp313-*"
skip  = ["*-manylinux*", "*-musllinux*", "*-win32", "*-win_amd64"]

[tool.cibuildwheel.macos]
repair-wheel-command = "delocate-wheel --ignore-missing-dependencies -w {dest_dir} {wheel}"

[tool.cibuildwheel.environment]
MACOSX_DEPLOYMENT_TARGET = "13.0"
ANDROID_HOME = "/path/to/android/sdk"
```

```bash
cibuildwheel --platform android --archs x86_64 --output-dir dist/
```

The Android Swift SDK bundle is auto-detected from `~/Library/org.swift.swiftpm/swift-sdks/`.

---

## License

MIT
