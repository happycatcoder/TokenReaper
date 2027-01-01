import json

from . import Task

SPEC = '''# Time-of-use electricity bill

`meter.bill.bill(readings, month, concession=False)` returns the bill of one meter for one month. Prices are in
`data/tariff.json`, in cents.

## Input

- `readings`: list of `{"start": "YYYY-MM-DDTHH:MM", "import_kwh": number or null, "export_kwh": number}`. Each covers
  30 minutes of local time from `start`. The list is in the order the meter sent it, not necessarily in time order.
- `month`: "YYYY-MM". Every half hour of that month is billed (48 per day; daylight saving is not applied).
- Readings outside the month are ignored altogether, for estimates too.

## Bad and repeated readings

- The meter may resend a half hour. The entry later in the list replaces the earlier one.
- A half hour is missing if it has no entry, or its (latest) `import_kwh` is null or negative.
- The export of a missing half hour is taken from its entry if there is one and is not negative, otherwise 0.

## Estimating missing import

- A missing half hour is estimated as the average import of the same time of day on the other days of the month of the
  same day type, counting measured values only.
- The day types are: working day, and non-working day (Saturdays, Sundays and holidays).
- If there is no such measured value, the estimate is 0.

## Periods

Holidays are listed in `data/tariff.json`.

| period | when |
|---|---|
| peak | working days, half hours starting 17:00 up to and including 20:30 |
| shoulder | working days, half hours starting 07:00 up to and including 16:30 |
| offpeak | all other half hours, and every half hour of a non-working day |

## Energy charge

- Each period's kWh is the sum of the measured and estimated import in that period.
- Peak and shoulder have one rate each.
- Offpeak is in two blocks: the first `offpeak_block_kwh` of the month's offpeak kWh cost `offpeak_first`, the rest
  `offpeak_rest`.

## Demand charge

- The demand is the highest import of any single peak half hour, in kW (kWh of the half hour times 2).
- A day with 4 or more missing half hours is suspect: none of its half hours count for demand.
- The demand charge is the demand times `demand_per_kw`.
- A month with less than `demand_waiver_kwh` of total import pays no demand charge.

## Supply charge

`supply_per_day` for every day of the month.

## Solar export

- Export is credited at `export_per_kwh` for all half hours alike.
- The credit can reduce the energy charge to zero but not below; it does not reduce demand or supply charges.
  What cannot be used is reported as `carried_credit`.

## Concession

A concession customer gets 10 % off the energy charge after the export credit, and off the supply charge. The demand
charge is not discounted.

## Result

A dict with `peak_kwh`, `shoulder_kwh`, `offpeak_kwh` (rounded to 3 decimals), `estimated_slots` (int) and, in whole
cents, `energy`, `export_credit`, `carried_credit`, `demand`, `supply`, `discount`, `total`.

- `energy` is the energy charge before the export credit. Each period, and each offpeak block, is rounded to a cent
  on its own, half a cent going up, and the rounded amounts are added.
- `export_credit` is the credit actually used.
- `demand`, `supply` and `discount` are each rounded the same way. `discount` is one amount, rounded once.
- `total` = energy - export_credit + demand + supply - discount.
'''

TARIFF = {"peak": 48, "shoulder": 31, "offpeak_first": 18, "offpeak_rest": 23, "offpeak_block_kwh": 300,
          "demand_per_kw": 1150, "demand_waiver_kwh": 100, "supply_per_day": 97, "export_per_kwh": 7,
          "holidays": ["2026-04-03", "2026-04-06", "2026-04-25"]}

