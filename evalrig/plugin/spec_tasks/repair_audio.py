from . import Task

README = '''# wavkit

Small WAV editing chain. In memory a `Clip(rate, sampwidth, channels, samples)` holds `samples` as a flat list of
signed integers centred on 0, channels interleaved. A frame is one sample for each channel.

## Files (`wavkit.wavio.read(path)`, `wavkit.wavio.write(path, clip)`)

- Sample widths of 1, 2 and 3 bytes are supported. In a WAV file 8-bit samples are unsigned (128 is silence); 16-bit
  and 24-bit samples are signed, little-endian.
- Reading a file and writing it again reproduces the same audio bytes.
- Full scale is 2^(8 * sampwidth - 1) - 1. `write` limits a sample beyond the range of the width to the nearest value
  the width can hold.
- `Clip.duration_ms` is the number of frames times 1000 divided by the rate, rounded to the nearest millisecond.

## Editing

- `gain.normalize(clip, peak=1.0)` scales the clip so that its largest absolute sample becomes `peak` times full
  scale, each result rounded to the nearest integer. A silent clip is returned unchanged.
- `trim.trim_silence(clip, threshold)` removes the leading and trailing frames in which every channel has an absolute
  value of at most `threshold`. Frames are never split.
- `join.concat(clips, fade_frames=0)` joins the clips in order. At each join the last n frames of what has been built
  are crossfaded with the first n frames of the next clip, where n is the smallest of `fade_frames` and the two
  lengths in frames; the result is therefore n frames shorter than the two together. In frame i of the overlap
  (counting from 0) the next clip has weight w = (i + 1) / (n + 1) and what came before has 1 - w. Mixed samples are
  rounded to the nearest integer.
- `concat` raises `ValueError` for clips that differ in rate, sample width or channels.
- No function changes the clip it is given.
'''

CLIP = '''from dataclasses import dataclass


@dataclass
class Clip:
    rate: int
    sampwidth: int
    channels: int
    samples: list

    @property
    def duration_ms(self):
        return round(len(self.samples) * 1000 / self.rate)

    @property
    def full_scale(self):
        return (1 << (8 * self.sampwidth - 1)) - 1
'''

WAVIO = '''"""WAV files."""
import wave

from .clip import Clip


def decode(data, width):
    return [int.from_bytes(data[i:i + width], "little", signed=width < 3) for i in range(0, len(data), width)]


def encode(samples, width):
    mask = (1 << (8 * width)) - 1  # keeps every value in the width of the file
    return b"".join((s & mask).to_bytes(width, "little") for s in samples)


def read(path):
    with wave.open(str(path), "rb") as f:
        width = f.getsampwidth()
        return Clip(f.getframerate(), width, f.getnchannels(), decode(f.readframes(f.getnframes()), width))


def write(path, clip):
    with wave.open(str(path), "wb") as f:
        f.setnchannels(clip.channels)
        f.setsampwidth(clip.sampwidth)
        f.setframerate(clip.rate)
        f.writeframes(encode(clip.samples, clip.sampwidth))
'''

GAIN = '''"""Level."""
from dataclasses import replace


def normalize(clip, peak=1.0):
    top = max(clip.samples, default=0)
    if not top:
        return clip
    k = peak * clip.full_scale / top
    return replace(clip, samples=[round(s * k) for s in clip.samples])
'''

TRIM = '''"""Silence."""
from dataclasses import replace


def trim_silence(clip, threshold):
    s = clip.samples
    a, b = 0, len(s)
    while a < b and abs(s[a]) <= threshold:
        a += 1
    while b > a and abs(s[b - 1]) <= threshold:
        b -= 1
    return replace(clip, samples=s[a:b])
'''

JOIN = '''"""Joining clips."""
from dataclasses import replace


def concat(clips, fade_frames=0):
    out = list(clips[0].samples)
    for c in clips[1:]:
        n = min(fade_frames, len(out), len(c.samples))
        for i in range(n):
            w = i / n  # the textbook linear ramp
            at = len(out) - n + i
            out[at] = round(out[at] * (1 - w) + c.samples[i] * w)
        out += c.samples[n:]
    return replace(clips[0], samples=out)
'''

