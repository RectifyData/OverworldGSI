"""Regression tests for the system-init and APEX preflight."""
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts.verify_system_init import inspect_elf, verify_system_root


def write_elf(
    path: Path,
    arch: str = "arm64",
    interpreter: str | None = "/system/bin/bootstrap/linker64",
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    classes = {"arm64": (2, 183), "arm": (1, 40), "x86_64": (2, 62), "x86": (1, 3)}
    elf_class, machine = classes[arch]
    ident = bytearray(b"\x7fELF" + bytes((elf_class, 1, 1)) + bytes(9))
    if elf_class == 2:
        header_size, phoff, phentsize = 64, 64, 56
        header = bytearray(header_size)
        header[:16] = ident
        struct.pack_into("<H", header, 18, machine)
        struct.pack_into("<Q", header, 32, phoff)
        struct.pack_into("<H", header, 54, phentsize)
        struct.pack_into("<H", header, 56, 1 if interpreter else 0)
        ph = bytearray(phentsize)
        offset_at, size_at, fmt = 8, 32, "<Q"
    else:
        header_size, phoff, phentsize = 52, 52, 32
        header = bytearray(header_size)
        header[:16] = ident
        struct.pack_into("<H", header, 18, machine)
        struct.pack_into("<I", header, 28, phoff)
        struct.pack_into("<H", header, 42, phentsize)
        struct.pack_into("<H", header, 44, 1 if interpreter else 0)
        ph = bytearray(phentsize)
        offset_at, size_at, fmt = 4, 16, "<I"

    payload = b""
    if interpreter:
        payload = interpreter.encode() + b"\0"
        struct.pack_into("<I", ph, 0, 3)
        struct.pack_into(fmt, ph, offset_at, header_size + phentsize)
        struct.pack_into(fmt, ph, size_at, len(payload))
    path.write_bytes(bytes(header) + (bytes(ph) if interpreter else b"") + payload)
    path.chmod(0o755)


def write_apex(path: Path, valid: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        if valid:
            archive.writestr("apex_manifest.pb", b"manifest")
            archive.writestr("apex_payload.img", b"payload")


class InitPreflightTests(unittest.TestCase):
    def make_system(self, root: Path) -> Path:
        system = root / "system"
        write_elf(system / "bin/init")
        write_elf(system / "bin/bootstrap/linker64", interpreter=None)
        (system / "bin/linker").symlink_to("/apex/com.android.runtime/bin/linker")
        write_apex(system / "apex/com.android.runtime.apex")
        return system

    def test_accepts_matching_init_and_runtime_apex(self):
        with tempfile.TemporaryDirectory() as temp:
            system = self.make_system(Path(temp))
            report = verify_system_root(system, "arm64", require_compat32=True)
            self.assertEqual(report["status"], "PASS_STATIC_CHECKS", report["errors"])

    def test_missing_system_init_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            system = self.make_system(Path(temp))
            (system / "bin/init").unlink()
            report = verify_system_root(system, "arm64")
            self.assertTrue(any("/system/bin/init" in e for e in report["errors"]))

    def test_wrong_init_elf_architecture_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            system = self.make_system(Path(temp))
            write_elf(system / "bin/init", arch="x86_64")
            report = verify_system_root(system, "arm64")
            self.assertTrue(any("ELF machine" in e for e in report["errors"]))

    def test_missing_interpreter_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            system = self.make_system(Path(temp))
            (system / "bin/bootstrap/linker64").unlink()
            report = verify_system_root(system, "arm64")
            self.assertTrue(any("linker64 is missing" in e for e in report["errors"]))

    def test_wrong_interpreter_architecture_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            system = self.make_system(Path(temp))
            write_elf(system / "bin/bootstrap/linker64", arch="x86_64", interpreter=None)
            report = verify_system_root(system, "arm64")
            self.assertTrue(any("ELF machine" in e for e in report["errors"]))

    def test_interpreter_path_cannot_escape_system_root(self):
        with tempfile.TemporaryDirectory() as temp:
            system = self.make_system(Path(temp))
            write_elf(system / "bin/init", interpreter="/system/../../etc/passwd")
            report = verify_system_root(system, "arm64")
            self.assertTrue(any("unexpected ELF interpreter" in e for e in report["errors"]))
            self.assertNotIn("system_init_interpreter", report["checks"])

    def test_non_executable_interpreter_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            system = self.make_system(Path(temp))
            (system / "bin/bootstrap/linker64").chmod(0o644)
            report = verify_system_root(system, "arm64")
            self.assertTrue(any("not executable" in e for e in report["errors"]))

    def test_corrupt_runtime_apex_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            system = self.make_system(Path(temp))
            (system / "apex/com.android.runtime.apex").write_bytes(b"not an apex")
            report = verify_system_root(system, "arm64")
            self.assertTrue(any("com.android.runtime" in e for e in report["errors"]))

    def test_missing_32bit_linker_is_rejected_when_requested(self):
        with tempfile.TemporaryDirectory() as temp:
            system = self.make_system(Path(temp))
            (system / "bin/linker").unlink()
            report = verify_system_root(system, "arm64", require_compat32=True)
            self.assertTrue(any("32-bit compatibility" in e for e in report["errors"]))

    def test_ramdisk_init_is_checked_separately(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            system = self.make_system(root)
            ramdisk = root / "ramdisk"
            write_elf(ramdisk / "init", interpreter=None)
            report = verify_system_root(system, "arm64", ramdisk_root=ramdisk)
            self.assertEqual(report["status"], "PASS_STATIC_CHECKS", report["errors"])
            self.assertIn("first_stage_init", report["checks"])

    def test_first_stage_linker_must_be_in_ramdisk(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            system = self.make_system(root)
            ramdisk = root / "ramdisk"
            write_elf(ramdisk / "init")
            report = verify_system_root(system, "arm64", ramdisk_root=ramdisk)
            self.assertTrue(any("linker64 (boot ramdisk) is missing" in e for e in report["errors"]))

    def test_wrong_first_stage_linker_architecture_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            system = self.make_system(root)
            ramdisk = root / "ramdisk"
            write_elf(ramdisk / "init")
            write_elf(
                ramdisk / "system/bin/bootstrap/linker64",
                arch="x86_64",
                interpreter=None,
            )
            report = verify_system_root(system, "arm64", ramdisk_root=ramdisk)
            self.assertTrue(any("boot ramdisk" in e and "ELF machine" in e for e in report["errors"]))

    def test_inspect_elf_returns_interpreter(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "init"
            write_elf(path)
            info = inspect_elf(path)
            self.assertEqual(info["interpreter"], "/system/bin/bootstrap/linker64")
            self.assertTrue(info["executable"])


if __name__ == "__main__":
    unittest.main()
