#!/usr/bin/env python3
"""Mirror an iPhone in a window and control it with the mouse and keyboard.

Touch: tap, drag and swipe on the video follow your finger.
Shortcuts: F1 Home | F2 realign pointer | F3 absolute/relative pointer | Ctrl+scroll pointer trim | Ctrl+Q quit
"""
import bisect
import math
import os
import socket
import subprocess
import sys
import time
from collections import deque

import gi
import numpy as np

gi.require_version("Gst", "1.0")
from gi.repository import Gst
from PySide6.QtCore import QEvent, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication, QWidget

from hid_peripheral import SOCKET_PATH

AIRPLAY_NAME = "iPhone Remote"
HERE = os.path.dirname(os.path.abspath(__file__))
RUNTIME_DIR = os.path.dirname(SOCKET_PATH)
UXPLAY_LOG = os.path.join(RUNTIME_DIR, "iphone-remote-uxplay.log")
HID_LOG = os.path.join(RUNTIME_DIR, "iphone-remote-hid.log")
VIDEO_FD = 3
MIN_PRESS_SECONDS = 0.1
ABSOLUTE_MAX = 32767

# Measured iOS pointer response at a 1080-pixel-tall stream: per-axis diagonal step
# per report -> stream pixels moved per unit sent.
MEASURED_RESPONSE = (
    (1, 0.358), (2, 0.376), (3, 0.436), (5, 0.472),
    (8, 0.495), (13, 0.523), (21, 0.542), (40, 0.758),
)
CALIBRATION_HEIGHT = 1080
CURVE_COUNTS = [0.0] + [step * math.sqrt(2) for step, _ in MEASURED_RESPONSE]
CURVE_PIXELS = [0.0] + [
    step * math.sqrt(2) * gain for step, gain in MEASURED_RESPONSE
]
HOME_REPORTS = 45
HOME_REPORT_SECONDS = 0.013
ARRIVAL_PIXELS = 1.5
ARRIVAL_TIMEOUT_SECONDS = 1.5
EDGE_PIXELS = 1.0
EDGE_OVERSHOOT = 120
# Visual correction, in pixels of a 1080-pixel-tall stream
VERIFY_SETTLE_SECONDS = 0.4
VERIFY_MIN_TRAVEL = 30
VERIFY_SEARCH_RADIUS = 90
VERIFY_OLD_CURSOR_RADIUS = 20
VERIFY_DIFF_THRESHOLD = 28
VERIFY_MIN_PIXELS = 60
VERIFY_MAX_PIXELS = 1800
# Touch paths keep a waypoint each time the finger moves this far
TOUCH_WAYPOINT_PIXELS = 6

SPECIAL_KEYS = {
    Qt.Key_Return: "enter", Qt.Key_Enter: "enter", Qt.Key_Escape: "escape",
    Qt.Key_Backspace: "backspace", Qt.Key_Tab: "tab", Qt.Key_Delete: "delete",
    Qt.Key_Left: "left", Qt.Key_Right: "right", Qt.Key_Up: "up", Qt.Key_Down: "down",
}


def uxplay_command():
    # UxPlay always appends a raw-video scaler, so the compressed stream leaves
    # through fd 3 and a tiny placeholder source satisfies the rest of its pipeline.
    video_out = (
        f"gdppay ! fdsink fd={VIDEO_FD} sync=false "
        "videotestsrc is-live=true pattern=black ! "
        "video/x-raw,width=16,height=16,framerate=1/1"
    )
    return [
        "uxplay", "-n", AIRPLAY_NAME, "-nh", "-srgb", "no", "-vsync", "no", "-fps", "60",
        "-vp", "h264parse config-interval=-1", "-vd", video_out,
        "-vc", "identity", "-vs", "fakesink",
    ]


class VideoReceiver:
    def __init__(self, fd):
        self.pipeline = Gst.parse_launch(
            f"fdsrc fd={fd} ! gdpdepay ! h264parse ! avdec_h264 max-threads=1 ! videoconvert ! "
            "video/x-raw,format=BGRx ! appsink name=sink max-buffers=1 drop=true sync=false"
        )
        self.sink = self.pipeline.get_by_name("sink")
        self.pipeline.set_state(Gst.State.PLAYING)

    def latest_frame(self):
        image = None
        while sample := self.sink.emit("try-pull-sample", 0):
            image = sample
        if image is None:
            return None
        structure = image.get_caps().get_structure(0)
        width, height = structure.get_value("width"), structure.get_value("height")
        buffer = image.get_buffer()
        ok, mapped = buffer.map(Gst.MapFlags.READ)
        if not ok:
            return None
        try:
            return QImage(mapped.data, width, height, width * 4, QImage.Format_RGB32).copy()
        finally:
            buffer.unmap(mapped)

    def stop(self):
        self.pipeline.set_state(Gst.State.NULL)


