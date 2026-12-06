#!/usr/bin/python3
"""GTK controls for the Gigabyte aorus-laptop WMI driver (v0.2.0)."""

import json
import subprocess
from bisect import bisect_left
import threading
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk

DRIVER = Path("/sys/devices/platform/aorus_laptop")
FAN_PWM_MAX = 225
FAN_PWM_COAST_MAX = 50

# Pass fixed code to the system Python. The UI never runs as root, and the
# privileged code accepts only defined operations and bounded numeric values.
# It receives requests over a private pipe and exits when the app closes it.
WRITER = r"""
import json
import sys
from signal import SIGHUP, SIGTERM, signal
from select import select
from time import monotonic
from pathlib import Path

driver = Path("/sys/devices/platform/aorus_laptop")
power_supplies = Path("/sys/class/power_supply")
pci_devices = Path("/sys/bus/pci/devices")

def number(text, minimum, maximum):
    value = int(text)
    if not minimum <= value <= maximum:
        raise ValueError(f"Value must be between {minimum} and {maximum}.")
    return value

def read(name):
    return (driver / name).read_text().strip()

def write(name, value):
    try:
        (driver / name).write_text(f"{value}\n")
    except OSError as error:
        raise ValueError(f"The driver could not set {name}: {error.strerror}.") from error
    if read(name) != str(value):
        raise ValueError(f"The driver did not read back the requested {name}.")

def set_if_changed(name, value):
    if read(name) != str(value):
        write(name, value)

def curve_point(index):
    write("fan_curve_index", index)
    return tuple(map(int, read("fan_curve_data").split()))


def prepare_custom_mode():
    # In v0.2.0 a direct Fixed/Auto -> Custom transition can update
    # the reported mode without clearing the firmware override.
    if number(read("fan_mode"), 0, 5) >= 3:
        write("fan_mode", 0)

def on_ac_power():
    for supply in power_supplies.glob("*"):
        try:
            if (supply / "type").read_text().strip() == "Mains":
                if (supply / "online").read_text().strip() == "1":
                    return True
        except OSError:
            continue
    return False


def temperature(path):
    value = int(path.read_text())
    if not 0 < value <= 125_000:
        raise ValueError(f"{path.name} has no valid temperature.")
    return value / 1000


def cooling_inputs():
    hwmon = next((driver / "hwmon").glob("hwmon*"), None)
    if hwmon is None:
        raise ValueError("The driver temperature sensors are unavailable.")
    cpu = temperature(hwmon / "temp1_input")
    rpm = int((hwmon / "fan1_input").read_text())
    if rpm < 0:
        raise ValueError("The CPU fan RPM sensor is unavailable.")
    gpu_path = hwmon / "temp2_input"
    try:
        gpu = temperature(gpu_path)
    except (OSError, ValueError):
        # The WMI GPU reading is normally zero when the dGPU is suspended.
        # Avoid waking it. Hand cooling back to firmware if its state is unknown.
        for device in pci_devices.glob("*"):
            if ((device / "vendor").read_text().strip() == "0x10de"
                    and (device / "class").read_text().strip().startswith("0x03")
                    and (device / "power/runtime_status").read_text().strip() != "suspended"):
                raise ValueError("The active NVIDIA GPU has no valid temperature reading.")
        gpu = None
    gpu_rpm = int((hwmon / "fan2_input").read_text()) if gpu is not None else None
    if gpu is not None and gpu > cpu:
        return gpu, "GPU", rpm, gpu_rpm
    return cpu, "CPU", rpm, gpu_rpm


def curve_duty(points, temp):
    if temp < points[0][0]:
        return points[0][1]
    for (low, bottom), (high, top) in zip(points, points[1:]):
        if temp < high and low < high:
            return round(bottom + (top - bottom) * (temp - low) / (high - low))
    return points[-1][1]


class SoftwareCooling:
    RPM_STALL_SECONDS = 8

    def __init__(self):
        self.points = None
        self.owns_fans = False
        self.speed = None
        self.target = self.temp = self.sensor = None
        self.heartbeat = 0
        self.stalled_since = {}
        self.message = ""

    def update_target(self, points, temp, sensor):
        self.target = curve_duty(points, temp)
        self.temp = temp
        self.sensor = sensor
        speed = FAN_PWM_MAX if temp >= 80 else self.target
        if speed == self.speed:
            return

        write("fan_custom_speed", speed)
        if self.speed is None:
            write("fan_mode", 5)
        self.speed = speed

    def start(self, requested):
        if self.owns_fans:
            raise ValueError("Stop the software curve before starting another.")
        if not on_ac_power():
            raise ValueError("Connect the charger before starting the software curve.")
        if not isinstance(requested, list) or not 2 <= len(requested) <= 15:
            raise ValueError("The software curve needs 2 to 15 points.")
        points = [(number(t, 0, 100), number(s, 0, FAN_PWM_MAX)) for t, s in requested]
        if any(t > u or s > v for (t, s), (u, v) in zip(points, points[1:])):
            raise ValueError("Temperature and fan speed must both rise or stay level.")
        temp, sensor, _, _ = cooling_inputs()
        self.owns_fans = True
        try:
            prepare_custom_mode()
            self.update_target(points, temp, sensor)
        except (OSError, ValueError) as error:
            self.stop(f"Could not start the software curve: {error}")
            return self.status()
        self.points = points
        self.message = ""
        return self.status()

    def stop(self, reason):
        self.points = None
        self.speed = None
        self.target = self.temp = self.sensor = None
        self.stalled_since.clear()
        if self.owns_fans:
            try:
                write("fan_mode", 0)
            except (OSError, ValueError) as error:
                self.message = f"{reason} Could not restore Normal mode: {error}"
                return
            self.owns_fans = False
        self.message = reason

    def tick(self):
        if not self.owns_fans:
            return
        if self.points is None:
            self.stop("Software curve stopped.")
            return
        now = monotonic()
        try:
            if now - self.heartbeat > 12:
                raise ValueError("The app stopped responding.")
            if not on_ac_power():
                raise ValueError("The charger was disconnected.")
            if read("fan_mode") != "5":
                self.owns_fans = False
                raise ValueError("Another control changed the fan mode.")
            temp, sensor, rpm, gpu_rpm = cooling_inputs()
            self.update_target(self.points, temp, sensor)
            self.check_fan_rpm(now, rpm, gpu_rpm)
        except (OSError, ValueError) as error:
            self.stop(f"Software curve stopped. {error}")

    def check_fan_rpm(self, now, cpu_rpm, gpu_rpm):
        # Below the fans' start threshold, 0 RPM is an expected result.
        if self.speed <= FAN_PWM_COAST_MAX:
            self.stalled_since.clear()
            return
        for fan, rpm in (("CPU", cpu_rpm), ("GPU", gpu_rpm)):
            if rpm is None or rpm > 0:
                self.stalled_since.pop(fan, None)
                continue
            since = self.stalled_since.setdefault(fan, now)
            if now - since >= self.RPM_STALL_SECONDS:
                raise ValueError(f"{fan} fan stayed at 0 RPM for {self.RPM_STALL_SECONDS} seconds at PWM {self.speed}.")

    def status(self):
        self.heartbeat = monotonic()
        return {
            "active": self.owns_fans,
            "speed": self.speed,
            "target": self.target,
            "temperature": self.temp,
            "sensor": self.sensor,
            "message": self.message,
        }


software = SoftwareCooling()

def execute(operation, *values):
    if operation == "soft-start":
        (points,) = values
        return software.start(points)
    if operation == "soft-stop":
        software.stop("Software curve stopped.")
        return software.status()
    if operation == "soft-status":
        return software.status()
    if software.owns_fans and operation in ("fan", "curve-set", "curve-load"):
        raise ValueError("Stop the software curve before changing firmware fan settings.")
    if operation == "curve-load":
        execute("fan", *values)
        return execute("curve-read")
    if operation == "battery":
        mode_text, cap_text = values
        mode = number(mode_text, 0, 1)
        cap = number(cap_text, 60, 100)
        if mode:
            set_if_changed("charge_limit", cap)
        set_if_changed("charge_mode", mode)
    elif operation == "fan":
        mode_text, speed_text = values
        mode = number(mode_text, 0, 5)
        speed = number(speed_text, 0, FAN_PWM_MAX)
        if mode == 3:
            prepare_custom_mode()
        if mode in (4, 5):
            set_if_changed("fan_custom_speed", speed)
        set_if_changed("fan_mode", mode)
    elif operation == "gpu":
        (mode_text,) = values
        set_if_changed("gpu_boost", number(mode_text, 0, 3))
    elif operation in ("curve-read", "curve-set"):
        original = number(read("fan_curve_index"), 0, 14)
        try:
            current = [curve_point(index) for index in range(15)]
            if operation == "curve-read":
                return current
            else:
                baseline, requested = map(json.loads, values)
                if [list(point) for point in current] != baseline:
                    raise ValueError("The curve changed since it was loaded. Reload it before saving.")
                if len(requested) != 15:
                    raise ValueError("The driver requires exactly 15 curve slots.")
                requested = [(number(t, 0, 100), number(s, 0, FAN_PWM_MAX)) for t, s in requested]
                if any(t > u or s > v for (t, s), (u, v) in zip(requested, requested[1:])):
                    raise ValueError("Temperature and fan speed must both rise or stay level.")

                def set_point(index, point):
                    temp, speed = point
                    write("fan_curve_index", index)
                    (driver / "fan_curve_data").write_text(f"{temp + 256 * speed}\n")
                    if curve_point(index) != point:
                        raise ValueError(f"The driver did not read back curve slot {index + 1}.")

                # Stop using the old curve or fixed override while the slots
                # are being updated, then enable the complete new curve.
                prepare_custom_mode()
                attempted = []
                try:
                    # The driver's table is cached. An explicit Apply must
                    # send every slot again after a power-source change, even
                    # if the driver's readback still matches the editor.
                    for index, point in enumerate(requested):
                        attempted.append(index)
                        set_point(index, point)
                    write("fan_mode", 3)
                except (OSError, ValueError) as error:
                    try:
                        for index in reversed(attempted):
                            temp, speed = current[index]
                            set_point(index, (temp, min(speed, FAN_PWM_MAX)))
                    except (OSError, ValueError) as restore_error:
                        raise ValueError(f"{error} Restoring the previous curve failed: {restore_error}") from error
                    capped = any(current[index][1] > FAN_PWM_MAX for index in attempted)
                    restored = "The previous points were restored within the PWM limit." if capped else "The previous curve was restored."
                    raise ValueError(f"{error} {restored} Check the current fan mode.") from error
                return requested
        finally:
            write("fan_curve_index", original)
    else:
        raise ValueError("Unknown driver operation.")


def run():
    next_poll = monotonic()
    try:
        while True:
            if software.owns_fans and monotonic() >= next_poll:
                software.tick()
                next_poll = monotonic() + 2
            timeout = max(0, next_poll - monotonic()) if software.owns_fans else None
            if not select([sys.stdin], [], [], timeout)[0]:
                continue
            line = sys.stdin.readline(8192)
            if not line.endswith("\n"):
                break
            try:
                request = json.loads(line)
                if not isinstance(request, list) or not request:
                    raise ValueError("Invalid driver request.")
                response = {"data": execute(*request)}
            except (OSError, ValueError, IndexError, TypeError) as error:
                response = {"error": str(error)}
            print(json.dumps(response), flush=True)
    finally:
        if software.owns_fans:
            software.stop("The app closed.")
            if software.owns_fans:
                print(software.message, file=sys.stderr)


def exit_helper(*_):
    raise SystemExit(0)


signal(SIGTERM, exit_helper)
signal(SIGHUP, exit_helper)
run()
"""
WRITER = f"FAN_PWM_MAX = {FAN_PWM_MAX}\nFAN_PWM_COAST_MAX = {FAN_PWM_COAST_MAX}\n" + WRITER


