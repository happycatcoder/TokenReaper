import datetime

from . import Task

README = '''# payroll

Two-week payslips for hourly staff. The pay rules are in `docs/pay_rules.md`.

## `payroll.run.payslip(employee, shifts, period_start, holidays=())`

- `employee`: `{"rate": cents per hour, "union": bool, "pension_bp": int, "garnishment": cents}`.
- `shifts`: list of `(start, end, break_minutes)`; `start` and `end` are `datetime.datetime`, `break_minutes` is the
  unpaid break recorded for the shift.
- `period_start`: a `datetime.date`; `holidays`: dates.

Returns a dict; money is whole cents:

    {"minutes": {"regular": m, "time_and_half": m, "double": m}, "topup_minutes": m, "night_allowance": cents,
     "gross": cents, "deductions": {"pension": c, "social": c, "tax": c, "union": c, "garnishment": c}, "net": cents}

`minutes` counts worked minutes by the multiplier they are paid at (1, 1.5, 2); top-up minutes are only in
`topup_minutes`. Every deduction key is always present.
'''

RULES = '''# Pay rules

## Periods and shifts

- A pay period is 14 days and `period_start` must be a Monday, otherwise `ValueError` is raised.
- Its two weeks are days 1-7 and days 8-14.
- A shift belongs, with all its minutes, to the date on which it starts.
- Shifts starting outside the period are ignored.
- Shifts may be given in any order.
- A shift that does not end after it starts, or is longer than 16 hours from start to end, raises `ValueError`.
- Shifts that overlap raise `ValueError`; one may start the minute another ends.
- These `ValueError` rules apply to every shift given, also to those outside the period.

## Paid time

- A shift lasting more than 6 hours from start to end has a break of at least 30 minutes deducted, even if less was recorded.
- Otherwise the recorded break is deducted.
- Each shift's time, after the break, is rounded to the nearest 15 minutes.
- A shift whose rounded time is under 3 hours is topped up to 3 hours. Top-up minutes are paid at the plain rate and
  count toward no overtime, daily or weekly.

## Multipliers

- Daily overtime: all shifts of one date are added up in order of start; minutes beyond 8 hours are paid 1.5 times,
  beyond 12 hours 2 times.
- Every minute on a Sunday date is paid at least 1.5 times.
- Every minute on a holiday date is paid 2 times.
- Multipliers never add up or multiply: a minute gets the highest one that applies to it.
- Weekly overtime: in each week, the minutes that no other rule has raised above 1 times are added up, and those beyond
  40 hours are paid 1.5 times.

## Night allowance

- A shift that starts at 18:00 or later, or before 04:00, earns a night allowance of 160 cents for each hour of its
  rounded time (top-up excluded). Multipliers do not change the allowance.

## Gross pay

- Work pay is rate times multiplier times hours over all minutes, plus top-up, rounded to a whole cent once on the
  total; half a cent rounds up.
- Gross is work pay plus night allowance.

## Deductions

They are worked out in this order; net is gross minus all of them.

- Pension: `pension_bp` hundredths of a percent of work pay (never of the night allowance), half a cent rounds up.
- Social: 8% of the part of gross above 50000 cents, rounded down, and at most 20000 cents.
- Tax: on gross minus pension. The first 100000 cents are free, the next 150000 are taxed at 20%, the rest at 30%;
  the total tax is rounded down to a whole cent.
- Union: 1500 cents for a union member, but nothing in a period with no shift.
- Garnishment: the requested amount, but only as far as net stays at least 80000 cents; it is never negative.
'''