class HidClient:
    def __init__(self):
        self.process = None
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        if not self._connect():
            with open(HID_LOG, "w") as log:
                self.process = subprocess.Popen(
                    [sys.executable, os.path.join(HERE, "hid_peripheral.py"), "serve"],
                    stdout=log, stderr=subprocess.STDOUT,
                )
            for _ in range(50):
                if self._connect():
                    break
                time.sleep(0.1)
            else:
                raise RuntimeError(f"Bluetooth service did not start, see {HID_LOG}")

    def _connect(self):
        try:
            self.socket.connect(SOCKET_PATH)
            return True
        except OSError:
            return False

    def send(self, command):
        try:
            self.socket.send(command.encode())
        except OSError as error:
            print(f"Bluetooth service unavailable: {error}", file=sys.stderr)

    def close(self):
        self.socket.close()
        if self.process:
            self.process.terminate()
            self.process.wait(timeout=5)


def interpolate(value, inputs, outputs):
    if value >= inputs[-1]:
        return outputs[-1]
    index = max(1, bisect.bisect_right(inputs, value))
    span = inputs[index] - inputs[index - 1]
    return outputs[index - 1] + (value - inputs[index - 1]) / span * (
        outputs[index] - outputs[index - 1]
    )


def grayscale(image):
    image = image.convertToFormat(QImage.Format_Grayscale8)
    data = np.frombuffer(image.constBits(), np.uint8)
    rows = data.reshape(image.height(), image.bytesPerLine())
    return rows[:, :image.width()].astype(np.int16)


def find_moved_cursor(before, after, estimate, old_position, scale, search_radius):
    """Locate the cursor's new position from what changed near where it should be."""
    if before.shape != after.shape:
        return None
    height, width = after.shape
    radius = int(search_radius * scale)
    left, right = max(0, int(estimate[0]) - radius), min(width, int(estimate[0]) + radius + 1)
    top, bottom = max(0, int(estimate[1]) - radius), min(height, int(estimate[1]) + radius + 1)
    if left >= right or top >= bottom:
        return None
    changed = np.abs(after[top:bottom, left:right] - before[top:bottom, left:right])
    ys, xs = np.nonzero(changed > VERIFY_DIFF_THRESHOLD)
    xs, ys = xs + left, ys + top
    keep = np.hypot(xs - old_position[0], ys - old_position[1]) > VERIFY_OLD_CURSOR_RADIUS * scale
    xs, ys = xs[keep], ys[keep]
    area = scale * scale
    if not VERIFY_MIN_PIXELS * area <= len(xs) <= VERIFY_MAX_PIXELS * area:
        return None
    return float(np.median(xs)), float(np.median(ys))