class DriverSession:
    def __init__(self):
        self.process = None

    def is_open(self):
        return self.process is not None and self.process.poll() is None

    def request(self, operation, *values):
        if not self.is_open():
            self.close()
            if operation in ("soft-status", "soft-stop"):
                return {"error": "Software curve connection closed."}
            self.process = subprocess.Popen(
                ["/usr/bin/pkexec", "--disable-internal-agent",
                 "/usr/bin/python3", "-I", "-c", WRITER],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True,
            )
        process = self.process
        try:
            process.stdin.write(json.dumps([operation, *values]) + "\n")
            process.stdin.flush()
            line = process.stdout.readline()
        except BrokenPipeError:
            line = ""
        if line:
            return json.loads(line)

        code = process.wait()
        error = process.stderr.read().strip()
        self.close()
        if code == 126:
            return {"error": "Authorization was canceled."}
        return {"error": error or "The administrator connection closed. Try applying again."}

    def close(self):
        if self.process is None:
            return
        process, self.process = self.process, None
        # EOF shuts down the helper even if the GUI exits unexpectedly.
        try:
            process.stdin.close()
        except BrokenPipeError:
            pass
        process.wait()
        process.stdout.close()
        process.stderr.close()


def read_int(name):
    try:
        return int((DRIVER / name).read_text())
    except (OSError, ValueError):
        return None