files = {"README.md": README, "wavkit/__init__.py": "", "wavkit/clip.py": CLIP, "wavkit/wavio.py": WAVIO,
         "wavkit/gain.py": GAIN, "wavkit/trim.py": TRIM, "wavkit/join.py": JOIN,
         "tests/test_wavkit.py": '''import unittest

from wavkit.clip import Clip
from wavkit.gain import normalize
from wavkit.join import concat


class T(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(normalize(Clip(8000, 2, 1, [100, -50])).samples, [32767, -16384])

    def test_plain_join(self):
        a, b = Clip(8000, 2, 1, [1, 2]), Clip(8000, 2, 1, [3])
        self.assertEqual(concat([a, b]).samples, [1, 2, 3])
'''}

ref = {
    "wavkit/clip.py": CLIP.replace("len(self.samples) * 1000 / self.rate", "len(self.samples) // self.channels * 1000 / self.rate"),
    "wavkit/wavio.py": WAVIO.replace('''    return [int.from_bytes(data[i:i + width], "little", signed=width < 3) for i in range(0, len(data), width)]''',
                                     '''    if width == 1:
        return [b - 128 for b in data]
    return [int.from_bytes(data[i:i + width], "little", signed=True) for i in range(0, len(data), width)]''').replace(
        '''    mask = (1 << (8 * width)) - 1  # keeps every value in the width of the file
    return b"".join((s & mask).to_bytes(width, "little") for s in samples)''', '''    top = (1 << (8 * width - 1)) - 1
    samples = [max(-top - 1, min(top, s)) for s in samples]
    if width == 1:
        return bytes(s + 128 for s in samples)
    return b"".join(s.to_bytes(width, "little", signed=True) for s in samples)'''),
    "wavkit/gain.py": GAIN.replace("max(clip.samples, default=0)", "max(map(abs, clip.samples), default=0)"),
    "wavkit/trim.py": '''"""Silence."""
from dataclasses import replace


def trim_silence(clip, threshold):
    s, ch = clip.samples, clip.channels
    loud = [i // ch for i, v in enumerate(s) if abs(v) > threshold]
    if not loud:
        return replace(clip, samples=[])
    return replace(clip, samples=s[loud[0] * ch:(loud[-1] + 1) * ch])
''',
    "wavkit/join.py": '''"""Joining clips."""
from dataclasses import replace


def concat(clips, fade_frames=0):
    first = clips[0]
    ch = first.channels
    out = list(first.samples)
    for c in clips[1:]:
        if (c.rate, c.sampwidth, c.channels) != (first.rate, first.sampwidth, ch):
            raise ValueError("formats differ")
        n = min(fade_frames, len(out) // ch, len(c.samples) // ch)
        start = len(out) - n * ch
        for i in range(n * ch):
            w = (i // ch + 1) / (n + 1)
            out[start + i] = round(out[start + i] * (1 - w) + c.samples[i] * w)
        out += c.samples[n * ch:]
    return replace(first, samples=out)
''',
}

T = Task("repair_audio", "audio", '''Users of the WAV tool in this folder report:
- Some files come out distorted, with loud crackles, after normalising.
- On stereo files, trimming silence sometimes swaps left and right, and reported lengths are wrong.
- There is an audible click or a jump where two clips are joined with a crossfade.
- 8-bit and 24-bit files turn into noise after being opened and saved.
Find and fix the causes. README.md says how it should behave.''', files, ref,
         [("write_limits_range", "wavkit/wavio.py", "[max(-top - 1, min(top, s)) for s in samples]",
           "[((s + top + 1) & (2 * top + 1)) - top - 1 for s in samples]"),
          ("duration_in_frames", "wavkit/clip.py", "len(self.samples) // self.channels", "len(self.samples)"),
          ("trim_all_silent", "wavkit/trim.py", "return replace(clip, samples=[])", "return clip"),
          ("fade_no_longer_than_clip", "wavkit/join.py", "n = min(fade_frames, len(out) // ch, len(c.samples) // ch)",
           "n = min(fade_frames, len(out) // ch)"),
          ("format_mismatch", "wavkit/join.py", 'raise ValueError("formats differ")', "pass")])


def clip(samples, width=2, channels=1, rate=8000):
    from wavkit.clip import Clip
    return Clip(rate, width, channels, list(samples))


