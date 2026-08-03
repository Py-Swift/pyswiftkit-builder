"""pyswiftkit_builder._android — Android Swift SDK toolset patching.

SwiftPM strips the API suffix from the target triple when resolving the
resource-dir (android28 → android) then falls back to the first registered
arch (armv7) when no exact match is found.  The workaround is to create a
per-arch toolset JSON inside the SDK bundle that injects the correct
-resource-dir, and update swift-sdk.json so every triple for that arch
references it.

Toolset options apply to TARGET builds only — host-tool builds (macro
plugins compiled for macOS) are unaffected.
"""
from __future__ import annotations

import json
from pathlib import Path


def patch_sdk_toolset(sdk_bundle: Path, arch: str, resource_dir: Path) -> None:
    """Write (or update) a per-arch toolset JSON and wire it into swift-sdk.json."""
    toolset_name = f"swift-toolset-{arch}.json"
    toolset_path = sdk_bundle / toolset_name

    # Start from the base toolset so we inherit -fPIC, -fuse-ld=lld, etc.
    base = sdk_bundle / "swift-toolset.json"
    toolset = json.loads(base.read_text()) if base.exists() else {"schemaVersion": "1.0"}

    # Remove any previous -resource-dir then append the correct one
    raw_opts: list[str] = list(
        toolset.setdefault("swiftCompiler", {}).get("extraCLIOptions", [])
    )
    cleaned: list[str] = []
    skip = False
    for opt in raw_opts:
        if skip:
            skip = False
            continue
        if opt == "-resource-dir":
            skip = True
            continue
        cleaned.append(opt)
    cleaned += ["-resource-dir", str(resource_dir)]
    toolset["swiftCompiler"]["extraCLIOptions"] = cleaned
    toolset_path.write_text(json.dumps(toolset, indent=2))

    # Point every triple for this arch at the new per-arch toolset
    sdk_json_path = sdk_bundle / "swift-sdk.json"
    sdk_data = json.loads(sdk_json_path.read_text())
    changed = False
    for triple, info in sdk_data.get("targetTriples", {}).items():
        if triple.startswith(arch + "-"):
            existing: list[str] = info.get("toolsetPaths", [])
            if toolset_name not in existing:
                info["toolsetPaths"] = [toolset_name] + [
                    p for p in existing if p != "swift-toolset.json"
                ]
                changed = True
    if changed:
        sdk_json_path.write_text(json.dumps(sdk_data, indent=2))
