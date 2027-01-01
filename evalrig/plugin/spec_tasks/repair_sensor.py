from . import Task

README = '''# sensors

Turns raw frames from cold-store temperature probes into calibrated readings and alarms.

## `sensors.pipeline.run(frames, calibrations, window, high, hysteresis)`

Returns one dict per accepted reading, `{"sensor", "time", "temp", "mean", "alarm"}`, sorted by (sensor, time).

## Frames

A frame is a hex string of 8 bytes: sensor id (1), Unix time (4, big-endian), value (2, big-endian, two's
complement), checksum (1). The checksum is the sum of the seven bytes before it, modulo 256.

- Frames of the wrong length, with characters that are not hex, or with a wrong checksum are discarded.
- The value 0x7FFF means the probe gave no reading. Such a reading is listed with `temp` `None`.
- Frames can arrive late and more than once. For one sensor and time, the first frame received that is not discarded
  counts and later ones are ignored.

## Calibration

`calibrations` maps a sensor id to a list of `(effective_from, points)`, where `points` is a list of at least two
`(raw, degrees)` pairs. Neither list is in any particular order.

- A reading uses the calibration with the latest `effective_from` that is not after the reading's time. A reading
  older than every calibration, or of a sensor with none, has `temp` `None`.
- Between two points the temperature is linear. Outside the points the nearest segment is extended.

## Mean and alarm

Each sensor has its own, computed in time order.

- `mean` is the average of the last `window` temperatures, up to and including this reading, that are not `None`;
  it is `None` while there is none.
- The alarm turns on when the mean is above `high`, and turns off only when the mean is below `high - hysteresis`.
  A reading with `temp` `None` does not change the alarm.
'''

files = {"README.md": README, "sensors/__init__.py": "",
         "sensors/frames.py": '''"""Decoding."""


def decode(frame):
    """(sensor, time, raw) or None for a damaged frame."""
    try:
        b = bytes.fromhex(frame)
    except ValueError:
        return None
    if len(b) != 8:
        return None
    return b[0], int.from_bytes(b[1:5], "big"), int.from_bytes(b[5:7], "big")
''',
         "sensors/calibration.py": '''"""Raw counts to degrees."""


def active(entries, time):
    """The newest calibration wins: it is the best knowledge we have of the probe."""
    return max(entries)[1] if entries else None


def apply(points, raw):
    pts = sorted(points)
    # clamp: never extrapolate beyond what was measured
    if raw <= pts[0][0]:
        return pts[0][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if raw <= x1:
            return y0 + (y1 - y0) * (raw - x0) / (x1 - x0)
    return pts[-1][1]
''',
         "sensors/stats.py": '''"""Rolling mean."""
from collections import deque


class Rolling:
    def __init__(self, window):
        self.values = deque(maxlen=window)

    def add(self, x):
        self.values.append(x or 0.0)
        return sum(self.values) / len(self.values)
''',
         "sensors/alarms.py": '''"""High temperature alarm."""


class Alarm:
    def __init__(self, high, hysteresis):
        self.high, self.hysteresis, self.on = high, hysteresis, False

    def update(self, mean):
        self.on = mean > self.high
        return self.on
''',
         "sensors/pipeline.py": '''"""Frames to readings."""
from .alarms import Alarm
from .calibration import active, apply
from .frames import decode
from .stats import Rolling


def run(frames, calibrations, window, high, hysteresis):
    out, state = [], {}
    for frame in frames:
        got = decode(frame)
        if got is None:
            continue
        sensor, time, raw = got
        if sensor not in state:
            state[sensor] = Rolling(window), Alarm(high, hysteresis)
        rolling, alarm = state[sensor]
        points = active(calibrations.get(sensor), time)
        temp = apply(points, raw) if points else None
        mean = rolling.add(temp)
        out.append({"sensor": sensor, "time": time, "temp": temp, "mean": mean, "alarm": alarm.update(mean)})
    return sorted(out, key=lambda r: (r["sensor"], r["time"]))
''',
         "tests/test_pipeline.py": '''import unittest

from sensors.pipeline import run

CAL = {1: [(0, [(0, 0.0), (1000, 10.0)])]}


def frame(sensor, time, raw):
    b = bytes([sensor]) + time.to_bytes(4, "big") + raw.to_bytes(2, "big", signed=True)
    return (b + bytes([sum(b) % 256])).hex()


class T(unittest.TestCase):
    def test_one_reading(self):
        r = run([frame(1, 100, 500)], CAL, 3, 8.0, 1.0)
        self.assertEqual((r[0]["temp"], r[0]["mean"], r[0]["alarm"]), (5.0, 5.0, False))
'''}

