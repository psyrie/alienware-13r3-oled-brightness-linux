#!/usr/bin/env python3
"""Validate and extract the 101 exact gamma rows exported from Windows."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Final

EXPECTED_PANEL: Final = "PANE0001"
EXPECTED_PANEL_TYPE: Final = 2
EXPECTED_DRIVER_VERSION: Final = "1.0.0.7"
APPROVED_DRIVER_SHA256S: Final = frozenset(
    (
        "9e6aa1fa62f4fcc17f21a509bd44bfdbfee16e86026be4ceff786d27841f7d95",
        "f81de3d9647ce7e66d8691bb1f795d63bce70541d4fb2e71e8d972d1ad63a01a",
    )
)
EXPECTED_VALUE_LENGTHS: Final = {
    "InterpolatedValues1": 825,
    "InterpolatedValues2": 825,
    "InterpolatedValues3": 825,
    "InterpolatedValues4": 858,
}
EXPECTED_TABLE_SIZE: Final = 101 * 33


class CaptureError(ValueError):
    """Raised when the Windows gamma-table export is invalid."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def validate_capture(data: object) -> bytes:
    if not isinstance(data, dict):
        raise CaptureError("capture must be a JSON object")

    expected_fields = {
        "format_version": 1,
        "source": "PanelDriver-registry-InterpolatedValues",
        "panel_acpi_id": EXPECTED_PANEL,
        "panel_type": EXPECTED_PANEL_TYPE,
        "driver_version": EXPECTED_DRIVER_VERSION,
        "brightness_order": "100-to-0",
        "gamma_bytes_per_level": 33,
    }
    for name, expected in expected_fields.items():
        if data.get(name) != expected:
            raise CaptureError(f"capture field {name!r} must be {expected!r}")

    if data.get("driver_sha256") not in APPROVED_DRIVER_SHA256S:
        raise CaptureError("capture does not identify an approved Dell 1.0.0.7 driver")

    lengths = data.get("registry_value_lengths")
    if lengths != EXPECTED_VALUE_LENGTHS:
        raise CaptureError("registry value lengths do not match the driver's 101-row layout")
    hashes = data.get("registry_value_sha256")
    if not isinstance(hashes, dict) or set(hashes) != set(EXPECTED_VALUE_LENGTHS):
        raise CaptureError("capture must include SHA-256 hashes for all four registry values")
    if any(
        not isinstance(value, str) or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
        for value in hashes.values()
    ):
        raise CaptureError("registry value hashes must be lowercase SHA-256 hex strings")

    levels = data.get("levels")
    if not isinstance(levels, list) or len(levels) != 101:
        raise CaptureError("capture must contain exactly 101 brightness rows")

    table = bytearray()
    for row_index, row in enumerate(levels):
        expected_brightness = 100 - row_index
        if not isinstance(row, dict) or row.get("brightness") != expected_brightness:
            raise CaptureError(
                f"row {row_index} must correspond to brightness {expected_brightness}"
            )
        values = row.get("gamma_bytes")
        if not isinstance(values, list) or len(values) != 33:
            raise CaptureError(f"brightness {expected_brightness} must contain 33 gamma bytes")
        if any(
            isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 255
            for value in values
        ):
            raise CaptureError(f"brightness {expected_brightness} contains an invalid gamma byte")
        table.extend(values)

    if len(table) != EXPECTED_TABLE_SIZE:
        raise CaptureError("internal gamma table size mismatch")
    if data.get("gamma_table_sha256") != sha256(table):
        raise CaptureError("gamma table SHA-256 does not match the exported rows")
    offset = 0
    for name, length in EXPECTED_VALUE_LENGTHS.items():
        value_hash = sha256(table[offset:offset + length])
        if hashes[name] != value_hash:
            raise CaptureError(f"registry value {name!r} SHA-256 does not match the exported rows")
        offset += length
    return bytes(table)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path, help="Windows registry gamma-table JSON")
    parser.add_argument("--output", type=Path, required=True, help="new 3333-byte LUT file")
    args = parser.parse_args()

    try:
        data = json.loads(args.capture.read_text(encoding="utf-8"))
        table = validate_capture(data)
        with args.output.open("xb") as output:
            output.write(table)
    except (OSError, json.JSONDecodeError, CaptureError) as exc:
        print(f"gamma-table import refused: {exc}", file=sys.stderr)
        return 1

    print(f"wrote {len(table)} verified gamma bytes to {args.output}")
    print(f"gamma table SHA-256: {sha256(table)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
