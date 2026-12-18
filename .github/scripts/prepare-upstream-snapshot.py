#!/usr/bin/env python3
"""Prepare and optionally dispatch a fixed upstream RustDesk build snapshot."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


TAG_PATTERN = re.compile(r"^v?\d+\.\d+\.\d+$")
REPOSITORY_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SNAPSHOT_REF_PATTERN = re.compile(r"^syscc-build/[A-Za-z0-9._/-]+$")
REQUIRED_BUILD_INPUTS = ("upload-artifact", "upload-tag")
WORKFLOW_PATH = Path(".github/workflows/flutter-tag.yml")
BUILD_WORKFLOW_PATH = Path(".github/workflows/flutter-build.yml")
METADATA_PATH = Path(".syscc/upstream-snapshot.json")
RELEASE_ACTION_PATTERN = re.compile(r"^\s*uses:\s+softprops/action-gh-release@")
IF_PATTERN = re.compile(r"^(\s*)if:\s*(.+?)(\r?\n)?$")


class SnapshotError(RuntimeError):
    """A snapshot cannot be prepared safely."""


def run(
    command: list[str],
    cwd: Path | None = None,
    *,
    capture: bool = False,
    env: dict[str, str] | None = None,
) -> str:
    result = subprocess.run(
        command,
        cwd=cwd,
        check=False,
        text=True,
        capture_output=capture,
        env=env,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() if capture else ""
        suffix = f": {detail[-2000:]}" if detail else ""
        raise SnapshotError(f"Command failed ({result.returncode}): {' '.join(command)}{suffix}")
    return result.stdout.strip() if capture else ""


def validate_repository(repository: str) -> None:
    if REPOSITORY_PATTERN.fullmatch(repository) is None:
        raise SnapshotError(f"Invalid GitHub repository: {repository}")


def validate_tag(tag: str) -> None:
    if TAG_PATTERN.fullmatch(tag) is None:
        raise SnapshotError(f"Only stable X.Y.Z tags are supported: {tag}")


def validate_snapshot_ref(snapshot_ref: str) -> None:
    if SNAPSHOT_REF_PATTERN.fullmatch(snapshot_ref) is None:
        raise SnapshotError(f"Snapshot ref must start with syscc-build/: {snapshot_ref}")


def repository_url(repository: str) -> str:
    validate_repository(repository)
    return f"https://github.com/{repository}.git"


def resolve_tag(repository: str, tag: str) -> str:
    validate_tag(tag)
    output = run(
        [
            "git",
            "ls-remote",
            repository_url(repository),
            f"refs/tags/{tag}",
            f"refs/tags/{tag}^{{}}",
        ],
        capture=True,
    )
    refs: dict[str, str] = {}
    for line in output.splitlines():
        fields = line.split()
        if len(fields) == 2:
            refs[fields[1]] = fields[0]
    sha = refs.get(f"refs/tags/{tag}^{{}}") or refs.get(f"refs/tags/{tag}")
    if sha is None or re.fullmatch(r"[0-9a-f]{40}", sha) is None:
        raise SnapshotError(f"Could not resolve upstream tag to a commit: {repository}:{tag}")
    return sha


def checkout_source(repository: str, tag: str, expected_sha: str, destination: Path) -> str:
    destination.parent.mkdir(parents=True, exist_ok=True)
    run(
        [
            "git",
            "clone",
            "--depth",
            "1",
            "--recurse-submodules",
            "--branch",
            tag,
            repository_url(repository),
            str(destination),
        ]
    )
    actual_sha = run(["git", "rev-parse", "HEAD"], cwd=destination, capture=True)
    if actual_sha != expected_sha:
        raise SnapshotError(
            f"Upstream tag moved during checkout: expected {expected_sha}, got {actual_sha}"
        )
    return actual_sha


def workflow_call_inputs(workflow: str) -> set[str]:
    marker = workflow.find("workflow_call:")
    if marker < 0:
        raise SnapshotError("Upstream flutter-build.yml does not expose workflow_call")
    end = workflow.find("\nenv:", marker)
    block = workflow[marker:] if end < 0 else workflow[marker:end]
    return set(re.findall(r"(?m)^      ([A-Za-z0-9_-]+):\s*$", block))


def adapt_build_workflow(build_workflow: str) -> str:
    """Add only the release gate needed by the snapshot trigger."""
    if "      publish-release:" not in build_workflow:
        match = re.search(r"(?m)^      upload-tag:\n(?:^        .*\n)*", build_workflow)
        if match is None:
            raise SnapshotError("Could not locate upload-tag in upstream flutter-build.yml")
        release_input = (
            "      publish-release:\n"
            "        type: boolean\n"
            "        default: true\n"
        )
        build_workflow = build_workflow[: match.end()] + release_input + build_workflow[match.end() :]

    lines = build_workflow.splitlines(keepends=True)
    release_indices = [
        index
        for index, line in enumerate(lines)
        if RELEASE_ACTION_PATTERN.match(line)
    ]
    if not release_indices:
        raise SnapshotError("No active Release action found in upstream flutter-build.yml")

    gated = 0
    for action_index in reversed(release_indices):
        action_indent = len(lines[action_index]) - len(lines[action_index].lstrip())
        condition_index: int | None = None
        for index in range(action_index - 1, -1, -1):
            candidate = lines[index]
            if candidate.strip() == "":
                continue
            candidate_indent = len(candidate) - len(candidate.lstrip())
            if candidate_indent < action_indent:
                break
            match = IF_PATTERN.match(candidate)
            if match and len(match.group(1)) == action_indent:
                condition_index = index
                break
        if condition_index is None:
            for index in range(action_index + 1, len(lines)):
                candidate = lines[index]
                if candidate.strip() == "":
                    continue
                candidate_indent = len(candidate) - len(candidate.lstrip())
                if candidate_indent < action_indent:
                    break
                match = IF_PATTERN.match(candidate)
                if match and len(match.group(1)) == action_indent:
                    condition_index = index
                    break
        if condition_index is None:
            lines.insert(action_index, " " * action_indent + "if: inputs.publish-release == true\n")
        else:
            condition = IF_PATTERN.match(lines[condition_index])
            assert condition is not None
            if "inputs.publish-release" not in condition.group(2):
                ending = condition.group(3) or "\n"
                lines[condition_index] = (
                    f"{condition.group(1)}if: {condition.group(2)} && "
                    f"inputs.publish-release == true{ending}"
                )
        gated += 1
    if gated != len(release_indices):
        raise SnapshotError("Could not gate every upstream Release action")
    return "".join(lines)


def snapshot_workflow(build_workflow: str) -> str:
    inputs = workflow_call_inputs(build_workflow)
    missing = [name for name in REQUIRED_BUILD_INPUTS if name not in inputs]
    if missing:
        raise SnapshotError(
            "Upstream flutter-build.yml is missing supported inputs: " + ", ".join(missing)
        )

    publish_metadata = ""
    if "publish-update-metadata" in inputs:
        publish_metadata = "      publish-update-metadata: false\n"

    return f'''name: Syscc upstream snapshot build
run-name: RustDesk ${{{{ inputs.upload-tag }}}} from ${{{{ github.ref_name }}}}

on:
  workflow_dispatch:
    inputs:
      source-ref:
        description: Compatibility input; the snapshot source is already fixed by this ref
        required: true
        type: string
      upload-artifact:
        description: Upload the packages as Actions artifacts
        required: true
        default: false
        type: boolean
      publish-release:
        description: Publish packages to the target repository Release
        required: true
        default: false
        type: boolean
      upload-tag:
        description: Release tag passed to the upstream build workflow
        required: true
        type: string

permissions:
  contents: write

jobs:
  run-upstream-build:
    uses: ./.github/workflows/flutter-build.yml
    secrets: inherit
    with:
      upload-artifact: ${{{{ inputs.upload-artifact }}}}
      upload-tag: ${{{{ inputs.upload-tag }}}}
      publish-release: ${{{{ inputs.publish-release }}}}
{publish_metadata}'''


def submodule_status(source: Path) -> list[dict[str, Any]]:
    output = run(["git", "submodule", "status", "--recursive"], cwd=source, capture=True)
    result: list[dict[str, Any]] = []
    for line in output.splitlines():
        fields = line.strip().split()
        if len(fields) < 2:
            continue
        marker = fields[0][0]
        result.append(
            {
                "path": fields[1],
                "sha": fields[0].lstrip("+-U"),
                "dirty": marker in "+-U",
            }
        )
    return result


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_metadata(
    source: Path,
    *,
    repository: str,
    tag: str,
    source_sha: str,
    snapshot_ref: str,
    override_script: Path,
    source_submodules: list[dict[str, Any]],
    materialized_submodules: list[str],
) -> None:
    metadata = {
        "schema": 1,
        "source_repository": repository,
        "source_tag": tag,
        "source_sha": source_sha,
        "snapshot_ref": snapshot_ref,
        "snapshot_base_sha": None,
        "override_script_sha256": file_sha256(override_script),
        "submodules": source_submodules,
        "materialized_submodules": materialized_submodules,
    }
    target = source / METADATA_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(metadata, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def materialize_submodule(source: Path, relative_path: str) -> None:
    path = source / relative_path
    if not path.is_dir():
        raise SnapshotError(f"Missing submodule directory: {relative_path}")
    nested_git = path / ".git"
    if nested_git.is_dir():
        shutil.rmtree(nested_git)
    elif nested_git.exists():
        nested_git.unlink()
    run(["git", "rm", "--cached", "-r", "--ignore-unmatch", "--", relative_path], cwd=source)
    run(["git", "add", "-f", "--", relative_path], cwd=source)
    staged = run(["git", "ls-files", "--stage", "--", relative_path], cwd=source, capture=True)
    if not staged or any(line.startswith("160000 ") for line in staged.splitlines()):
        raise SnapshotError(f"Failed to materialize submodule: {relative_path}")


def apply_overrides(
    source: Path,
    override_script: Path,
    *,
    apply_syscc_overrides: bool,
    apply_hbb_overrides: bool,
    pre_elevate_service: bool,
) -> None:
    if apply_syscc_overrides and os.environ.get("FIXED_PASSWORD", "").strip():
        raise SnapshotError(
            "FIXED_PASSWORD cannot be embedded in a public snapshot; "
            "complete the managed-credential design before enabling it"
        )
    environment = os.environ.copy()
    environment.update(
        {
            "GITHUB_WORKSPACE": str(source),
            "SYSCC_SOURCE_ROOT": str(source),
            "APPLY_SYSCC_OVERRIDES": "true" if apply_syscc_overrides else "false",
            "APPLY_HBB_CONFIG_OVERRIDES": "true" if apply_hbb_overrides else "false",
            "PRE_ELEVATE_SERVICE": "true" if pre_elevate_service else "false",
        }
    )
    result = subprocess.run(
        [sys.executable, str(override_script)],
        cwd=source,
        env=environment,
        check=False,
        text=True,
        capture_output=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise SnapshotError(f"Source override failed: {detail[-4000:]}")


def ensure_clean_submodules(source: Path) -> None:
    result = subprocess.run(
        [
            "git",
            "submodule",
            "foreach",
            "--recursive",
            "git diff --quiet && git diff --cached --quiet && test -z \"$(git ls-files --others --exclude-standard)\"",
        ],
        cwd=source,
        check=False,
        text=True,
        capture_output=True,
    )
    if result.returncode != 0:
        detail = result.stdout.strip() or result.stderr.strip()
        raise SnapshotError(
            "Snapshot contains modified submodule content; use a reproducible submodule commit "
            f"before enabling these overrides: {detail[-2000:]}"
        )


def commit_snapshot(source: Path, snapshot_ref: str) -> tuple[str, str]:
    source_head = run(["git", "rev-parse", "HEAD"], cwd=source, capture=True)
    run(["git", "config", "user.name", "syscc snapshot"], cwd=source)
    run(["git", "config", "user.email", "actions@syscc.invalid"], cwd=source)
    run(["git", "switch", "--orphan", snapshot_ref, "--discard-changes"], cwd=source)
    run(["git", "checkout", source_head, "--", "."], cwd=source)
    run(["git", "add", "-A"], cwd=source)
    run(["git", "commit", "-m", f"syscc: prepare RustDesk {snapshot_ref} snapshot"], cwd=source)
    base_sha = run(["git", "rev-parse", "HEAD"], cwd=source, capture=True)

    metadata_path = source / METADATA_PATH
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["snapshot_base_sha"] = base_sha
    metadata_path.write_text(json.dumps(metadata, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    run(["git", "add", str(METADATA_PATH)], cwd=source)
    run(["git", "commit", "-m", "Record snapshot metadata"], cwd=source)
    final_sha = run(["git", "rev-parse", "HEAD"], cwd=source, capture=True)
    return base_sha, final_sha


def push_snapshot(source: Path, repository: str, snapshot_ref: str) -> None:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        raise SnapshotError("GITHUB_TOKEN is required to push a snapshot")
    basic_auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    run(
        [
            "git",
            "-c",
            "credential.helper=",
            "-c",
            f"http.extraheader=AUTHORIZATION: basic {basic_auth}",
            "push",
            "--no-thin",
            repository_url(repository),
            f"HEAD:refs/heads/{snapshot_ref}",
        ],
        cwd=source,
    )


def dispatch_snapshot(
    repository: str,
    snapshot_ref: str,
    *,
    source_tag: str,
    upload_artifact: bool,
    upload_tag: str,
    publish_release: bool,
) -> None:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        raise SnapshotError("GITHUB_TOKEN is required to dispatch a snapshot")
    payload = {
        "ref": snapshot_ref,
        "inputs": {
            "source-ref": source_tag,
            "upload-artifact": "true" if upload_artifact else "false",
            "publish-release": "true" if publish_release else "false",
            "upload-tag": upload_tag,
        },
    }
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repository}/actions/workflows/flutter-tag.yml/dispatches",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            if response.status != 204:
                raise SnapshotError(f"Workflow dispatch returned HTTP {response.status}")
    except urllib.error.HTTPError as error:
        raise SnapshotError(f"Workflow dispatch returned HTTP {error.code}") from None
    except urllib.error.URLError as error:
        raise SnapshotError(f"Workflow dispatch failed: {error.reason}") from None


def write_output(values: dict[str, str]) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with Path(output_path).open("a", encoding="utf-8") as output:
            for key, value in values.items():
                output.write(f"{key}={value}\n")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-repository", required=True)
    parser.add_argument("--source-tag", required=True)
    parser.add_argument("--target-repository", required=True)
    parser.add_argument("--snapshot-ref", required=True)
    parser.add_argument("--override-script", type=Path, required=True)
    parser.add_argument("--apply-syscc-overrides", action="store_true")
    parser.add_argument("--apply-hbb-overrides", action="store_true")
    parser.add_argument("--pre-elevate-service", action="store_true")
    parser.add_argument("--upload-artifact", action="store_true")
    parser.add_argument("--upload-tag", default="")
    parser.add_argument("--publish-release", action="store_true")
    parser.add_argument("--push", action="store_true")
    parser.add_argument("--dispatch", action="store_true")
    parser.add_argument("--work-directory", type=Path)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    validate_repository(args.source_repository)
    validate_repository(args.target_repository)
    validate_tag(args.source_tag)
    validate_snapshot_ref(args.snapshot_ref)
    if not args.override_script.is_file():
        raise SnapshotError(f"Missing override script: {args.override_script}")
    if args.dispatch and not args.push:
        raise SnapshotError("--dispatch requires --push")

    expected_sha = resolve_tag(args.source_repository, args.source_tag)
    temporary_directory: tempfile.TemporaryDirectory[str] | None = None
    if args.work_directory:
        source = args.work_directory.resolve()
        if source.exists():
            shutil.rmtree(source)
        source.mkdir(parents=True)
    else:
        temporary_directory = tempfile.TemporaryDirectory(prefix="rustdesk-upstream-")
        source = Path(temporary_directory.name) / "source"

    try:
        source_sha = checkout_source(args.source_repository, args.source_tag, expected_sha, source)
        if not (source / BUILD_WORKFLOW_PATH).is_file():
            raise SnapshotError(f"Missing upstream build workflow: {BUILD_WORKFLOW_PATH}")
        build_workflow = (source / BUILD_WORKFLOW_PATH).read_text(encoding="utf-8")
        adapted_build_workflow = adapt_build_workflow(build_workflow)
        (source / BUILD_WORKFLOW_PATH).write_text(adapted_build_workflow, encoding="utf-8")
        generated_workflow = snapshot_workflow(adapted_build_workflow)
        (source / WORKFLOW_PATH).write_text(generated_workflow, encoding="utf-8")
        source_submodules = submodule_status(source)
        apply_overrides(
            source,
            args.override_script.resolve(),
            apply_syscc_overrides=args.apply_syscc_overrides,
            apply_hbb_overrides=args.apply_hbb_overrides,
            pre_elevate_service=args.pre_elevate_service,
        )
        materialized_submodules: list[str] = []
        if args.apply_hbb_overrides:
            materialize_submodule(source, "libs/hbb_common")
            materialized_submodules.append("libs/hbb_common")
        ensure_clean_submodules(source)
        write_metadata(
            source,
            repository=args.source_repository,
            tag=args.source_tag,
            source_sha=source_sha,
            snapshot_ref=args.snapshot_ref,
            override_script=args.override_script.resolve(),
            source_submodules=source_submodules,
            materialized_submodules=materialized_submodules,
        )
        base_sha, final_sha = commit_snapshot(source, args.snapshot_ref)
        if args.push:
            push_snapshot(source, args.target_repository, args.snapshot_ref)
        upload_tag = args.upload_tag or args.source_tag
        if args.dispatch:
            dispatch_snapshot(
                args.target_repository,
                args.snapshot_ref,
                source_tag=args.source_tag,
                upload_artifact=args.upload_artifact,
                upload_tag=upload_tag,
                publish_release=args.publish_release,
            )
        values = {
            "source-sha": source_sha,
            "snapshot-base-sha": base_sha,
            "snapshot-ref-sha": final_sha,
            "snapshot-ref": args.snapshot_ref,
            "upload-tag": upload_tag,
        }
        write_output(values)
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary_path:
            with Path(summary_path).open("a", encoding="utf-8") as summary:
                summary.write("## Upstream build snapshot\n\n")
                for key, value in values.items():
                    summary.write(f"- `{key}`: `{value}`\n")
        print(json.dumps(values, sort_keys=True))
        return 0
    finally:
        if temporary_directory is not None:
            temporary_directory.cleanup()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SnapshotError as error:
        print(f"::error::{error}", file=sys.stderr)
        raise SystemExit(1)