files = {
    "README.md": README,
    "docs/pay_rules.md": RULES,
    "payroll/__init__.py": "",
    "payroll/data/rates.json": '''{
  "daily_tiers": [[480, 1.5], [720, 2.0]],
  "sunday": 1.5,
  "holiday": 2.0,
  "weekly_minutes": 2400,
  "weekly_multiplier": 1.5,
  "night_cents_per_hour": 160,
  "call_in_minutes": 180,
  "union_cents": 1500,
  "net_floor_cents": 80000
}
''',
    "payroll/data/tax.json": '''{
  "bands": [[100000, 0], [150000, 20], [null, 30]],
  "social_over_cents": 50000,
  "social_percent": 8,
  "social_max_cents": 20000
}
''',
    "payroll/config.py": '''import json
from pathlib import Path

DATA = Path(__file__).parent / "data"
RATES = json.loads((DATA / "rates.json").read_text())
TAX = json.loads((DATA / "tax.json").read_text())
''',
    "payroll/money.py": '''"""Cent arithmetic. Whole numbers only."""


def half_up(num, den):
    return (2 * num + den) // (2 * den)
''',
    "payroll/shifts.py": '''"""Which shifts count."""
from datetime import timedelta


def validate(shifts):
    ordered = sorted(shifts)
    last_end = None
    for start, end, _ in ordered:
        if not start < end <= start + timedelta(hours=16):
            raise ValueError("bad shift")
        if last_end and start < last_end:
            raise ValueError("overlap")
        last_end = end
    return ordered


def in_period(shifts, period_start):
    end = period_start + timedelta(days=14)
    return [s for s in shifts if period_start <= s[0].date() < end]
''',
    "payroll/breaks.py": '''"""Unpaid breaks and rounding."""


def paid_minutes(start, end, recorded):
    clocked = int((end - start).total_seconds() // 60)
    # long shifts: the law says a rest is taken whether or not anyone wrote it down
    if clocked >= 360:
        recorded = max(recorded, 30)
    return (clocked - recorded + 7) // 15 * 15
''',
    "payroll/daily.py": '''"""Daily overtime."""
from .config import RATES


def split(minutes):
    """[(minutes, multiplier)] of one stretch of work."""
    (first, half), (second, double) = RATES["daily_tiers"]
    parts = [(min(minutes, first), 1.0), (max(0, min(minutes, second) - first), half), (max(0, minutes - second), double)]
    return [p for p in parts if p[0]]


def day_parts(shift_minutes):
    """One date's shifts, in order."""
    return [part for minutes in shift_minutes for part in split(minutes)]
''',
    "payroll/rates.py": '''"""Premiums of particular dates."""
from .config import RATES


def day_rate(day, holidays):
    if day in holidays:
        return RATES["holiday"]
    if day.weekday() == 6:
        return RATES["sunday"]
    return 1.0


def combine(day, tier):
    # premium days stack on top of overtime
    return day * tier
''',
    "payroll/weekly.py": '''"""Weekly overtime."""
from .config import RATES


def overtime(plain_by_week):
    """Minutes to move from 1x to 1.5x, over the whole period."""
    # a two-week period, so two weeks' worth of hours
    return max(0, sum(plain_by_week) - 2 * RATES["weekly_minutes"])
''',
    "payroll/night.py": '''"""Night allowance."""
from .config import RATES
from .money import half_up


def is_night(start):
    return start.hour >= 18 or start.hour < 4


def allowance(minutes):
    return half_up(minutes * RATES["night_cents_per_hour"], 60)
''',
    "payroll/deductions.py": '''"""Statutory and agreed deductions."""
from .config import RATES, TAX
from .money import half_up


def pension(work_pay, gross, bp):
    # pensionable pay: what the employee earns
    return half_up(gross * bp, 10000)


def social(gross):
    return min(max(0, gross - TAX["social_over_cents"]) * TAX["social_percent"] // 100, TAX["social_max_cents"])


def tax(taxable):
    total = 0
    for width, percent in TAX["bands"]:
        part = taxable if width is None else min(taxable, width)
        total += part * percent
        taxable -= part
    return total // 100


def union(member, shifts):
    return RATES["union_cents"] if member and shifts else 0
''',
    "payroll/garnishment.py": '''"""Court orders."""
from .config import RATES


def amount(requested, gross, taken):
    # the protected floor is about what somebody earns
    return max(0, min(requested, gross - RATES["net_floor_cents"]))
''',
    "payroll/run.py": '''"""Putting a payslip together."""
from datetime import timedelta

from . import daily, deductions, garnishment, night, rates, weekly
from .breaks import paid_minutes
from .config import RATES
from .money import half_up
from .shifts import in_period, validate


def payslip(employee, shifts, period_start, holidays=()):
    if period_start.weekday() != 0:
        raise ValueError("period must start on a Monday")
    shifts = in_period(validate(shifts), period_start)
    days, topup, night_minutes = {}, 0, 0
    for start, end, pause in shifts:
        minutes = paid_minutes(start, end, pause)
        days.setdefault(start.date(), []).append(minutes)
        topup += max(0, RATES["call_in_minutes"] - minutes)
        if night.is_night(start):
            night_minutes += minutes

    buckets = {1.0: 0, 1.5: 0, 2.0: 0}
    plain = [0, 0]
    weighted = 0.0
    for day, worked in days.items():
        week = (day - period_start) // timedelta(days=7)
        base = rates.day_rate(day, set(holidays))
        for minutes, tier in daily.day_parts(worked):
            mult = rates.combine(base, tier)
            weighted += minutes * mult
            buckets[1.0 if mult <= 1 else 1.5 if mult < 2 else 2.0] += minutes
            if mult == 1.0:
                plain[week] += minutes
        # everything on the clock that week counts
        plain[week] += sum(max(0, RATES["call_in_minutes"] - m) for m in worked)
    extra = weekly.overtime(plain)
    buckets[1.0] -= extra
    buckets[1.5] += extra
    weighted += extra * (RATES["weekly_multiplier"] - 1)

    rate = employee["rate"]
    work_pay = half_up(rate * int((weighted + topup) * 4), 240)
    allowance = night.allowance(night_minutes)
    gross = work_pay + allowance
    taken = {"pension": deductions.pension(work_pay, gross, employee["pension_bp"]),
             "social": deductions.social(gross)}
    taken["tax"] = deductions.tax(gross - taken["pension"])
    taken["union"] = deductions.union(employee["union"], shifts)
    taken["garnishment"] = garnishment.amount(employee["garnishment"], gross, sum(taken.values()))
    return {"minutes": {"regular": buckets[1.0], "time_and_half": buckets[1.5], "double": buckets[2.0]},
            "topup_minutes": topup, "night_allowance": allowance, "gross": gross, "deductions": taken,
            "net": gross - sum(taken.values())}
''',
    "tests/test_run.py": '''import unittest
from datetime import date, datetime

from payroll.run import payslip


class T(unittest.TestCase):
    def test_one_day(self):
        slip = payslip({"rate": 2000, "union": False, "pension_bp": 0, "garnishment": 0},
                       [(datetime(2027, 3, 2, 9), datetime(2027, 3, 2, 13), 0)], date(2027, 3, 1))
        self.assertEqual((slip["gross"], slip["net"]), (8000, 8000))
''',
}


