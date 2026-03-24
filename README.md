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

## All `[tool.pyswiftkit]` options

| Key                  | Default                        | Description |
|----------------------|--------------------------------|-------------|
| `products`           | *(required)*                   | List of lowercase Swift product names |
| `source-dir`         | `""` (flat layout)             | Prefix directory — e.g. `"src"` |
| `build-config`       | `"release"`                    | `swift build -c` value. Env: `SWIFT_BUILD_CONFIG` |
| `swift-sdk`          | auto-detected (Android only)   | Android SDK bundle name. Env: `SWIFT_SDK` |
| `android-api-min`    | `28`                           | Minimum Android API level |
| `extra-swift-flags`  | `[]`                           | Flags appended verbatim to `swift build` |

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
