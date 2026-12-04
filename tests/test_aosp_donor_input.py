"""Tests for AOSP donor directory and image preparation."""

import lzma
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import make


class AospDonorInputTests(unittest.TestCase):
    def test_xz_system_image_is_decompressed_and_extracted(self):
        with tempfile.TemporaryDirectory() as root:
            work = Path(root) / "work"
            work.mkdir()
            archive = Path(root) / "system.img.xz"
            payload = b"mock raw ext4 image"
            with lzma.open(archive, "wb") as stream:
                stream.write(payload)

            porter = make.RomPorter("donor-test")
            porter.work_dir = str(work)
            porter.aosp_donor = str(archive)

            def extract(image, output, fs_type=None, logger=None):
                self.assertEqual(Path(image).read_bytes(), payload)
                self.assertEqual(fs_type, "ext4")
                Path(output).mkdir(parents=True, exist_ok=True)
                (Path(output) / "build.prop").write_text(
                    "ro.build.version.sdk=34\n"
                )
                return 0

            with (
                patch("make.tools.detect_filesystem", return_value="ext4"),
                patch("make.tools.unpack_filesystem", side_effect=extract),
                patch("make.sparse.is_sparse", return_value=False),
            ):
                self.assertEqual(porter._prepare_aosp_donor(), 0)

            self.assertEqual(
                porter.aosp_donor, str(work / "aosp-donor")
            )
            self.assertTrue(
                (work / "aosp-donor" / "build.prop").is_file()
            )
            self.assertFalse((work / "aosp-donor-decoded.img").exists())

    def test_extracted_parent_directory_resolves_to_system_root(self):
        with tempfile.TemporaryDirectory() as root:
            parent = Path(root)
            system = parent / "system"
            system.mkdir()
            (system / "build.prop").write_text("ro.build.version.sdk=34\n")
            porter = make.RomPorter("donor-test")
            porter.work_dir = root
            porter.aosp_donor = str(parent)

            self.assertEqual(porter._prepare_aosp_donor(), 0)
            self.assertEqual(porter.aosp_donor, str(system))


if __name__ == "__main__":
    unittest.main()
