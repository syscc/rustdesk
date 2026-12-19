#!/usr/bin/env python3
"""Verify a complete staged RustDesk delivery and optionally publish it."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path


def run(command: list[str], *, capture: bool = False) -> str:
    result = subprocess.run(command, check=False, text=True, capture_output=capture)
    if result.returncode:
        detail = result.stderr.strip() if capture else ""
        raise RuntimeError(f"command failed: {' '.join(command)}{': ' + detail if detail else ''}")
    return result.stdout.strip() if capture else ""


def expected(version: str) -> list[set[str]]:
    prefix = f"rustdesk-{version}-"
    return [
        {f"{prefix}0-x86_64.pkg.tar.zst"},
        {f"{prefix}0.aarch64-suse.rpm"},
        {f"{prefix}0.aarch64.rpm"},
        {f"{prefix}0.x86_64-suse.rpm"},
        {f"{prefix}0.x86_64.rpm"},
        {f"{prefix}aarch64.apk", f"{prefix}aarch64-signed.apk"},
        {f"{prefix}aarch64.AppImage"},
        {f"{prefix}aarch64.deb"},
        {f"{prefix}aarch64.dmg"},
        {f"{prefix}aarch64.exe"},
        {f"{prefix}aarch64.flatpak"},
        {f"{prefix}aarch64.msi"},
        {f"{prefix}armv7-sciter.deb"},
        {f"{prefix}armv7.apk", f"{prefix}armv7-signed.apk"},
        {f"{prefix}universal.apk", f"{prefix}universal-signed.apk"},
        {f"{prefix}unsigned.tar.gz"},
        {f"{prefix}x86-sciter.exe"},
        {f"{prefix}x86_64-sciter.deb"},
        {f"{prefix}x86_64-sciter.flatpak"},
        {f"{prefix}x86_64.apk", f"{prefix}x86_64-signed.apk"},
        {f"{prefix}x86_64.AppImage"},
        {f"{prefix}x86_64.deb"},
        {f"{prefix}x86_64.dmg"},
        {f"{prefix}x86_64.exe"},
        {f"{prefix}x86_64.flatpak"},
        {f"{prefix}x86_64.msi"},
        {"rustdesk.sbom.json"},
    ]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--staged", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()

    version = args.tag.removeprefix("v")
    files = sorted(path for path in args.staged.rglob("*") if path.is_file())
    by_name: dict[str, list[Path]] = {}
    for path in files:
        by_name.setdefault(path.name, []).append(path)

    missing = [sorted(options) for options in expected(version) if not any(name in by_name for name in options)]
    if missing:
        raise RuntimeError("missing required release assets: " + ", ".join("/".join(item) for item in missing))
    selected: list[Path] = []
    for options in expected(version):
        matches = [path for name in options for path in by_name.get(name, [])]
        if len(matches) != 1:
            raise RuntimeError("asset must occur exactly once: " + ", ".join(sorted(options)))
        selected.append(matches[0])

    if args.output.exists():
        shutil.rmtree(args.output)
    args.output.mkdir(parents=True)
    manifest = []
    for source in sorted(selected, key=lambda path: path.name):
        destination = args.output / source.name
        shutil.copy2(source, destination)
        digest = hashlib.sha256(destination.read_bytes()).hexdigest()
        manifest.append({"name": destination.name, "size": destination.stat().st_size, "sha256": digest})
    (args.output / "SHA256SUMS").write_text(
        "".join(f"{item['sha256']}  {item['name']}\n" for item in manifest), encoding="utf-8"
    )
    (args.output / "delivery-manifest.json").write_text(
        json.dumps({"tag": args.tag, "assets": manifest}, indent=2) + "\n", encoding="utf-8"
    )

    if args.publish:
        repository = os.environ.get("GITHUB_REPOSITORY", "syscc/rustdesk")
        view = subprocess.run(
            ["gh", "release", "view", args.tag, "--repo", repository],
            check=False, text=True, capture_output=True,
        )
        if view.returncode:
            run(["gh", "release", "create", args.tag, "--repo", repository,
                 "--title", args.tag, "--notes", "Automated RustDesk upstream snapshot delivery"])
        for path in sorted(args.output.iterdir()):
            run(["gh", "release", "upload", args.tag, str(path), "--repo", repository, "--clobber"])
        run(["gh", "release", "edit", args.tag, "--repo", repository,
             "--draft=false", "--prerelease=false", "--title", args.tag])
    print(json.dumps({"tag": args.tag, "assets": len(manifest), "output": str(args.output)}, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as error:
        print(f"::error::{error}")
        raise SystemExit(1)
