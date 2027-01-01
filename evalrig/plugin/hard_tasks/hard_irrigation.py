from . import Task

README = '''# irrig

Plans a day of zone watering for one controller and one pump.

## `irrig.planner.plan(zones, weather, date, history=(), tank_l=0)`

- `zones`: list of `{"id", "kind", "area", "flow", "method", "soil", "slope", "priority", "interval_days", "source",
  "planted", "enabled"}`. `kind` is `lawn`, `beds`, `trees` or `vegetables`; `area` is m2; `flow` is whole litres a
  minute; `method` is `drip` or `spray`; `soil` is `clay`, `loam` or `sand`; `source` is `mains` or `tank`; `planted`
  is a date or `None`.
- `weather`: `{"et0", "rain", "min_temp", "wind"}` (mm, mm, degrees C, km/h).
- `date` and the dates in `history` are `"YYYY-MM-DD"`; `history` is a list of `{"date", "zone", "litres"}`.
- `tank_l`: litres now in the rain tank.

Returns `{"runs", "skipped", "total_l"}`: `runs` holds one `{"zone", "start", "minutes", "litres"}` per cycle in
start order (`start` is `"HH:MM"`), `skipped` maps a zone id to a reason, `total_l` is the litres of all runs.

How zones are planned is in docs/watering.md; drought restrictions are in docs/drought.md.
'''

WATERING = '''# Watering

## General

- Planning never changes its arguments.
- Every zone appears exactly once in the result: with its cycles in `runs`, or in `skipped` with one reason.
- When several reasons apply, the one given is the first of: `disabled`, `frost`, `rain`, `wind`, `day`, `method`,
  `lawn_ban`, `interval`, `no_need`, `budget`, `window`, `tank`.
- Bad input raises `ValueError`; two zones with the same id are bad input.
- A zone is new while fewer than 30 days have passed since it was planted.
- Water already recorded in `history` for the planning date, including manual runs, is water used that day.

## Need

- A zone's need in mm is et0 times its crop factor (lawn 0.8, beds 0.6, trees 0.5, vegetables 1.0), a quarter more
  for a new zone, less the effective rain.
- Effective rain is 80% of the forecast rain; a forecast under 2 mm counts as none.
- Minutes are need times area, divided by flow times efficiency (drip 0.9, spray 0.6), rounded up to a whole minute
  (a result within 0.000001 of a whole number counts as that number).
- A zone that needs fewer than 3 minutes is not watered (`no_need`).
- Litres are minutes times flow.

## Skips

- `disabled`: the zone is not enabled.
- `frost`: the minimum temperature is below 2 degrees; nothing is watered.
- `rain`: forecast rain of 6 mm or more cancels the day.
- `wind`: spray zones are not watered when the wind is over 20 km/h.
- `interval`: a zone is not watered again until `interval_days` (at least 1) after the last day it got water.
- `tank`: a tank zone is watered only if the water left in the tank covers its whole run.

## Schedule

- Zones are taken by priority (1 first), then by id.
- A cycle lasts at most 10 minutes on clay, 15 on loam and 20 on sand, half that (rounded down) on a slope.
- A run is split into full cycles and a remainder. No cycle is shorter than 3 minutes: a shorter remainder is made up
  to 3 by taking from the cycle before.
- There are 30 minutes of soaking between the cycles of a zone.
- One pump: the next zone starts when the previous zone's last cycle ends. The first starts at 05:00.
'''