def sub(path, *pairs):
    text = files[path]
    for a, b in pairs:
        assert a in text, a
        text = text.replace(a, b)
    return text


ref = {
    "payroll/breaks.py": sub("payroll/breaks.py", ("if clocked >= 360:", "if clocked > 360:")),
    "payroll/daily.py": sub("payroll/daily.py", ('''    return [part for minutes in shift_minutes for part in split(minutes)]''',
                                                 '''    return split(sum(shift_minutes))''')),
    "payroll/rates.py": sub("payroll/rates.py", ('''    # premium days stack on top of overtime
    return day * tier''', '''    return max(day, tier)''')),
    "payroll/weekly.py": sub("payroll/weekly.py", ('''    # a two-week period, so two weeks' worth of hours
    return max(0, sum(plain_by_week) - 2 * RATES["weekly_minutes"])''',
        '''    return sum(max(0, m - RATES["weekly_minutes"]) for m in plain_by_week)''')),
    "payroll/deductions.py": sub("payroll/deductions.py", ('''    # pensionable pay: what the employee earns
    return half_up(gross * bp''', '''    return half_up(work_pay * bp''')),
    "payroll/garnishment.py": sub("payroll/garnishment.py", ('''    # the protected floor is about what somebody earns
    return max(0, min(requested, gross - RATES''', '''    return max(0, min(requested, gross - taken - RATES''')),
    "payroll/run.py": sub("payroll/run.py", ('''        # everything on the clock that week counts
        plain[week] += sum(max(0, RATES["call_in_minutes"] - m) for m in worked)
''', "")),
}

