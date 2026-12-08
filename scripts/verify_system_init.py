#!/usr/bin/env python3
"""Validate GSI second-stage init, its ELF loader, and system APEX containers.

A GSI contains /system/bin/init. The target device's first-stage /init lives in
the boot ramdisk and is checked separately with --ramdisk-root.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import struct
import sys
import zipfile

ARCHES = {
    "arm64": (2, 183),
    "arm": (1, 40),
    "x86_64": (2, 62),
    "x86": (1, 3),
}
PT_INTERP = 3


def unpack(fmt: str, data: bytes, offset: int) -> int:
    size = struct.calcsize(fmt)
    if offset < 0 or offset + size > len(data):
        raise ValueError("truncated ELF header or program-header table")
    return struct.unpack_from(fmt, data, offset)[0]


def inspect_elf(path: Path) -> dict:
    """Read an ELF executable's class, machine and PT_INTERP without running it."""
    data = path.read_bytes()
    if len(data) < 52 or data[:4] != b"\x7fELF":
        raise ValueError("not a valid ELF executable")
    elf_class, encoding = data[4], data[5]
    if elf_class not in (1, 2):
        raise ValueError(f"unsupported ELF class {elf_class}")
    if encoding != 1:
        raise ValueError("only little-endian Android ELF binaries are supported")
    machine = unpack("<H", data, 18)

    if elf_class == 2:
        if len(data) < 64:
            raise ValueError("truncated ELF64 header")
        phoff = unpack("<Q", data, 32)
        phentsize = unpack("<H", data, 54)
        phnum = unpack("<H", data, 56)
        min_phentsize = 56
        p_offset_at, p_filesz_at = 8, 32
        offset_fmt = filesz_fmt = "<Q"
    else:
        phoff = unpack("<I", data, 28)
        phentsize = unpack("<H", data, 42)
        phnum = unpack("<H", data, 44)
        min_phentsize = 32
        p_offset_at, p_filesz_at = 4, 16
        offset_fmt = filesz_fmt = "<I"

    interpreters = []
    if phnum:
        if phentsize < min_phentsize:
            raise ValueError("invalid ELF program-header entry size")
        if phoff > len(data) or phnum > (len(data) - phoff) // phentsize:
            raise ValueError("ELF program-header table is out of bounds")
        for index in range(phnum):
            header = phoff + index * phentsize
            if unpack("<I", data, header) != PT_INTERP:
                continue
            offset = unpack(offset_fmt, data, header + p_offset_at)
            length = unpack(filesz_fmt, data, header + p_filesz_at)
            if length < 2 or offset > len(data) or length > len(data) - offset:
                raise ValueError("ELF PT_INTERP segment is out of bounds")
            raw = data[offset:offset + length]
            if raw[-1] != 0 or b"\0" in raw[:-1]:
                raise ValueError("ELF PT_INTERP path is malformed")
            interpreters.append(raw[:-1].decode("utf-8"))

    if len(interpreters) > 1:
        raise ValueError("ELF contains multiple PT_INTERP segments")
    return {
        "elf_class": elf_class,
        "machine": machine,
        "interpreter": interpreters[0] if interpreters else None,
        "size_bytes": len(data),
        "executable": bool(path.stat().st_mode & 0o111),
    }


def system_relative_path(interpreter: str) -> Path | None:
    """Map a safe /system interpreter path beneath an extracted system root."""
    prefix = "/system/"
    if not interpreter.startswith(prefix):
        return None
    relative = Path(interpreter[len(prefix):])
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        return None
    return relative


def check_elf(path: Path, logical_path: str, arch: str, errors: list[str]) -> dict | None:
    if not path.is_file():
        errors.append(f"{logical_path} is missing or is not a regular file")
        return None
    if not path.stat().st_mode & 0o111:
        errors.append(f"{logical_path} is not executable")
    try:
        info = inspect_elf(path)
    except (OSError, UnicodeError, ValueError) as error:
        errors.append(f"{logical_path}: {error}")
        return None

    expected_class, expected_machine = ARCHES[arch]
    if info["elf_class"] != expected_class:
        errors.append(
            f"{logical_path} has ELF class {info['elf_class']}; "
            f"expected {expected_class} for {arch}"
        )
    if info["machine"] != expected_machine:
        errors.append(
            f"{logical_path} has ELF machine {info['machine']}; "
            f"expected {expected_machine} for {arch}"
        )
    interpreter = info["interpreter"]
    if interpreter and system_relative_path(interpreter) is None:
        errors.append(f"{logical_path} has unexpected ELF interpreter: {interpreter}")
    return info