def cpu_temperature_text():
    # The aorus-laptop hwmon driver reports CPU temperature on channel 1
    # in millidegrees Celsius. The hwmon directory number can change on boot.
    for sensor in (DRIVER / "hwmon").glob("hwmon*/temp1_input"):
        value = read_int(sensor)
        if value is not None and 0 < value <= 125_000:
            return f"CPU temperature: {value / 1000:.0f} °C"
    return "CPU temperature unavailable"


def fan_rpm_text():
    for hwmon in (DRIVER / "hwmon").glob("hwmon*"):
        cpu = read_int(hwmon / "fan1_input")
        gpu = read_int(hwmon / "fan2_input")
        if cpu is not None or gpu is not None:
            readings = [f"{name} fan: {rpm} RPM"
                        for name, rpm in (("CPU", cpu), ("GPU", gpu)) if rpm is not None]
            return "  ·  ".join(readings)
    return "Fan RPM unavailable"


def combo(labels):
    widget = Gtk.ComboBoxText()
    for label in labels:
        widget.append_text(label)
    return widget


def spin(low, high):
    widget = Gtk.SpinButton.new_with_range(low, high, 1)
    widget.set_numeric(True)
    return widget


def button(label, callback, suggested=False):
    widget = Gtk.Button.new_with_label(label)
    widget.connect("clicked", callback)
    if suggested:
        widget.get_style_context().add_class("suggested-action")
    return widget