RUN2 = '''"""Payslip, worked out minute block by minute block in quarter hours."""
from datetime import timedelta
from fractions import Fraction as F
from math import floor


def nearest(x):
    return floor(x + F(1, 2))


def payslip(employee, shifts, period_start, holidays=()):
    if period_start.isoweekday() != 1:
        raise ValueError("Monday")
    previous = None
    for s, e, _ in sorted(shifts, key=lambda x: x[0]):
        hours = (e - s) / timedelta(hours=1)
        if hours <= 0 or hours > 16 or (previous is not None and s < previous):
            raise ValueError("shift")
        previous = e
    blocks = []  # (week, date, multiplier) per paid quarter hour
    topup = nights = count = 0
    per_day = {}
    for s, e, pause in sorted(shifts, key=lambda x: x[0]):
        offset = (s.date() - period_start).days
        if offset not in range(14):
            continue
        count += 1
        length = (e - s).seconds // 60
        if length > 360 and pause < 30:
            pause = 30
        q = nearest(F(length - pause, 15))
        topup += max(0, 12 - q)
        if not 4 <= s.hour < 18:
            nights += q
        for _ in range(q):
            seen = per_day.get(offset, 0)
            per_day[offset] = seen + 1
            mult = F(2) if seen >= 48 else F(3, 2) if seen >= 32 else F(1)
            if s.date().isoweekday() == 7:
                mult = max(mult, F(3, 2))
            if s.date() in holidays:
                mult = F(2)
            blocks.append([offset // 7, offset, mult])
    for week in (0, 1):
        plain = sorted((b for b in blocks if b[0] == week and b[2] == 1), key=lambda b: b[1])
        for b in plain[160:]:
            b[2] = F(3, 2)
    rate = employee["rate"]
    work = nearest(sum((b[2] for b in blocks), F(topup)) * rate / 4)
    night = nights * 40
    gross = work + night
    d = {"pension": nearest(F(work * employee["pension_bp"], 10000))}
    d["social"] = min(20000, max(0, gross - 50000) * 8 // 100)
    base = gross - d["pension"]
    d["tax"] = floor(F(max(0, min(base, 250000) - 100000), 5) + F(3 * max(0, base - 250000), 10))
    d["union"] = 1500 if employee["union"] and count else 0
    d["garnishment"] = max(0, min(employee["garnishment"], gross - sum(d.values()) - 80000))
    by = {m: 15 * sum(b[2] == m for b in blocks) for m in (F(1), F(3, 2), F(2))}
    return {"minutes": {"regular": by[1], "time_and_half": by[F(3, 2)], "double": by[2]}, "topup_minutes": topup * 15,
            "night_allowance": night, "gross": gross, "deductions": d, "net": gross - sum(d.values())}
'''

T = Task("hard_payroll", "payroll", '''Payroll has had these complaints about the payslip code in this folder:
- Someone who worked two shifts on the same day, more than eight hours together, got no overtime.
- Someone who did 46 hours one week and 30 the next got no overtime either.
- Some Sunday and holiday hours are paid at silly rates, far above double time.
- A person with a court order took home less than the protected minimum.
Find and fix the causes, and make the payslips follow the documentation (README.md and docs/).''', files, ref, [
    ("short_break_rule_needs_more_than_six_hours", "payroll/breaks.py", "if clocked > 360:", "if clocked >= 360:"),
    ("topup_does_not_count_toward_weekly_overtime", "payroll/run.py", "    extra = weekly.overtime(plain)",
     "    plain[0] += topup\n    extra = weekly.overtime(plain)"),
    ("pension_excludes_night_allowance", "payroll/deductions.py", "half_up(work_pay * bp", "half_up(gross * bp"),
    ("garnishment_keeps_net_floor", "payroll/garnishment.py", "gross - taken - RATES", "gross - RATES"),
    ("night_shift_window", "payroll/night.py", " or start.hour < 4", ""),
    ("union_dues_need_a_shift", "payroll/deductions.py", "if member and shifts else 0", "if member else 0"),
])
T.kind = "maintenance"
T.ref2 = {"payroll/run.py": RUN2}
T.silent = ["short_break_rule_needs_more_than_six_hours", "topup_does_not_count_toward_weekly_overtime",
            "pension_excludes_night_allowance"]


def at(day, hour, minute=0):
    """Day 0 is Monday 1 March 2027."""
    return datetime.datetime(2027, 3, 1) + datetime.timedelta(days=day, hours=hour, minutes=minute)


def sh(day, hour, minutes, pause=0, minute=0):
    start = at(day, hour, minute)
    return (start, start + datetime.timedelta(minutes=minutes), pause)


def run(shifts, holidays=(), rate=2000, union=False, bp=0, garnishment=0, start=0):
    from payroll.run import payslip
    return payslip({"rate": rate, "union": union, "pension_bp": bp, "garnishment": garnishment}, shifts,
                   datetime.date(2027, 3, 1) + datetime.timedelta(days=start), [at(d, 0).date() for d in holidays])


