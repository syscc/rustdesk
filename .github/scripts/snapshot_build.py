"""Fail-closed, standard-library adaptations for an upstream snapshot build."""
from __future__ import annotations

import re

CHECKOUT_PREFIX = "actions/checkout@"
UPLOAD = "actions/upload-artifact@043fb46d1a93c77aae656e7c1c64a875d1fc6a0a"
DOWNLOAD = "actions/download-artifact@3e5f45b2cfb9172054b4087a40e8e0b5a5461e7c"
RELEASE_PREFIX = "softprops/action-gh-release@"
JOB_RE = re.compile(r"^  ([A-Za-z0-9_-]+):\n$")
STEP_RE = re.compile(r"^      - ")
FIXED_PASSWORD_ENV = '  FIXED_PASSWORD: "${{ secrets.FIXED_PASSWORD }}"\n'


def step_text(source: bool, hbb: bool, elevate: bool) -> str:
    domain = "${{ secrets.SERVER_DOMAIN }}" if hbb else "''"
    public_key = "${{ secrets.SERVER_PUBLIC_KEY }}" if hbb else "''"
    api_server = "${{ secrets.API_SERVER }}" if source else "''"
    pre_elevate = (
        "${{ runner.os == 'Windows' && ("
        + str(elevate).lower()
        + " || secrets.PRE_ELEVATE_SERVICE == 'true') }}"
    )
    return (
        "      - name: Apply validated repository configuration\n"
        "        shell: bash\n"
        "        env:\n"
        f"          SERVER_DOMAIN: {domain}\n"
        f"          SERVER_PUBLIC_KEY: {public_key}\n"
        f"          API_SERVER: {api_server}\n"
        "          FIXED_PASSWORD: ''\n"
        f"          APPLY_SYSCC_OVERRIDES: {str(source).lower()}\n"
        f"          APPLY_HBB_CONFIG_OVERRIDES: {str(hbb).lower()}\n"
        f"          PRE_ELEVATE_SERVICE: {pre_elevate}\n"
        "          SYSCC_DISTRIBUTION: 'true'\n"
        "        run: >-\n"
        "          set -euo pipefail; python_command=python3; command -v \"$python_command\"\n"
        "          >/dev/null 2>&1 || python_command=python; \"$python_command\" .syscc/apply.py\n"
    )


def job_ranges(lines):
    starts = [i for i, line in enumerate(lines) if JOB_RE.fullmatch(line)]
    for index, start in enumerate(starts):
        yield lines[start].split(":", 1)[0].strip(), start, starts[index + 1] if index + 1 < len(starts) else len(lines)


def step_ranges(lines, start, end):
    starts = [i for i in range(start, end) if STEP_RE.match(lines[i])]
    for index, step_start in enumerate(starts):
        yield step_start, starts[index + 1] if index + 1 < len(starts) else end


def step_uses(lines, start, end, prefix):
    return any(
        line.strip().startswith(("- uses: " + prefix, "uses: " + prefix))
        for line in lines[start:end]
    )


def release_condition(lines, start, end):
    for line in lines[start:end]:
        if line.lstrip().startswith("if:"):
            condition = line.split(":", 1)[1].strip()
            condition = re.sub(r"\s*&&\s*inputs\.publish-release\s*==\s*true", "", condition)
            condition = re.sub(r"\s*inputs\.publish-release\s*==\s*true", "", condition)
            condition = re.sub(r"\s*&&\s*env\.PUBLISH_UPDATE_METADATA\s*!=\s*'true'", "", condition)
            condition = re.sub(r"\s*&&\s*env\.PUBLISH_UPDATE_METADATA\s*==\s*'true'", "", condition)
            return condition.strip() or "inputs.upload-artifact == true"
    return "inputs.upload-artifact == true"


def release_paths(lines, start, end):
    for index in range(start, end):
        if lines[index].lstrip().startswith("files:"):
            files_indent = len(lines[index]) - len(lines[index].lstrip())
            inline = lines[index].split(":", 1)[1].strip()
            if inline and inline not in {"|", ">", "|-", "|+", ">-", ">+"}:
                return "            " + inline + "\n"
            values = []
            for line in lines[index + 1 : end]:
                if line.strip() and len(line) - len(line.lstrip()) <= files_indent:
                    break
                values.append(line)
            if not values or not any(value.strip() for value in values):
                raise ValueError("Upstream release files block is empty")
            return "".join(values)
    raise ValueError("Upstream release step has no files block")