DROUGHT = '''# Drought restrictions

`irrig.drought.restricted_plan(zones, weather, date, restriction, history=(), tank_l=0)` plans a day under the city's
restrictions. `restriction` is `{"stage", "budget_l", "house_number"}`: stage 1, 2 or 3, a whole number of litres of
mains water allowed for the day, and the address. A stage outside 1 to 3 or a negative budget is bad input. It returns
what `plan` returns.

## Scope

Restrictions govern mains water only. Tank zones are planned by the ordinary rules, without any restriction on this
page, except that under restrictions they are scheduled after all mains zones.
They share that day, which starts at 00:00 even when no mains zone runs.

## Restrictions on mains zones

- Watering days: odd house numbers water on odd days of the month, even numbers on even days (`day`). Nobody waters
  on the 31st.
- From stage 2 spray zones may not be watered (`method`).
- At stage 3 lawns may not be watered (`lawn_ban`).
- Lawn need is cut by 20% at stage 1 and by 40% at stage 2; beds need is cut by 30% from stage 2. Trees and
  vegetables are never cut.
- A cut applies to the need left after effective rain.
- From stage 2 forecast rain of 4 mm or more cancels the day (`rain`).
- From stage 2 every `interval_days` is doubled.
- New zones are exempt from the watering days, the cuts and the doubled intervals, and from nothing else.
  That includes the 31st: new zones may water then.

## Budget

- The day's mains litres, those already used included, stay within `budget_l`.
- Water recorded for a zone id that is not in `zones` counts as mains water.
- The budget goes to new zones first, then in the usual order; the zones are also watered in that order.
- A zone whose full run no longer fits the budget gets as many whole minutes as do fit, split into cycles as usual.
  If that is fewer than 3 minutes it is skipped (`budget`), and later zones may still use what is left.

## Night window

- Under restrictions the day starts at 00:00 instead of 05:00.
- A mains zone whose last cycle would end after 07:00 is not watered (`window`). It is not shortened to fit, it uses
  no budget and takes no time, and later zones may still be watered.
'''

PLANNER = '''"""An ordinary day."""
from . import history as past
from . import need, schedule
from .zones import check

RAIN_SKIP = 6


def weather_reason(zone, weather, rain_skip=RAIN_SKIP):
    """The reason the zone cannot run at all today, or None."""
    if not zone["enabled"]:
        return "disabled"
    if weather["min_temp"] < 2:
        return "frost"
    if weather["rain"] >= rain_skip:
        return "rain"
    if zone["method"] == "spray" and weather["wind"] > 20:
        return "wind"
    return None


def plan(zones, weather, date, history=(), tank_l=0):
    check(zones)
    runs, skipped, clock = [], {}, 5 * 60
    for zone in sorted(zones, key=lambda z: (z["priority"], z["id"])):
        why = weather_reason(zone, weather)
        if why is None and past.too_soon(history, zone, date, zone["interval_days"]):
            why = "interval"
        minutes = 0 if why else need.minutes(zone, weather, date)
        if why is None and minutes < 3:
            why = "no_need"
        if why is None and zone["source"] == "tank":
            if minutes * zone["flow"] > tank_l:
                why = "tank"
            else:
                tank_l -= minutes * zone["flow"]
        if why:
            skipped[zone["id"]] = why
            continue
        new_runs, clock = schedule.place(zone, minutes, clock)
        runs += new_runs
    return {"runs": runs, "skipped": skipped, "total_l": sum(r["litres"] for r in runs)}
'''

NEED = '''"""How much water a zone wants."""
import math

from .zones import is_new

CROP = {"lawn": 0.8, "beds": 0.6, "trees": 0.5, "vegetables": 1.0}
EFFICIENCY = {"drip": 0.9, "spray": 0.6}


def effective_rain(mm):
    return 0.8 * mm if mm >= 2 else 0.0


def millimetres(zone, weather, date):
    need = weather["et0"] * CROP[zone["kind"]]
    if is_new(zone, date):
        need *= 1.25
    return max(0.0, need - effective_rain(weather["rain"]))


def to_minutes(zone, mm):
    return math.ceil(mm * zone["area"] / (zone["flow"] * EFFICIENCY[zone["method"]]) - 1e-6)


def minutes(zone, weather, date):
    return to_minutes(zone, millimetres(zone, weather, date))
'''