def label(text):
    widget = Gtk.Label(label=text, xalign=0)
    widget.set_line_wrap(True)
    return widget


def interpolate(left, right, temperature):
    low, speed_low = left
    high, speed_high = right
    return round(speed_low + (speed_high - speed_low) * (temperature - low) / (high - low))


def expand_curve(points):
    """Fill unused slots with points along the edited curve."""
    expanded = list(points)
    while len(expanded) < 15:
        index = max(
            range(len(expanded) - 1),
            key=lambda n: expanded[n + 1][0] - expanded[n][0],
        )
        left, right = expanded[index:index + 2]
        if right[0] - left[0] > 1:
            temperature = (left[0] + right[0]) // 2
            # Interpolate against the anchors to avoid accumulating rounding.
            anchor = bisect_left([point[0] for point in points], temperature)
            speed = interpolate(points[anchor - 1], points[anchor], temperature)
            expanded.insert(index + 1, (temperature, speed))
        elif expanded[0][0] > 0:
            temperature, speed = expanded[0]
            expanded.insert(0, (temperature - 1, speed))
        else:
            temperature, speed = expanded[-1]
            expanded.append((temperature + 1, speed))
    return expanded


def display_points(slots):
    # Hide exact duplicate slots. Preserve different speeds at the same
    # temperature so the user can see and fix an existing vertical step.
    if not slots:
        return []
    points = []
    for point in slots:
        if not points or point != points[-1]:
            points.append(point)
    # Hide slots that already lie on a straight segment, including the
    # interpolated slots filled in by expand_curve after adding/deleting.
    shortest = [[points[0]]]
    for end in range(1, len(points)):
        best = shortest[-1] + [points[end]]
        for start in range(end - 1):
            left, right = points[start], points[end]
            if left[0] >= right[0] or left[1] > right[1]:
                continue
            middle = points[start + 1:end]
            if all(left[0] < t < right[0] and interpolate(left, right, t) == speed
                   for t, speed in middle):
                candidate = shortest[start] + [right]
                if len(candidate) < len(best):
                    best = candidate
        shortest.append(best)
    return shortest[-1]


