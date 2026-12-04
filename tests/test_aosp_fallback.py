"""Tests for conservative same-SDK AOSP binary fallback."""

import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.aosp_fallback import AospFallbackError, apply_aosp_fallback


def write_props(root, sdk="34"):
    root.mkdir(parents=True, exist_ok=True)
    (root / "build.prop").write_text(
        f"ro.build.version.sdk={sdk}\nro.build.version.release=14\n"
        "ro.product.cpu.abi=arm64-v8a\n",
        encoding="utf-8",
    )


def write_elf(path, needed=()):
    """Create a minimal ELF64/AArch64 ET_DYN with optional DT_NEEDED tags."""
    path.parent.mkdir(parents=True, exist_ok=True)
    names = [b"\0"] + [name.encode() + b"\0" for name in needed]
    strings = b"".join(names)
    offsets = []
    cursor = 1
    for item in names[1:]:
        offsets.append(cursor)
        cursor += len(item)
    dynamic = [(1, offset) for offset in offsets]
    dynamic.extend([(5, 0x200), (10, len(strings)), (0, 0)])
    data = bytearray(0x200 + len(strings))
    ident = b"\x7fELF" + bytes([2, 1, 1]) + bytes(9)
    data[:16] = ident
    struct.pack_into("<HHIQQQIHHHHHH", data, 16,
                     3, 183, 1, 0, 64, 0, 0, 64, 56, 2, 0, 0, 0)
    struct.pack_into("<IIQQQQQQ", data, 64, 1, 5, 0, 0, 0,
                     len(data), len(data), 0x1000)
    dyn_size = len(dynamic) * 16
    struct.pack_into("<IIQQQQQQ", data, 120, 2, 4, 0x100, 0x100,
                     0, dyn_size, dyn_size, 8)
    for index, entry in enumerate(dynamic):
        struct.pack_into("<qQ", data, 0x100 + index * 16, *entry)
    data[0x200:] = strings
    path.write_bytes(data)


class AospFallbackTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.target = self.root / "target"
        self.donor = self.root / "donor"
        self.backups = self.root / "backups"
        self.report = self.root / "report.json"
        write_props(self.target)
        write_props(self.donor)
        write_elf(self.donor / "bin/linker64")
        (self.target / "lib64").mkdir()
        (self.target / "lib64/libc.so").write_bytes(b"libc")

    def tearDown(self):
        self.temp.cleanup()

    def _features(self, path):
        return {"SVE"} if str(path).startswith(str(self.target)) else set()

    def test_replaces_flagged_file_and_keeps_backup(self):
        target_file = self.target / "bin/surfaceflinger"
        donor_file = self.donor / "bin/surfaceflinger"
        write_elf(target_file)
        write_elf(donor_file)
        target_file.write_bytes(target_file.read_bytes() + b"vendor")
        donor_file.write_bytes(donor_file.read_bytes() + b"aosp")
        original = target_file.read_bytes()
        with patch("tools.aosp_fallback.find_cpu_features", side_effect=self._features):
            result = apply_aosp_fallback(
                self.target, self.donor, backup_dir=self.backups,
                report_path=self.report,
            )
        self.assertEqual(result["replaced_count"], 1)
        self.assertEqual(target_file.read_bytes(), donor_file.read_bytes())
        self.assertEqual(
            (self.backups / "bin/surfaceflinger").read_bytes(), original
        )
        self.assertEqual(json.loads(self.report.read_text())["replaced_count"], 1)

    def test_sdk_mismatch_fails_before_mutating_target(self):
        target_file = self.target / "bin/init"
        donor_file = self.donor / "bin/init"
        write_elf(target_file)
        write_elf(donor_file)
        original = target_file.read_bytes()
        (self.donor / "build.prop").write_text(
            "ro.build.version.sdk=35\nro.build.version.release=15\n"
        )
        with patch("tools.aosp_fallback.find_cpu_features", side_effect=self._features):
            with self.assertRaisesRegex(AospFallbackError, "SDK mismatch"):
                apply_aosp_fallback(
                    self.target, self.donor, backup_dir=self.backups,
                    report_path=self.report,
                )
        self.assertEqual(target_file.read_bytes(), original)
        self.assertFalse(self.report.exists())

    def test_missing_matching_donor_is_reported_not_replaced(self):
        target_file = self.target / "bin/init"
        write_elf(target_file)
        with patch("tools.aosp_fallback.find_cpu_features", side_effect=self._features):
            result = apply_aosp_fallback(
                self.target, self.donor, backup_dir=self.backups,
                report_path=self.report,
            )
        self.assertEqual(result["replaced_count"], 0)
        self.assertEqual(result["files"][0]["status"], "skipped")
        self.assertFalse(self.backups.exists())

    def test_donor_symlink_is_resolved_inside_donor_tree(self):
        target_file = self.target / "bin/toybox"
        donor_file = self.donor / "bin/toybox"
        write_elf(target_file)
        write_elf(self.donor / "bin/toybox.aosp")
        donor_file.symlink_to("toybox.aosp")
        with patch("tools.aosp_fallback.find_cpu_features", side_effect=self._features):
            result = apply_aosp_fallback(
                self.target, self.donor, backup_dir=self.backups,
                report_path=self.report,
            )
        self.assertEqual(result["replaced_count"], 1)
        self.assertEqual(target_file.read_bytes(),
                         (self.donor / "bin/toybox.aosp").read_bytes())

    def test_missing_dependency_is_not_replaced(self):
        target_file = self.target / "bin/init"
        donor_file = self.donor / "bin/init"
        write_elf(target_file)
        write_elf(donor_file, needed=("libmissing.so",))
        with patch("tools.aosp_fallback.find_cpu_features", side_effect=self._features):
            result = apply_aosp_fallback(
                self.target, self.donor, backup_dir=self.backups,
                report_path=self.report,
            )
        self.assertEqual(result["replaced_count"], 0)
        self.assertIn("libmissing.so", result["files"][0]["reason"])

    def test_donor_symlink_cannot_escape_tree(self):
        target_file = self.target / "bin/init"
        donor_file = self.donor / "bin/init"
        write_elf(target_file)
        donor_file.parent.mkdir(parents=True, exist_ok=True)
        donor_file.symlink_to("/etc/passwd")
        with patch("tools.aosp_fallback.find_cpu_features", side_effect=self._features):
            result = apply_aosp_fallback(
                self.target, self.donor, backup_dir=self.backups,
                report_path=self.report,
            )
        self.assertEqual(result["replaced_count"], 0)
        self.assertIn("escapes", result["files"][0]["reason"])

    def test_target_executable_mode_is_preserved(self):
        target_file = self.target / "bin/init"
        donor_file = self.donor / "bin/init"
        write_elf(target_file)
        write_elf(donor_file)
        target_file.chmod(0o755)
        donor_file.chmod(0o644)
        with patch("tools.aosp_fallback.find_cpu_features", side_effect=self._features):
            apply_aosp_fallback(
                self.target, self.donor, backup_dir=self.backups,
                report_path=self.report,
            )
        self.assertEqual(os.stat(target_file).st_mode & 0o777, 0o755)


if __name__ == "__main__":
    unittest.main()
