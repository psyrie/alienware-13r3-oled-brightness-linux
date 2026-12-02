#!/usr/bin/env python3
"""Plan or explicitly apply one Dell 13 R3 OLED brightness update over DP AUX."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import pwd
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

import validate_alienware_inf as inf_validator
import validate_windows_interpolated_values as gamma_validator

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_AUX: Final = "/dev/drm_dp_aux0"
DEFAULT_CONNECTOR: Final = "card1-eDP-1"
INSTALLED_PROFILE: Final = Path(
    "/usr/local/share/panel-aux-brightness/alienware-13r3-oled-profile.json"
)
SOURCE_PROFILE: Final = ROOT / "Custom13R3/1.0.0.7/alienware-13r3-oled-profile.json"
CURRENT_LEVEL_PATH: Final = Path("/var/lib/panel-aux-brightness/current-level")
VIRTUAL_BACKLIGHT_BRIGHTNESS: Final = Path(
    "/sys/class/backlight/alienware13r3_oled_aux/brightness"
)
KSCREEN_OUTPUT: Final = DEFAULT_CONNECTOR.split("-", 1)[1]
LOCK_PATH: Final = Path("/run/lock/panel-aux-brightness.lock")
STEP_SIZE: Final = 1
EXPECTED_GAMMA_SHA256: Final = "0b055da895ad375d8cfc9350523fb37cc686fc251c3f4f543afbd1db8d2960ab"
EXPECTED_INF_SHA256: Final = "658bf56b3af5e5832ec954601d1554d4e882c3c0f90a86d2ed16a45b2e0bfec0"
EXPECTED_TABLE_SHA256: Final = {
    "AOR": "873a3031d951232b340f38c28af269cadc52d3405aa3d64682b97f0c1b0dc494",
    "DELVSS": "20ad8a3fda5d9a81ba2a265e62fa2d44c8ffca8879fc4eb97dd65d750bc406f8",
    "ACLCutoffAndDelta": "6a6140b28ec330f7434607628b015ee829b5b65d38b7967e7aa12c98d5bc8d21",
    "SP": "775a660d60ea6d1cee1aa7a780780ffa344dd82099ed237b7465fad3fb039ded",
    "IRC": "226e5c0cc58bd6295b53bf00e7e9b9c06d1f8a679f7755721aba461c634ad95c",
}
EXPECTED_DPCD_REVISION: Final = 0x12
TCON_HANDSHAKE_REGISTER: Final = 0x490
HANDSHAKE: Final = b"PARAAUX-REG"
HANDSHAKE_RETRY_COUNT: Final = 20
GAMMA_DELAY_SECONDS: Final = 0.001
# The corresponding KMDF context byte is never assigned in the reference image.
CONTEXT_RESERVED_BYTE: Final = 0


class BrightnessError(ValueError):
    """Raised when calibration evidence or requested operation is invalid."""


@dataclass(frozen=True)
class Calibration:
    gamma: bytes
    aor: bytes
    delvss: bytes
    acl: bytes
    sp: bytes
    irc: bytes
    acl_threshold: int
    driver_sha256: str
    gamma_sha256: str


@dataclass(frozen=True)
class Operation:
    kind: Literal["write", "delay"]
    address: int | None = None
    value: int | None = None

    def as_json(self) -> dict[str, int | str]:
        if self.kind == "delay":
            return {"kind": self.kind, "milliseconds": 1}
        assert self.address is not None and self.value is not None
        return {"kind": self.kind, "address": f"0x{self.address:03x}", "value": self.value}


def _read_json(path: Path, label: str) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BrightnessError(f"cannot read {label} {path}: {exc}") from exc


def load_calibration(gamma_path: Path, baseline_path: Path, inf_path: Path) -> Calibration:
    gamma_document = _read_json(gamma_path, "Windows gamma export")
    gamma = gamma_validator.validate_capture(gamma_document)
    if not isinstance(gamma_document, dict):
        raise BrightnessError("Windows gamma export must be a JSON object")

    baseline = _read_json(baseline_path, "Windows baseline")
    if not isinstance(baseline, dict):
        raise BrightnessError("Windows baseline must be a JSON object")
    if baseline.get("format_version") != 1:
        raise BrightnessError("Windows baseline format_version must be 1")
    if baseline.get("panel_acpi_id") != gamma_validator.EXPECTED_PANEL:
        raise BrightnessError("Windows baseline does not identify ACPI\\PANE0001")

    driver = baseline.get("driver")
    if not isinstance(driver, dict):
        raise BrightnessError("Windows baseline is missing driver metadata")
    if driver.get("service_name") != "PanelDriver" or driver.get("service_state") != "Running":
        raise BrightnessError("Windows baseline must show the PanelDriver service running")
    if driver.get("driver_version") != gamma_validator.EXPECTED_DRIVER_VERSION:
        raise BrightnessError("Windows baseline driver version is not Dell 1.0.0.7")
    if driver.get("sys_sha256") != gamma_document.get("driver_sha256"):
        raise BrightnessError("Windows gamma export and baseline identify different driver images")

    try:
        inf_bytes = inf_path.read_bytes()
        inf_text = inf_bytes.decode("utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise BrightnessError(f"cannot read Dell INF {inf_path}: {exc}") from exc
    if "ACPI\\PANE0001" not in inf_text or "1.0.0.7" not in inf_text:
        raise BrightnessError("Dell INF does not identify panel PANE0001 and driver version 1.0.0.7")
    inf_hash = hashlib.sha256(inf_bytes).hexdigest()
    if driver.get("inf_sha256") != inf_hash:
        raise BrightnessError("Windows baseline and selected Dell INF have different SHA-256 hashes")

    try:
        inf_values, inf_acl_threshold = inf_validator.extract_registry_values(inf_path)
    except (OSError, inf_validator.ValidationError) as exc:
        raise BrightnessError(f"Dell INF calibration validation failed: {exc}") from exc
    inf_validator.build_manifest(inf_path)

    tables = baseline.get("igfx_registry_tables")
    if not isinstance(tables, dict) or tables.get("PanelType") != gamma_validator.EXPECTED_PANEL_TYPE:
        raise BrightnessError("Windows baseline must identify the 13.3-inch PanelType 2")
    if tables.get("BrightLevelForACL") != inf_acl_threshold:
        raise BrightnessError("Windows baseline ACL threshold does not match the Dell INF")

    for name, expected in inf_values.items():
        encoded = tables.get(name)
        if not isinstance(encoded, str):
            raise BrightnessError(f"Windows baseline is missing binary calibration table {name}")
        try:
            captured = bytes.fromhex(encoded)
        except ValueError as exc:
            raise BrightnessError(f"Windows baseline table {name} is not valid hexadecimal") from exc
        if captured != expected:
            raise BrightnessError(f"Windows baseline table {name} does not match the Dell INF")

    irc = b"".join(inf_values[f"IRC{index}"] for index in range(1, 10))
    return Calibration(
        gamma=gamma,
        aor=inf_values["AOR"],
        delvss=inf_values["DELVSS"],
        acl=inf_values["ACLCutoffAndDelta"],
        sp=inf_values["SP"],
        irc=irc,
        acl_threshold=inf_acl_threshold,
        driver_sha256=str(gamma_document["driver_sha256"]),
        gamma_sha256=str(gamma_document["gamma_table_sha256"]),
    )


def build_profile_document(gamma_path: Path, baseline_path: Path, inf_path: Path) -> dict[str, object]:
    calibration = load_calibration(gamma_path, baseline_path, inf_path)
    gamma_document = _read_json(gamma_path, "Windows gamma export")
    assert isinstance(gamma_document, dict)
    tables = {
        "gamma": calibration.gamma,
        "AOR": calibration.aor,
        "DELVSS": calibration.delvss,
        "ACLCutoffAndDelta": calibration.acl,
        "SP": calibration.sp,
        "IRC": calibration.irc,
    }
    return {
        "format_version": 1,
        "panel_name": "Alienware 13 R3 OLED",
        "panel_acpi_id": gamma_validator.EXPECTED_PANEL,
        "panel_type": gamma_validator.EXPECTED_PANEL_TYPE,
        "driver_version": gamma_validator.EXPECTED_DRIVER_VERSION,
        "driver_sha256": calibration.driver_sha256,
        "source_inf_sha256": hashlib.sha256(inf_path.read_bytes()).hexdigest(),
        "gamma_table_sha256": calibration.gamma_sha256,
        "source_registry_value_sha256": gamma_document["registry_value_sha256"],
        "acl_threshold": calibration.acl_threshold,
        "tables_hex": {name: value.hex() for name, value in tables.items()},
    }


def load_profile(path: Path) -> Calibration:
    document = _read_json(path, "panel profile")
    if not isinstance(document, dict):
        raise BrightnessError("panel profile must be a JSON object")
    expected_fields = {
        "format_version": 1,
        "panel_name": "Alienware 13 R3 OLED",
        "panel_acpi_id": gamma_validator.EXPECTED_PANEL,
        "panel_type": gamma_validator.EXPECTED_PANEL_TYPE,
        "driver_version": gamma_validator.EXPECTED_DRIVER_VERSION,
    }
    for name, expected in expected_fields.items():
        if document.get(name) != expected:
            raise BrightnessError(f"panel profile field {name!r} must be {expected!r}")
    if document.get("driver_sha256") not in gamma_validator.APPROVED_DRIVER_SHA256S:
        raise BrightnessError("panel profile does not identify an approved Dell 1.0.0.7 driver")
    if document.get("source_inf_sha256") != EXPECTED_INF_SHA256:
        raise BrightnessError("panel profile does not identify the validated Dell INF")
    if document.get("gamma_table_sha256") != EXPECTED_GAMMA_SHA256:
        raise BrightnessError("panel profile does not identify the validated Windows gamma table")
    if document.get("acl_threshold") != 100:
        raise BrightnessError("panel profile ACL threshold must be 100")

    registry_hashes = document.get("source_registry_value_sha256")
    if (not isinstance(registry_hashes, dict)
            or set(registry_hashes) != set(gamma_validator.EXPECTED_VALUE_LENGTHS)
            or any(not isinstance(value, str) or len(value) != 64
                   or any(character not in "0123456789abcdef" for character in value)
                   for value in registry_hashes.values())):
        raise BrightnessError("panel profile registry-value hashes are invalid")

    encoded_tables = document.get("tables_hex")
    expected_names = {"gamma", *EXPECTED_TABLE_SHA256}
    if not isinstance(encoded_tables, dict) or set(encoded_tables) != expected_names:
        raise BrightnessError("panel profile has missing or unexpected calibration tables")
    tables: dict[str, bytes] = {}
    for name, encoded in encoded_tables.items():
        if not isinstance(encoded, str):
            raise BrightnessError(f"panel profile table {name} must be hexadecimal text")
        try:
            value = bytes.fromhex(encoded)
        except ValueError as exc:
            raise BrightnessError(f"panel profile table {name} is not valid hexadecimal") from exc
        expected_digest = (EXPECTED_GAMMA_SHA256 if name == "gamma"
                           else EXPECTED_TABLE_SHA256[name])
        if hashlib.sha256(value).hexdigest() != expected_digest:
            raise BrightnessError(f"panel profile table {name} SHA-256 does not match")
        tables[name] = value
    expected_lengths = {
        "gamma": 101 * 33,
        "AOR": 202,
        "DELVSS": 101,
        "ACLCutoffAndDelta": 42,
        "SP": 101,
        "IRC": 909,
    }
    for name, length in expected_lengths.items():
        if len(tables[name]) != length:
            raise BrightnessError(f"panel profile table {name} must contain exactly {length} bytes")
    return Calibration(
        gamma=tables["gamma"],
        aor=tables["AOR"],
        delvss=tables["DELVSS"],
        acl=tables["ACLCutoffAndDelta"],
        sp=tables["SP"],
        irc=tables["IRC"],
        acl_threshold=100,
        driver_sha256=str(document["driver_sha256"]),
        gamma_sha256=str(document["gamma_table_sha256"]),
    )


def default_profile_path() -> Path:
    if INSTALLED_PROFILE.is_file():
        return INSTALLED_PROFILE
    return SOURCE_PROFILE


def _write(address: int, value: int) -> Operation:
    return Operation("write", address, value)


def build_brightness_plan(brightness: int, calibration: Calibration) -> list[Operation]:
    if isinstance(brightness, bool) or not isinstance(brightness, int) or not 1 <= brightness <= 100:
        raise BrightnessError("brightness must be an integer from 1 through 100")
    if len(calibration.gamma) != 101 * 33:
        raise BrightnessError("gamma table must contain exactly 101 rows of 33 bytes")
    expected_lengths = {
        "AOR": (calibration.aor, 202),
        "DELVSS": (calibration.delvss, 101),
        "ACLCutoffAndDelta": (calibration.acl, 42),
        "SP": (calibration.sp, 101),
        "IRC": (calibration.irc, 909),
    }
    for name, (value, length) in expected_lengths.items():
        if len(value) != length:
            raise BrightnessError(f"{name} calibration must contain exactly {length} bytes")
    if not 0 <= calibration.acl_threshold <= 100:
        raise BrightnessError("ACL threshold must be between 0 and 100")

    writes = [
        _write(0x491, 0x0F), _write(0x492, 0xFF), _write(0x493, 0x00),
        _write(0x492, 0x9D), _write(0x493, calibration.aor[brightness * 2]),
        _write(0x492, 0x9B), _write(0x493, calibration.aor[brightness * 2 + 1]),
        _write(0x491, 0x0F), _write(0x492, 0xFF), _write(0x493, 0x02),
        _write(0x492, 0x30), _write(0x493, calibration.delvss[brightness]),
        _write(0x492, 0x33), _write(0x493, CONTEXT_RESERVED_BYTE),
        _write(0x491, 0x0E), _write(0x492, 0x80),
    ]

    if brightness > calibration.acl_threshold:
        offset = (brightness - calibration.acl_threshold) * 2
        if offset + 1 >= len(calibration.acl):
            raise BrightnessError("ACL delta table does not cover the requested brightness")
        writes.extend((
            _write(0x493, 0x90), _write(0x492, 0x90),
            _write(0x493, calibration.acl[offset]),
            _write(0x492, 0x91), _write(0x493, calibration.acl[offset + 1]),
        ))
    else:
        writes.append(_write(0x493, 0x80))

    writes.extend((
        _write(0x491, 0x02), _write(0x492, 0x7F), _write(0x493, 0x01),
        _write(0x491, 0x07), _write(0x492, 0xFF), _write(0x493, 0x04),
    ))
    row_offset = (100 - brightness) * 33
    gamma_row = calibration.gamma[row_offset:row_offset + 33]
    for index, value in enumerate(gamma_row):
        if index in (10, 21, 32):
            value &= 0x0F
        writes.extend((_write(0x492, 0x10 + index), _write(0x493, value)))
    writes.append(Operation("delay"))

    writes.extend((
        _write(0x492, 0x32), _write(0x493, 0x01),
        _write(0x491, 0x02), _write(0x492, 0xEB), _write(0x493, 0x91),
        _write(0x491, 0x09), _write(0x492, 0xF0), _write(0x493, 0xEF),
        _write(0x492, 0xF9), _write(0x493, calibration.sp[brightness]),
        _write(0x491, 0x02), _write(0x492, 0xEB), _write(0x493, 0x96),
        _write(0x491, 0x0E),
    ))
    irc_offset = brightness * 9
    for index, value in enumerate(calibration.irc[irc_offset:irc_offset + 9]):
        writes.extend((_write(0x492, 0x10 + index), _write(0x493, value)))
    return writes


def _read_byte(fd: int, address: int, operation: str) -> int:
    value = os.pread(fd, 1, address)
    if len(value) != 1:
        raise OSError(f"{operation} at DPCD[0x{address:03x}] returned {len(value)} bytes, expected 1")
    return value[0]


def _write_byte(fd: int, address: int, value: int, operation: str) -> None:
    written = os.pwrite(fd, bytes((value,)), address)
    if written != 1:
        raise OSError(f"{operation} to DPCD[0x{address:03x}] wrote {written} bytes, expected 1")


def validate_aux_mapping(aux_device: str, connector: str) -> None:
    aux_name = Path(aux_device).name
    if not aux_name.startswith("drm_dp_aux") or not aux_name.removeprefix("drm_dp_aux").isdigit():
        raise BrightnessError(f"refusing unexpected AUX device name: {aux_device}")
    try:
        sysfs_node = Path("/sys/class/drm_dp_aux_dev") / aux_name
        resolved = sysfs_node.resolve(strict=True)
    except OSError as exc:
        raise BrightnessError(f"cannot resolve AUX sysfs mapping for {aux_device}: {exc}") from exc
    if connector not in str(resolved):
        raise BrightnessError(f"{aux_device} maps to {resolved}, not expected connector {connector}")
    try:
        device_info = os.stat(aux_device)
        sysfs_device = (sysfs_node / "dev").read_text(encoding="ascii").strip()
        expected_major, expected_minor = (int(part) for part in sysfs_device.split(":", 1))
    except (OSError, ValueError) as exc:
        raise BrightnessError(f"cannot verify AUX character device identity for {aux_device}: {exc}") from exc
    if not stat.S_ISCHR(device_info.st_mode):
        raise BrightnessError(f"refusing non-character AUX path: {aux_device}")
    if (os.major(device_info.st_rdev), os.minor(device_info.st_rdev)) != (expected_major, expected_minor):
        raise BrightnessError(f"{aux_device} does not match the character device exposed by {sysfs_node}")
    status_path = Path("/sys/class/drm") / connector / "status"
    try:
        status = status_path.read_text(encoding="ascii").strip()
    except OSError as exc:
        raise BrightnessError(f"cannot read connector status {status_path}: {exc}") from exc
    if status != "connected":
        raise BrightnessError(f"refusing disconnected connector {connector} (status: {status})")


def probe_dpcd(fd: int, read_count: int = 10) -> int:
    values = [_read_byte(fd, 0x000, f"DPCD revision probe {index + 1}")
              for index in range(read_count)]
    if any(value != values[0] for value in values[1:]):
        raise BrightnessError("DPCD revision is unstable; refusing panel writes")
    if values[0] != EXPECTED_DPCD_REVISION:
        raise BrightnessError(
            f"unexpected DPCD revision 0x{values[0]:02x}; expected 0x{EXPECTED_DPCD_REVISION:02x}"
        )
    return values[0]


def perform_handshake(fd: int) -> None:
    if _read_byte(fd, TCON_HANDSHAKE_REGISTER, "initial TCON status") == 1:
        return
    for attempt in range(1, HANDSHAKE_RETRY_COUNT + 1):
        for value in HANDSHAKE:
            _write_byte(fd, TCON_HANDSHAKE_REGISTER, value, f"TCON handshake attempt {attempt}")
        if _read_byte(fd, TCON_HANDSHAKE_REGISTER, f"TCON status attempt {attempt}") == 1:
            return
    raise BrightnessError(f"TCON handshake did not reach status 0x01 after {HANDSHAKE_RETRY_COUNT} attempts")


def apply_plan(fd: int, plan: list[Operation]) -> None:
    write_count = 0
    for operation in plan:
        if operation.kind == "delay":
            time.sleep(GAMMA_DELAY_SECONDS)
        else:
            assert operation.address is not None and operation.value is not None
            _write_byte(fd, operation.address, operation.value, "brightness transaction")
            write_count += 1
    print(f"completed {write_count} private AUX writes")


def acquire_transaction_lock() -> int:
    flags = os.O_CREAT | os.O_RDWR | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    lock_fd = os.open(LOCK_PATH, flags, 0o600)
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    return lock_fd


def _read_level_file(path: Path, label: str, required: bool) -> int | None:
    flags = os.O_RDONLY | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except FileNotFoundError as exc:
        if not required:
            return None
        raise BrightnessError(
            f"no {label} is recorded; set a known level with "
            "--set-brightness before using --step"
        ) from exc
    try:
        try:
            value = os.read(fd, 16).decode("ascii").strip()
        except UnicodeDecodeError as exc:
            raise BrightnessError(
                f"stored {label} in {path} is not valid ASCII"
            ) from exc
    finally:
        os.close(fd)
    if not value.isdecimal() or not 0 <= int(value) <= 100:
        raise BrightnessError(
            f"stored {label} in {path} is invalid; "
            "set a known level with --set-brightness first"
        )
    return int(value)


def read_current_level() -> int:
    value = _read_level_file(CURRENT_LEVEL_PATH, "brightness state", required=True)
    assert value is not None
    return max(1, value)


def slider_level_to_panel_level(slider_level: int) -> int:
    if not 0 <= slider_level <= 100:
        raise BrightnessError("slider brightness must be from 0 through 100")
    return max(1, slider_level)


def panel_level_to_slider_level(panel_level: int) -> int:
    if not 1 <= panel_level <= 100:
        raise BrightnessError("panel brightness must be from 1 through 100")
    return panel_level


def slider_request_matches_panel_level(slider_level: int, panel_level: int) -> bool:
    if panel_level == 1:
        return slider_level in (0, 1)
    return slider_level == panel_level_to_slider_level(panel_level)


def step_brightness(current: int, direction: str) -> int:
    if direction not in ("up", "down"):
        raise BrightnessError("step direction must be up or down")
    delta = STEP_SIZE if direction == "up" else -STEP_SIZE
    return min(100, max(1, current + delta))


def sync_virtual_backlight(brightness: int) -> None:
    virtual_brightness = panel_level_to_slider_level(brightness) + 1
    if not VIRTUAL_BACKLIGHT_BRIGHTNESS.exists():
        return
    try:
        current = int(VIRTUAL_BACKLIGHT_BRIGHTNESS.read_text(encoding="ascii").strip())
    except ValueError as exc:
        raise BrightnessError("virtual backlight sysfs value is invalid") from exc
    if current != virtual_brightness:
        VIRTUAL_BACKLIGHT_BRIGHTNESS.write_text(
            f"{virtual_brightness}\n", encoding="ascii"
        )


def active_wayland_session() -> tuple[str, str, Path, str]:
    loginctl = shutil.which("loginctl")
    if loginctl is None:
        raise BrightnessError("loginctl is required to switch the KDE display output")
    try:
        sessions = subprocess.run(
            [loginctl, "list-sessions", "--no-legend", "--no-pager"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BrightnessError(f"cannot list desktop sessions: {exc}") from exc
    if sessions.returncode:
        raise BrightnessError(
            sessions.stderr.strip() or "loginctl could not list desktop sessions"
        )

    for line in sessions.stdout.splitlines():
        fields = line.split()
        if len(fields) < 4 or fields[3] != "seat0":
            continue
        session_id, uid, username = fields[:3]
        properties: dict[str, str] = {}
        for property_name in ("Active", "Type", "Remote"):
            try:
                result = subprocess.run(
                    [
                        loginctl,
                        "show-session",
                        session_id,
                        f"--property={property_name}",
                        "--value",
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise BrightnessError(
                    f"cannot inspect desktop session {session_id}: {exc}"
                ) from exc
            if result.returncode:
                raise BrightnessError(
                    result.stderr.strip()
                    or f"loginctl could not inspect desktop session {session_id}"
                )
            properties[property_name] = result.stdout.strip()

        if (
            properties["Active"] != "yes"
            or properties["Type"] != "wayland"
            or properties["Remote"] != "no"
        ):
            continue

        runtime = Path("/run/user") / uid
        wayland_sockets = sorted(
            socket for socket in runtime.glob("wayland-*") if socket.is_socket()
        )
        if (runtime / "bus").exists() and wayland_sockets:
            try:
                home = pwd.getpwnam(username).pw_dir
            except KeyError as exc:
                raise BrightnessError(
                    f"desktop session user {username} is not present in the user database"
                ) from exc
            return username, home, runtime, wayland_sockets[0].name

    raise BrightnessError("no active local KDE Wayland session is available to reapply the ICC profile")


def parse_kscreen_json_outputs(output: str) -> list[dict[str, object]]:
    try:
        document = json.loads(output)
    except json.JSONDecodeError as exc:
        raise BrightnessError("kscreen-doctor returned invalid JSON while verifying output state") from exc
    if not isinstance(document, dict) or not isinstance(document.get("outputs"), list):
        raise BrightnessError("kscreen-doctor JSON did not contain an outputs list")
    outputs = document["outputs"]
    if any(not isinstance(item, dict) for item in outputs):
        raise BrightnessError("kscreen-doctor JSON contained an invalid output entry")
    return outputs


def parse_kscreen_json_icc_profile_path(
    outputs: list[dict[str, object]], output_name: str
) -> str | None:
    matching_outputs = [item for item in outputs if item.get("name") == output_name]
    if len(matching_outputs) != 1:
        raise BrightnessError(
            f"kscreen-doctor JSON did not identify exactly one {output_name} output "
            "while reading its ICC profile"
        )
    profile_path = matching_outputs[0].get("iccProfilePath")
    if profile_path is None or profile_path == "":
        return None
    if not isinstance(profile_path, str) or "\n" in profile_path:
        raise BrightnessError(
            f"kscreen-doctor reported an invalid ICC profile path for {output_name}"
        )
    return profile_path


def _kscreen_command_prefix() -> list[str]:
    kscreen_doctor = shutil.which("kscreen-doctor")
    runuser = shutil.which("runuser")
    if kscreen_doctor is None or runuser is None:
        raise BrightnessError("kscreen-doctor and runuser are required to reapply ICC profiles")
    username, home, runtime, wayland_display = active_wayland_session()
    return [
        runuser,
        "-u",
        username,
        "--",
        "env",
        f"HOME={home}",
        f"USER={username}",
        f"LOGNAME={username}",
        f"XDG_RUNTIME_DIR={runtime}",
        f"DBUS_SESSION_BUS_ADDRESS=unix:path={runtime / 'bus'}",
        f"WAYLAND_DISPLAY={wayland_display}",
        "XDG_SESSION_TYPE=wayland",
        "XDG_CURRENT_DESKTOP=KDE",
        "QT_QPA_PLATFORM=wayland",
        kscreen_doctor,
    ]


def _invoke_kscreen_doctor(
    command_prefix: list[str], arguments: list[str], purpose: str
) -> str:
    try:
        result = subprocess.run(
            command_prefix + arguments,
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BrightnessError(f"could not {purpose}: {exc}") from exc
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise BrightnessError(detail or f"kscreen-doctor failed to {purpose}")
    return result.stdout


def reapply_kscreen_icc_profile() -> None:
    command_prefix = _kscreen_command_prefix()
    outputs = parse_kscreen_json_outputs(
        _invoke_kscreen_doctor(
            command_prefix,
            ["--json"],
            f"query active ICC profile for {KSCREEN_OUTPUT}",
        )
    )
    profile_path = parse_kscreen_json_icc_profile_path(outputs, KSCREEN_OUTPUT)
    if profile_path is None:
        print(f"no ICC profile is assigned to {KSCREEN_OUTPUT}; nothing to reapply")
        return

    print(f"reapplying ICC profile after brightness change: {profile_path}")
    _invoke_kscreen_doctor(
        command_prefix,
        [
            f"output.{KSCREEN_OUTPUT}.iccprofile.{profile_path}",
            f"output.{KSCREEN_OUTPUT}.colorProfileSource.ICC",
        ],
        f"reapply ICC profile on {KSCREEN_OUTPUT}",
    )
    updated_outputs = parse_kscreen_json_outputs(
        _invoke_kscreen_doctor(
            command_prefix,
            ["--json"],
            f"verify ICC profile on {KSCREEN_OUTPUT}",
        )
    )
    actual_profile_path = parse_kscreen_json_icc_profile_path(
        updated_outputs, KSCREEN_OUTPUT
    )
    if actual_profile_path != profile_path:
        raise BrightnessError(
            f"requested ICC profile {profile_path} for {KSCREEN_OUTPUT}, "
            f"but KScreen reports {actual_profile_path or 'no ICC profile'}"
        )
    print(f"verified ICC profile after brightness change: {profile_path}")


def _save_level_file(path: Path, brightness: int) -> None:
    _save_text_file(path, f"{brightness}\n")


def _save_text_file(path: Path, text: str) -> None:
    state_dir = path.parent
    state_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    temporary_path = state_dir / f".{path.name}.{os.getpid()}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(temporary_path, flags, 0o600)
        try:
            data = text.encode("utf-8")
            if os.write(fd, data) != len(data):
                raise OSError(f"short write while saving {path.name}")
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary_path, path)
    finally:
        temporary_path.unlink(missing_ok=True)


def save_current_level(brightness: int) -> None:
    if not 1 <= brightness <= 100:
        raise BrightnessError("brightness state must be from 1 through 100")
    _save_level_file(CURRENT_LEVEL_PATH, brightness)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--plan-brightness", type=int, metavar="1..100",
                        help="print the exact AUX transaction plan without accessing hardware")
    action.add_argument("--set-brightness", type=int, metavar="1..100",
                        help="apply a positive panel brightness")
    action.add_argument("--step", choices=("up", "down"), metavar="up|down",
                        help=f"apply a {STEP_SIZE}% step from the last successful setting")
    parser.add_argument("--profile", type=Path, help="validated panel profile JSON")
    parser.add_argument("--gamma-export", type=Path, help="validated Windows registry LUT JSON")
    parser.add_argument("--windows-baseline", type=Path, help="read-only Windows baseline JSON")
    parser.add_argument("--inf", type=Path, help="Dell 1.0.0.7 PanelDriver.inf")
    parser.add_argument("--aux", default=DEFAULT_AUX, help=f"DRM DP AUX device (default: {DEFAULT_AUX})")
    parser.add_argument("--connector", default=DEFAULT_CONNECTOR,
                        help=f"internal eDP connector (default: {DEFAULT_CONNECTOR})")
    parser.add_argument("--confirm-brightness-write", action="store_true",
                        help="explicitly authorize the private TCON brightness transaction")
    parser.add_argument("--no-backlight-sync", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    try:
        if args.gamma_export is not None or args.windows_baseline is not None or args.inf is not None:
            if args.profile is not None:
                raise BrightnessError("--profile cannot be combined with Windows source inputs")
            if args.gamma_export is None or args.windows_baseline is None:
                raise BrightnessError("--gamma-export and --windows-baseline must be provided together")
            inf_path = args.inf or ROOT / "Custom13R3/1.0.0.7/PanelDriver.inf"
            calibration = load_calibration(args.gamma_export, args.windows_baseline, inf_path)
        else:
            calibration = load_profile(args.profile or default_profile_path())

        if args.plan_brightness is not None:
            brightness = args.plan_brightness
            plan = build_brightness_plan(brightness, calibration)
            output = {
                "brightness": brightness,
                "driver_sha256": calibration.driver_sha256,
                "gamma_table_sha256": calibration.gamma_sha256,
                "operation_count": len(plan),
                "operations": [operation.as_json() for operation in plan],
                "hardware_accessed": False,
            }
            print(json.dumps(output, indent=2))
            return 0

        if args.set_brightness is not None and not 1 <= args.set_brightness <= 100:
            raise BrightnessError("brightness must be an integer from 1 through 100")
        if not args.confirm_brightness_write:
            raise BrightnessError("refusing panel writes without --confirm-brightness-write")
        if os.geteuid() != 0:
            raise BrightnessError("root is required to access the root-only DRM DP AUX device")
        lock_fd = acquire_transaction_lock()
        icc_reapply_error: OSError | BrightnessError | None = None
        try:
            if args.step is not None:
                current = read_current_level()
                brightness = step_brightness(current, args.step)
                if brightness == current:
                    print(f"brightness is already at the {args.step} limit ({current}%)")
                    return 0
            else:
                brightness = args.set_brightness
            plan = build_brightness_plan(brightness, calibration)
            validate_aux_mapping(args.aux, args.connector)

            read_fd = os.open(args.aux, os.O_RDONLY | os.O_CLOEXEC)
            try:
                revision = probe_dpcd(read_fd)
                print(f"verified {args.aux} for {args.connector}; stable DPCD revision 0x{revision:02x}")
            finally:
                os.close(read_fd)

            fd = os.open(args.aux, os.O_RDWR | os.O_CLOEXEC)
            try:
                perform_handshake(fd)
                print(f"TCON handshake ready; applying brightness {brightness}")
                apply_plan(fd, plan)
                try:
                    reapply_kscreen_icc_profile()
                except (OSError, BrightnessError) as exc:
                    icc_reapply_error = exc
            except (OSError, BrightnessError):
                print("AUX transaction failed after starting; panel state may be partially updated. "
                      "Do not retry automatically; follow the recovery instructions.", file=sys.stderr)
                raise
            finally:
                os.close(fd)
            try:
                save_current_level(brightness)
            except OSError as exc:
                extra_error = (
                    f"; ICC profile reapplication also failed: {icc_reapply_error}"
                    if icc_reapply_error is not None else ""
                )
                raise BrightnessError(
                    f"brightness {brightness}% was applied, but saving brightness state failed; "
                    f"set a known level again before using --step: {exc}{extra_error}"
                ) from exc
            except BrightnessError as exc:
                extra_error = (
                    f"; ICC profile reapplication also failed: {icc_reapply_error}"
                    if icc_reapply_error is not None else ""
                )
                raise BrightnessError(
                    f"brightness {brightness}% was applied, but saving brightness state "
                    f"failed: {exc}{extra_error}"
                ) from exc
            if not args.no_backlight_sync:
                try:
                    sync_virtual_backlight(brightness)
                except (OSError, BrightnessError) as exc:
                    extra_error = (
                        f"; ICC profile reapplication also failed: {icc_reapply_error}"
                        if icc_reapply_error is not None else ""
                    )
                    raise BrightnessError(
                        f"brightness {brightness}% was applied and saved, but syncing "
                        f"the KDE backlight interface failed: {exc}{extra_error}"
                    ) from exc
            if icc_reapply_error is not None:
                raise BrightnessError(
                    f"brightness {brightness}% was applied and saved, but "
                    f"ICC profile reapplication failed: {icc_reapply_error}"
                ) from icc_reapply_error
        finally:
            os.close(lock_fd)
        return 0
    except (OSError, json.JSONDecodeError, BrightnessError, gamma_validator.CaptureError,
            inf_validator.ValidationError) as exc:
        print(f"brightness operation refused/failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