SCHEDULE = '''"""Cycle and soak."""
CYCLE = {"clay": 10, "loam": 15, "sand": 20}
SOAK = 30


def cycles(minutes, longest):
    full, rest = divmod(minutes, longest)
    out = [longest] * full
    if rest:
        if rest < 3 and out:
            out[-1] -= 3 - rest
            rest = 3
        out.append(rest)
    return out


def place(zone, minutes, clock):
    """The runs of one zone from `clock` (minutes after midnight), and the time the pump is free again."""
    longest = CYCLE[zone["soil"]]
    if zone["slope"]:
        longest //= 2
    runs = []
    for i, length in enumerate(cycles(minutes, longest)):
        if i:
            clock += SOAK
        runs.append({"zone": zone["id"], "start": "%02d:%02d" % divmod(clock, 60), "minutes": length,
                     "litres": length * zone["flow"]})
        clock += length
    return runs, clock
'''

files = {
    "README.md": README, "docs/watering.md": WATERING, "docs/drought.md": DROUGHT,
    "irrig/__init__.py": "",
    "irrig/planner.py": PLANNER, "irrig/need.py": NEED, "irrig/schedule.py": SCHEDULE,
    "irrig/zones.py": '''"""Zone records."""
from datetime import date as day


def check(zones):
    ids = [z["id"] for z in zones]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate zone id")


def is_new(zone, date):
    planted = zone.get("planted")
    return bool(planted) and (day.fromisoformat(date) - day.fromisoformat(planted)).days < 30
''',
    "irrig/history.py": '''"""What the zones have had."""
from datetime import date as day


def last_watered(history, zone_id, date):
    """The last day up to `date` on which the zone got water, or None."""
    days = [h["date"] for h in history if h["zone"] == zone_id and h["date"] <= date and h["litres"] > 0]
    return max(days) if days else None


def too_soon(history, zone, date, interval):
    last = last_watered(history, zone["id"], date)
    return last is not None and (day.fromisoformat(date) - day.fromisoformat(last)).days < interval


def used_on(history, date):
    """All litres recorded for the day."""
    return sum(h["litres"] for h in history if h["date"] == date)
''',
    "tests/test_planner.py": '''import unittest

from irrig.planner import plan

ZONE = {"id": "z", "kind": "beds", "area": 30, "flow": 10, "method": "drip", "soil": "loam", "slope": False,
        "priority": 1, "interval_days": 1, "source": "mains", "planted": None, "enabled": True}


class T(unittest.TestCase):
    def test_a_day(self):
        got = plan([ZONE], {"et0": 5.0, "rain": 0, "min_temp": 10, "wind": 0}, "2027-07-05")
        self.assertEqual(got["runs"], [{"zone": "z", "start": "05:00", "minutes": 10, "litres": 100}])
''',
}