class PointerController:
    """Steers the relative iOS pointer toward an absolute position in the video."""

    def __init__(self, hid):
        self.hid = hid
        self.bounds = None
        self.scale = 1.0
        self.trim = 1.0
        self.x = self.y = self.target_x = self.target_y = 0.0
        self.homing_until = 0.0
        self.actions = deque()
        self.head_since = None
        self.button_down = False
        self.down_sent_at = 0.0
        self.edges_synced = set()
        self.latest_image = None
        self.rest_gray = None
        self.rest_position = (0.0, 0.0)
        self.last_motion_at = 0.0
        self.verified = True
        # Absolute reports place the iOS pointer directly; relative steering is the fallback.
        self.absolute = True
        self.sent_absolute = None

    def toggle_absolute(self):
        self.absolute = not self.absolute
        self.home()
        return self.absolute

    def observe(self, image):
        self.latest_image = image

    def note_motion(self):
        self.last_motion_at = time.monotonic()
        self.verified = False

    def verify(self, now):
        if self.absolute:
            self.verified = True
            return
        if self.verified or self.latest_image is None:
            return
        if now - self.last_motion_at < VERIFY_SETTLE_SECONDS:
            return
        current = grayscale(self.latest_image)
        travel = math.hypot(self.x - self.rest_position[0], self.y - self.rest_position[1])
        if self.rest_gray is not None and travel >= VERIFY_MIN_TRAVEL * self.scale:
            # Look near the prediction first, then across the whole screen.
            for search_radius in (VERIFY_SEARCH_RADIUS, CALIBRATION_HEIGHT * 2):
                found = find_moved_cursor(
                    self.rest_gray, current, (self.x, self.y), self.rest_position,
                    self.scale, search_radius,
                )
                if found:
                    self.x, self.y = found
                    break
        self.rest_gray = current
        self.rest_position = (self.x, self.y)
        self.verified = True

    def set_frame(self, width, height):
        if self.bounds == (width, height):
            return
        self.bounds = (width, height)
        self.scale = max(width, height) / CALIBRATION_HEIGHT
        self.target_x = min(self.target_x, width - 1)
        self.target_y = min(self.target_y, height - 1)
        self.home()

    def home(self):
        if self.bounds is None:
            return
        if self.absolute:
            self.sent_absolute = None  # resend the position on the next tick
            self.verified = True
            return
        for _ in range(HOME_REPORTS):
            self.hid.send("move -400 -400")
        self.x = self.y = 0.0
        self.edges_synced = {"left", "top"}
        self.homing_until = time.monotonic() + HOME_REPORTS * HOME_REPORT_SECONDS + 0.15
        self.rest_gray = None
        self.rest_position = (0.0, 0.0)
        self.last_motion_at = self.homing_until
        self.verified = False

    def set_target(self, x, y):
        if self.bounds is None:
            return
        self.target_x = max(0.0, min(self.bounds[0] - 1.0, x))
        self.target_y = max(0.0, min(self.bounds[1] - 1.0, y))

    def press(self):
        self.actions.append("down")

    def release(self):
        self.actions.append("up")

    def queue_path_point(self, x, y):
        """Queue a waypoint; the pointer reaches it before later actions run."""
        self.actions.append(("goto", x, y))

    def lift(self):
        """Release without waiting for visual correction, so swipes keep their speed."""
        self.actions.append("lift")

    def cancel_press(self):
        self.actions.clear()
        self.head_since = None
        if self.button_down:
            self.button_down = False
            self.hid.send("up")

    def pixels_for(self, counts):
        pixels = interpolate(counts, CURVE_COUNTS, CURVE_PIXELS)
        return pixels * self.scale / self.trim

    def step_absolute(self):
        width, height = self.bounds
        position = (
            round(self.target_x / max(1.0, width - 1.0) * ABSOLUTE_MAX),
            round(self.target_y / max(1.0, height - 1.0) * ABSOLUTE_MAX),
        )
        self.x, self.y = self.target_x, self.target_y
        if position != self.sent_absolute:
            self.hid.send(f"abs {position[0]} {position[1]}")
            self.sent_absolute = position

    def step(self):
        # iOS ignores absolute reports while a button is held, so drags use relative moves
        # from the exact press point; the next absolute report re-anchors after release.
        if self.absolute and not self.button_down:
            self.step_absolute()
            return
        error_x, error_y = self.target_x - self.x, self.target_y - self.y
        distance = math.hypot(error_x, error_y)
        if distance < self.pixels_for(1):
            return
        counts = interpolate(distance * self.trim / self.scale, CURVE_PIXELS, CURVE_COUNTS)
        send_x = round(error_x / distance * counts)
        send_y = round(error_y / distance * counts)
        if not send_x and not send_y:
            if abs(error_x) >= abs(error_y):
                send_x = 1 if error_x > 0 else -1
            else:
                send_y = 1 if error_y > 0 else -1
        sent = math.hypot(send_x, send_y)
        moved = self.pixels_for(sent)
        self.x += send_x / sent * moved
        self.y += send_y / sent * moved
        self.hid.send(f"move {send_x} {send_y}")
        self.note_motion()

    def sync_edges(self):
        """The phone stops the pointer at screen edges, which cancels accumulated drift."""
        if self.button_down or self.absolute:
            return
        width, height = self.bounds
        edges = (
            ("left", self.target_x <= EDGE_PIXELS, -EDGE_OVERSHOOT, 0, "x", 0.0),
            ("right", self.target_x >= width - 1 - EDGE_PIXELS, EDGE_OVERSHOOT, 0, "x", width - 1.0),
            ("top", self.target_y <= EDGE_PIXELS, 0, -EDGE_OVERSHOOT, "y", 0.0),
            ("bottom", self.target_y >= height - 1 - EDGE_PIXELS, 0, EDGE_OVERSHOOT, "y", height - 1.0),
        )
        for name, at_edge, dx, dy, axis, value in edges:
            if not at_edge:
                self.edges_synced.discard(name)
            elif name not in self.edges_synced:
                self.hid.send(f"move {dx} {dy}")
                setattr(self, axis, value)
                self.edges_synced.add(name)
                self.note_motion()

    def run_actions(self, now):
        while self.actions:
            if self.head_since is None:
                self.head_since = now
            command = self.actions[0]
            if isinstance(command, tuple):
                # Skip waypoints that one pointer report can reach, so swipes keep their speed.
                reach = self.pixels_for(CURVE_COUNTS[-1])
                while (
                    len(self.actions) > 1 and isinstance(self.actions[1], tuple)
                    and math.hypot(self.actions[1][1] - self.x, self.actions[1][2] - self.y) <= reach
                ):
                    self.actions.popleft()
                command = self.actions[0]
                self.set_target(command[1], command[2])
            arrived = math.hypot(self.target_x - self.x, self.target_y - self.y) <= max(
                ARRIVAL_PIXELS, self.pixels_for(1)
            )
            travel = math.hypot(self.x - self.rest_position[0], self.y - self.rest_position[1])
            trusted = self.verified or travel < VERIFY_MIN_TRAVEL * self.scale
            if command == "lift" or isinstance(command, tuple):
                trusted = True  # only presses wait for visual correction
            if (not arrived or not trusted) and now - self.head_since < ARRIVAL_TIMEOUT_SECONDS:
                return
            if command in ("up", "lift") and now - self.down_sent_at < MIN_PRESS_SECONDS:
                return
            self.actions.popleft()
            self.head_since = None
            if isinstance(command, tuple):
                continue
            if command == "lift":
                command = "up"
            self.hid.send(command)
            self.button_down = command == "down"
            if self.button_down:
                self.down_sent_at = now
                self.sent_absolute = None

    def tick(self):
        if self.bounds is None:
            return
        now = time.monotonic()
        if now < self.homing_until:
            return
        self.verify(now)
        self.step()
        self.sync_edges()
        self.run_actions(now)