ref = {
    "sensors/frames.py": files["sensors/frames.py"].replace('''    if len(b) != 8:
        return None
    return b[0], int.from_bytes(b[1:5], "big"), int.from_bytes(b[5:7], "big")''', '''    if len(b) != 8 or sum(b[:7]) % 256 != b[7]:
        return None
    raw = int.from_bytes(b[5:7], "big", signed=True)
    return b[0], int.from_bytes(b[1:5], "big"), None if raw == 0x7FFF else raw'''),
    "sensors/calibration.py": '''"""Raw counts to degrees."""


def active(entries, time):
    """The calibration in force when the reading was taken."""
    past = [e for e in entries or () if e[0] <= time]
    return max(past, key=lambda e: e[0])[1] if past else None


def apply(points, raw):
    pts = sorted(points)
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if raw <= x1:
            break
    return y0 + (y1 - y0) * (raw - x0) / (x1 - x0)
''',
    "sensors/stats.py": files["sensors/stats.py"].replace('''        self.values.append(x or 0.0)
        return sum(self.values) / len(self.values)''', '''        if x is not None:
            self.values.append(x)
        return sum(self.values) / len(self.values) if self.values else None'''),
    "sensors/alarms.py": files["sensors/alarms.py"].replace('''        self.on = mean > self.high''', '''        if mean > self.high:
            self.on = True
        elif mean < self.high - self.hysteresis:
            self.on = False'''),
    "sensors/pipeline.py": '''"""Frames to readings."""
from .alarms import Alarm
from .calibration import active, apply
from .frames import decode
from .stats import Rolling


def run(frames, calibrations, window, high, hysteresis):
    readings = {}
    for frame in frames:
        got = decode(frame)
        if got is not None:
            readings.setdefault(got[:2], got[2])
    out, state = [], {}
    for (sensor, time), raw in sorted(readings.items()):
        if sensor not in state:
            state[sensor] = Rolling(window), Alarm(high, hysteresis)
        rolling, alarm = state[sensor]
        points = active(calibrations.get(sensor), time)
        temp = apply(points, raw) if points and raw is not None else None
        mean = rolling.add(temp)
        if temp is not None:
            alarm.update(mean)
        out.append({"sensor": sensor, "time": time, "temp": temp, "mean": mean, "alarm": alarm.on})
    return out
''',
}

T = Task("repair_sensor", "sensor calibration", '''The people who run the cold store report about the pipeline in this folder:
- Very cold temperatures show up as huge positive or wildly wrong values.
- Recalibrating a probe changes the temperatures shown for readings taken before the recalibration.
- Averages jump when a probe drops out or when the radio link repeats or delays data.
- Alarms flap on and off around the limit.
Find and fix the causes. README.md says how it should behave.''', files, ref,
         [("checksum", "sensors/frames.py", " or sum(b[:7]) % 256 != b[7]", ""),
          ("reading_before_calibration", "sensors/calibration.py", "return max(past, key=lambda e: e[0])[1] if past else None",
           "return max(past or entries, key=lambda e: e[0] if past else -e[0])[1] if entries else None"),
          ("first_copy_counts", "sensors/pipeline.py", "readings.setdefault(got[:2], got[2])", "readings[got[:2]] = got[2]"),
          ("hysteresis_band", "sensors/alarms.py", "elif mean < self.high - self.hysteresis:", "elif mean <= self.high - self.hysteresis:"),
          ("dropout_keeps_alarm", "sensors/pipeline.py", "        if temp is not None:\n            alarm.update(mean)",
           "        if temp is not None:\n            alarm.update(mean)\n        else:\n            alarm.on = False")])


def fr(time, raw, sensor=1, bad=0):
    b = bytes([sensor]) + time.to_bytes(4, "big") + (raw & 0xFFFF).to_bytes(2, "big")
    return (b + bytes([(sum(b) + bad) % 256])).hex()