def check_apexes(apex_dir: Path, errors: list[str]) -> list[dict]:
    results = []
    if not apex_dir.is_dir():
        errors.append("/system/apex directory is missing")
        return results

    packages = sorted((*apex_dir.glob("*.apex"), *apex_dir.glob("*.capex")))
    if not packages:
        errors.append("/system/apex contains no APEX packages")
    runtime_found = False

    for package in packages:
        item = {"name": package.name, "valid": False}
        try:
            with zipfile.ZipFile(package) as archive:
                damaged = archive.testzip()
                names = set(archive.namelist())
                manifest = archive.getinfo("apex_manifest.pb") if "apex_manifest.pb" in names else None
                payload_name = next(
                    (name for name in ("apex_payload.img", "original_apex") if name in names),
                    None,
                )
                payload = archive.getinfo(payload_name) if payload_name else None
                has_manifest = manifest is not None and manifest.file_size > 0
                has_payload = payload is not None and payload.file_size > 0
                item.update({
                    "zip_integrity": damaged is None,
                    "has_manifest": has_manifest,
                    "has_payload": has_payload,
                })
                item["valid"] = damaged is None and has_manifest and has_payload
                if damaged:
                    errors.append(f"/system/apex/{package.name} has corrupt ZIP member: {damaged}")
                if not has_manifest or not has_payload:
                    errors.append(f"/system/apex/{package.name} lacks required APEX entries")
        except (OSError, EOFError, ValueError, zipfile.BadZipFile, RuntimeError) as error:
            errors.append(f"/system/apex/{package.name} is unreadable: {error}")
        results.append(item)
        if package.name.startswith("com.android.runtime.") and item["valid"]:
            runtime_found = True

    if not runtime_found:
        errors.append("no valid com.android.runtime APEX was found under /system/apex")
    return results


def verify_system_root(
    system_root: Path,
    arch: str,
    require_compat32: bool = False,
    ramdisk_root: Path | None = None,
) -> dict:
    """Return a machine-readable static validation report."""
    system_root = system_root.resolve()
    errors: list[str] = []
    warnings: list[str] = []
    report = {
        "schema_version": 1,
        "status": "FAIL",
        "architecture": arch,
        "system_root": str(system_root),
        "checks": {},
        "errors": errors,
        "warnings": warnings,
        "scope": (
            "Static filesystem/ELF/APEX checks only; not a boot test or a "
            "validation of the target kernel, vendor ramdisk, or HALs."
        ),
    }
    if arch not in ARCHES:
        errors.append(f"unsupported architecture: {arch}")
        return report
    if not system_root.is_dir():
        errors.append(f"system root does not exist: {system_root}")
        return report

    init = check_elf(system_root / "bin/init", "/system/bin/init", arch, errors)
    report["checks"]["system_init"] = init
    if init and init.get("interpreter"):
        interpreter = init["interpreter"]
        relative = system_relative_path(interpreter)
        if relative is not None:
            loader = check_elf(
                system_root / relative, interpreter, arch, errors
            )
        else:
            loader = None
        init["interpreter_exists"] = loader is not None
        report["checks"]["system_init_interpreter"] = loader

    if require_compat32:
        linker = system_root / "bin/linker"
        present = os.path.lexists(linker)
        if not present:
            errors.append("32-bit compatibility requested but /system/bin/linker is absent")
        report["checks"]["compat32_linker"] = {
            "path": "/system/bin/linker",
            "present": present,
            "is_symlink": linker.is_symlink(),
        }

    report["checks"]["apex_packages"] = check_apexes(system_root / "apex", errors)

    if ramdisk_root is not None:
        ramdisk_root = ramdisk_root.resolve()
        report["ramdisk_root"] = str(ramdisk_root)
        first = check_elf(ramdisk_root / "init", "/init (boot ramdisk)", arch, errors)
        report["checks"]["first_stage_init"] = first
        if first and first.get("interpreter"):
            interpreter = first["interpreter"]
            relative = system_relative_path(interpreter)
            if relative is not None:
                loader = check_elf(
                    ramdisk_root / "system" / relative,
                    f"{interpreter} (boot ramdisk)",
                    arch,
                    errors,
                )
            else:
                loader = None
            first["interpreter_exists_in_ramdisk"] = loader is not None
            report["checks"]["first_stage_interpreter"] = loader
    else:
        warnings.append(
            "/init belongs to the boot ramdisk and was not checked; pass "
            "--ramdisk-root with an extracted ramdisk to inspect it"
        )

    report["status"] = "PASS_STATIC_CHECKS" if not errors else "FAIL"
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--system-root", required=True, type=Path)
    parser.add_argument("--ramdisk-root", type=Path)
    parser.add_argument("--arch", required=True, choices=tuple(ARCHES))
    parser.add_argument("--require-compat32", action="store_true")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args(argv)
    report = verify_system_root(
        args.system_root,
        args.arch,
        require_compat32=args.require_compat32,
        ramdisk_root=args.ramdisk_root,
    )
    rendered = json.dumps(report, indent=2)
    print(rendered)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(rendered + "\n", encoding="utf-8")
    return 0 if report["status"] == "PASS_STATIC_CHECKS" else 1


if __name__ == "__main__":
    sys.exit(main())
