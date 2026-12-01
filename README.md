# iPhone on Linux

See and control an iPhone from a Linux desktop, similar to iPhone Mirroring on macOS.
Nothing is installed on the iPhone and no jailbreak is needed.

- **Video:** [UxPlay](https://github.com/FDH2/UxPlay) receives the iPhone's AirPlay screen mirroring, and `mirror.py` shows it in a window.
- **Input:** `hid_peripheral.py` makes the computer appear as a Bluetooth LE mouse and keyboard. The iPhone uses it through AssistiveTouch.

## Requirements

- Linux with BlueZ and a Bluetooth adapter that supports the LE peripheral role. The code uses the adapter `hci0`.
- An iPhone with AssistiveTouch.
- A network connection between the two (see [Network](#network)).

Developed on Nobara (Fedora 44) with KDE Plasma on Wayland, Python 3.14, PySide6 6.11, BlueZ 5.86, GStreamer 1.28 and UxPlay 1.73.7. Other distributions and versions are untested.

## Install

On Fedora or Nobara:

```sh
sudo dnf install uxplay bluez avahi python3-pyside6 python3-numpy \
    python3-gobject-base python3-dbus gstreamer1-plugins-base \
    gstreamer1-plugins-bad-free gstreamer1-plugin-libav
git clone https://github.com/jdlorentzen/iPhone_on_Linux.git
cd iPhone_on_Linux
```

| Package | Used for |
| --- | --- |
| `uxplay` | AirPlay receiver |
| `bluez` | Bluetooth LE peripheral |
| `avahi` | Lets the iPhone discover the AirPlay receiver |
| `python3-pyside6` | Window and input events |
| `python3-numpy` | Finding the pointer in the video (relative mode) |
| `python3-gobject-base` | GStreamer and GLib bindings |
| `python3-dbus` | Talking to BlueZ |
| `gstreamer1-plugins-*`, `gstreamer1-plugin-libav` | Video transport and H.264 decoding |

Make sure the services are running:

```sh
sudo systemctl enable --now bluetooth avahi-daemon
```

If you run a firewall, allow mDNS and UxPlay's ports. Fedora's default `FedoraWorkstation` zone needed no changes.

## First-time setup

1. On the iPhone, turn on **Settings > Accessibility > Touch > AssistiveTouch**.
2. Start the Bluetooth service in a terminal, so you can see the pairing code:

   ```sh
   ./hid_peripheral.py serve
   ```

3. On the iPhone, open **Settings > Accessibility > Touch > AssistiveTouch > Devices > Bluetooth Devices** and choose **Linux Remote**. If a code appears in the terminal, enter it on the iPhone. An iPhone already paired with the computer may connect without pairing again.
4. Leave the service running, or stop it with Ctrl+C. `mirror.py` reuses a running service and otherwise starts its own.

## Network

Video travels over the network, and Bluetooth carries only input. Either:

- put both devices on the same Wi-Fi network, or
- turn on **Personal Hotspot** and connect the iPhone with a USB cable that carries data (USB tethering).

Public Wi-Fi often blocks the discovery AirPlay needs; USB tethering gets around that.

## Run

```sh
./mirror.py
```

Then open Control Center on the iPhone, tap **Screen Mirroring**, and choose **iPhone Remote**.

## Controls

| Input | Action |
| --- | --- |
| Left click, or touchscreen tap | Tap |
| Click and drag, or touchscreen swipe | Drag or swipe |
| Scroll wheel | Scroll |
| Typing | Types on the iPhone (US layout) |
| Enter, Esc, Backspace, Tab, Delete, arrows | Sent to the iPhone |
| F1 | Home |
| F2 | Realign the pointer |
| F3 | Switch between absolute and relative pointer |
| Ctrl+scroll | Trim pointer speed for relative movement, including drags |
| Ctrl+Q | Quit |

Some laptops need Fn held for the F-keys. Only one finger is tracked on a touchscreen.

The pointer is absolute by default, so it goes directly to your cursor. iOS ignores absolute positions while a button is held, so drags use relative movement.

## Scripting

While the service is running, commands can be sent from a terminal:

```sh
./hid_peripheral.py send home
./hid_peripheral.py send type "hello"
```

| Command | Action |
| --- | --- |
| `move DX DY` | Move the pointer by a relative amount |
| `abs X Y` | Move to a screen position, 0-32767 on each axis |
| `click [HOLD_MS]` | Tap (held 100 ms by default) |
| `down` / `up` | Press or release the button |
| `scroll N` | Scroll |
| `type TEXT` | Type text |
| `enter` | Press Enter |
| `key NAME` | `enter`, `escape`, `backspace`, `tab`, `delete`, `left`, `right`, `up`, `down` |
| `home` | Go to the Home Screen |

## Troubleshooting

Logs are written to `$XDG_RUNTIME_DIR`:

- `iphone-remote-uxplay.log` for video
- `iphone-remote-hid.log` for Bluetooth, when `mirror.py` started the service

| Problem | Try |
| --- | --- |
| "iPhone Remote" is missing from Screen Mirroring | Check the network, `avahi-daemon` and the firewall, or use USB tethering |
| Video works but clicks do nothing | Check that AssistiveTouch is on and the iPhone is connected to Linux Remote in Bluetooth settings |
| Pairing code is not visible | Run `./hid_peripheral.py serve` in a terminal, or read the Bluetooth log |
| Taps land in the wrong place | Press F2, or try F3 |
| Swipes travel too far or too short | Adjust with Ctrl+scroll |
| USB tethering does not appear | Use a different cable; some only charge |

## Limitations

- Swipes are still being tuned.
- Typing supports the US layout only, with no right-click and no Ctrl, Alt or Command shortcuts.
- Video has some lag, and UxPlay's default request gives a fairly low resolution.

## Credits

Code and techniques:

- [iPhone Use](https://github.com/YueChen-C/iPhone-use) by YueChen (MIT): original source of the absolute pointer HID layout.
- [Mac_iPhone_touch](https://github.com/Heresyouyou/Mac_iPhone_touch) by Heresyouyou (MIT): where this project got that layout, and the findings that a held button must be resent and that iOS ignores absolute reports during a drag.
- [aico-link](https://github.com/AidenAI-IO/aico-link) by AidenAI-IO: research on iOS pointer input, consulted during development. No code from it is used.

Software this project runs or imports. None of it is included in this repository, and each has its own license:

| Project | License (as packaged by Fedora) |
| --- | --- |
| [UxPlay](https://github.com/FDH2/UxPlay) | GPL-3.0-or-later and LGPL-2.1-or-later |
| [BlueZ](https://www.bluez.org/) | GPL-2.0-or-later |
| [Avahi](https://avahi.org/) | LGPL-2.1-or-later and others |
| [GStreamer](https://gstreamer.freedesktop.org/) and its plugins | LGPL-2.1-or-later and others |
| [PySide6 / Qt](https://doc.qt.io/qtforpython/) | LGPL-3.0-only or GPL-3.0-only with Qt exception |
| [NumPy](https://numpy.org/) | BSD-3-Clause and others |
| [PyGObject](https://pygobject.gnome.org/) | LGPL-2.1-or-later |
| [dbus-python](https://dbus.freedesktop.org/doc/dbus-python/) | MIT |
| [Python](https://www.python.org/) | Python-2.0.1 |

Written with the help of [Claude Code](https://claude.com/claude-code).

iPhone, AirPlay and macOS are trademarks of Apple Inc. This project is not affiliated with Apple.

## License

[BSD Zero Clause (0BSD)](LICENSE): use, change and share it for any purpose, with no attribution required. The adapted HID layout stays under the MIT License; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
