#!/usr/bin/env python3
"""Present this computer as a Bluetooth LE mouse + keyboard (HID over GATT).

Run the service:     ./hid_peripheral.py serve
Send it a command:   ./hid_peripheral.py send move 40 0
Commands: move DX DY | abs X Y (0-32767) | click [HOLD_MS] | down | up | scroll N | type TEXT | enter | key NAME | home
"""
import os
import signal
import socket
import sys
import time
from collections import deque

SOCKET_PATH = os.path.join(
    os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"), "iphone-remote.sock"
)
DEVICE_NAME = "Linux Remote"
REPORT_INTERVAL_MS = 12
DEFAULT_CLICK_MS = 100

BLUEZ = "org.bluez"
ADAPTER_PATH = "/org/bluez/hci0"
DBUS_OM = "org.freedesktop.DBus.ObjectManager"
DBUS_PROPS = "org.freedesktop.DBus.Properties"
GATT_SERVICE = "org.bluez.GattService1"
GATT_CHRC = "org.bluez.GattCharacteristic1"
GATT_DESC = "org.bluez.GattDescriptor1"
ADVERTISEMENT = "org.bluez.LEAdvertisement1"
AGENT = "org.bluez.Agent1"

KEYBOARD_ID, MOUSE_ID, CONSUMER_ID, ABSOLUTE_ID = 1, 2, 3, 4
ABSOLUTE_MAX = 32767
# iOS treats a held button as released if no report arrives for a while
HOLD_RESEND_SECONDS = 0.1
CONSUMER_HOME = 0x0223

REPORT_MAP = bytes.fromhex(
    # Keyboard: modifiers, reserved, six key slots
    "05 01 09 06 A1 01 85 01"
    "05 07 19 E0 29 E7 15 00 25 01 75 01 95 08 81 02"
    "95 01 75 08 81 01"
    "95 06 75 08 15 00 25 65 05 07 19 00 29 65 81 00"
    "C0"
    # Absolute pointer: 3 buttons, 16-bit X/Y over the whole screen. It comes before the
    # relative mouse, as in a layout known to work with iOS AssistiveTouch.
    # Adapted from iPhone Use via Mac_iPhone_touch (MIT), see THIRD_PARTY_NOTICES.md.
    "05 01 09 02 A1 01 85 04 09 01 A1 00"
    "05 09 19 01 29 03 15 00 25 01 95 03 75 01 81 02"
    "95 01 75 05 81 01"
    "05 01 09 30 09 31 16 00 00 26 FF 7F 75 10 95 02 81 02"
    "C0 C0"
    # Mouse: 3 buttons, 16-bit relative X/Y, 8-bit wheel
    "05 01 09 02 A1 01 85 02 09 01 A1 00"
    "05 09 19 01 29 03 15 00 25 01 95 03 75 01 81 02"
    "95 01 75 05 81 01"
    "05 01 09 30 09 31 16 01 80 26 FF 7F 75 10 95 02 81 06"
    "09 38 15 81 25 7F 75 08 95 01 81 06"
    "C0 C0"
    # Consumer control: one 16-bit usage
    "05 0C 09 01 A1 01 85 03"
    "15 00 26 FF 03 19 00 2A FF 03 75 10 95 01 81 00"
    "C0"
)

NAMED_KEYS = {
    "enter": 0x28, "escape": 0x29, "backspace": 0x2A, "tab": 0x2B, "delete": 0x4C,
    "right": 0x4F, "left": 0x50, "down": 0x51, "up": 0x52,
}
SHIFTED = '!@#$%^&*()'
PUNCTUATION = {
    " ": (0x2C, False), "-": (0x2D, False), "_": (0x2D, True), "=": (0x2E, False),
    "+": (0x2E, True), "[": (0x2F, False), "{": (0x2F, True), "]": (0x30, False),
    "}": (0x30, True), "\\": (0x31, False), "|": (0x31, True), ";": (0x33, False),
    ":": (0x33, True), "'": (0x34, False), '"': (0x34, True), "`": (0x35, False),
    "~": (0x35, True), ",": (0x36, False), "<": (0x36, True), ".": (0x37, False),
    ">": (0x37, True), "/": (0x38, False), "?": (0x38, True), "\n": (0x28, False),
    "\t": (0x2B, False),
}


