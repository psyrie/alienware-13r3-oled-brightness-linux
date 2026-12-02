#!/usr/bin/env bash

set -euo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
project_dir=$(cd -- "$script_dir/.." && pwd)
destdir=${DESTDIR:-}
module_name=panel_aux_backlight
module_version=1.0.0
module_source="$project_dir/dkms/$module_name"

if [[ -z "$destdir" && "$EUID" -ne 0 ]]; then
    printf 'Run with sudo, or set DESTDIR for a staged install.\n' >&2
    exit 1
fi

profile="$project_dir/Custom13R3/alienware-13r3-oled-profile.json"
for required in \
    "$profile" \
    "$project_dir/tools/panel_aux_brightness.py" \
    "$project_dir/tools/panel_aux_backlight_bridge.py" \
    "$project_dir/tools/validate_alienware_inf.py" \
    "$project_dir/tools/validate_windows_interpolated_values.py" \
    "$module_source/dkms.conf" \
    "$module_source/Makefile" \
    "$module_source/panel_aux_backlight.c" \
    "$script_dir/panel-aux-backlight-bridge.service" \
    "$script_dir/panel_aux_backlight.conf"; do
    if [[ ! -f "$required" ]]; then
        printf 'Required release file is missing: %s\n' "$required" >&2
        exit 1
    fi
done

if [[ -z "$destdir" ]]; then
    if ! command -v dkms >/dev/null 2>&1; then
        printf 'DKMS is required; install dkms and the headers for your running kernel.\n' >&2
        exit 1
    fi
    running_kernel=$(uname -r)
    kernel_build="/lib/modules/$running_kernel/build/Makefile"
    if [[ ! -e "$kernel_build" ]]; then
        printf 'Kernel headers are missing for %s (%s).\n' "$(uname -r)" "$kernel_build" >&2
        exit 1
    fi
fi

python3 "$project_dir/tools/panel_aux_brightness.py" \
    --profile "$profile" --plan-brightness 50 >/dev/null

lib_dir="$destdir/usr/local/lib/panel-aux-brightness"
share_dir="$destdir/usr/local/share/panel-aux-brightness"
bin_dir="$destdir/usr/local/bin"
unit_dir="$destdir/etc/systemd/system"
dkms_source_dir="$destdir/usr/src/${module_name}-${module_version}"
modules_load_dir="$destdir/etc/modules-load.d"
install -d -m 0755 "$lib_dir" "$share_dir" "$bin_dir" "$unit_dir" \
    "$dkms_source_dir" "$modules_load_dir"
install -m 0644 "$project_dir/tools/panel_aux_brightness.py" \
    "$project_dir/tools/panel_aux_backlight_bridge.py" \
    "$project_dir/tools/validate_alienware_inf.py" \
    "$project_dir/tools/validate_windows_interpolated_values.py" "$lib_dir/"
install -m 0644 "$profile" "$share_dir/alienware-13r3-oled-profile.json"
install -m 0755 "$script_dir/panel-aux-brightness" \
    "$script_dir/panel-aux-brightness-key" "$bin_dir/"
install -m 0644 "$script_dir/panel-aux-backlight-bridge.service" "$unit_dir/"
install -m 0644 "$script_dir/panel_aux_backlight.conf" "$modules_load_dir/"
install -m 0644 "$module_source/dkms.conf" "$module_source/Makefile" \
    "$module_source/panel_aux_backlight.c" "$dkms_source_dir/"

if [[ -n "$destdir" ]]; then
    printf 'Staged files only; DKMS and systemd were not modified.\n'
    exit 0
fi

if command -v systemctl >/dev/null 2>&1; then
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
rm -f -- /etc/systemd/system/panel-aux-brightness-hotkeys.service
rm -f -- /usr/local/lib/panel-aux-brightness/panel_aux_hotkeys.py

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
    printf 'Removing existing DKMS registration for %s/%s.\n' "$module_name" "$module_version"
    dkms remove -m "$module_name" -v "$module_version" --all
fi
dkms add -m "$module_name" -v "$module_version"

build_count=0
running_kernel_built=0
for kernel_dir in /lib/modules/*; do
    [[ -d "$kernel_dir" ]] || continue
    kernel_version=${kernel_dir##*/}
    [[ -e "$kernel_dir/build/Makefile" ]] || continue
    dkms install -m "$module_name" -v "$module_version" -k "$kernel_version"
    build_count=$((build_count + 1))
    if [[ "$kernel_version" == "$running_kernel" ]]; then
        running_kernel_built=1
    fi
done
if [[ "$build_count" -eq 0 ]]; then
    printf 'No installed kernel has build headers; DKMS module was not built.\n' >&2
    exit 1
fi
if [[ "$running_kernel_built" -ne 1 ]]; then
    printf 'DKMS did not install %s/%s for the running kernel %s.\n' \
        "$module_name" "$module_version" "$running_kernel" >&2
    exit 1
fi
if ! modinfo -k "$running_kernel" "$module_name" >/dev/null 2>&1; then
    printf 'DKMS reported success, but %s is not installed for kernel %s. Check `dkms status` and the matching kernel headers.\n' \
        "$module_name" "$running_kernel" >&2
    exit 1
fi

if ! modprobe "$module_name"; then
    printf 'Could not load %s for kernel %s; inspect `dkms status` and `modinfo -k %s %s`.\n' \
        "$module_name" "$running_kernel" "$running_kernel" "$module_name" >&2
    exit 1
fi
if [[ ! -e /sys/class/backlight/alienware13r3_oled_aux/brightness ]]; then
    printf 'DKMS module loaded but its virtual backlight sysfs device is missing.\n' >&2
    exit 1
fi
systemctl daemon-reload
systemctl enable --now panel-aux-backlight-bridge.service

if [[ -n "${SUDO_USER:-}" ]] && command -v runuser >/dev/null 2>&1; then
    user_runtime="/run/user/$(id -u "$SUDO_USER")"
    if [[ -S "$user_runtime/bus" ]]; then
        if ! runuser -u "$SUDO_USER" -- env \
            XDG_RUNTIME_DIR="$user_runtime" \
            DBUS_SESSION_BUS_ADDRESS="unix:path=$user_runtime/bus" \
            systemctl --user restart plasma-powerdevil.service; then
            printf 'PowerDevil could not be restarted automatically; run systemctl --user restart plasma-powerdevil.service\n' >&2
        fi
    else
        printf 'Restart PowerDevil in your desktop session to detect the new slider: systemctl --user restart plasma-powerdevil.service\n'
    fi
else
    printf 'Restart PowerDevil in your desktop session to detect the new slider: systemctl --user restart plasma-powerdevil.service\n'
fi

printf 'Installed DKMS module and enabled the KDE backlight bridge.\n'
