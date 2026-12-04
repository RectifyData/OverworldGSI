"""Tests that fallback reports and originals ship with compressed outputs."""

import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import make


class AospFallbackOutputTests(unittest.TestCase):
    def test_zip_contains_report_and_original_binary_backup(self):
        with tempfile.TemporaryDirectory() as root:
            output_root = Path(root) / "out"
            build_dir = output_root / "fallback-test"
            build_dir.mkdir(parents=True)
            image = build_dir / "system.img"
            image.write_bytes(b"system-image")
            report = build_dir / "aosp-fallback-report.json"
            report.write_text('{"replaced_count": 1}\n')
            backup = build_dir / "aosp-fallback-backup/bin/init"
            backup.parent.mkdir(parents=True)
            backup.write_bytes(b"original-init")

            porter = make.RomPorter("fallback-test")
            porter.output_path = str(build_dir / "fallback")
            porter.output_images = {"system": str(image)}

            with patch("make.output_dir", str(output_root)):
                self.assertEqual(porter.compress_output(), 0)

            archive = Path(porter.output_path + ".zip")
            with zipfile.ZipFile(archive) as package:
                self.assertEqual(
                    package.read("aosp-fallback-report.json"),
                    b'{"replaced_count": 1}\n',
                )
                self.assertEqual(
                    package.read("aosp-fallback-backup/bin/init"),
                    b"original-init",
                )
                self.assertEqual(package.read("system.img"), b"system-image")


if __name__ == "__main__":
    unittest.main()