files = {
    "docs/tariff_rules.md": SPEC,
    "data/tariff.json": json.dumps(TARIFF, indent=2) + "\n",
    "meter/__init__.py": "",
    "meter/periods.py": '''"""Which tariff period a half hour belongs to."""


def period(at):
    """`at`: datetime of the start of the half hour."""
    if at.weekday() >= 5:
        return "offpeak"
    if 17 <= at.hour <= 21:
        return "peak"
    if 7 <= at.hour < 17:
        return "shoulder"
    return "offpeak"
''',
    "meter/bill.py": '''"""Monthly bill. The rules are in docs/tariff_rules.md."""


def bill(readings, month, concession=False):
    raise NotImplementedError
''',
    "tests/test_bill.py": '''import unittest

from meter.bill import bill


class T(unittest.TestCase):
    def test_supply_and_one_reading(self):
        r = bill([{"start": "2026-04-01T18:00", "import_kwh": 1.0, "export_kwh": 0}], "2026-04")
        self.assertEqual(r["supply"], 30 * 97)
        self.assertGreaterEqual(r["peak_kwh"], 1.0)
''',
}

BILL = '''"""Monthly bill. The rules are in docs/tariff_rules.md."""
import calendar
import json
from collections import Counter
from datetime import datetime, timedelta
from fractions import Fraction as F
from pathlib import Path

TARIFF = json.loads((Path(__file__).resolve().parents[1] / "data/tariff.json").read_text())


def cents(x):
    return int(x + F(1, 2))


def working(at):
    return at.weekday() < 5 and at.date().isoformat() not in TARIFF["holidays"]


def key(at):
    return at.time(), working(at)


def period(at):
    if working(at):
        if 17 <= at.hour < 21:
            return "peak"
        if 7 <= at.hour < 17:
            return "shoulder"
    return "offpeak"


def bill(readings, month, concession=False):
    y, m = int(month[:4]), int(month[5:])
    days = calendar.monthrange(y, m)[1]
    latest = {}
    for r in readings:
        latest[datetime.fromisoformat(r["start"])] = r
    slots = [datetime(y, m, 1) + timedelta(minutes=30 * i) for i in range(48 * days)]
    measured, pool, export = {}, {}, F(0)
    for s in slots:
        r = latest.get(s)
        if r:
            export += max(F(0), F(str(r["export_kwh"])))
            v = r["import_kwh"]
            if v is not None and v >= 0:
                measured[s] = F(str(v))
                pool.setdefault(key(s), []).append(measured[s])
    kwh = {"peak": F(0), "shoulder": F(0), "offpeak": F(0)}
    top, estimated = F(0), 0
    gaps = Counter(s.date() for s in slots if s not in measured)
    for s in slots:
        if s in measured:
            v = measured[s]
            if period(s) == "peak" and gaps[s.date()] < 4:
                top = max(top, v)
        else:
            estimated += 1
            p = pool.get(key(s))
            v = sum(p) / len(p) if p else F(0)
        kwh[period(s)] += v
    block = TARIFF["offpeak_block_kwh"]
    energy = (cents(kwh["peak"] * TARIFF["peak"]) + cents(kwh["shoulder"] * TARIFF["shoulder"])
              + cents(min(kwh["offpeak"], block) * TARIFF["offpeak_first"])
              + cents(max(F(0), kwh["offpeak"] - block) * TARIFF["offpeak_rest"]))
    credit = cents(export * TARIFF["export_per_kwh"])
    used = min(credit, energy)
    demand = 0
    if sum(kwh.values()) >= TARIFF["demand_waiver_kwh"]:
        demand = cents(top * 2 * TARIFF["demand_per_kw"])
    supply = days * TARIFF["supply_per_day"]
    discount = cents(F(energy - used + supply, 10)) if concession else 0
    return {"peak_kwh": round(float(kwh["peak"]), 3), "shoulder_kwh": round(float(kwh["shoulder"]), 3),
            "offpeak_kwh": round(float(kwh["offpeak"]), 3), "estimated_slots": estimated, "energy": energy,
            "export_credit": used, "carried_credit": credit - used, "demand": demand, "supply": supply,
            "discount": discount, "total": energy - used + demand + supply - discount}
'''