def key_for_char(char):
    """Return (HID usage, needs shift) for a US-layout character, or None."""
    if "a" <= char <= "z":
        return 0x04 + ord(char) - ord("a"), False
    if "A" <= char <= "Z":
        return 0x04 + ord(char) - ord("A"), True
    if "1" <= char <= "9":
        return 0x1E + ord(char) - ord("1"), False
    if char == "0":
        return 0x27, False
    if char in SHIFTED:
        return 0x1E + SHIFTED.index(char), True
    return PUNCTUATION.get(char)


def mouse_report(buttons=0, dx=0, dy=0, wheel=0):
    clamp = lambda value, limit: max(-limit, min(limit, value))
    return (
        bytes([buttons])
        + clamp(dx, 32767).to_bytes(2, "little", signed=True)
        + clamp(dy, 32767).to_bytes(2, "little", signed=True)
        + clamp(wheel, 127).to_bytes(1, "little", signed=True)
    )


def absolute_report(buttons, x, y):
    clamp = lambda value: max(0, min(ABSOLUTE_MAX, value))
    return bytes([buttons]) + clamp(x).to_bytes(2, "little") + clamp(y).to_bytes(2, "little")


def serve():
    import dbus
    import dbus.exceptions
    import dbus.mainloop.glib
    import dbus.service
    from gi.repository import GLib

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()

    def byte_array(data):
        return dbus.Array([dbus.Byte(b) for b in data], signature="y")

    class Rejected(dbus.exceptions.DBusException):
        _dbus_error_name = "org.bluez.Error.Rejected"

    class NotSupported(dbus.exceptions.DBusException):
        _dbus_error_name = "org.bluez.Error.NotSupported"

    class Descriptor(dbus.service.Object):
        def __init__(self, chrc, index, uuid, value):
            self.path = f"{chrc.path}/desc{index}"
            self.chrc, self.uuid, self.value = chrc, uuid, value
            super().__init__(bus, self.path)

        def props(self):
            return {GATT_DESC: {
                "Characteristic": dbus.ObjectPath(self.chrc.path),
                "UUID": self.uuid,
                "Flags": dbus.Array(["read"], signature="s"),
            }}

        @dbus.service.method(GATT_DESC, in_signature="a{sv}", out_signature="ay")
        def ReadValue(self, options):
            return byte_array(self.value)

    class Characteristic(dbus.service.Object):
        def __init__(self, service, index, uuid, flags, value=b""):
            self.path = f"{service.path}/char{index}"
            self.service, self.uuid, self.flags, self.value = service, uuid, flags, value
            self.notifying = False
            self.descriptors = []
            super().__init__(bus, self.path)
            service.characteristics.append(self)

        def props(self):
            return {GATT_CHRC: {
                "Service": dbus.ObjectPath(self.service.path),
                "UUID": self.uuid,
                "Flags": dbus.Array(self.flags, signature="s"),
            }}

        @dbus.service.method(GATT_CHRC, in_signature="a{sv}", out_signature="ay")
        def ReadValue(self, options):
            offset = int(options.get("offset", 0))
            return byte_array(self.value[offset:])

        @dbus.service.method(GATT_CHRC, in_signature="aya{sv}")
        def WriteValue(self, value, options):
            self.value = bytes(value)

        @dbus.service.method(GATT_CHRC)
        def StartNotify(self):
            self.notifying = True
            print(f"Client subscribed to {self.path.rsplit('/', 1)[-1]}", flush=True)

        @dbus.service.method(GATT_CHRC)
        def StopNotify(self):
            self.notifying = False

        @dbus.service.signal(DBUS_PROPS, signature="sa{sv}as")
        def PropertiesChanged(self, interface, changed, invalidated):
            pass

        def notify(self, data):
            self.value = data
            if self.notifying:
                self.PropertiesChanged(GATT_CHRC, {"Value": byte_array(data)}, [])
            return self.notifying

    class Service(dbus.service.Object):
        def __init__(self, index, uuid):
            self.path = f"/com/linuxremote/service{index}"
            self.uuid = uuid
            self.characteristics = []
            super().__init__(bus, self.path)

        def props(self):
            return {GATT_SERVICE: {"UUID": self.uuid, "Primary": True}}

    class Application(dbus.service.Object):
        def __init__(self, services):
            self.path = "/com/linuxremote"
            self.services = services
            super().__init__(bus, self.path)

        @dbus.service.method(DBUS_OM, out_signature="a{oa{sa{sv}}}")
        def GetManagedObjects(self):
            objects = {}
            for service in self.services:
                objects[dbus.ObjectPath(service.path)] = service.props()
                for chrc in service.characteristics:
                    objects[dbus.ObjectPath(chrc.path)] = chrc.props()
                    for desc in chrc.descriptors:
                        objects[dbus.ObjectPath(desc.path)] = desc.props()
            return objects

    class Advertisement(dbus.service.Object):
        path = "/com/linuxremote/advertisement"

        def __init__(self):
            super().__init__(bus, self.path)

        @dbus.service.method(DBUS_PROPS, in_signature="s", out_signature="a{sv}")
        def GetAll(self, interface):
            return {
                "Type": "peripheral",
                "ServiceUUIDs": dbus.Array(["1812"], signature="s"),
                "Appearance": dbus.UInt16(0x03C0),
                "LocalName": DEVICE_NAME,
                "Discoverable": True,
            }

        @dbus.service.method(ADVERTISEMENT)
        def Release(self):
            pass

    class PairingAgent(dbus.service.Object):
        """Shows a passkey here that must be typed on the iPhone."""
        path = "/com/linuxremote/agent"

        @dbus.service.method(AGENT)
        def Release(self):
            pass

        @dbus.service.method(AGENT, in_signature="ouq")
        def DisplayPasskey(self, device, passkey, entered):
            if entered == 0:
                print(f"\n>>> Enter this code on the iPhone: {passkey:06d}\n", flush=True)

        @dbus.service.method(AGENT, in_signature="os")
        def DisplayPinCode(self, device, pincode):
            print(f"\n>>> Enter this code on the iPhone: {pincode}\n", flush=True)

        @dbus.service.method(AGENT, in_signature="os")
        def AuthorizeService(self, device, uuid):
            pass

        @dbus.service.method(AGENT, in_signature="ou")
        def RequestConfirmation(self, device, passkey):
            raise Rejected("Numeric comparison is not used")

        @dbus.service.method(AGENT, in_signature="o")
        def RequestAuthorization(self, device):
            raise Rejected("Passkey pairing is required")

        @dbus.service.method(AGENT, in_signature="o", out_signature="s")
        def RequestPinCode(self, device):
            raise NotSupported("Not supported")

        @dbus.service.method(AGENT, in_signature="o", out_signature="u")
        def RequestPasskey(self, device):
            raise NotSupported("Not supported")

        @dbus.service.method(AGENT)
        def Cancel(self):
            print("Pairing cancelled", flush=True)

    device_info = Service(0, "180a")
    Characteristic(device_info, 0, "2a29", ["read"], b"Linux Remote")
    Characteristic(device_info, 1, "2a50", ["read"], bytes.fromhex("02 6B1D 0102 0001"))

    battery = Service(1, "180f")
    Characteristic(battery, 0, "2a19", ["read", "notify"], bytes([100]))

    hid = Service(2, "1812")
    Characteristic(hid, 0, "2a4a", ["read"], bytes.fromhex("11 01 00 02"))
    Characteristic(hid, 1, "2a4b", ["encrypt-read"], REPORT_MAP)
    Characteristic(hid, 2, "2a4c", ["write-without-response"], b"\x00")
    Characteristic(hid, 3, "2a4e", ["read", "write-without-response"], b"\x01")

    reports = {}
    for offset, (report_id, size) in enumerate(
        ((KEYBOARD_ID, 8), (MOUSE_ID, 6), (CONSUMER_ID, 2), (ABSOLUTE_ID, 5))
    ):
        chrc = Characteristic(
            hid, 4 + offset, "2a4d", ["encrypt-read", "encrypt-notify"], bytes(size)
        )
        chrc.descriptors.append(Descriptor(chrc, 0, "2908", bytes([report_id, 1])))
        reports[report_id] = chrc

    queue = deque()
    mouse_buttons = [0]

    resume_at = [0.0]
    last_mouse_report_at = [0.0]

    def pump():
        now = time.monotonic()
        if queue and now >= resume_at[0]:
            report_id, data = queue.popleft()
            if report_id is None:  # A pause, in seconds
                resume_at[0] = now + data
            else:
                reports[report_id].notify(data)
                if report_id in (MOUSE_ID, ABSOLUTE_ID):
                    last_mouse_report_at[0] = now
        elif mouse_buttons[0] and now - last_mouse_report_at[0] >= HOLD_RESEND_SECONDS:
            reports[MOUSE_ID].notify(mouse_report(mouse_buttons[0]))
            last_mouse_report_at[0] = now
        return True

    def tap_key(usage, shift=False):
        modifiers = 0x02 if shift else 0
        queue.append((KEYBOARD_ID, bytes([modifiers, 0, usage, 0, 0, 0, 0, 0])))
        queue.append((KEYBOARD_ID, bytes(8)))

    def handle(line):
        parts = line.rstrip("\n").split(" ", 1)
        command, rest = parts[0], parts[1] if len(parts) > 1 else ""
        if command == "move":
            dx, dy = (int(v) for v in rest.split())
            queue.append((MOUSE_ID, mouse_report(mouse_buttons[0], dx, dy)))
        elif command == "abs":
            x, y = (int(v) for v in rest.split())
            queue.append((ABSOLUTE_ID, absolute_report(mouse_buttons[0], x, y)))
        elif command == "click":
            hold_ms = max(0, min(2000, int(rest))) if rest else DEFAULT_CLICK_MS
            queue.append((MOUSE_ID, mouse_report(1)))
            queue.append((None, hold_ms / 1000))
            queue.append((MOUSE_ID, mouse_report(0)))
        elif command in ("down", "up"):
            mouse_buttons[0] = 1 if command == "down" else 0
            queue.append((MOUSE_ID, mouse_report(mouse_buttons[0])))
        elif command == "scroll":
            queue.append((MOUSE_ID, mouse_report(mouse_buttons[0], wheel=int(rest))))
        elif command == "type":
            for char in rest:
                key = key_for_char(char)
                if key:
                    tap_key(*key)
        elif command == "enter":
            tap_key(0x28)
        elif command == "key":
            tap_key(NAMED_KEYS[rest])
        elif command == "home":
            queue.append((CONSUMER_ID, CONSUMER_HOME.to_bytes(2, "little")))
            queue.append((CONSUMER_ID, bytes(2)))
        else:
            print(f"Unknown command: {line!r}", flush=True)

    if os.path.exists(SOCKET_PATH):
        os.unlink(SOCKET_PATH)
    control = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    control.bind(SOCKET_PATH)
    os.chmod(SOCKET_PATH, 0o600)

    def on_control(_fd, _condition):
        try:
            handle(control.recv(4096).decode())
        except (KeyError, ValueError, UnicodeDecodeError) as error:
            print(f"Bad command: {error}", flush=True)
        return True

    GLib.io_add_watch(control.fileno(), GLib.IO_IN, on_control)
    GLib.timeout_add(REPORT_INTERVAL_MS, pump)

    loop = GLib.MainLoop()
    app = Application([device_info, battery, hid])
    advertisement = Advertisement()
    agent = PairingAgent(bus, PairingAgent.path)
    adapter = bus.get_object(BLUEZ, ADAPTER_PATH)
    gatt_manager = dbus.Interface(adapter, "org.bluez.GattManager1")
    adv_manager = dbus.Interface(adapter, "org.bluez.LEAdvertisingManager1")
    agent_manager = dbus.Interface(bus.get_object(BLUEZ, "/org/bluez"), "org.bluez.AgentManager1")

    def fail(step):
        def handler(error):
            print(f"Failed to {step}: {error}", file=sys.stderr, flush=True)
            loop.quit()
        return handler

    agent_manager.RegisterAgent(PairingAgent.path, "DisplayOnly")
    agent_manager.RequestDefaultAgent(PairingAgent.path)
    gatt_manager.RegisterApplication(
        app.path, {},
        reply_handler=lambda: print("HID service registered", flush=True),
        error_handler=fail("register HID service"),
    )
    adv_manager.RegisterAdvertisement(
        advertisement.path, {},
        reply_handler=lambda: print(f"Advertising as '{DEVICE_NAME}'", flush=True),
        error_handler=fail("start advertising"),
    )

    for sig in (signal.SIGINT, signal.SIGTERM):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, loop.quit)
    try:
        loop.run()
    finally:
        for cleanup in (
            lambda: adv_manager.UnregisterAdvertisement(advertisement.path),
            lambda: gatt_manager.UnregisterApplication(app.path),
            lambda: agent_manager.UnregisterAgent(PairingAgent.path),
        ):
            try:
                cleanup()
            except dbus.exceptions.DBusException:
                pass
        control.close()
        if os.path.exists(SOCKET_PATH):
            os.unlink(SOCKET_PATH)
        print("Stopped", flush=True)


def send(args):
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
        client.sendto(" ".join(args).encode(), SOCKET_PATH)


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "serve":
        serve()
    elif len(sys.argv) >= 3 and sys.argv[1] == "send":
        send(sys.argv[2:])
    else:
        print(__doc__)
        sys.exit(2)