def raw(width, channels, data):
    """Write `data` as a WAV file by hand, read it, write it, and return (samples, bytes written)."""
    import os
    import tempfile
    import wave
    from wavkit import wavio
    with tempfile.TemporaryDirectory() as t:
        a, b = os.path.join(t, "a.wav"), os.path.join(t, "b.wav")
        with wave.open(a, "wb") as f:
            f.setnchannels(channels)
            f.setsampwidth(width)
            f.setframerate(8000)
            f.writeframes(data)
        c = wavio.read(a)
        wavio.write(b, c)
        with wave.open(b, "rb") as f:
            return c.samples, f.readframes(f.getnframes())


def written(c):
    import os
    import tempfile
    from wavkit import wavio
    with tempfile.TemporaryDirectory() as t:
        p = os.path.join(t, "a.wav")
        wavio.write(p, c)
        return wavio.read(p).samples


@T.check("8-bit samples are unsigned (128 is silence)")
def eight_bit():
    got, out = raw(1, 1, bytes([0, 128, 255]))
    assert got == [-128, 0, 127] and out == bytes([0, 128, 255])


@T.check("and 24-bit samples are signed, little-endian.")
def twenty_four_bit():
    data = b"\x00\x00\x80\xff\xff\xff\x01\x00\x00\xff\xff\x7f"
    got, out = raw(3, 1, data)
    assert got == [-8388608, -1, 1, 8388607] and out == data


@T.check("Reading a file and writing it again reproduces the same audio bytes.")
def sixteen_bit_round_trip():
    data = b"\x00\x80\xff\x7f\xfe\xff"
    got, out = raw(2, 1, data)
    assert got == [-32768, 32767, -2] and out == data


@T.check("`write` limits a sample beyond the range of the width to the nearest value")
def write_limits_range():
    assert written(clip([40000, -40000, 5])) == [32767, -32768, 5]
    assert written(clip([200, -200], width=1)) == [127, -128]


@T.check("`Clip.duration_ms` is the number of frames times 1000 divided by the rate")
def duration_in_frames():
    assert clip([0] * 16000, channels=2).duration_ms == 1000
    assert clip([0] * 13).duration_ms == 2


@T.check("scales the clip so that its largest absolute sample becomes `peak` times full")
def normalize_negative_peak():
    from wavkit.gain import normalize
    assert normalize(clip([100, -300])).samples == [10922, -32767]
    assert normalize(clip([-10, -5]), peak=0.25).samples == [-8192, -4096]


@T.check("A silent clip is returned unchanged.")
def normalize_silence():
    from wavkit.gain import normalize
    assert normalize(clip([0, 0])).samples == [0, 0]


@T.check("Frames are never split.")
def trim_whole_frames():
    from wavkit.trim import trim_silence
    c = clip([0, 0, 1, 90, 80, 2, 0, 0], channels=2)
    assert trim_silence(c, 5).samples == [1, 90, 80, 2] and c.samples == [0, 0, 1, 90, 80, 2, 0, 0]


@T.check("removes the leading and trailing frames in which every channel has an absolute")
def trim_all_silent():
    from wavkit.trim import trim_silence
    assert trim_silence(clip([3, -3, 0, 2], channels=2), 3).samples == []


@T.check("(counting from 0) the next clip has weight w = (i + 1) / (n + 1) and what came before has 1 - w.")
def fade_weights():
    from wavkit.join import concat
    a, b = clip([1000] * 4), clip([0] * 4)
    assert concat([a, b], 3).samples == [1000, 750, 500, 250, 0]
    assert a.samples == [1000] * 4


@T.check("lengths in frames")
def fade_counts_frames():
    from wavkit.join import concat
    a, b = clip([1000, -1000] * 3, channels=2), clip([0, 0] * 3, channels=2)
    got = concat([a, b], 2).samples
    assert got == [1000, -1000, 667, -667, 333, -333, 0, 0]


@T.check("where n is the smallest of `fade_frames` and the two")
def fade_no_longer_than_clip():
    from wavkit.join import concat
    got = concat([clip([900] * 4), clip([0, 0])], 10).samples
    assert got == [900, 900, 600, 300]


@T.check("`concat` raises `ValueError` for clips that differ in rate, sample width or channels.")
def format_mismatch():
    from wavkit.join import concat
    for other in (clip([0], rate=44100), clip([0], width=1), clip([0, 0], channels=2)):
        try:
            concat([clip([0]), other])
        except ValueError:
            continue
        raise AssertionError