class CurvePlot(Gtk.DrawingArea):
    def __init__(self, changed):
        super().__init__(can_focus=True)
        self.changed = changed
        self.points = []
        self.selected = None
        self.dragging = False
        self.set_size_request(420, 270)
        self.get_accessible().set_name("Fan speed versus temperature")
        self.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.KEY_PRESS_MASK
        )
        self.connect("draw", self.draw_plot)
        self.connect("button-press-event", self.press)
        self.connect("button-release-event", self.release)
        self.connect("motion-notify-event", self.motion)
        self.connect("key-press-event", self.key_press)

    def geometry(self):
        return 58, 18, max(1, self.get_allocated_width() - 79), max(1, self.get_allocated_height() - 69)

    def position(self, temperature, speed):
        left, top, width, height = self.geometry()
        return left + temperature * width / 100, top + (FAN_PWM_MAX - speed) * height / FAN_PWM_MAX

    def value_at(self, x, y):
        left, top, width, height = self.geometry()
        return (
            min(100, max(0, round((x - left) * 100 / width))),
            min(FAN_PWM_MAX, max(0, round(FAN_PWM_MAX * (1 - (y - top) / height)))),
        )

    def draw_plot(self, _, cr):
        left, top, width, height = self.geometry()
        context = self.get_style_context()
        fg = context.get_color(context.get_state())
        found, accent = context.lookup_color("theme_selected_bg_color")
        if not found:
            accent = Gdk.RGBA()
            accent.parse("#408cd9")

        def text(value, x, y, alignment=0):
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.88)
            cr.move_to(x - alignment * cr.text_extents(value)[4], y)
            cr.show_text(value)

        cr.set_font_size(11)
        cr.set_line_width(1)
        for temp in range(0, 101, 20):
            x, bottom = self.position(temp, 0)
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.20)
            cr.move_to(x, top)
            cr.line_to(x, bottom)
            cr.stroke()
            text(str(temp), x, bottom + 16, 0.5)
        for pwm in (0, 50, 100, 150, 200, FAN_PWM_MAX):
            _, y = self.position(0, pwm)
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.20)
            cr.move_to(left, y)
            cr.line_to(left + width, y)
            cr.stroke()
            text(str(pwm), left - 8, y + 4, 1)
        text("Temperature (°C)", left + width / 2, top + height + 37, 0.5)
        cr.save()
        cr.translate(13, top + height / 2)
        cr.rotate(-1.5708)
        text("Fan PWM", 0, 0, 0.5)
        cr.restore()

        if self.points:
            positions = [self.position(*point) for point in self.points]
            cr.set_source_rgba(accent.red, accent.green, accent.blue, 1)
            cr.set_line_width(2)
            cr.move_to(*positions[0])
            for point in positions[1:]:
                cr.line_to(*point)
            cr.stroke()
            for index, (x, y) in enumerate(positions):
                cr.set_source_rgba(accent.red, accent.green, accent.blue, 1)
                cr.arc(x, y, 7 if index == self.selected else 4.5, 0, 6.2832)
                cr.fill()
                if index == self.selected:
                    cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.9)
                    cr.arc(x, y, 8, 0, 6.2832)
                    cr.stroke()
        return False

    def notify(self):
        self.queue_draw()
        self.changed()

    def press(self, _, event):
        if event.button != 1 or not self.points:
            return False
        self.grab_focus()
        x, y = event.x, event.y
        hits = [
            ((px - x) ** 2 + (py - y) ** 2, index)
            for index, (px, py) in enumerate(self.position(*point) for point in self.points)
            if (px - x) ** 2 + (py - y) ** 2 <= 100
        ]
        if hits:
            self.selected = min(hits)[1]
            self.dragging = True
        elif event.type == Gdk.EventType.DOUBLE_BUTTON_PRESS:
            left, top, width, height = self.geometry()
            if left <= x <= left + width and top <= y <= top + height:
                self.insert(*self.value_at(x, y))
        else:
            self.selected = None
        self.notify()
        return True

    def motion(self, _, event):
        if self.dragging and self.selected is not None:
            self.move(*self.value_at(event.x, event.y))
        return False

    def release(self, _, event):
        if event.button == 1:
            self.dragging = False
        return False

    def key_press(self, _, event):
        if not self.points:
            return False
        if event.keyval in (Gdk.KEY_Tab, Gdk.KEY_ISO_Left_Tab):
            return False
        if event.keyval in (Gdk.KEY_bracketleft, Gdk.KEY_bracketright):
            delta = -1 if event.keyval == Gdk.KEY_bracketleft else 1
            self.selected = (self.selected + delta) % len(self.points) if self.selected is not None else 0
            self.notify()
            return True
        if self.selected is None:
            return False
        if event.keyval == Gdk.KEY_Delete:
            self.remove()
            return True
        delta = {
            Gdk.KEY_Left: (-1, 0), Gdk.KEY_Right: (1, 0),
            Gdk.KEY_Up: (0, 3), Gdk.KEY_Down: (0, -3),
        }.get(event.keyval)
        if delta:
            temperature, speed = self.points[self.selected]
            self.move(temperature + delta[0], speed + delta[1])
            return True
        return False

    def move(self, temperature, speed):
        index = self.selected
        low = self.points[index - 1] if index > 0 else (0, 0)
        high = self.points[index + 1] if index + 1 < len(self.points) else (100, FAN_PWM_MAX)
        if low[0] <= high[0] and low[1] <= high[1]:
            self.points[index] = (
                max(low[0], min(high[0], temperature)),
                max(low[1], min(high[1], speed)),
            )
            self.notify()

    def insert(self, temperature, speed):
        if len(self.points) >= 15:
            return
        index = bisect_left([point[0] for point in self.points], temperature)
        low = self.points[index - 1] if index else (0, 0)
        high = self.points[index] if index < len(self.points) else (100, FAN_PWM_MAX)
        if low[0] <= temperature <= high[0] and low[1] <= high[1]:
            point = (temperature, max(low[1], min(high[1], speed)))
            if point not in self.points:
                self.points.insert(index, point)
                self.selected = index
                self.notify()

    def remove(self):
        if self.selected is not None and len(self.points) > 2:
            del self.points[self.selected]
            self.selected = None
            self.notify()