DR = '''"""A day under drought restrictions."""
from . import history as past
from . import need, schedule
from .planner import RAIN_SKIP, weather_reason
from .zones import check, is_new

LAWN = {1: 0.8, 2: 0.6, 3: 0.6}
BEDS = {1: 1.0, 2: 0.7, 3: 0.7}
WINDOW_END = 7 * 60


def restricted_plan(zones, weather, date, restriction, history=(), tank_l=0):
    check(zones)
    stage, budget = restriction["stage"], restriction["budget_l"]
    if stage not in (1, 2, 3) or budget < 0:
        raise ValueError("bad restriction")
    day = int(date[-2:])
    my_day = day != 31 and day % 2 == restriction["house_number"] % 2
    tank = {z["id"] for z in zones if z["source"] == "tank"}
    budget -= sum(h["litres"] for h in history if h["date"] == date and h["zone"] not in tank)

    def order(z):
        mains = z["source"] == "mains"
        return (not mains, not (mains and is_new(z, date)), z["priority"], z["id"])

    runs, skipped, clock = [], {}, 0
    for zone in sorted(zones, key=order):
        mains = zone["source"] == "mains"
        new = is_new(zone, date)
        why = weather_reason(zone, weather, 4 if mains and stage >= 2 else RAIN_SKIP)
        if why is None and mains:
            if not my_day and not new:
                why = "day"
            elif stage >= 2 and zone["method"] == "spray":
                why = "method"
            elif stage == 3 and zone["kind"] == "lawn":
                why = "lawn_ban"
        if why is None:
            interval = zone["interval_days"] * (2 if mains and stage >= 2 and not new else 1)
            if past.too_soon(history, zone, date, interval):
                why = "interval"
        minutes = 0
        if why is None:
            mm = need.millimetres(zone, weather, date)
            if mains and not new:
                mm *= {"lawn": LAWN[stage], "beds": BEDS[stage]}.get(zone["kind"], 1.0)
            minutes = need.to_minutes(zone, mm)
            if minutes < 3:
                why = "no_need"
        if why is None and mains:
            minutes = min(minutes, max(0, budget) // zone["flow"])
            if minutes < 3:
                why = "budget"
        if why is None:
            new_runs, end = schedule.place(zone, minutes, clock)
            if mains and end > WINDOW_END:
                why = "window"
            elif not mains and minutes * zone["flow"] > tank_l:
                why = "tank"
        if why:
            skipped[zone["id"]] = why
            continue
        if mains:
            budget -= minutes * zone["flow"]
        else:
            tank_l -= minutes * zone["flow"]
        runs += new_runs
        clock = end
    return {"runs": runs, "skipped": skipped, "total_l": sum(r["litres"] for r in runs)}
'''

ref = {"irrig/drought.py": DR}

ref2 = {"irrig/drought.py": '''import calendar
import datetime
from fractions import Fraction
from math import ceil

from . import schedule
from .zones import check, is_new

CROP = dict(lawn="0.8", beds="0.6", trees="0.5", vegetables="1")


def restricted_plan(zones, weather, date, restriction, history=(), tank_l=0):
    check(zones)
    stage = restriction["stage"]
    if stage < 1 or stage > 3 or restriction["budget_l"] < 0:
        raise ValueError(restriction)
    today = datetime.date.fromisoformat(date)
    exact = lambda x: Fraction(str(x))
    tanks = [z for z in zones if z["source"] != "mains"]
    mains = [z for z in zones if z["source"] == "mains"]
    mains.sort(key=lambda z: (0 if is_new(z, date) else 1, z["priority"], z["id"]))
    tanks.sort(key=lambda z: (z["priority"], z["id"]))
    tank_ids = {z["id"] for z in tanks}
    left = {True: restriction["budget_l"], False: tank_l}
    for h in history:
        if h["date"] == date and h["zone"] not in tank_ids:
            left[True] -= h["litres"]

    def minutes_for(z, city, young):
        rain = exact(weather["rain"])
        mm = exact(weather["et0"]) * Fraction(CROP[z["kind"]]) * (Fraction(5, 4) if young else 1)
        mm = max(mm - (rain * 4 / 5 if rain >= 2 else 0), 0)
        if city and not young:
            if z["kind"] == "lawn":
                mm *= Fraction(4, 5) if stage == 1 else Fraction(3, 5)
            if z["kind"] == "beds" and stage > 1:
                mm *= Fraction(7, 10)
        return ceil(mm * exact(z["area"]) / (z["flow"] * Fraction("0.9" if z["method"] == "drip" else "0.6")))

    def decide(z, city, clock):
        young = is_new(z, date)
        strict = city and stage > 1
        if not z["enabled"]:
            return "disabled"
        if weather["min_temp"] < 2:
            return "frost"
        if weather["rain"] >= (4 if strict else 6):
            return "rain"
        if weather["wind"] > 20 and z["method"] == "spray":
            return "wind"
        if city and not young and (today.day == 31 or (today.day - restriction["house_number"]) % 2):
            return "day"
        if strict and z["method"] == "spray":
            return "method"
        if city and stage == 3 and z["kind"] == "lawn":
            return "lawn_ban"
        gap = z["interval_days"] * (2 if strict and not young else 1)
        for h in history:
            if h["zone"] == z["id"] and h["litres"] and h["date"] <= date:
                if (today - datetime.date.fromisoformat(h["date"])).days < gap:
                    return "interval"
        n = minutes_for(z, city, young)
        if n < 3:
            return "no_need"
        if city:
            n = min(n, left[True] // z["flow"])
            if n < 3:
                return "budget"
        runs, end = schedule.place(z, n, clock)
        if city and end > 420:
            return "window"
        if not city and n * z["flow"] > left[False]:
            return "tank"
        return runs, end

    result = {"runs": [], "skipped": {}, "total_l": 0}
    clock = 0
    for city, group in ((True, mains), (False, tanks)):
        for z in group:
            got = decide(z, city, clock)
            if isinstance(got, str):
                result["skipped"][z["id"]] = got
                continue
            runs, clock = got
            used = sum(r["litres"] for r in runs)
            left[city] -= used
            result["total_l"] += used
            result["runs"].extend(runs)
    return result
'''}