class MirrorWindow(QWidget):
    def __init__(self, receiver, hid):
        super().__init__()
        self.receiver, self.hid = receiver, hid
        self.frame = None
        self.pointer = PointerController(hid)
        self.scroll_remainder = 0
        self.touch_id = None
        self.touch_last = None
        self.setAttribute(Qt.WA_AcceptTouchEvents)
        self.setWindowTitle("iPhone Remote")
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.CrossCursor)
        self.resize(420, 860)

        self.video_timer = QTimer(self, timeout=self.update_frame, interval=16)
        self.video_timer.start()
        self.move_timer = QTimer(self, timeout=self.pointer.tick, interval=16)
        self.move_timer.start()

    def video_rect(self):
        if self.frame is None:
            return QRectF(self.rect())
        size = self.frame.size().toSizeF().scaled(self.size().toSizeF(), Qt.KeepAspectRatio)
        left = (self.width() - size.width()) / 2
        top = (self.height() - size.height()) / 2
        return QRectF(left, top, size.width(), size.height())

    def update_frame(self):
        frame = self.receiver.latest_frame()
        if frame is None:
            return
        reshaped = self.frame is None or frame.size() != self.frame.size()
        self.frame = frame
        self.pointer.set_frame(frame.width(), frame.height())
        self.pointer.observe(frame)
        if reshaped:
            available = self.screen().availableGeometry()
            target = frame.size().scaled(
                int(available.width() * 0.9), int(available.height() * 0.9), Qt.KeepAspectRatio
            )
            self.resize(target)
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("black"))
        if self.frame is None:
            painter.setPen(QColor("white"))
            painter.drawText(
                self.rect().adjusted(24, 24, -24, -24),
                Qt.AlignCenter | Qt.TextWordWrap,
                f"On your iPhone, open Control Center, tap Screen Mirroring, "
                f"and choose “{AIRPLAY_NAME}”.",
            )
            return
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.drawImage(self.video_rect(), self.frame)

    def to_stream(self, position):
        area = self.video_rect()
        return (
            (position.x() - area.left()) / area.width() * self.frame.width(),
            (position.y() - area.top()) / area.height() * self.frame.height(),
        )

    def aim_pointer(self, position):
        if self.frame is None:
            return
        self.pointer.set_target(*self.to_stream(position))

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.TouchBegin, QEvent.TouchUpdate, QEvent.TouchEnd, QEvent.TouchCancel):
            self.touch_event(event)
            return True
        return super().event(event)

    def touch_event(self, event):
        """Replay one finger's path: press where it landed, follow it, release where it lifted."""
        kind = event.type()
        if kind == QEvent.TouchCancel:
            self.touch_id = None
            self.pointer.cancel_press()
            return
        if self.frame is None:
            return
        points = event.points()
        if kind == QEvent.TouchBegin and points:
            self.touch_id = points[0].id()
            self.touch_last = None
        if self.touch_id is None:
            return
        point = next((p for p in points if p.id() == self.touch_id), None)
        if point is None:
            return
        x, y = self.to_stream(point.position())
        if kind == QEvent.TouchBegin or self.touch_last is None:
            self.pointer.queue_path_point(x, y)
            self.pointer.press()
            self.touch_last = (x, y)
            return
        released = point.state() == point.State.Released or kind == QEvent.TouchEnd
        spacing = TOUCH_WAYPOINT_PIXELS * self.pointer.scale
        if released or math.hypot(x - self.touch_last[0], y - self.touch_last[1]) >= spacing:
            self.pointer.queue_path_point(x, y)
            self.touch_last = (x, y)
        if released:
            self.pointer.lift()
            self.touch_id = None
            self.touch_last = None

    def mouseMoveEvent(self, event):
        self.aim_pointer(event.position())

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.aim_pointer(event.position())
            self.pointer.press()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.aim_pointer(event.position())
            self.pointer.release()

    def wheelEvent(self, event):
        steps = event.angleDelta().y()
        if event.modifiers() & Qt.ControlModifier:
            if steps:
                trim = self.pointer.trim * (1.05 if steps > 0 else 0.95)
                self.pointer.trim = max(0.5, min(2.0, trim))
            return
        self.scroll_remainder += steps
        whole = int(self.scroll_remainder / 120)
        if whole:
            self.scroll_remainder -= whole * 120
            self.hid.send(f"scroll {whole}")

    def keyPressEvent(self, event):
        key = event.key()
        modifiers = event.modifiers()
        if key == Qt.Key_Q and modifiers & Qt.ControlModifier:
            self.close()
        elif key == Qt.Key_F1:
            self.hid.send("home")
        elif key == Qt.Key_F2:
            self.pointer.home()
        elif key == Qt.Key_F3:
            mode = "absolute" if self.pointer.toggle_absolute() else "relative"
            self.setWindowTitle(f"iPhone Remote ({mode} pointer)")
        elif key in SPECIAL_KEYS:
            self.hid.send(f"key {SPECIAL_KEYS[key]}")
        elif event.text() and event.text().isprintable() and not modifiers & Qt.ControlModifier:
            self.hid.send(f"type {event.text()}")

    def focusOutEvent(self, _event):
        self.pointer.cancel_press()


def start_uxplay():
    read_fd, write_fd = os.pipe()
    redirect = "" if write_fd == VIDEO_FD else f"{VIDEO_FD}>&{write_fd} {write_fd}>&-"
    with open(UXPLAY_LOG, "w") as log:
        process = subprocess.Popen(
            ["bash", "-c", f'exec "$@" {redirect}', "bash", *uxplay_command()],
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            pass_fds=(write_fd,),
        )
    os.close(write_fd)
    return process, read_fd


def main():
    Gst.init(None)
    app = QApplication(sys.argv)
    hid = HidClient()
    uxplay, read_fd = start_uxplay()
    receiver = VideoReceiver(read_fd)
    window = MirrorWindow(receiver, hid)
    window.show()
    try:
        return app.exec()
    finally:
        uxplay.terminate()
        try:
            uxplay.wait(timeout=5)
        except subprocess.TimeoutExpired:
            uxplay.kill()
        receiver.stop()
        hid.close()


if __name__ == "__main__":
    sys.exit(main())
