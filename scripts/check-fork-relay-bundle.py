#!/usr/bin/env python3
"""Validate the trusted fork extension's authority, build stamp and exact package parity."""
import argparse
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parent.parent
EXT = ROOT / "packages/browser-relay"
RELAY = ROOT / "packages/coding-agent/src/tools/browser/relay"
FILES = {"LICENSE", "background.js", "manifest.json", "options.html", "options.js"}
EXPECTED = {
    "manifest_version": 3,
    "name": "OMP Browser Relay",
    "version": "0.1.0",
    "description": "Lets the omp coding agent drive your existing tabs through a local CDP relay.",
    "author": "Stencil Labs, Inc.",
    "homepage_url": "https://omp.sh",
    "permissions": ["debugger", "tabs", "tabGroups", "storage", "alarms"],
    "background": {"service_worker": "background.js"},
    "options_page": "options.html",
    "action": {"default_title": "OMP Browser Relay (click for settings)"},
}

def require(condition, message):
    if not condition:
        raise SystemExit(message)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage-e2e", type=Path)
    options = parser.parse_args()
    source = json.loads((EXT / "extension/manifest.json").read_bytes())
    require(source == EXPECTED, "Fork extension manifest changed")
    omp_version = json.loads((ROOT / "packages/coding-agent/package.json").read_bytes())["version"]
    generated = RELAY / "extension.generated.json"
    if generated.is_file():
        require(omp_version == "19.3.0", "Unreviewed generated relay packaging transition")
        bundle = json.loads(generated.read_bytes())
        require(set(bundle) == {"build", "files"}, "Unexpected extension bundle metadata")
        require(set(bundle["files"]) == FILES, "Unexpected or missing embedded extension file")
        require(all(isinstance(v, str) for v in bundle["files"].values()), "Unexpected binary extension asset")
        embedded = {n: v.encode() for n, v in bundle["files"].items()}
        digest = hashlib.sha256()
        for name in sorted(embedded):
            digest.update(name.encode() + b"\0" + embedded[name] + b"\0")
        build = digest.hexdigest()[:16]
        require(bundle["build"] == build, "Incorrect embedded extension build stamp")
        stamp = (
            f"const OMP_INSTALL_VERSION = {json.dumps(omp_version)};\n"
            f"const OMP_INSTALL_BUILD = {json.dumps(build)};\n"
        ).encode()
    else:
        require(omp_version == "19.0.1", "Missing generated extension on non-legacy version")
        embedded = {n: (RELAY / f"extension-assets/{n}.txt").read_bytes() for n in FILES}
        stamp = f"const OMP_INSTALL_VERSION = {json.dumps(omp_version)};\n".encode()
    require(json.loads(embedded["manifest.json"]) == EXPECTED, "Embedded manifest changed")
    worker = embedded["background.js"]
    for disallowed in (b"connectNative", b"sendNativeMessage", b"chrome.scripting", b"chrome.sidePanel"):
        require(disallowed not in worker, "Unexpected permission-dependent API in worker")
    if options.stage_e2e:
        require(generated.is_file(), "E2E staging requires the reviewed generated archive")
        stored = dict(embedded)
        stored["background.js"] = stamp + worker
        stored["manifest.json"] = json.dumps({**source, "version_name": omp_version}).encode()
        options.stage_e2e.mkdir(parents=True, exist_ok=False)
        for name, content in stored.items():
            (options.stage_e2e / name).write_bytes(content)
        print(f"Staged validated extension files for Chrome E2E on {omp_version}")
        return
    with ZipFile(EXT / "dist/omp-browser-relay-extension.zip") as archive:
        require(sorted(archive.namelist()) == sorted(FILES), "Unexpected or duplicate ZIP member")
        for name in sorted(FILES):
            stored = archive.read(name)
            require(stored == (EXT / "dist/extension" / name).read_bytes(), f"ZIP/directory mismatch: {name}")
            if name == "background.js":
                require(stored == stamp + embedded[name], "Packed worker stamp or embedded parity mismatch")
            elif name == "manifest.json":
                packed = json.loads(stored)
                require(packed.pop("version_name", None) == omp_version, "Packed manifest version mismatch")
                require(packed == EXPECTED, "Packed extension manifest changed")
            else:
                require(stored == embedded[name], f"Embedded packaging parity mismatch: {name}")
    print(f"Verified source, embedded, unpacked and ZIP relay for {omp_version}")

if __name__ == "__main__":
    main()