T = Task("spec_energy", "energy metering",
         "Implement meter.bill.bill according to docs/tariff_rules.md, with the prices in data/tariff.json.",
         files, {"meter/bill.py": BILL},
         [("holidays_offpeak", "meter/bill.py", 'at.weekday() < 5 and at.date().isoformat() not in TARIFF["holidays"]',
           "at.weekday() < 5"),
          ("peak_ends_2030", "meter/bill.py", "17 <= at.hour < 21", "17 <= at.hour <= 21"),
          ("estimate_same_day_type", "meter/bill.py", "return at.time(), working(at)", "return at.time()"),
          ("suspect_day_no_demand", "meter/bill.py", " and gaps[s.date()] < 4:", ":"),
          ("demand_waived", "meter/bill.py", 'if sum(kwh.values()) >= TARIFF["demand_waiver_kwh"]:', "if True:"),
          ("concession_not_on_demand", "meter/bill.py", "cents(F(energy - used + supply, 10))",
           "cents(F(energy - used + supply + demand, 10))")])


def rd(start, imp, exp=0):
    return {"start": start, "import_kwh": imp, "export_kwh": exp}


def full(value=0.0, skip=(), month="2026-04"):
    """Every half hour of the month at `value`, except those starting with one of `skip`."""
    import calendar
    y, m = int(month[:4]), int(month[5:])
    out = []
    for d in range(1, calendar.monthrange(y, m)[1] + 1):
        for i in range(48):
            s = "%s-%02dT%02d:%02d" % (month, d, i // 2, 30 * (i % 2))
            if not (skip and s.startswith(tuple(skip))):
                out.append(rd(s, value))
    return out


def run(readings, month="2026-04", **kw):
    from meter.bill import bill
    return bill(readings, month, **kw)


# April 2026: 1st is a Wednesday; 3rd and 6th are holidays, 25th is a holiday on a Saturday: 20 working days, 10 others


@T.check("`supply_per_day` for every day of the month.")
def supply_and_keys():
    r = run(full())
    assert set(r) == {"peak_kwh", "shoulder_kwh", "offpeak_kwh", "estimated_slots", "energy", "export_credit",
                      "carried_credit", "demand", "supply", "discount", "total"}
    assert r["supply"] == 2910 and r["total"] == 2910 and r["estimated_slots"] == 0


@T.check("The entry later in the list replaces the earlier one.")
def resend_replaces():
    r = run(full() + [rd("2026-04-01T18:00", 5.0), rd("2026-04-01T18:00", 2.0)])
    assert r["peak_kwh"] == 2.0


@T.check("Readings outside the month are ignored")
def outside_month():
    r = run(full() + [rd("2026-03-31T18:00", 9.0, 9), rd("2026-05-01T18:00", 9.0, 9)])
    assert r["peak_kwh"] == 0 and r["export_credit"] + r["carried_credit"] == 0


@T.check("working days, half hours starting 17:00 up to and including 20:30")
def peak_ends_2030():
    r = run(full() + [rd("2026-04-01T17:00", 1.0), rd("2026-04-01T20:30", 2.0), rd("2026-04-01T21:00", 4.0)])
    assert r["peak_kwh"] == 3.0 and r["offpeak_kwh"] == 4.0


@T.check("working days, half hours starting 07:00 up to and including 16:30")
def shoulder_bounds():
    r = run(full() + [rd("2026-04-01T06:30", 1.0), rd("2026-04-01T07:00", 2.0), rd("2026-04-01T16:30", 4.0)])
    assert r["shoulder_kwh"] == 6.0 and r["offpeak_kwh"] == 1.0


@T.check("The day types are: working day, and non-working day (Saturdays, Sundays and holidays).")
def holidays_offpeak():
    r = run(full() + [rd("2026-04-03T18:00", 1.0), rd("2026-04-06T12:00", 2.0)])
    assert r["offpeak_kwh"] == 3.0 and r["peak_kwh"] == 0 and r["shoulder_kwh"] == 0


@T.check("A half hour is missing if it has no entry, or its (latest) `import_kwh` is null or negative.")
def missing_forms():
    r = run(full(skip=("2026-04-01T12:00",)) + [rd("2026-04-02T12:00", None), rd("2026-04-07T12:00", -1)])
    assert r["estimated_slots"] == 3 and r["shoulder_kwh"] == 0


@T.check("A missing half hour is estimated as the average import of the same time of day on the other days of the month of the")
def estimate_same_day_type():
    # May 2026 has no holidays: 21 working days, the 1st is one
    base = full(skip=("2026-05-01T12:00",), month="2026-05")
    for x in base:
        if x["start"].endswith("T12:00"):
            x["import_kwh"] = 9.0 if int(x["start"][8:10]) in (2, 3, 9, 10, 16, 17, 23, 24, 30, 31) else 1.0
    assert run(base, "2026-05")["shoulder_kwh"] == 21.0  # 20 measured working days and one estimate of 1.0


@T.check("The export of a missing half hour is taken from its entry if there is one and is not negative, otherwise 0.")
def export_of_missing():
    r = run(full() + [rd("2026-04-01T12:00", None, 3), rd("2026-04-02T12:00", None, -5)])  # both missing: of a measured one's negative export the rules say nothing
    assert r["export_credit"] + r["carried_credit"] == 21


@T.check("Offpeak is in two blocks: the first `offpeak_block_kwh` of the month's offpeak kWh cost `offpeak_first`")
def offpeak_blocks():
    r = run(full() + [rd("2026-04-04T%02d:00" % h, 40.0) for h in range(10)])
    assert r["offpeak_kwh"] == 400 and r["energy"] == 300 * 18 + 100 * 23


@T.check("on its own, half a cent going up, and the rounded amounts are added.")
def rounding_per_period():
    # 0.03125 kWh * 48 = 1.5 and 0.5 kWh * 31 = 15.5: each goes up
    r = run(full() + [rd("2026-04-01T18:00", 0.03125), rd("2026-04-01T12:00", 0.5)])
    assert r["energy"] == 2 + 16


@T.check("The demand is the highest import of any single peak half hour, in kW (kWh of the half hour times 2).")
def demand_peak_only():
    r = run(full(0.1) + [rd("2026-04-01T18:00", 2.0), rd("2026-04-01T12:00", 9.0), rd("2026-04-04T18:00", 9.0)])
    assert r["demand"] == 4600


@T.check("A day with 4 or more missing half hours is suspect: none of its half hours count for demand.")
def suspect_day_no_demand():
    gaps = tuple("2026-04-02T0%s" % t for t in ("0:00", "0:30", "1:00", "1:30"))
    base = full(0.1, skip=gaps) + [rd("2026-04-01T18:00", 2.0), rd("2026-04-02T18:00", 5.0)]
    assert run(base)["demand"] == 4600
    assert run(base + [rd(gaps[0], 0.1)])["demand"] == 11500  # 3 missing: the day counts


@T.check("A month with less than `demand_waiver_kwh` of total import pays no demand charge.")
def demand_waived():
    r = run(full() + [rd("2026-04-01T18:00", 5.0)])
    assert r["demand"] == 0


@T.check("The credit can reduce the energy charge to zero but not below; it does not reduce demand or supply charges.")
def export_credit_floor():
    r = run(full(0.1) + [rd("2026-04-01T12:00", 0.1, 10000)])
    assert r["export_credit"] == r["energy"] and r["carried_credit"] == 70000 - r["energy"]
    assert r["total"] == r["demand"] + r["supply"]


@T.check("A concession customer gets 10 % off the energy charge after the export credit, and off the supply charge.")
def concession_after_export():
    r = run(full() + [rd("2026-04-01T12:00", 10.0, 10)], concession=True)
    assert r["energy"] == 310 and r["discount"] == 315 and r["total"] == 310 - 70 + 2910 - 315


@T.check("charge is not discounted.")
def concession_not_on_demand():
    r = run(full(0.1), concession=True)
    assert r["demand"] == 230 and r["total"] == r["energy"] + 230 + 2910 - r["discount"]
    assert r["discount"] == int((r["energy"] + 2910) / 10 + 0.5)
