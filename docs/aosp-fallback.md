# Same-SDK AOSP ARM64 fallback

The legacy firmware converter can optionally replace detected newer AArch64
system executables/libraries with the same-path ELF64/AArch64 file from an
already extracted generic AOSP system tree.

This is a **fallback replacement**, not a disassembler/recompiler or general
binary translator. It targets the generic ARM64/ARMv8.0-A baseline using
OverworldGSI's existing instruction-feature detector.

## Prepare a donor

Build a generic AOSP image for the same Android release and the gsi_arm64
target. You can pass the extracted system directory, raw system.img, sparse
system.img, or the compressed system.img.xz produced by OverworldGSI's AOSP
builder. Image inputs are automatically decompressed (XZ), unsparsed when
needed, and extracted with OverworldGSI's filesystem tools. The resulting
tree must contain build.prop and normal system paths such as bin/, lib64/,
apex/ and framework/.

The donor Android SDK must exactly match the firmware being converted. Do not
use a donor from a different Android release or a 32-bit/x86 build.

## Use it

    python cli.py build my-port /path/to/factory-firmware.zip \
      --aosp-donor /path/to/OverworldGSI-android17-release-gsi_arm64-userdebug-system.img.xz \
      --compress

Without --aosp-donor, the existing build behavior is unchanged.

The fallback scans the extracted system tree for ELF64/AArch64 files with
detected newer CPU instructions. The current scanner uses a maintained set of
instruction patterns; it is not a complete AArch64 decoder, so a clean scan
does not prove every binary is ARMv8.0-A-only. Review the report and treat this
as a conservative compatibility aid, not an ISA certification. A replacement
is accepted only when:

- The target and donor Android SDK values match.
- The donor has the exact same relative path and resolves to a regular file
  inside the donor tree (donor symlinks are resolved without following them
  outside the tree).
- The donor is ELF64, little-endian AArch64, and the known newer-instruction
  detector reports no newer features.
- Every DT_NEEDED library name exists in the target system tree.

The tool preserves the target executable's permission bits, stores originals
under tmp/<build-name>/aosp-fallback-backup/, and writes a JSON report to
tmp/<build-name>/aosp-fallback-report.json. Both the report and original
binaries are copied to out/<build-name>/ and included in the compressed ZIP.
Skipped files include a reason. Restore an original by copying its matching
aosp-fallback-backup/<system-relative-path> back into the extracted system tree.

## Limitations

Matching SDK and ELF architecture is necessary, not sufficient. The tool checks
dependency names but does not prove symbol-version compatibility, private
framework ABI compatibility, linker namespace behavior, SELinux policy,
VINTF/HAL contracts, kernel compatibility, or actual runtime behavior. It
never replaces vendor/odm partitions and never claims that the result boots.
Review the JSON report and boot-test on the actual target device.
