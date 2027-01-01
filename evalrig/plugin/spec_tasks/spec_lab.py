from . import Task

SPEC = '''# Plate analysis

`lab.plate.analyze(readings, layout)` turns the absorbance readings of one 96-well plate into sample concentrations.

## Input

- `readings`: dict from well name to the text the reader exported for that well.
- `layout`: dict from well name to a role: `"blank"`, `"empty"`, `"std:<concentration>"` or `"sample:<id>:<dilution>"`,
  for example `"std:12.5"` or `"sample:P07:10"`.

### Well names

Well names are a row letter A to H and a column 1 to 12. They may be written `a1`, `A1` or `A01`; all three name the
same well, and `readings` and `layout` need not write it the same way.

### Reading text

- A normal reading is a number such as `0.512`. Some instruments are set to a locale that writes `0,512`; a comma is a
  decimal mark.
- `OVRFLW` means the well was too dense to measure.
- An empty string, or a well of the layout that is missing from `readings`, means there is no reading.
- Wells with the role `empty`, and wells that are not in the layout, are ignored.

## Blank correction

The blank value is the median of the blank wells that have a numeric reading. It is subtracted from every standard and
sample reading. A corrected value below zero is kept as it is.

## Standard curve

1. For each standard concentration, average the corrected readings of its wells. Wells with no reading or `OVRFLW`
   are left out of the average.
2. Levels whose mean corrected signal is above 2.0 are outside the reader's linear range and are left out of the curve.
   A level with no usable well is left out too.
3. Fit a straight line, signal = slope * concentration + intercept, by least squares through the level means
   (one point per level, not one per well).
4. The plate is valid only if at least 4 levels are in the fit and the R squared of the fit is at least 0.98.

## Samples

A sample is all the wells with the same id. All wells of one id have the same dilution.

- If any well of a sample reads `OVRFLW`, the whole sample is `OVER`.
- Wells with no reading are skipped. A sample with no reading left is `NO_DATA`.
- The coefficient of variation (CV) is the sample standard deviation (n - 1) divided by the mean, of the corrected
  readings. A sample with one reading has no CV and cannot have a high one.
- With 3 or more readings and a CV above 15 %, the one reading farthest from the median is dropped and the mean and CV
  are computed again. This is done once only.
- With 2 readings nothing is dropped.
- A sample whose CV is still above 15 % is flagged `HIGH_CV`; its concentration is still reported.

## Limits of quantitation

The limits are judged on the mean corrected signal of the sample, before the dilution is applied.

- Below the mean signal of the lowest fitted level with a concentration above zero: `BLOQ`.
- Above the mean signal of the highest fitted level: `ALOQ`.

A signal exactly equal to either limit is inside the range.

## Concentration

concentration = (mean corrected signal - intercept) / slope * dilution, rounded to 3 significant figures.

## Result

```
{"valid": true, "slope": 0.01, "intercept": 0.0,
 "samples": {"P07": {"conc": 123.0, "flag": "OK", "n": 3}}}
```

- `slope` and `intercept` are not rounded. If fewer than 2 levels can be fitted they are `null` (`None`).
- `n` is the number of readings that went into the sample's mean. It is 0 for `NO_DATA`.
- `conc` is `None` for every flag except `OK` and `HIGH_CV`.
- A sample gets exactly one flag. Where several apply, the first of this list wins: `INVALID_PLATE`, `OVER`,
  `NO_DATA`, `BLOQ` or `ALOQ`, `HIGH_CV`, `OK`.
- On an invalid plate every sample is `INVALID_PLATE`, still listed, with its `n` computed as usual.

## Errors

`analyze` raises `ValueError` if no blank well has a numeric reading.
'''

