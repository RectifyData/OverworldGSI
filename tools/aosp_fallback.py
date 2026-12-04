"""Conservatively replace newer AArch64 system ELFs with AOSP equivalents.

The donor must be an already extracted AOSP system tree from the same Android
SDK release. This is a file-level fallback, not binary translation and not a
guarantee of device compatibility.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import struct
import tempfile
from pathlib import Path
from typing import Any

from tools.isa import find_cpu_features

EM_AARCH64 = 183
ELFCLASS64 = 2
ELFDATA2LSB = 1
PT_LOAD = 1
PT_DYNAMIC = 2
DT_NULL = 0
DT_NEEDED = 1
DT_STRTAB = 5
DT_STRSZ = 10
MAX_STRTAB_SIZE = 16 * 1024 * 1024


class AospFallbackError(ValueError):
    """The donor tree cannot safely be used for this target."""


def _inside(root: Path, path: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _resolve_inside(root: Path, path: Path) -> Path:
    root = root.resolve(strict=True)
    resolved = path.resolve(strict=True)
    if not _inside(root, resolved):
        raise AospFallbackError(f"path escapes its system tree: {path}")
    return resolved


def _read_exact(stream, size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise AospFallbackError("truncated ELF metadata")
    return data


def read_aarch64_elf(path: str | Path) -> dict[str, Any] | None:
    """Read ELF64/AArch64 identity and DT_NEEDED without external tools."""
    try:
        with open(path, "rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            ident = stream.read(16)
            if (
                len(ident) != 16
                or ident[:4] != b"\x7fELF"
                or ident[4] != ELFCLASS64
                or ident[5] != ELFDATA2LSB
                or ident[6] != 1
            ):
                return None
            stream.seek(0)
            header = _read_exact(stream, 64)
            elf_type, machine = struct.unpack_from("<HH", header, 16)
            if machine != EM_AARCH64 or elf_type not in (2, 3):
                return None
            phoff = struct.unpack_from("<Q", header, 32)[0]
            ehsize, phentsize, phnum = struct.unpack_from("<HHH", header, 52)
            if (
                ehsize < 64
                or phentsize < 56
                or phnum == 0
                or phnum == 0xFFFF
                or phoff > size
                or phnum > (size - phoff) // phentsize
            ):
                raise AospFallbackError("invalid ELF program-header table")

            loads: list[tuple[int, int, int]] = []
            dynamic: tuple[int, int] | None = None
            for index in range(phnum):
                stream.seek(phoff + index * phentsize)
                values = struct.unpack("<IIQQQQQQ", _read_exact(stream, 56))
                kind, _flags, offset, vaddr, _paddr, filesz, _memsz, _align = values
                if offset > size or filesz > size - offset:
                    raise AospFallbackError("ELF segment exceeds file bounds")
                if kind == PT_LOAD:
                    loads.append((vaddr, filesz, offset))
                elif kind == PT_DYNAMIC:
                    dynamic = (offset, filesz)

            needed_offsets: list[int] = []
            strtab_vaddr = None
            strtab_size = None
            if dynamic:
                offset, length = dynamic
                if length > 16 * 1024 * 1024 or length % 16:
                    raise AospFallbackError("invalid ELF dynamic section")
                stream.seek(offset)
                for _ in range(length // 16):
                    tag, value = struct.unpack("<qQ", _read_exact(stream, 16))
                    if tag == DT_NULL:
                        break
                    if tag == DT_NEEDED:
                        needed_offsets.append(value)
                    elif tag == DT_STRTAB:
                        strtab_vaddr = value
                    elif tag == DT_STRSZ:
                        strtab_size = value

            needed: list[str] = []
            if needed_offsets:
                if (
                    strtab_vaddr is None
                    or strtab_size is None
                    or strtab_size <= 0
                    or strtab_size > MAX_STRTAB_SIZE
                ):
                    raise AospFallbackError("ELF dependencies have no safe string table")
                strtab_offset = None
                for vaddr, filesz, file_offset in loads:
                    if vaddr <= strtab_vaddr < vaddr + filesz:
                        relative = strtab_vaddr - vaddr
                        if strtab_size <= filesz - relative:
                            strtab_offset = file_offset + relative
                            break
                if strtab_offset is None:
                    raise AospFallbackError("ELF string table is outside load segments")
                stream.seek(strtab_offset)
                strings = _read_exact(stream, strtab_size)
                for item in needed_offsets:
                    if item >= len(strings):
                        raise AospFallbackError("ELF dependency string offset is invalid")
                    end = strings.find(b"\0", item)
                    if end < 0:
                        raise AospFallbackError("unterminated ELF dependency name")
                    name = strings[item:end].decode("utf-8", errors="strict")
                    if not name or "/" in name or name in (".", ".."):
                        raise AospFallbackError(f"unsafe ELF dependency name: {name!r}")
                    needed.append(name)

            return {
                "class": 64,
                "machine": "AArch64",
                "type": "ET_EXEC" if elf_type == 2 else "ET_DYN",
                "needed": sorted(set(needed)),
            }
    except (OSError, struct.error, UnicodeDecodeError) as error:
        raise AospFallbackError(f"cannot inspect ELF {path}: {error}") from error


def read_android_properties(root: str | Path) -> dict[str, str]:
    root = Path(root).resolve()
    candidates = (root / "build.prop", root / "system" / "build.prop",
                  root / "etc" / "build.prop")
    prop = next((path for path in candidates if path.is_file()), None)
    if prop is None:
        raise AospFallbackError(f"no build.prop found under donor/target tree: {root}")
    values: dict[str, str] = {}
    for raw in prop.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "!")) or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    sdk = (values.get("ro.build.version.sdk")
           or values.get("ro.system.build.version.sdk")
           or values.get("ro.product.build.version.sdk"))
    if not sdk or not sdk.isdigit():
        raise AospFallbackError(f"build.prop has no numeric Android SDK: {prop}")
    release = (values.get("ro.build.version.release")
               or values.get("ro.system.build.version.release")
               or values.get("ro.build.version.codename")
               or "")
    abi_values = [
        values.get(key, "")
        for key in (
            "ro.product.cpu.abi",
            "ro.product.cpu.abi64",
            "ro.product.cpu.abilist",
            "ro.product.cpu.abilist64",
            "ro.vendor.product.cpu.abilist64",
        )
    ]
    abi_tokens = {
        token.strip()
        for value in abi_values
        for token in value.split(",")
        if token.strip()
    }
    if abi_tokens and "arm64-v8a" not in abi_tokens:
        raise AospFallbackError(
            f"system tree does not advertise arm64-v8a: {prop}"
        )
    return {
        "sdk": sdk,
        "release": release,
        "abi": sorted(abi_tokens),
        "build_prop": str(prop),
    }


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _iter_elf_files(root: Path):
    for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
        base = Path(current)
        dirs[:] = [name for name in dirs if not (base / name).is_symlink()]
        for name in files:
            path = base / name
            try:
                if path.is_symlink() or not path.is_file() or path.stat().st_size < 64:
                    continue
                with path.open("rb") as stream:
                    if stream.read(4) == b"\x7fELF":
                        yield path
            except OSError:
                continue


def _available_library_names(root: Path) -> set[str]:
    found: set[str] = set()
    for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
        base = Path(current)
        dirs[:] = [name for name in dirs if not (base / name).is_symlink()]
        for name in files:
            path = base / name
            if path.is_symlink():
                try:
                    resolved = _resolve_inside(root, path)
                    if resolved.is_file():
                        found.add(name)
                except (OSError, AospFallbackError):
                    continue
            elif path.is_file():
                found.add(name)
    return found


def _atomic_copy(source: Path, destination: Path, mode: int) -> None:
    fd, temporary = tempfile.mkstemp(prefix=f".{destination.name}.aosp-",
                                     dir=destination.parent)
    os.close(fd)
    try:
        shutil.copyfile(source, temporary)
        os.chmod(temporary, mode)
        os.replace(temporary, destination)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def apply_aosp_fallback(
    target_root: str | Path,
    donor_root: str | Path,
    *,
    backup_dir: str | Path,
    report_path: str | Path,
    logger=None,
) -> dict[str, Any]:
    """Replace flagged ARM64 ELF files with verified same-SDK AOSP files.

    Original files are backed up outside the image tree. The operation fails
    before writing anything if the donor's Android SDK does not match.
    """
    target = Path(target_root).resolve(strict=True)
    donor = Path(donor_root).resolve(strict=True)
    if not target.is_dir() or not donor.is_dir() or target == donor:
        raise AospFallbackError("target and donor must be different system directories")

    target_info = read_android_properties(target)
    donor_info = read_android_properties(donor)
    if target_info["sdk"] != donor_info["sdk"]:
        raise AospFallbackError(
            "Android SDK mismatch: target "
            f"{target_info['sdk']} vs AOSP donor {donor_info['sdk']}"
        )

    donor_has_arm64 = False
    for donor_file in _iter_elf_files(donor):
        try:
            if read_aarch64_elf(donor_file) is not None:
                donor_has_arm64 = True
                break
        except AospFallbackError:
            continue
    if not donor_has_arm64:
        raise AospFallbackError(
            "AOSP donor contains no valid ELF64/AArch64 binaries"
        )

    available = _available_library_names(target)
    plan: list[tuple[Path, Path, str, list[str], list[str]]] = []
    results: list[dict[str, Any]] = []
    saw_aarch64 = False

    for target_path in _iter_elf_files(target):
        try:
            target_elf = read_aarch64_elf(target_path)
        except AospFallbackError:
            continue
        if target_elf is None:
            continue
        saw_aarch64 = True
        features = find_cpu_features(str(target_path))
        if features is None or not features:
            continue
        relative = target_path.relative_to(target)
        donor_path = donor / relative
        entry = {
            "path": relative.as_posix(),
            "detected_features": sorted(features),
            "status": "skipped",
        }
        try:
            donor_file = _resolve_inside(donor, donor_path)
            if not donor_file.is_file():
                raise AospFallbackError("matching AOSP path is not a regular file")
            donor_elf = read_aarch64_elf(donor_file)
            if donor_elf is None:
                raise AospFallbackError("AOSP replacement is not ELF64/AArch64")
            donor_features = find_cpu_features(str(donor_file))
            if donor_features is None:
                raise AospFallbackError("could not verify AOSP instruction set")
            if donor_features:
                raise AospFallbackError(
                    "AOSP replacement still contains newer instructions: "
                    + ", ".join(sorted(donor_features))
                )
            missing = sorted(set(donor_elf["needed"]) - available)
            if missing:
                raise AospFallbackError(
                    "dependencies absent from target system tree: " + ", ".join(missing)
                )
            entry["donor_path"] = relative.as_posix()
            entry["dependencies"] = donor_elf["needed"]
            entry["status"] = "planned"
            plan.append((target_path, donor_file, relative.as_posix(),
                         sorted(features), donor_elf["needed"]))
        except (OSError, AospFallbackError) as error:
            entry["reason"] = str(error)
        results.append(entry)

    if not saw_aarch64:
        raise AospFallbackError(
            "target system contains no valid ELF64/AArch64 binaries"
        )

    backups = Path(backup_dir).resolve()
    report = Path(report_path).resolve()
    if any(_inside(root, path) for root in (target, donor)
           for path in (backups, report)):
        raise AospFallbackError(
            "backup and report paths must remain outside target and donor trees"
        )
    applied: list[tuple[Path, Path, int]] = []
    try:
        for target_path, donor_file, relative, features, needed in plan:
            backup = backups / Path(relative)
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target_path, backup, follow_symlinks=False)
            original_mode = stat.S_IMODE(target_path.stat().st_mode)
            _atomic_copy(donor_file, target_path, original_mode)
            applied.append((target_path, backup, original_mode))
            entry = next(item for item in results if item["path"] == relative)
            entry.update({
                "status": "replaced",
                "backup": f"aosp-fallback-backup/{relative}",
                "original_sha256": _sha256(backup),
                "replacement_sha256": _sha256(target_path),
                "dependencies": needed,
            })
            if logger:
                logger(f"AOSP fallback replaced {relative} ({', '.join(features)})")
    except Exception:
        for target_path, backup, mode in reversed(applied):
            _atomic_copy(backup, target_path, mode)
        raise

    payload = {
        "format": 1,
        "operation": "same-sdk-aosp-arm64-fallback",
        "target": {"sdk": target_info["sdk"], "release": target_info["release"]},
        "donor": {"sdk": donor_info["sdk"], "release": donor_info["release"]},
        "target_architecture": "arm64-v8a (ELF64/AArch64)",
        "baseline": "ARMv8.0-A fallback candidates according to the current instruction-pattern scanner",
        "instruction_scanner": "tools/isa.py pattern scan; not a complete AArch64 decoder",
        "replaced_count": len(applied),
        "skipped_count": sum(item["status"] == "skipped" for item in results),
        "files": results,
        "limitations": [
            "This is same-path file replacement, not instruction translation.",
            "The instruction scanner only recognizes its implemented patterns; it is not a complete decoder and can miss newer instructions.",
            "ELF dependency names are checked; symbol versions and runtime behavior are not proven.",
            "Device boot, vendor HAL, kernel, VINTF, SELinux and hardware compatibility still require testing.",
        ],
    }
    try:
        report.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(
            prefix=f".{report.name}.", dir=report.parent
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, indent=2)
                stream.write("\n")
            os.replace(temporary, report)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
    except Exception:
        for target_path, backup, mode in reversed(applied):
            _atomic_copy(backup, target_path, mode)
        raise
    return payload