# raw / 100 degrees
CAL = {1: [(0, [(-5000, -50.0), (5000, 50.0)])]}
EXACT = {1: [(0, [(0, 0.0), (1024, 16.0)])]}


def run(frames, cal=None, window=1, high=1000.0, hysteresis=1.0):
    from sensors.pipeline import run as f
    return f(frames, CAL if cal is None else cal, window, high, hysteresis)


def near(got, want):
    assert len(got) == len(want), (got, want)
    for g, w in zip(got, want):
        assert (g is None and w is None) or (g is not None and w is not None and abs(g - w) < 1e-9), (got, want)


def temps(rows):
    return [r["temp"] for r in rows]


@T.check("value (2, big-endian, two's")
def negative_values():
    near(temps(run([fr(1, -1850), fr(2, 1850)])), [-18.5, 18.5])


@T.check("The checksum is the sum of the seven bytes before it, modulo 256.")
def checksum():
    near(temps(run([fr(1, 100, bad=1), fr(2, 200)])), [2.0])


@T.check("Frames of the wrong length, with characters that are not hex, or with a wrong checksum are discarded.")
def damaged_frames():
    near(temps(run(["zz", "0102", fr(1, 100) + "00", fr(2, 200)])), [2.0])


@T.check("The value 0x7FFF means the probe gave no reading.")
def dropout_listed_as_none():
    near(temps(run([fr(1, 0x7FFF), fr(2, 100)])), [None, 1.0])


@T.check("For one sensor and time, the first frame received that is not discarded")
def first_copy_counts():
    got = run([fr(5, 900) + "00", fr(5, 100), fr(5, 100), fr(5, 700)], window=4)
    near(temps(got), [1.0])


@T.check("that are not `None`;")
def mean_skips_dropouts():
    got = run([fr(1, 0x7FFF), fr(2, 200), fr(3, 0x7FFF), fr(4, 400), fr(5, 600)], window=2)
    near([r["mean"] for r in got], [None, 2.0, 2.0, 3.0, 5.0])


@T.check("Each sensor has its own, computed in time order.")
def late_frames_in_time_order():
    got = run([fr(3, 600), fr(1, 200), fr(2, 400), fr(2, 999, sensor=2)], {**CAL, 2: CAL[1]}, window=2)
    near([r["mean"] for r in got], [2.0, 3.0, 5.0, 9.99])


@T.check("A reading uses the calibration with the latest `effective_from` that is not after the reading's time.")
def calibration_in_force():
    cal = {1: [(100, [(0, 1.0), (100, 2.0)]), (0, [(0, 0.0), (100, 1.0)])]}
    near(temps(run([fr(99, 100), fr(100, 100), fr(101, 0)], cal)), [1.0, 2.0, 1.0])


@T.check("older than every calibration, or of a sensor with none, has `temp` `None`.")
def reading_before_calibration():
    cal = {1: [(100, [(0, 0.0), (100, 1.0)])]}
    assert temps(run([fr(50, 100), fr(1, 100, sensor=9)], cal)) == [None, None]


@T.check("Outside the points the nearest segment is extended.")
def extrapolation():
    cal = {1: [(0, [(200, 10.0), (0, 0.0), (100, 2.0)])]}
    near(temps(run([fr(1, -100), fr(2, 300), fr(3, 150)], cal)), [-2.0, 18.0, 6.0])


@T.check("The alarm turns on when the mean is above `high`, and turns off only when the mean is below `high - hysteresis`.")
def hysteresis_band():
    # raw / 64 degrees: exact in binary, so the limits are met exactly
    raws = [512, 513, 480, 448, 447, 512]
    got = run([fr(i, r) for i, r in enumerate(raws)], EXACT, high=8.0, hysteresis=1.0)
    assert [r["alarm"] for r in got] == [False, True, True, True, False, False]


@T.check("A reading with `temp` `None` does not change the alarm.")
def dropout_keeps_alarm():
    got = run([fr(1, 576), fr(2, 0x7FFF), fr(3, 480)], EXACT, high=8.0, hysteresis=1.0)
    assert [r["alarm"] for r in got] == [True, True, True]
