import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock


MODULE_PATH = Path(__file__).with_name("prepare-upstream-snapshot.py")
SPEC = importlib.util.spec_from_file_location("prepare_upstream_snapshot", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


BUILD_WORKFLOW = """name: Build

on:
  workflow_call:
    inputs:
      upload-artifact:
        type: boolean
        default: true
      upload-tag:
        type: string
        default: nightly
      publish-update-metadata:
        type: boolean
        default: false

env:
  UPLOAD_ARTIFACT: ${{ inputs.upload-artifact }}

jobs:
  build-for-windows-flutter:
    steps:
      - name: Build
  build-for-windows-sciter:
    steps:
      - name: Build
  sbom:
    steps:
      - name: Publish Release
        uses: softprops/action-gh-release@sha
        if: env.UPLOAD_ARTIFACT == 'true'
  linux:
    steps:
      - name: Publish Release
        uses: softprops/action-gh-release@sha
        if: env.UPLOAD_ARTIFACT == 'true' && env.PUBLISH_UPDATE_METADATA != 'true'
  android:
    steps:
      # - name: Publish ipa package
      #   uses: softprops/action-gh-release@sha
      - name: Publish DMG package
        uses: softprops/action-gh-release@sha
"""


class PrepareSnapshotTests(unittest.TestCase):
    def test_adapts_release_input_and_gates_every_active_release_action(self):
        adapted = MODULE.adapt_build_workflow(BUILD_WORKFLOW)

        self.assertEqual(adapted.count("      publish-release:\n"), 1)
        self.assertEqual(adapted.count("inputs.publish-release == true"), 3)
        self.assertEqual(adapted.count("- name: Install unzip"), 2)
        self.assertIn(
            "if: env.UPLOAD_ARTIFACT == 'true' && inputs.publish-release == true",
            adapted,
        )
        self.assertIn(
            "if: env.UPLOAD_ARTIFACT == 'true' && env.PUBLISH_UPDATE_METADATA != 'true' && inputs.publish-release == true",
            adapted,
        )
        self.assertIn("#   uses: softprops/action-gh-release@sha", adapted)

    def test_generates_snapshot_trigger_with_compatible_inputs(self):
        adapted = MODULE.adapt_build_workflow(BUILD_WORKFLOW)
        trigger = MODULE.snapshot_workflow(
            adapted,
            trigger_on_push=True,
            upload_artifact=False,
            upload_tag="snapshot-test",
            publish_release=False,
        )

        self.assertIn("name: Syscc upstream snapshot build", trigger)
        self.assertIn("push:", trigger)
        self.assertIn("publish-release: false", trigger)
        self.assertIn('upload-tag: "snapshot-test"', trigger)
        self.assertIn("uses: ./.github/workflows/flutter-build.yml", trigger)
        self.assertIn("publish-release: false", trigger)
        self.assertIn("publish-update-metadata: false", trigger)

    def test_rejects_non_stable_tags_and_invalid_repositories(self):
        with self.assertRaises(MODULE.SnapshotError):
            MODULE.validate_tag("master")
        with self.assertRaises(MODULE.SnapshotError):
            MODULE.validate_tag("1.5.5-rc1")
        with self.assertRaises(MODULE.SnapshotError):
            MODULE.validate_repository("rustdesk/rustdesk/extra")
        with self.assertRaises(MODULE.SnapshotError):
            MODULE.validate_snapshot_ref("main")

    def test_rejects_fixed_password_before_snapshot_commit(self):
        with mock.patch.dict(MODULE.os.environ, {"FIXED_PASSWORD": "x"}, clear=False):
            with self.assertRaises(MODULE.SnapshotError):
                MODULE.apply_overrides(
                    Path("/tmp/unused-source"),
                    Path("/tmp/unused-override.py"),
                    apply_syscc_overrides=True,
                    apply_hbb_overrides=False,
                    pre_elevate_service=False,
                )

    def test_metadata_records_source_and_override_script(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / ".git").mkdir()
            (root / ".gitmodules").write_text("", encoding="utf-8")
            override = root / "override.py"
            override.write_text("override", encoding="utf-8")
            with mock.patch.object(MODULE, "run", return_value=""):
                MODULE.write_metadata(
                    root,
                    repository="rustdesk/rustdesk",
                    tag="1.5.5",
                    source_sha="a" * 40,
                    snapshot_ref="syscc-build/test",
                    override_script=override,
                    source_submodules=[],
                    materialized_submodules=[],
                )
            metadata = (root / MODULE.METADATA_PATH).read_text(encoding="utf-8")
            self.assertIn('"source_tag": "1.5.5"', metadata)
            self.assertIn('"snapshot_ref": "syscc-build/test"', metadata)
            self.assertIn('"snapshot_base_sha": null', metadata)


if __name__ == "__main__":
    unittest.main()