def mins(slip):
    m = slip["minutes"]
    return m["regular"], m["time_and_half"], m["double"]


def days(n, hours=8, first=0):
    """n long days from `first`, 30 minutes break, `hours` paid each."""
    return [sh(first + i, 8, hours * 60 + 30, 30) for i in range(n)]


def bad(*a, **k):
    try:
        run(*a, **k)
    except ValueError:
        return
    raise AssertionError("no ValueError")


@T.check("`period_start` must be a Monday, otherwise `ValueError` is raised.")
def period_starts_monday():
    bad([], start=1)


@T.check("A shift belongs, with all its minutes, to the date on which it starts.")
def shift_belongs_to_start_date():
    slip = run([sh(0, 8, 300), sh(0, 20, 300)])  # second one ends on Tuesday
    assert mins(slip) == (480, 120, 0)


@T.check("Shifts starting outside the period are ignored.")
def outside_period_ignored():
    slip = run([sh(-1, 9, 240), sh(0, 9, 240), sh(13, 22, 240), sh(14, 9, 240)])
    assert slip["minutes"]["regular"] + slip["minutes"]["time_and_half"] == 480


@T.check("Shifts may be given in any order.")
def any_order():
    a = [sh(2, 9, 240), sh(1, 9, 240)]
    assert run(a)["gross"] == run(a[::-1])["gross"] == 16000


@T.check("A shift that does not end after it starts, or is longer than 16 hours from start to end, raises `ValueError`.")
def bad_shift_length():
    bad([sh(0, 9, 0)])
    bad([sh(0, 5, 961)])
    run([sh(0, 5, 960)])


@T.check("Shifts that overlap raise `ValueError`; one may start the minute another ends.")
def overlaps():
    bad([sh(0, 9, 240), sh(0, 12, 240)])
    assert mins(run([sh(0, 9, 240), sh(0, 13, 180)])) == (420, 0, 0)


@T.check("A shift lasting more than 6 hours from start to end has a break of at least 30 minutes deducted")
def long_shift_break_forced():
    assert mins(run([sh(0, 9, 420, 10)])) == (390, 0, 0)


@T.check("A shift lasting more than 6 hours from start to end")
def short_break_rule_needs_more_than_six_hours():
    assert mins(run([sh(0, 9, 360)])) == (360, 0, 0)


@T.check("Otherwise the recorded break is deducted.")
def recorded_break_deducted():
    assert mins(run([sh(0, 9, 300, 45)])) == (255, 0, 0) and mins(run([sh(0, 9, 480, 60)])) == (420, 0, 0)


@T.check("Each shift's time, after the break, is rounded to the nearest 15 minutes.")
def quarter_hour_rounding():
    assert mins(run([sh(0, 9, 247), sh(1, 9, 248)])) == (495, 0, 0)


@T.check("A shift whose rounded time is under 3 hours is topped up to 3 hours.")
def call_in_topup():
    slip = run([sh(0, 9, 60)])
    assert (slip["topup_minutes"], slip["gross"], mins(slip)) == (120, 6000, (60, 0, 0))


@T.check("Top-up minutes are paid at the plain rate")
def topup_paid_plain_on_sunday():
    assert run([sh(6, 9, 60)])["gross"] == 2000 * 3 // 2 + 4000


@T.check("count toward no overtime, daily or weekly.")
def topup_does_not_count_toward_weekly_overtime():
    slip = run(days(4, 9) + [sh(4, 9, 60)])  # 32 h plain + 4 h daily overtime + 1 h worked
    assert mins(slip) == (1980, 240, 0) and slip["topup_minutes"] == 120
    slip = run(days(5, 8) + [sh(5, 9, 60)])
    assert mins(slip) == (2400, 60, 0)


@T.check("all shifts of one date are added up in order of start; minutes beyond 8 hours are paid 1.5 times,")
def daily_overtime_over_shifts():
    assert mins(run([sh(0, 6, 300), sh(0, 14, 300)])) == (480, 120, 0)


@T.check("beyond 12 hours 2 times.")
def daily_double_time():
    assert mins(run([sh(0, 6, 870, 30)])) == (480, 240, 120)


