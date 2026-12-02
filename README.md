# Alienware 13 R3 OLED brightness bridge — v1.0.0

Control brightness for 13 R3 OLED under Linux. Tested panel model: JJT6C_133KL05 (CW 49, 2015).
Though my panel always had some visible banding in some scenarios, I still don't see noticeable burn-in on the display, therefore my goal of prolonging the lifetime of the panel (and my eyes), 

Provides a virtual KDE backlight device and a guarded userspace bridge to apply validated OLED brightness transactions.
The DKMS module only registers the virtual backlight; the userspace setter owns all DisplayPort AUX access.

Washed-out appearance between 0-10%, though in Windows it is similar. Use at your own risk!

## Requirements

- Linux with DKMS, systemd, Python 3, and headers for the running kernel.
- KDE Plasma/PowerDevil for the standard desktop brightness slider.
- The internal panel exposed through the expected DRM DisplayPort AUX device.

Install DKMS and matching kernel headers with your distribution's package
manager, extract this directory, then run:

```sh
sudo bash packaging/install.sh
```

If PowerDevil does not select the new virtual backlight automatically, restart
it in the desktop session:

```sh
systemctl --user restart plasma-powerdevil.service
```

Set brightness with the Plasma slider or the installed command:

```sh
sudo panel-aux-brightness --set-brightness 42 --confirm-brightness-write
```

The setter requires root and explicit write confirmation. It checks the
connector/AUX mapping and TCON handshake, serializes panel transactions, and
does not automatically retry a partial AUX write. Keep an independent system
recovery path available while testing.

Check bridge activity with:

```sh
sudo systemctl status panel-aux-backlight-bridge.service
sudo journalctl -u panel-aux-backlight-bridge.service -f
```

Remove the installed package with:

```sh
sudo bash packaging/uninstall.sh
```

## Bundle contents

- `Custom13R3/1.0.0.7/alienware-13r3-oled-profile.json`: validated,
  machine-independent panel calibration.
- `tools/`: brightness setter, KDE bridge, and validators required by the
  setter's imports.
- `dkms/panel_aux_backlight/`: virtual backlight module source and DKMS
  metadata; it performs no AUX writes.
- `packaging/`: install/uninstall scripts, command wrappers, systemd unit,
  and module autoload configuration.