def staged_step(job_name, step_index, condition, paths, matrix):
    suffix = "-${{ matrix.job.arch }}${{ matrix.job.suffix }}" if matrix else ""
    return (
        "      - name: Stage release files\n"
        f"        if: {condition}\n"
        f"        uses: {UPLOAD}\n"
        "        with:\n"
        f"          name: syscc-release-{job_name}{suffix}-{step_index}\n"
        "          path: |\n"
        f"{paths}"
        "          if-no-files-found: error\n"
        "          retention-days: 14\n"
    )


def adapt(build: str, *, source: bool = False, hbb: bool = False, elevate: bool = False, stage_releases: bool = True):
    """Replace every upstream Release upload with artifact staging and inject config."""
    lines = build.splitlines(keepends=True)
    lines = ["  FIXED_PASSWORD: ''\n" if line == FIXED_PASSWORD_ENV else line for line in lines]
    edits = []
    release_count = 0
    configured = []
    for job_name, job_start, job_end in job_ranges(lines):
        job_lines = lines[job_start:job_end]
        matrix = any(line.startswith("    strategy:") for line in job_lines)
        steps = list(step_ranges(lines, job_start, job_end))
        checkout_count = 0
        checkout_end = None
        for step_index, (step_start, step_end) in enumerate(steps):
            block = lines[step_start:step_end]
            if step_uses(lines, step_start, step_end, CHECKOUT_PREFIX):
                if any("submodules: recursive" in line for line in block):
                    checkout_count += 1
                    checkout_end = step_end
            if not stage_releases or not step_uses(lines, step_start, step_end, RELEASE_PREFIX):
                continue
            paths = release_paths(lines, step_start, step_end)
            replacement = staged_step(
                job_name, step_index, release_condition(lines, step_start, step_end), paths, matrix
            )
            edits.append((step_start, step_end, replacement))
            release_count += 1
        if steps and (source or hbb or elevate) and job_name.startswith(("build-", "generate-", "generate_")):
            if checkout_count != 1 or checkout_end is None:
                raise ValueError(f"Expected one recursive checkout in {job_name}")
            edits.append((checkout_end, checkout_end, step_text(source, hbb, elevate)))
            configured.append(job_name)
        if "permissions:" in job_lines and "      contents: write\n" in job_lines:
            line_index = job_start + job_lines.index("      contents: write\n")
            edits.append((line_index, line_index + 1, "      contents: read\n"))
    if stage_releases and release_count == 0:
        raise ValueError("No upstream Release actions found")
    for start, end, replacement in sorted(edits, reverse=True):
        lines[start:end] = [replacement]
    return "".join(lines), configured


def wrapper(*, push, upload, tag, publish, source, hbb, elevate):
    trigger = "  push:\n    branches: ['syscc-build/**']\n" if push else ""
    publish_flag = " --publish" if publish else ""
    return f'''name: Syscc upstream snapshot build
run-name: RustDesk upstream snapshot build
on:
{trigger}  workflow_dispatch:
permissions:
  contents: write
concurrency:
  group: flutter-release-{tag}
  cancel-in-progress: false
jobs:
  preflight:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@34e114876b0b11c390a56381ad16ebd13914f8d5
        with:
          persist-credentials: false
{step_text(source, hbb, elevate)}  run-upstream-build:
    needs: preflight
    uses: ./.github/workflows/flutter-build.yml
    secrets: inherit
    with:
      upload-artifact: {str(upload).lower()}
      upload-tag: "{tag}"
      publish-update-metadata: false
  verify-release:
    needs: run-upstream-build
    if: {str(upload).lower()}
    runs-on: ubuntu-latest
    permissions:
      contents: {'write' if publish else 'read'}
    steps:
      - uses: actions/checkout@34e114876b0b11c390a56381ad16ebd13914f8d5
        with:
          persist-credentials: false
      - uses: {DOWNLOAD}
        with:
          pattern: syscc-release-*
          path: staged
      - name: Verify complete delivery
        env:
          GH_TOKEN: ${{{{ github.token }}}}
        run: python3 .syscc/verify-release.py --staged staged --output delivery --tag {tag}{publish_flag}
      - name: Retain verified delivery
        uses: {UPLOAD}
        with:
          name: syscc-verified-delivery
          path: delivery
          if-no-files-found: error
          retention-days: 30
'''