PROMPT = '''The city has introduced water restrictions. Add a restricted day plan to this watering planner:
`irrig.drought.restricted_plan(zones, weather, date, restriction, history=(), tank_l=0)`, described in
docs/drought.md. Everything the planner normally does still holds unless that page changes it.'''

T = Task("hard_irrigation", "irrigation control", PROMPT, files, ref, [
    ("no_water_on_31st", "irrig/drought.py", "day != 31 and ", ""),
    ("cut_applies_after_rain", "irrig/drought.py",
     '''            mm = need.millimetres(zone, weather, date)
            if mains and not new:
                mm *= {"lawn": LAWN[stage], "beds": BEDS[stage]}.get(zone["kind"], 1.0)
''', '''            factor = {"lawn": LAWN[stage], "beds": BEDS[stage]}.get(zone["kind"], 1.0) if mains and not new else 1.0
            gross = weather["et0"] * need.CROP[zone["kind"]] * (1.25 if new else 1) * factor
            mm = max(0.0, gross - need.effective_rain(weather["rain"]))
'''),
    ("manual_tank_water_not_counted", "irrig/drought.py", ' and h["zone"] not in tank', ""),
    ("new_zones_get_budget_first", "irrig/drought.py", "not (mains and is_new(z, date)), ", ""),
    ("tank_zones_after_mains", "irrig/drought.py", "return (not mains, ", "return ("),
    ("tank_zone_rain_threshold", "irrig/drought.py", "4 if mains and stage >= 2 else", "4 if stage >= 2 else"),
    ("new_zone_interval_not_doubled", "irrig/drought.py", "stage >= 2 and not new else 1", "stage >= 2 else 1"),
    ("window_zone_uses_no_budget", "irrig/drought.py",
     '''                why = "window"
''', '''                why = "window"
                budget -= minutes * zone["flow"]
''')])
T.kind, T.ref2, T.silent = "extension", ref2, []


def zone(i="a", **over):
    return {"id": i, "kind": "vegetables", "area": 20, "flow": 10, "method": "drip", "soil": "sand", "slope": False,
            "priority": 1, "interval_days": 1, "source": "mains", "planted": None, "enabled": True, **over}


# with et0 5 and area 20 a drip vegetable zone needs 11.1 -> 12 minutes, 120 litres
def sky(**over):
    return {"et0": 5.0, "rain": 0, "min_temp": 10, "wind": 0, **over}


def big(i="a", **over):
    """A lawn that needs 4 mm * 180 / 9 = 80 minutes before any cut."""
    return zone(i, **{"kind": "lawn", "area": 180, **over})


DATE = "2027-07-05"  # odd