files = {
    "docs/plate_analysis.md": SPEC,
    "lab/__init__.py": "",
    "lab/wells.py": '''"""Reading the reader's export."""


def parse(text):
    """The absorbance, or None when the well holds no number."""
    try:
        return float(text)
    except ValueError:
        return None
''',
    "lab/stats.py": '''"""Small statistics helpers."""
from statistics import mean, pstdev


def cv(values):
    """Coefficient of variation."""
    return pstdev(values) / mean(values)


def fit(points):
    """Least squares line through [(x, y)]: (slope, intercept)."""
    mx, my = mean(x for x, _ in points), mean(y for _, y in points)
    slope = sum((x - mx) * (y - my) for x, y in points) / sum((x - mx) ** 2 for x, _ in points)
    return slope, my - slope * mx
''',
    "lab/plate.py": '''"""Plate analysis; the rules are in docs/plate_analysis.md."""


def analyze(readings, layout):
    raise NotImplementedError
''',
    "tests/test_plate.py": '''import unittest

from lab.plate import analyze


class T(unittest.TestCase):
    def test_clean_plate(self):
        layout = {"A1": "blank", "A2": "std:10", "A3": "std:20", "A4": "std:50", "A5": "std:100", "B1": "sample:s:1"}
        readings = {"A1": "0.05", "A2": "0.15", "A3": "0.25", "A4": "0.55", "A5": "1.05", "B1": "0.35"}
        r = analyze(readings, layout)
        self.assertTrue(r["valid"])
        self.assertEqual(r["samples"]["s"]["conc"], 30.0)
''',
}

PLATE = '''"""Plate analysis; the rules are in docs/plate_analysis.md."""
from statistics import mean, median, stdev

from .stats import fit


def name(w):
    return w[0].upper() + str(int(w[1:]))


def parse(text):
    if text.strip() == "OVRFLW":
        return "OVER"
    try:
        return float(text.strip().replace(",", "."))
    except ValueError:
        return None


def cv(v):
    if len(v) < 2:
        return 0.0
    m = mean(v)
    return stdev(v) / abs(m) if m else float("inf")


def analyze(readings, layout):
    got = {name(w): parse(t) for w, t in readings.items()}
    blanks, stds, samples = [], {}, {}
    for w, role in layout.items():
        v = got.get(name(w))
        kind, *rest = role.split(":")
        if kind == "blank" and isinstance(v, float):
            blanks.append(v)
        elif kind == "std":
            stds.setdefault(float(rest[0]), []).append(v)
        elif kind == "sample":
            samples.setdefault(rest[0], [float(rest[1]), []])[1].append(v)
    if not blanks:
        raise ValueError("no blank")
    blank = median(blanks)
    levels = []
    for c, vals in stds.items():
        use = [v - blank for v in vals if isinstance(v, float)]
        if use and mean(use) <= 2.0 + 1e-9:
            levels.append((c, mean(use)))
    slope = intercept = None
    valid = False
    if len(levels) >= 2:
        slope, intercept = fit(levels)
        my = mean(y for _, y in levels)
        total = sum((y - my) ** 2 for _, y in levels)
        res = sum((y - slope * x - intercept) ** 2 for x, y in levels)
        valid = len(levels) >= 4 and total > 0 and 1 - res / total >= 0.98
    out = {}
    for sid, (dil, vals) in samples.items():
        use = [v - blank for v in vals if isinstance(v, float)]
        if len(use) >= 3 and cv(use) > 0.15:
            mid = median(use)
            use.remove(max(use, key=lambda v: abs(v - mid)))
        conc, flag = None, "OK"
        if not valid:
            flag = "INVALID_PLATE"
        elif "OVER" in vals:
            flag = "OVER"
        elif not use:
            flag = "NO_DATA"
        else:
            signal = mean(use)
            low = min(levels)[1] if min(levels)[0] > 0 else sorted(levels)[1][1]
            if signal < low - 1e-9:
                flag = "BLOQ"
            elif signal > max(levels)[1] + 1e-9:
                flag = "ALOQ"
            else:
                if cv(use) > 0.15:
                    flag = "HIGH_CV"
                conc = float("%.3g" % ((signal - intercept) / slope * dil))
        out[sid] = {"conc": conc, "flag": flag, "n": len(use)}
    return {"valid": valid, "slope": slope, "intercept": intercept, "samples": out}
'''

