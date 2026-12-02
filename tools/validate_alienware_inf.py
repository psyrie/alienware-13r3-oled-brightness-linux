#!/usr/bin/env python3
"""Validate Alienware 13 R3 OLED panel tables from the Windows INF.

This tool intentionally does not generate an i915 firmware blob yet. The
Alienware INF supplies the expected 101 IRC rows (909 bytes), but does not
contain the interpolation table required by the copied legacy i915 reference.
The emitted manifest is the auditable input for independently validating that
remaining data before a loadable firmware blob is produced.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Final

VENDOR_DRIVER_VERSION: Final = "1.0.0.7"
EXPECTED_LENGTHS: Final = {
    "AOR": 202,
    "DELVSS": 101,
    "ACLCutoffAndDelta": 42,
    "SP": 101,
}
IRC_KEY_COUNT: Final = 9
IRC_BYTES_PER_KEY: Final = 99
IRC_FINAL_KEY_BYTES: Final = 117
INTERPOLATION_ROW_COUNT: Final = 101
REFERENCE_IRC_LENGTH: Final = 101 * 9

REGISTRY_LINE = re.compile(
    r'^HKLM,\s*"SOFTWARE\\Intel\\IGFX",\s*"(?P<name>[^"]+)",\s*'
    r'(?P<flags>0x[0-9A-Fa-f]+),\s*(?P<value>.*)$'
)


class ValidationError(ValueError):
    """Raised when an INF value is malformed or does not match this panel."""


def parse_byte_list(value: str, line_number: int, name: str) -> bytes:
    """Parse a comma-separated INF binary registry value."""
    value = value.split(";", 1)[0].strip()
    if not value:
        raise ValidationError(f"line {line_number}: {name} has no byte values")

    result = bytearray()
    for token in value.split(","):
        token = token.strip()
        try:
            byte = int(token, 16)
        except ValueError as exc:
            raise ValidationError(
                f"line {line_number}: {name} contains invalid byte {token!r}"
            ) from exc
        if not 0 <= byte <= 0xFF:
            raise ValidationError(
                f"line {line_number}: {name} byte {token!r} is outside 0x00..0xff"
            )
        result.append(byte)
    return bytes(result)


def parse_dword(value: str, line_number: int, name: str) -> int:
    """Parse an INF DWORD registry value, which is decimal in this driver."""
    value = value.split(";", 1)[0].strip()
    try:
        return int(value, 0)
    except ValueError as exc:
        raise ValidationError(
            f"line {line_number}: {name} contains invalid DWORD {value!r}"
        ) from exc


def extract_registry_values(path: Path) -> tuple[dict[str, bytes], int]:
    """Extract the panel registry values from the INF exactly once each."""
    binary_values: dict[str, bytes] = {}
    brightness_for_acl: int | None = None

    for line_number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        match = REGISTRY_LINE.match(line.strip())
        if not match:
            continue

        name = match.group("name")
        flags = int(match.group("flags"), 16)
        value = match.group("value")
        if name == "BrightLevelForACL":
            if brightness_for_acl is not None:
                raise ValidationError(f"line {line_number}: duplicate {name}")
            if flags != 0x00010001:
                raise ValidationError(f"line {line_number}: {name} is not a DWORD value")
            brightness_for_acl = parse_dword(value, line_number, name)
        elif name in EXPECTED_LENGTHS or name.startswith("IRC"):
            if name in binary_values:
                raise ValidationError(f"line {line_number}: duplicate {name}")
            if flags != 0x00000001:
                raise ValidationError(f"line {line_number}: {name} is not a binary value")
            binary_values[name] = parse_byte_list(value, line_number, name)

    if brightness_for_acl is None:
        raise ValidationError("BrightLevelForACL is missing")
    return binary_values, brightness_for_acl


def sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def build_manifest(inf_path: Path) -> dict[str, object]:
    """Validate authoritative registry tables and create an auditable manifest."""
    values, brightness_for_acl = extract_registry_values(inf_path)

    for name, expected_length in EXPECTED_LENGTHS.items():
        actual = values.get(name)
        if actual is None:
            raise ValidationError(f"{name} is missing")
        if len(actual) != expected_length:
            raise ValidationError(
                f"{name} has {len(actual)} bytes; expected {expected_length}"
            )

    if brightness_for_acl != 100:
        raise ValidationError(
            f"BrightLevelForACL is {brightness_for_acl}; expected vendor value 100"
        )

    irc_chunks: list[bytes] = []
    for index in range(1, IRC_KEY_COUNT + 1):
        name = f"IRC{index}"
        value = values.get(name)
        if value is None:
            raise ValidationError(f"{name} is missing")
        expected_length = IRC_FINAL_KEY_BYTES if index == IRC_KEY_COUNT else IRC_BYTES_PER_KEY
        if len(value) != expected_length:
            raise ValidationError(
                f"{name} has {len(value)} bytes; expected {expected_length}"
            )
        irc_chunks.append(value)
    irc = b"".join(irc_chunks)

    tables: dict[str, bytes] = {
        "AOR": values["AOR"],
        "DELVSS": values["DELVSS"],
        "ACLCutoffAndDelta": values["ACLCutoffAndDelta"],
        "IRC": irc,
        "SP": values["SP"],
    }

    return {
        "format_version": 1,
        "panel": "Alienware 13 R3 OLED",
        "source": {
            "inf": inf_path.name,
            "driver_version": VENDOR_DRIVER_VERSION,
            "sha256": sha256(inf_path.read_bytes()),
        },
        "brightness_for_acl": brightness_for_acl,
        "table_lengths": {name: len(value) for name, value in tables.items()},
        "table_sha256": {name: sha256(value) for name, value in tables.items()},
        "native_irc_rows": len(irc) // 9,
        "reference_irc_rows": INTERPOLATION_ROW_COUNT,
        "firmware_generation": {
            "status": "blocked",
            "reason": (
                f"The INF provides {len(irc)} IRC bytes ({len(irc) // 9} rows), matching "
                f"the reference {REFERENCE_IRC_LENGTH}-byte IRC layout, but does not "
                "contain the 101-row interpolation table. Validate the interpolation "
                "table against PanelDriver.sys before emitting a loadable firmware blob."
            ),
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inf", type=Path, help="path to PanelDriver.inf")
    parser.add_argument(
        "--manifest",
        type=Path,
        default=Path("alienware_13r3_panel_manifest.json"),
        help="path for the validated manifest (default: %(default)s)",
    )
    args = parser.parse_args()

    try:
        manifest = build_manifest(args.inf)
    except (OSError, ValidationError) as exc:
        print(f"validation failed: {exc}", file=sys.stderr)
        return 1

    args.manifest.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"validated {args.inf} and wrote {args.manifest}")
    print(manifest["firmware_generation"]["reason"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