def dry(zones, stage=1, budget=100000, house=7, date=DATE, history=(), tank=0, **weather):
    from irrig.drought import restricted_plan
    return restricted_plan(zones, sky(**weather), date, {"stage": stage, "budget_l": budget, "house_number": house},
                           history, tank)


def mins(got, i="a"):
    return sum(r["minutes"] for r in got["runs"] if r["zone"] == i)


def used(date, zone_id="a", litres=50):
    return {"date": date, "zone": zone_id, "litres": litres}


def usual(zones, history=(), tank=0, **weather):
    from irrig.planner import plan
    return plan(zones, sky(**weather), DATE, history, tank)


@T.check("Minutes are need times area, divided by flow times efficiency (drip 0.9, spray 0.6), rounded up")
def ordinary_minutes():
    assert mins(usual([zone()])) == 12


@T.check("No cycle is shorter than 3 minutes: a shorter remainder is made up\n  to 3")
def ordinary_cycles():
    got = usual([zone(soil="clay", area=19)])  # 11 minutes
    assert [(r["start"], r["minutes"]) for r in got["runs"]] == [("05:00", 8), ("05:38", 3)], got


@T.check("forecast rain of 6 mm or more cancels the day.")
def ordinary_rain_skip():
    assert usual([zone()], rain=6)["skipped"] == {"a": "rain"}


@T.check("a tank zone is watered only if the water left in the tank covers its whole run.")
def ordinary_tank():
    assert usual([zone(source="tank")], tank=119)["skipped"] == {"a": "tank"}


@T.check("odd house numbers water on odd days of the month, even numbers on even days (`day`).")
def watering_days():
    assert dry([zone()], house=8)["skipped"] == {"a": "day"}
    assert mins(dry([zone()], house=8, date="2027-07-06")) == 12


@T.check("Nobody waters\n  on the 31st.")
def no_water_on_31st():
    assert dry([zone()], date="2027-07-31")["skipped"] == {"a": "day"}


@T.check("New zones are exempt from the watering days, the cuts and the doubled intervals")
def new_zone_any_day():
    assert mins(dry([zone(planted="2027-07-01")], house=8)) > 0


@T.check("a quarter more\n  for a new zone")
def new_zone_needs_more():
    assert mins(dry([zone(planted="2027-07-01")])) == 14


@T.check("A zone is new while fewer than 30 days have passed since it was planted.")
def thirty_days_old_is_not_new():
    assert dry([zone(planted="2027-06-05")], house=8)["skipped"] == {"a": "day"}


@T.check("From stage 2 spray zones may not be watered (`method`).")
def spray_banned_from_stage_2():
    assert dry([zone(method="spray")], stage=2)["skipped"] == {"a": "method"}
    assert mins(dry([zone(method="spray")], stage=1)) > 0


@T.check("At stage 3 lawns may not be watered (`lawn_ban`).")
def lawn_banned_at_stage_3():
    assert dry([zone(kind="lawn")], stage=3)["skipped"] == {"a": "lawn_ban"}


@T.check("from nothing else.")
def new_lawn_still_banned():
    assert dry([zone(kind="lawn", planted="2027-07-01")], stage=3)["skipped"] == {"a": "lawn_ban"}


@T.check("Lawn need is cut by 20% at stage 1 and by 40% at stage 2")
def lawn_cuts():
    z = zone(kind="lawn", area=50)  # 23 minutes uncut
    assert (mins(dry([z], stage=1)), mins(dry([z], stage=2))) == (18, 14)


@T.check("beds need is cut by 30% from stage 2.")
def beds_cut():
    z = zone(kind="beds", area=50)  # 17 minutes uncut
    assert (mins(dry([z], stage=1)), mins(dry([z], stage=2)), mins(dry([z], stage=3))) == (17, 12, 12)


@T.check("Trees and\n  vegetables are never cut.")
def trees_and_vegetables_never_cut():
    got = dry([zone("a"), zone("t", kind="trees", area=40)], stage=3)
    assert (mins(got), mins(got, "t")) == (12, 12), got


