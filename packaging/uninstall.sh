#!/usr/bin/env bash

set -euo pipefail

destdir=${DESTDIR:-}
module_name=panel_aux_backlight
module_version=1.0.0

if [[ -z "$destdir" && "$EUID" -ne 0 ]]; then
    printf 'Run with sudo, or set DESTDIR for a staged uninstall.\n' >&2
    exit 1
fi

if [[ -z "$destdir" ]] && command -v systemctl >/dev/null 2>&1; then
    if systemctl is-active --quiet panel-aux-backlight-bridge.service; then
        systemctl stop panel-aux-backlight-bridge.service
    fi
    if systemctl is-enabled --quiet panel-aux-backlight-bridge.service; then
        systemctl disable panel-aux-backlight-bridge.service
    fi
    if systemctl is-active --quiet panel-aux-brightness-hotkeys.service; then
        systemctl stop panel-aux-brightness-hotkeys.service
    fi
    if systemctl is-enabled --quiet panel-aux-brightness-hotkeys.service; then
        systemctl disable panel-aux-brightness-hotkeys.service
    fi
fi

if [[ -z "$destdir" ]]; then
    running_kernel=$(uname -r)
    if [[ -d "/sys/module/$module_name" ]]; then
        if modinfo -k "$running_kernel" "$module_name" >/dev/null 2>&1; then
            modprobe -r "$module_name"
        elif command -v rmmod >/dev/null 2>&1; then
            printf 'Loaded %s has no module file for %s; removing the stale loaded module directly.\n' \
                "$module_name" "$running_kernel"
            rmmod "$module_name"
        else
            printf 'Loaded %s has no module file for %s and rmmod is unavailable.\n' \
                "$module_name" "$running_kernel" >&2
            exit 1
        fi
    fi
    if ! dkms_status=$(dkms status); then
        printf 'Could not query the DKMS registration tree.\n' >&2
        exit 1
    fi
    if grep -Fq -- "${module_name}/${module_version}" <<<"$dkms_status"; then
        dkms remove -m "$module_name" -v "$module_version" --all
    fi
fi

rm -f -- \
    "$destdir/usr/local/bin/panel-aux-brightness" \
    "$destdir/usr/local/bin/panel-aux-brightness-key" \
    "$destdir/usr/local/lib/panel-aux-brightness/panel_aux_brightness.py" \
    "$destdir/usr/local/lib/panel-aux-brightness/panel_aux_backlight_bridge.py" \
    "$destdir/usr/local/lib/panel-aux-brightness/panel_aux_hotkeys.py" \
    "$destdir/usr/local/lib/panel-aux-brightness/validate_alienware_inf.py" \
    "$destdir/usr/local/lib/panel-aux-brightness/validate_windows_interpolated_values.py" \
    "$destdir/usr/local/share/panel-aux-brightness/alienware-13r3-oled-profile.json" \
    "$destdir/etc/systemd/system/panel-aux-backlight-bridge.service" \
    "$destdir/etc/systemd/system/panel-aux-brightness-hotkeys.service" \
    "$destdir/etc/modules-load.d/panel_aux_backlight.conf" \
    "$destdir/var/lib/panel-aux-brightness/last-active-level" \
    "$destdir/var/lib/panel-aux-brightness/last-icc-profile" \
    "$destdir/usr/src/${module_name}-${module_version}/dkms.conf" \
    "$destdir/usr/src/${module_name}-${module_version}/Makefile" \
    "$destdir/usr/src/${module_name}-${module_version}/panel_aux_backlight.c" \
    "$destdir/var/lib/panel-aux-brightness/current-level"
rmdir --ignore-fail-on-non-empty \
    "$destdir/usr/local/lib/panel-aux-brightness" \
    "$destdir/usr/local/share/panel-aux-brightness" \
    "$destdir/usr/src/${module_name}-${module_version}" \
    "$destdir/var/lib/panel-aux-brightness" 2>/dev/null || true

if [[ -z "$destdir" ]] && command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload
fi

if [[ -z "$destdir" ]] \
    && [[ -n "${SUDO_USER:-}" ]] \
    && command -v runuser >/dev/null 2>&1; then
    user_runtime="/run/user/$(id -u "$SUDO_USER")"
    if [[ -S "$user_runtime/bus" ]]; then
        if ! runuser -u "$SUDO_USER" -- env \
            XDG_RUNTIME_DIR="$user_runtime" \
            DBUS_SESSION_BUS_ADDRESS="unix:path=$user_runtime/bus" \
            systemctl --user restart plasma-powerdevil.service; then
            printf 'PowerDevil could not be restarted automatically; run systemctl --user restart plasma-powerdevil.service in your session.\n' >&2
        fi
    else
        printf 'Restart PowerDevil in your desktop session to refresh the backlight list: systemctl --user restart plasma-powerdevil.service\n'
    fi
elif [[ -z "$destdir" ]]; then
    printf 'Restart PowerDevil in your desktop session to refresh the backlight list: systemctl --user restart plasma-powerdevil.service\n'
fi

printf 'Removed the virtual backlight and bridge; no panel writes or sudoers changes were performed.\n'
