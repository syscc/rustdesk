import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("verify-release.py")


class VerifyReleaseTests(unittest.TestCase):
    def run_verify(self, staged, output, tag="1.5.4"):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--staged", str(staged), "--output", str(output), "--tag", tag],
            check=False, capture_output=True, text=True,
        )

    def test_complete_delivery_creates_manifest_and_checksums(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("verify_release", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as temporary:
            staged = Path(temporary) / "staged"
            output = Path(temporary) / "delivery"
            staged.mkdir()
            for options in module.expected("1.5.4"):
                (staged / sorted(options)[0]).write_bytes(b"fixture")
            result = self.run_verify(staged, output)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((output / "SHA256SUMS").is_file())
            manifest = json.loads((output / "delivery-manifest.json").read_text())
            self.assertEqual(len(manifest["assets"]), 27)

    def test_missing_asset_fails_before_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            staged = Path(temporary) / "staged"
            output = Path(temporary) / "delivery"
            staged.mkdir()
            (staged / "rustdesk.sbom.json").write_bytes(b"fixture")
            result = self.run_verify(staged, output)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("missing required release assets", result.stderr + result.stdout)


if __name__ == "__main__":
    unittest.main()