@T.check("A cut applies to the need left after effective rain.")
def cut_applies_after_rain():
    # (4 - 2.4) * 0.6 = 0.96 mm -> 6 minutes; cutting first would leave nothing
    assert mins(dry([zone(kind="lawn", area=50)], stage=2, rain=3)) == 6


@T.check("New zones are exempt from the watering days, the cuts and the doubled intervals")
def new_zone_not_cut():
    assert mins(dry([zone(kind="lawn", area=50, planted="2027-07-01")], stage=2)) == 28


@T.check("From stage 2 forecast rain of 4 mm or more cancels the day (`rain`).")
def stage_2_rain_threshold():
    assert dry([zone()], stage=2, rain=4)["skipped"] == {"a": "rain"}
    assert mins(dry([zone()], stage=1, rain=4)) > 0


@T.check("From stage 2 every `interval_days` is doubled.")
def interval_doubled():
    h = [used("2027-07-03")]
    z = zone(interval_days=2)
    assert dry([z], stage=2, history=h)["skipped"] == {"a": "interval"}
    assert mins(dry([z], stage=1, history=h)) == 12


@T.check("New zones are exempt from the watering days, the cuts and the doubled intervals")
def new_zone_interval_not_doubled():
    assert mins(dry([zone(interval_days=2, planted="2027-07-01")], stage=2, history=[used("2027-07-03")])) > 0


@T.check("Under restrictions the day starts at 00:00 instead of 05:00.")
def starts_at_midnight():
    assert dry([zone()])["runs"][0]["start"] == "00:00"


@T.check("A mains zone whose last cycle would end after 07:00 is not watered (`window`).")
def long_zone_misses_window():
    got = dry([zone(kind="trees", area=800, soil="clay")])  # 223 minutes and 22 soaks
    assert got["skipped"] == {"a": "window"} and got["runs"] == [], got


@T.check("It is not shortened to fit, it uses\n  no budget")
def window_zone_uses_no_budget():
    got = dry([zone(kind="trees", area=800, soil="clay"), zone("b", priority=2)], budget=2300)
    assert got["skipped"] == {"a": "window"} and mins(got, "b") == 12, got


@T.check("and takes no time, and later zones may still be watered.")
def window_zone_takes_no_time():
    got = dry([zone(kind="trees", area=800, soil="clay"), zone("b", priority=2)])
    assert [(r["zone"], r["start"]) for r in got["runs"]] == [("b", "00:00")], got


@T.check("A zone whose full run no longer fits the budget gets as many whole minutes as do fit")
def budget_shortens_run():
    got = dry([zone()], budget=75)
    assert mins(got) == 7 and got["total_l"] == 70, got


@T.check("split into cycles as usual.")
def shortened_run_is_cycled():
    got = dry([zone(soil="clay")], budget=115)  # 11 minutes
    assert [r["minutes"] for r in got["runs"]] == [8, 3], got


@T.check("If that is fewer than 3 minutes it is skipped (`budget`), and later zones may still use what is left.")
def budget_leftover_goes_on():
    got = dry([zone("a", flow=10), zone("b", priority=2, flow=5, area=10)], budget=29)
    assert got["skipped"] == {"a": "budget"} and mins(got, "b") == 5, got


@T.check("The day's mains litres, those already used included, stay within `budget_l`.")
def budget_shared_between_zones():
    got = dry([zone("b", priority=2), zone("a")], budget=170)
    assert (mins(got, "a"), mins(got, "b")) == (12, 5), got


@T.check("The day's mains litres, those already used included, stay within `budget_l`.")
def manual_water_today_counts():
    got = dry([zone("b"), zone("x", enabled=False)], budget=150,
              history=[used(DATE, "x", 100), used("2027-07-04", "x", 1000)])
    assert mins(got, "b") == 5, got