class CurveDialog(Gtk.Window):
    def __init__(self, parent):
        super().__init__(title="Custom fan curve", transient_for=parent, modal=True)
        self.parent_window = parent
        self.baseline = None
        self.initial_points = []
        self.busy = False
        self.set_default_size(720, 490)
        self.connect("delete-event", self.close_request)
        self.connect("destroy", lambda *_: parent.close_curve())
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin=18)
        self.add(outer)
        help_text = label("Drag a point to move it. Double-click empty space to add a point. Use Remove point to delete the selected point.")
        outer.pack_start(help_text, False, False, 0)
        self.plot = CurvePlot(self.update_controls)
        outer.pack_start(self.plot, True, True, 0)
        readings = Gtk.Box(spacing=12)
        outer.pack_start(readings, False, False, 0)
        self.selection = label("")
        readings.pack_start(self.selection, True, True, 0)
        self.temperature = label(parent.temperature.get_text())
        readings.pack_end(self.temperature, False, False, 0)
        self.fan_rpm = label(parent.fan_rpm.get_text())
        outer.pack_start(self.fan_rpm, False, False, 0)
        self.software_status = label(parent.software_status.get_text())
        outer.pack_start(self.software_status, False, False, 0)
        self.status = label("")
        outer.pack_start(self.status, False, False, 0)
        actions = Gtk.Box(spacing=8)
        outer.pack_start(actions, False, False, 0)
        self.reload_button = button("Reload", lambda *_: self.reload())
        self.remove_button = button("Remove point", lambda *_: self.plot.remove())
        self.apply_button = button("Apply curve", self.apply, suggested=True)
        self.software_button = button("Start software curve (AC)", self.toggle_software)
        self.software_button.set_tooltip_text(
            f"On AC: stopped fans are allowed through PWM {FAN_PWM_COAST_MAX}. PWM {FAN_PWM_MAX} at 80 °C."
        )
        actions.pack_start(self.reload_button, False, False, 0)
        actions.pack_start(self.remove_button, False, False, 0)
        actions.pack_end(self.apply_button, False, False, 0)
        actions.pack_end(self.software_button, False, False, 0)
        self.update_controls()

    def close_request(self, *_):
        if self.busy:
            return True
        return self.has_changes() and not self.discard_changes()

    def has_changes(self):
        return self.plot.points != self.initial_points

    def discard_changes(self):
        prompt = Gtk.MessageDialog(
            transient_for=self, modal=True, message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.NONE, text="Discard your unapplied curve changes?",
        )
        prompt.add_button("Keep editing", Gtk.ResponseType.CANCEL)
        prompt.add_button("Discard changes", Gtk.ResponseType.OK)
        prompt.set_default_response(Gtk.ResponseType.CANCEL)
        response = prompt.run()
        prompt.destroy()
        return response == Gtk.ResponseType.OK

    def reload(self):
        if self.has_changes() and not self.discard_changes():
            return
        if self.parent_window.session.is_open():
            self.parent_window.run_driver("curve-read")
            return
        self.parent_window.run_driver("curve-load", *self.parent_window.fan_settings())

    def prepare(self):
        if self.parent_window.session.is_open():
            self.reload()
        else:
            self.status.set_text(
                "Apply the main window’s fan settings to authorize this session and load the curve."
            )

    def apply(self, *_):
        requested = (
            expand_curve(self.plot.points) if self.has_changes()
            else [(temp, min(speed, FAN_PWM_MAX)) for temp, speed in self.baseline]
        )
        self.parent_window.run_driver(
            "curve-set", json.dumps(self.baseline), json.dumps(requested)
        )

    def toggle_software(self, *_):
        if self.parent_window.software_active:
            self.parent_window.run_driver("soft-stop")
        else:
            self.parent_window.run_driver("soft-start", self.plot.points)

    def set_busy(self, busy, message=None):
        self.busy = busy
        if message:
            self.status.set_text(message)
        self.update_controls()

    def finish(self, operation, message, data):
        if data is not None:
            slots = [tuple(point) for point in data]
            if any(not (0 <= temp <= 100 and 0 <= speed <= 255) for temp, speed in slots):
                message = "The driver returned curve values outside the supported range."
            else:
                self.baseline = slots
                if operation != "curve-set":
                    self.plot.points = display_points(
                        [(temp, min(speed, FAN_PWM_MAX)) for temp, speed in slots]
                    )
                    self.plot.selected = None
                    if any(speed > FAN_PWM_MAX for _, speed in slots):
                        message = f"Saved values above PWM {FAN_PWM_MAX} will be capped when you apply."
                    else:
                        message = "Apply curve saves the points and activates Custom curve mode."
                else:
                    message = "Curve sent to the driver. Check fan RPM to verify it took effect."
                self.initial_points = self.plot.points.copy()
                self.plot.queue_draw()
        self.status.set_text(message)
        self.set_busy(False)

    def update_controls(self):
        points = self.plot.points
        selected = self.plot.selected
        valid = all(t <= u and s <= v for (t, s), (u, v) in zip(points, points[1:]))
        software_active = self.parent_window.software_active
        can_edit = not self.busy and not software_active and self.baseline is not None
        self.plot.set_sensitive(can_edit)
        self.software_button.set_label("Stop software curve" if software_active else "Start software curve (AC)")
        self.software_button.set_sensitive(
            not self.busy and (software_active or (can_edit and len(points) >= 2 and valid))
        )
        session_open = self.parent_window.session.is_open()
        self.reload_button.set_label("Reload" if session_open else "Apply fan settings and load")
        fan_mode, _ = self.parent_window.fan_settings()
        self.reload_button.set_sensitive(not self.busy and not software_active and (session_open or fan_mode >= 0))
        self.remove_button.set_sensitive(can_edit and selected is not None and len(points) > 2)
        self.apply_button.set_sensitive(can_edit and len(points) >= 2 and valid)
        detail = f"{len(points)} / 15 points"
        if selected is not None:
            temperature, speed = points[selected]
            detail += f"  ·  Selected point: {temperature} °C, PWM {speed}"
        if self.has_changes():
            detail += "  ·  Unapplied changes"
        if not valid:
            detail += "  ·  Fan speed must rise or stay level as temperature increases."
        self.selection.set_text(detail)


