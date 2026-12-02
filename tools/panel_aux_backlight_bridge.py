#!/usr/bin/env python3
"""Coalesce sysfs backlight changes and apply them to the panel over AUX."""

from __future__ import annotations

import logging
import os
import subprocess
import time
from pathlib import Path

import panel_aux_brightness as brightness

POLL_INTERVAL_SECONDS = 0.025
COALESCE_SECONDS = 0.08
STARTUP_RESTORE_GUARD_SECONDS = 3.0
SETTER = Path("/usr/local/bin/panel-aux-brightness")


def parse_backlight_level(value: str) -> int:
    _, logical_level = parse_virtual_backlight(value)
    return logical_level


def parse_virtual_backlight(value: str) -> tuple[int, int]:
    try:
        virtual_level = int(value.strip())
    except ValueError as exc:
        raise brightness.BrightnessError("virtual backlight brightness is not an integer") from exc
    if not 0 <= virtual_level <= 101:
        raise brightness.BrightnessError(
            "virtual backlight brightness must be from 0 through 101"
        )
    return virtual_level, max(0, virtual_level - 1)


def slider_level_to_panel_level(slider_level: int) -> int:
    return brightness.slider_level_to_panel_level(slider_level)


def panel_level_to_slider_level(panel_level: int) -> int:
    return brightness.panel_level_to_slider_level(panel_level)


def startup_reset_is_pending(
    slider_level: int,
    restore_level: int,
    restore_until: float | None,
    now: float,
) -> bool:
    return (
        restore_until is not None
        and now < restore_until
        and not brightness.slider_request_matches_panel_level(
            slider_level, restore_level
        )
    )


def poll_decision(
    requested: int,
    applied: int | None,
    pending: int | None,
    pending_since: float | None,
    now: float,
) -> tuple[bool, int | None, float | None]:
    if requested == applied:
        return False, None, None
    if pending_since is None:
        return False, requested, now
    if now - pending_since >= COALESCE_SECONDS:
        return True, None, None
    return False, requested, pending_since


def run_setter(level: int, logger: logging.Logger) -> bool:
    if not 1 <= level <= 100:
        logger.error("refusing non-positive brightness target %d%%", level)
        return False
    started = time.monotonic()
    command = [
        str(SETTER),
        "--set-brightness",
        str(level),
        "--confirm-brightness-write",
        "--no-backlight-sync",
    ]
    try:
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.error(
            "brightness update to %d%% failed after %.3fs: %s",
            level,
            time.monotonic() - started,
            exc,
        )
        return False

    duration = time.monotonic() - started
    if result.returncode:
        details = []
        if result.stderr.strip():
            details.append(f"stderr: {result.stderr.strip()}")
        if result.stdout.strip():
            stdout = result.stdout.strip().replace("\n", "; ")
            details.append(f"stdout: {stdout}")
        detail = "; ".join(details) or f"setter exited with status {result.returncode}"
        logger.error(
            "brightness update to %d%% failed with status %d after %.3fs: %s",
            level,
            result.returncode,
            duration,
            detail,
        )
        return False
    detail = result.stdout.strip().replace("\n", "; ")
    logger.info(
        "applied %d%% to OLED in %.3fs%s",
        level,
        duration,
        f": {detail}" if detail else "",
    )
    return True


def read_virtual_request() -> tuple[int, int]:
    try:
        value = brightness.VIRTUAL_BACKLIGHT_BRIGHTNESS.read_text(encoding="ascii")
    except OSError as exc:
        raise brightness.BrightnessError(
            f"cannot read {brightness.VIRTUAL_BACKLIGHT_BRIGHTNESS}: {exc}"
        ) from exc
    return parse_virtual_backlight(value)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logger = logging.getLogger("panel-aux-backlight-bridge")
    if os.geteuid() != 0:
        logger.error("the backlight bridge must run as root")
        return 1

    try:
        if not brightness.VIRTUAL_BACKLIGHT_BRIGHTNESS.exists():
            raise brightness.BrightnessError(
                "virtual backlight is missing; load the panel_aux_backlight DKMS module"
            )
        stored_level = (
            brightness.read_current_level()
            if brightness.CURRENT_LEVEL_PATH.exists()
            else None
        )
        if stored_level is not None:
            initial_level = stored_level
            brightness.sync_virtual_backlight(initial_level)
            virtual_level = panel_level_to_slider_level(initial_level) + 1
        else:
            virtual_level, slider_request = read_virtual_request()
            initial_level = slider_level_to_panel_level(slider_request)
    except (OSError, brightness.BrightnessError) as exc:
        logger.error("cannot initialize backlight bridge: %s", exc)
        return 1

    logger.info(
        "startup virtual backlight value %d maps to panel brightness %d%%",
        virtual_level,
        initial_level,
    )
    if run_setter(initial_level, logger):
        applied: int | None = initial_level
        failed_level: int | None = None
    else:
        applied = None
        failed_level: int | None = initial_level
    pending: int | None = None
    pending_since: float | None = None
    last_virtual_level = virtual_level
    startup_restore_target = initial_level if stored_level is not None else None
    startup_restore_until = (
        time.monotonic() + STARTUP_RESTORE_GUARD_SECONDS
        if startup_restore_target is not None else None
    )
    logger.info("backlight bridge ready at %d%%", initial_level)

    while True:
        try:
            virtual_level, slider_request = read_virtual_request()
            requested = slider_level_to_panel_level(slider_request)
            stored_level = (
                brightness.read_current_level()
                if brightness.CURRENT_LEVEL_PATH.exists()
                else None
            )
        except (OSError, brightness.BrightnessError) as exc:
            logger.error("cannot read brightness state: %s", exc)
            time.sleep(POLL_INTERVAL_SECONDS)
            continue

        if virtual_level != last_virtual_level:
            logger.info(
                "received virtual value %d, slider %d%% maps to panel target %d%%",
                virtual_level,
                slider_request,
                requested,
            )
            last_virtual_level = virtual_level

        now = time.monotonic()
        if (
            startup_restore_target is not None
            and startup_restore_until is not None
            and now >= startup_restore_until
        ):
            startup_restore_target = None
            startup_restore_until = None

        if (
            startup_reset_is_pending(
                slider_request, startup_restore_target, startup_restore_until, now
            )
        ):
            requested = startup_restore_target
            logger.info(
                "overriding startup slider reset; restoring saved brightness %d%%",
                requested,
            )
            brightness.sync_virtual_backlight(requested)
            slider_request = panel_level_to_slider_level(requested)
            virtual_level = slider_request + 1
            last_virtual_level = virtual_level

        if requested == failed_level:
            pending = None
            pending_since = None
        elif (
            stored_level is not None
            and brightness.slider_request_matches_panel_level(
                slider_request, stored_level
            )
        ):
            applied = requested
            failed_level = None
            pending = None
            pending_since = None
        else:
            should_apply, pending, pending_since = poll_decision(
                requested, applied, pending, pending_since, now
            )
            if should_apply:
                logger.info(
                    "applying panel target %d%% for slider %d%% (virtual value %d)",
                    requested,
                    slider_request,
                    virtual_level,
                )
                if run_setter(requested, logger):
                    applied = requested
                    failed_level = None
                else:
                    failed_level = requested
                pending = None
                pending_since = None

        time.sleep(POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    raise SystemExit(main())