T = Task("spec_lab", "lab data",
         "Write lab.plate.analyze as docs/plate_analysis.md describes it. The helpers already in lab/ may or may not fit the rules.",
         files, {"lab/plate.py": PLATE},
         [("well_name_forms", "lab/plate.py", "return w[0].upper() + str(int(w[1:]))", "return w"),
          ("comma_decimal", "lab/plate.py", '.replace(",", ".")', ""),
          ("blank_is_median", "lab/plate.py", "blank = median(blanks)", "blank = mean(blanks)"),
          ("saturated_level_left_out", "lab/plate.py", "if use and mean(use) <= 2.0 + 1e-9:", "if use:"),
          ("cv_uses_n_minus_1", "lab/plate.py", "return stdev(v) / abs(m)",
           "return stdev(v) * ((len(v) - 1) / len(v)) ** 0.5 / abs(m)"),
          ("pair_keeps_both", "lab/plate.py", "len(use) >= 3 and", "len(use) >= 2 and")])


def plate(samples=(), stds=None, blanks=("0.100",), layout=(), readings=()):
    """A plate whose blank is 0.1 and whose curve is signal = concentration / 100. `samples`: {well: (role, raw text)}."""
    from lab.plate import analyze
    lay, got = {}, {}
    for i, text in enumerate(blanks):
        lay["H%d" % (i + 1)], got["H%d" % (i + 1)] = "blank", text
    stds = stds if stds is not None else {10: 0.1, 20: 0.2, 50: 0.5, 100: 1.0, 160: 1.6}
    for i, (c, s) in enumerate(stds.items()):
        lay["A%d" % (i + 1)], got["A%d" % (i + 1)] = "std:%s" % c, "%.4f" % (s + 0.1)
    for w, (role, text) in dict(samples).items():
        lay[w], got[w] = role, text
    lay.update(layout)
    got.update(readings)
    return analyze(got, lay)


def S(*signals, dil=1, sid="s"):
    """Sample wells from corrected signals (or raw text)."""
    return {"C%d" % (i + 1): ("sample:%s:%s" % (sid, dil), x if isinstance(x, str) else "%.4f" % (x + 0.1))
            for i, x in enumerate(signals)}


def one(r, conc, flag, n):
    got = r["samples"]["s"]
    assert got["flag"] == flag and got["n"] == n, got
    assert got["conc"] is None if conc is None else abs(got["conc"] - conc) < 1e-9, got


@T.check("concentration = (mean corrected signal - intercept) / slope * dilution, rounded to 3 significant figures.")
def concentration_rounded_with_dilution():
    one(plate(S(0.4567, dil=10)), 457.0, "OK", 1)


@T.check("They may be written `a1`, `A1` or `A01`; all three name the")
def well_name_forms():
    from lab.plate import analyze
    lay = {"A1": "blank", "A02": "std:10", "a3": "std:20", "A4": "std:50", "A5": "std:100", "b01": "sample:s:1"}
    got = {"a01": "0.1", "A2": "0.2", "A03": "0.3", "a4": "0.6", "A05": "1.1", "B1": "0.4"}
    one(analyze(got, lay), 30.0, "OK", 1)


@T.check("Some instruments are set to a locale that writes `0,512`; a comma is a")
def comma_decimal():
    one(plate(S("0,400")), 30.0, "OK", 1)


@T.check("Wells with the role `empty`, and wells that are not in the layout, are ignored.")
def empty_wells_ignored():
    one(plate(S(0.3), layout={"D1": "empty"}, readings={"D1": "OVRFLW", "D2": "9.9"}), 30.0, "OK", 1)


@T.check("The blank value is the median of the blank wells that have a numeric reading.")
def blank_is_median():
    r = plate(S(0.3), blanks=("0.100", "0.100", "0.700", ""))
    one(r, 30.0, "OK", 1)
    assert abs(r["intercept"]) < 1e-9