class ControlWindow(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Gigabyte WMI Control")
        self.set_default_size(520, 570)
        self.busy = False
        self.curve_dialog = None
        self.software_active = False
        self.session = DriverSession()
        self.connect("delete-event", lambda *_: self.busy)
        self.connect("destroy", lambda *_: self.session.close())

        header = Gtk.HeaderBar(title="Gigabyte WMI Control", show_close_button=True)
        header.pack_end(button("Refresh", lambda *_: self.refresh()))
        self.set_titlebar(header)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin=16)
        self.add(outer)
        self.status = label("")
        outer.pack_start(self.status, False, False, 0)
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        outer.pack_start(scroll, True, True, 0)
        self.controls = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        scroll.add(self.controls)

        battery = self.section("Battery charging")
        self.charge_mode = combo(["Normal charging", "Use charge limit"])
        self.charge_limit = spin(60, 100)
        self.charge_apply = button("Apply battery settings", self.apply_battery, suggested=True)
        self.add_row(battery, 0, "Charging mode", self.charge_mode)
        self.add_row(battery, 1, "Charge limit (%)", self.charge_limit)
        self.cycles = label("")
        battery.attach(self.cycles, 0, 2, 1, 1)
        battery.attach(self.charge_apply, 1, 2, 1, 1)

        fan = self.section("Cooling")
        self.fan_mode = combo(["Normal", "Silent", "Gaming", "Custom curve", "Auto", "Fixed"])
        self.fan_speed = spin(0, FAN_PWM_MAX)
        self.fan_apply = button("Apply fan settings", self.apply_fan)
        self.add_row(fan, 0, "Fan mode", self.fan_mode)
        self.add_row(fan, 1, f"Fan PWM (0–{FAN_PWM_MAX})", self.fan_speed)
        readings = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.temperature = label("")
        self.fan_rpm = label("")
        readings.pack_start(self.temperature, False, False, 0)
        readings.pack_start(self.fan_rpm, False, False, 0)
        fan.attach(readings, 0, 2, 1, 1)
        fan.attach(self.fan_apply, 1, 2, 1, 1)

        self.curve_button = button("Edit fan curve…", self.open_curve)
        fan.attach(self.curve_button, 0, 3, 1, 1)
        self.software_stop = button("Stop software curve", lambda *_: self.run_driver("soft-stop"))
        self.software_stop.set_no_show_all(True)
        fan.attach(self.software_stop, 1, 3, 1, 1)
        self.software_status = label("")
        self.software_status.set_no_show_all(True)
        fan.attach(self.software_status, 0, 4, 2, 1)

        gpu = self.section("GPU")
        self.gpu_mode = combo(["0 (off)", "1", "2", "3"])
        self.gpu_apply = button("Apply GPU setting", self.apply_gpu)
        self.add_row(gpu, 0, "Boost mode", self.gpu_mode)
        gpu.attach(self.gpu_apply, 1, 1, 1, 1)

        self.charge_mode.connect("changed", self.update_controls)
        self.fan_mode.connect("changed", self.update_controls)
        self.gpu_mode.connect("changed", self.update_controls)
        self.refresh()
        timer = GLib.timeout_add_seconds(3, self.poll_cooling)
        self.connect("destroy", lambda *_: GLib.source_remove(timer))

    def poll_cooling(self):
        self.refresh_cooling_readings()
        if self.software_active and not self.busy:
            if self.session.is_open():
                self.run_driver("soft-status")
            else:
                self.show_software_status(False, "Software curve connection closed.")
                self.refresh()
        return GLib.SOURCE_CONTINUE

    def show_software_status(self, active, message):
        self.software_active = active
        self.software_stop.set_visible(active)
        self.software_status.set_text(message)
        self.software_status.set_visible(bool(message))
        if self.curve_dialog is not None:
            self.curve_dialog.software_status.set_text(message)
            self.curve_dialog.update_controls()
        self.update_controls()

    def refresh_cooling_readings(self):
        temperature = cpu_temperature_text()
        rpm = fan_rpm_text()
        self.temperature.set_text(temperature)
        self.fan_rpm.set_text(rpm)
        if self.curve_dialog is not None:
            self.curve_dialog.temperature.set_text(temperature)
            self.curve_dialog.fan_rpm.set_text(rpm)
        return GLib.SOURCE_CONTINUE

    def section(self, title):
        frame = Gtk.Frame(label=title)
        self.controls.pack_start(frame, False, False, 0)
        grid = Gtk.Grid(column_spacing=18, row_spacing=8, margin=12, column_homogeneous=True)
        frame.add(grid)
        return grid

    @staticmethod
    def add_row(grid, row, name, widget):
        caption = label(name)
        caption.set_mnemonic_widget(widget)
        widget.get_accessible().set_name(name)
        grid.attach(caption, 0, row, 1, 1)
        grid.attach(widget, 1, row, 1, 1)

    def refresh(self, message=None):
        if self.busy:
            return

        charge_mode = read_int("charge_mode")
        charge_limit = read_int("charge_limit")
        fan_mode = read_int("fan_mode")
        fan_speed = read_int("fan_custom_speed")
        gpu_mode = read_int("gpu_boost")
        charge_ready = charge_mode in (0, 1) and charge_limit is not None
        self.charge_mode.set_sensitive(charge_ready)
        self.charge_mode.set_active(charge_mode if charge_ready else -1)
        self.charge_limit.set_value(charge_limit if charge_limit and 60 <= charge_limit <= 100 else 80)
        self.fan_mode.set_sensitive(fan_mode in range(6))
        self.fan_mode.set_active(fan_mode if fan_mode in range(6) else -1)
        self.fan_speed.set_value(min(fan_speed, FAN_PWM_MAX) if fan_speed in range(256) else 128)
        self.gpu_mode.set_sensitive(gpu_mode in range(4))
        self.gpu_mode.set_active(gpu_mode if gpu_mode in range(4) else -1)
        self.curve_button.set_sensitive((DRIVER / "fan_curve_data").is_file())
        cycles = read_int("battery_cycle")
        self.cycles.set_text(f"Battery cycles: {cycles}" if cycles is not None else "")
        self.refresh_cooling_readings()
        self.update_controls()
        if message is None:
            message = (
                "Driver connected."
                if any(value is not None for value in (charge_mode, fan_mode, gpu_mode))
                else "Driver unavailable. Load aorus_laptop, then click Refresh."
            )
        self.status.set_text(message)

    def update_controls(self, *_):
        self.charge_limit.set_sensitive(self.charge_mode.get_active() == 1)
        self.charge_apply.set_sensitive(self.charge_mode.get_active() >= 0)
        self.fan_mode.set_sensitive(not self.software_active and self.fan_mode.get_active() >= 0)
        self.fan_speed.set_sensitive(not self.software_active and self.fan_mode.get_active() in (4, 5))
        self.fan_apply.set_sensitive(not self.software_active and self.fan_mode.get_active() >= 0)
        self.gpu_apply.set_sensitive(self.gpu_mode.get_active() >= 0)

    def apply_battery(self, *_):
        self.run_driver("battery", self.charge_mode.get_active(), self.charge_limit.get_value_as_int())

    def fan_settings(self):
        return self.fan_mode.get_active(), self.fan_speed.get_value_as_int()

    def apply_fan(self, *_):
        self.run_driver("fan", *self.fan_settings())

    def apply_gpu(self, *_):
        self.run_driver("gpu", self.gpu_mode.get_active())

    def open_curve(self, *_):
        if self.curve_dialog is None:
            self.curve_dialog = CurveDialog(self)
            self.curve_dialog.show_all()
            self.curve_dialog.prepare()
        self.curve_dialog.present()

    def close_curve(self):
        self.curve_dialog = None

    def run_driver(self, operation, *values):
        if self.busy:
            return
        self.busy = True
        if operation != "soft-status":
            self.controls.set_sensitive(False)
        message = (
            "Working with the driver…" if self.session.is_open()
            else "Waiting for administrator authorization…"
        )
        if self.curve_dialog is not None and (operation.startswith("curve") or operation in ("soft-start", "soft-stop")):
            self.curve_dialog.set_busy(True, message)
        elif operation != "soft-status":
            self.status.set_text(message)

        def worker():
            try:
                reply = self.session.request(operation, *values)
                message = reply.get("error", "Driver settings applied.")
                GLib.idle_add(self.finish, operation, message, reply.get("data"))
            except (OSError, ValueError) as error:
                GLib.idle_add(self.finish, operation, str(error), None)

        threading.Thread(target=worker, daemon=True).start()

    def finish(self, operation, message, data):
        self.busy = False
        self.controls.set_sensitive(True)
        if operation.startswith("soft-"):
            was_active = self.software_active
            if data is not None:
                active = data["active"]
                speed = data["speed"]
                if speed is None:
                    message = data["message"]
                else:
                    target = data["target"]
                    message = f"Software curve · {data['sensor']} {data['temperature']:.0f} °C · PWM {target} from curve"
                    if speed == 0:
                        message += " · Fixed duty 0 sent"
                    elif speed != target:
                        message += f" · PWM {speed} sent (80 °C override)"
            else:
                active = self.software_active and self.session.is_open()
            self.show_software_status(active, message)
            if operation != "soft-status" or was_active != active:
                self.refresh()
            if self.curve_dialog is not None and operation != "soft-status":
                self.curve_dialog.status.set_text("")
                self.curve_dialog.set_busy(False)
        elif operation.startswith("curve"):
            if operation in ("curve-load", "curve-set"):
                self.refresh()
            self.curve_dialog.finish(operation, message, data)
        else:
            self.refresh(message)
        return GLib.SOURCE_REMOVE


class ControlApp(Gtk.Application):
    def do_activate(self):
        window = self.get_active_window() or ControlWindow(self)
        window.show_all()
        window.present()


if __name__ == "__main__":
    raise SystemExit(ControlApp(application_id="local.gigabyte.WmiControl").run())