@T.check("Every minute on a Sunday date is paid at least 1.5 times.")
def sunday_premium():
    slip = run([sh(6, 9, 240)])
    assert mins(slip) == (0, 240, 0) and slip["gross"] == 12000


@T.check("Every minute on a holiday date is paid 2 times.")
def holiday_double():
    slip = run([sh(2, 9, 240)], holidays=(2,))
    assert mins(slip) == (0, 0, 240) and slip["gross"] == 16000


@T.check("Multipliers never add up or multiply: a minute gets the highest one that applies to it.")
def multipliers_do_not_stack():
    slip = run([sh(6, 6, 870, 30)])
    assert mins(slip) == (0, 720, 120) and slip["gross"] == 2000 * 12 * 3 // 2 + 8000


@T.check("Weekly overtime: in each week,")
def weekly_overtime_per_week():
    slip = run(days(5) + days(1, 6, 5) + days(3, 8, 7))
    assert mins(slip) == (2400 + 1440, 360, 0)


@T.check("the minutes that no other rule has raised above 1 times are added up")
def premium_minutes_do_not_count_toward_weekly():
    slip = run(days(5), holidays=(0,))
    assert mins(run(days(6), holidays=(0,))) == (2400, 0, 480) and mins(slip) == (1920, 0, 480)


@T.check("A shift that starts at 18:00 or later, or before 04:00, earns a night allowance")
def night_shift_window():
    assert run([sh(0, 3, 240, minute=45)])["night_allowance"] == 640
    assert run([sh(0, 4, 240)])["night_allowance"] == 0
    assert run([sh(0, 18, 240)])["night_allowance"] == 640


@T.check("160 cents for each hour of its\n  rounded time (top-up excluded). Multipliers do not change the allowance.")
def night_allowance_on_worked_time():
    slip = run([sh(6, 20, 60)])
    assert slip["night_allowance"] == 160 and slip["gross"] == 3000 + 4000 + 160


@T.check("rounded to a whole cent once on the\n  total; half a cent rounds up.")
def work_pay_rounded_once():
    assert run([sh(0, 9, 195), sh(1, 9, 195)], rate=1002)["gross"] == 6513  # 6.5 h * 1002
    assert run([sh(0, 9, 195)], rate=1002)["gross"] == 3257  # 3256.5


@T.check("Pension: `pension_bp` hundredths of a percent of work pay")
def pension_amount():
    assert run(days(1), bp=525)["deductions"]["pension"] == 840


@T.check("(never of the night allowance)")
def pension_excludes_night_allowance():
    slip = run([sh(0, 20, 480, 30)], bp=1000)
    assert slip["deductions"]["pension"] == 1500


@T.check("Social: 8% of the part of gross above 50000 cents, rounded down, and at most 20000 cents.")
def social_contribution():
    assert run(days(4))["deductions"]["social"] == 1120
    assert run(days(5) + days(5, 8, 7), rate=20000)["deductions"]["social"] == 20000


@T.check("Tax: on gross minus pension. The first 100000 cents are free, the next 150000 are taxed at 20%, the rest at 30%;")
def tax_bands():
    slip = run(days(5) + days(5, 8, 7), rate=4000, bp=500)  # gross 320000, pension 16000
    assert slip["deductions"]["tax"] == 30000 + 16200


@T.check("Union: 1500 cents for a union member")
def union_dues():
    assert run(days(1), union=True)["deductions"]["union"] == 1500


@T.check("but nothing in a period with no shift.")
def union_dues_need_a_shift():
    assert run([sh(20, 9, 240)], union=True)["deductions"]["union"] == 0


@T.check("but only as far as net stays at least 80000 cents")
def garnishment_keeps_net_floor():
    slip = run(days(5) + days(2, 8, 7), union=True, bp=500, garnishment=50000)
    assert slip["net"] == 80000


@T.check("it is never negative.")
def garnishment_never_negative():
    slip = run(days(1), garnishment=5000)
    assert slip["deductions"]["garnishment"] == 0 and slip["net"] == 16000


@T.check("net is gross minus all of them.")
def net_is_gross_minus_deductions():
    slip = run(days(5), union=True, bp=300, garnishment=1000)
    d = slip["deductions"]
    assert set(d) == {"pension", "social", "tax", "union", "garnishment"} and d["garnishment"] == 0
    assert slip["net"] == slip["gross"] - sum(d.values())