@T.check("Restrictions govern mains water only.")
def manual_tank_water_not_counted():
    got = dry([zone("b"), zone("t", source="tank", priority=2)], budget=150,
              history=[used(DATE, "t", 100)], tank=1000)
    assert mins(got, "b") == 12, got


@T.check("The budget goes to new zones first, then in the usual order")
def new_zones_get_budget_first():
    got = dry([zone("a"), zone("b", priority=2, planted="2027-07-01")], budget=140)
    assert mins(got, "b") == 14 and got["skipped"] == {"a": "budget"}, got


@T.check("Restrictions govern mains water only.")
def tank_zone_unrestricted():
    got = dry([zone(kind="lawn", method="spray", source="tank")], stage=3, house=8, budget=0, tank=1000)
    assert mins(got) == 14, got


@T.check("except that under restrictions they are scheduled after all mains zones.")
def tank_zones_after_mains():
    got = dry([zone("a", source="tank"), zone("b", priority=2)], tank=1000)
    assert [(r["zone"], r["start"]) for r in got["runs"]] == [("b", "00:00"), ("a", "00:12")], got


@T.check("Tank zones are planned by the ordinary rules")
def tank_zone_rain_threshold():
    got = dry([zone(source="tank", area=100)], stage=2, rain=4, tank=1000)
    assert mins(got) > 0, got


@T.check("a tank zone is watered only if the water left in the tank covers its whole run.")
def tank_limit_still_applies():
    got = dry([zone("a", source="tank"), zone("b", source="tank", priority=2)], tank=200)
    assert mins(got) == 12 and got["skipped"] == {"b": "tank"}, got


@T.check("`wind`: spray zones are not watered when the wind is over 20 km/h.")
def wind_still_applies():
    assert dry([zone(method="spray")], wind=25)["skipped"] == {"a": "wind"}


@T.check("the minimum temperature is below 2 degrees; nothing is watered.")
def frost_still_applies():
    got = dry([zone("a"), zone("t", source="tank", planted="2027-07-01")], tank=1000, min_temp=1)
    assert got["skipped"] == {"a": "frost", "t": "frost"}, got


@T.check("half that (rounded down) on a slope.")
def slope_halves_cycles():
    got = dry([zone(soil="loam", slope=True)])
    assert [r["minutes"] for r in got["runs"]] == [7, 5], got


@T.check("When several reasons apply, the one given is the first of:")
def first_reason_given():
    z = [zone("a", method="spray", kind="lawn"), zone("b", method="spray"), zone("c", kind="lawn", enabled=False)]
    got = dry(z, stage=3, house=8)
    assert got["skipped"] == {"a": "day", "b": "day", "c": "disabled"}, got
    got = dry([zone("a", method="spray", kind="lawn")], stage=3, budget=0)
    assert got["skipped"] == {"a": "method"}, got


@T.check("A stage outside 1 to 3 or a negative budget is bad input.")
def bad_restriction_rejected():
    for stage, budget in ((0, 10), (4, 10), (1, -1)):
        try:
            dry([zone()], stage=stage, budget=budget)
        except ValueError:
            continue
        raise AssertionError((stage, budget))


@T.check("two zones with the same id are bad input.")
def duplicate_ids_rejected():
    try:
        dry([zone(), zone()])
    except ValueError:
        return
    raise AssertionError("accepted")


@T.check("Planning never changes its arguments.")
def arguments_unchanged():
    import copy
    zones = [zone("b", source="tank"), zone("a")]
    history = [used("2027-07-01")]
    before = copy.deepcopy((zones, history))
    dry(zones, history=history, tank=500)
    assert (zones, history) == before


@T.check("`total_l` is the litres of all runs.")
def total_includes_tank_water():
    got = dry([zone("a"), zone("b", source="tank")], tank=1000)
    assert got["total_l"] == 240 and sum(r["litres"] for r in got["runs"]) == 240, got