@T.check("A corrected value below zero is kept as it is.")
def negative_kept():
    xs, ys = [0, 10, 20, 50, 100], [-0.06, 0.1, 0.2, 0.5, 1.0]
    r = plate(S(0.3), stds=dict(zip(xs, ys)))
    mx, my = sum(xs) / 5, sum(ys) / 5
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sum((x - mx) ** 2 for x in xs)
    assert abs(r["intercept"] - (my - slope * mx)) < 1e-9


@T.check("Levels whose mean corrected signal is above 2.0 are outside the reader's linear range and are left out of the curve.")
def saturated_level_left_out():
    r = plate(S(1.5), stds={10: 0.1, 20: 0.2, 50: 0.5, 100: 1.0, 300: 2.4})
    assert r["valid"] and abs(r["slope"] - 0.01) < 1e-9
    one(r, None, "ALOQ", 1)


@T.check("(one point per level, not one per well).")
def fit_through_level_means():
    r = plate(S(0.3), stds={10: 0.1, 20: 0.2, 50: 0.5, 100: 1.1},
              layout={"B%d" % i: "std:10" for i in range(1, 4)}, readings={"B%d" % i: "0.2000" for i in range(1, 4)})
    xs, ys = [10, 20, 50, 100], [0.1, 0.2, 0.5, 1.1]
    mx, my = sum(xs) / 4, sum(ys) / 4
    want = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sum((x - mx) ** 2 for x in xs)
    assert abs(r["slope"] - want) < 1e-9


@T.check("The plate is valid only if at least 4 levels are in the fit and the R squared of the fit is at least 0.98.")
def validity():
    r = plate(S(0.3), stds={10: 0.1, 20: 0.2, 50: 0.5})
    assert r["valid"] is False
    one(r, None, "INVALID_PLATE", 1)
    assert plate(S(0.3), stds={10: 0.5, 20: 0.2, 50: 0.9, 100: 0.8})["valid"] is False


@T.check("If any well of a sample reads `OVRFLW`, the whole sample is `OVER`.")
def one_overflow_marks_sample():
    r = plate(S(0.3, "OVRFLW", 0.3))["samples"]["s"]
    assert r["flag"] == "OVER" and r["conc"] is None


@T.check("A sample with no reading left is `NO_DATA`.")
def no_data():
    one(plate(S("", ""), readings={}), None, "NO_DATA", 0)


@T.check("The coefficient of variation (CV) is the sample standard deviation (n - 1) divided by the mean")
def cv_uses_n_minus_1():
    # CV is 16.9 % with n - 1 and 13.8 % with n, so only the first drops the 0.59
    one(plate(S(0.42, 0.50, 0.59)), 46.0, "OK", 2)


@T.check("With 3 or more readings and a CV above 15 %, the one reading farthest from the median is dropped")
def outlier_dropped():
    one(plate(S(0.50, 0.52, 0.90)), 51.0, "OK", 2)


@T.check("This is done once only.")
def outlier_dropped_once():
    one(plate(S(0.20, 0.50, 0.55, 1.10)), 41.7, "HIGH_CV", 3)


@T.check("With 2 readings nothing is dropped.")
def pair_keeps_both():
    one(plate(S(0.3, 0.7)), 50.0, "HIGH_CV", 2)


@T.check("The limits are judged on the mean corrected signal of the sample, before the dilution is applied.")
def limits_before_dilution():
    one(plate(S(0.05, dil=100)), None, "BLOQ", 1)
    one(plate(S(1.5, dil=2)), 300.0, "OK", 1)


@T.check("Below the mean signal of the lowest fitted level with a concentration above zero: `BLOQ`.")
def zero_standard_is_not_the_low_limit():
    one(plate(S(0.05), stds={0: 0.0, 10: 0.1, 20: 0.2, 50: 0.5, 100: 1.0}), None, "BLOQ", 1)


@T.check("`INVALID_PLATE`, `OVER`,")
def flag_precedence():
    one(plate(S(0.01, 0.02, 0.09)), None, "BLOQ", 2)  # high CV too


@T.check("`analyze` raises `ValueError` if no blank well has a numeric reading.")
def no_blank_error():
    try:
        plate(S(0.3), blanks=("OVRFLW",))
    except ValueError:
        return
    raise AssertionError
