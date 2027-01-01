import json

from . import Task

SPEC = '''# Which appointment times may be offered

`clinic.slots.open_slots(day, provider, kind, appointments, now)` returns the start times, as sorted "HH:MM" strings,
at which an appointment of type `kind` can be booked with `provider` on `day`.

- `day`: ISO date. `now`: "YYYY-MM-DDTHH:MM", clinic local time.
- `provider`: a key of `providers` in `data/clinic.json`. `kind`: a key of `types` there.
- `appointments`: list of dicts with `provider`, `day`, `start` ("HH:MM"), `kind`, `status`
  ("booked", "cancelled" or "tentative") and, for tentative ones, `held_at` ("YYYY-MM-DDTHH:MM").

An unknown provider or type raises `ValueError`.
All times are clinic local time; daylight saving does not matter here.
Dates are written as YYYY-MM-DD.

## Opening hours

- The clinic's hours for each weekday are in `hours`. A weekday that is not listed is closed.
- A provider with `hours` of their own works those hours instead, on the weekdays listed there, and does not work
  on the other weekdays. A provider without own hours works the clinic's hours.
- A provider never works when the clinic is closed, and never outside the clinic's hours: own hours that reach
  further are cut to the clinic's.
- On the dates in `holidays` the clinic is closed.
- On the dates in `half_days` the clinic closes at 12:30 and there is no lunch break.
- Lunch (`lunch`) is not bookable.
- On the last Friday of each month the clinic closes at 15:00 for the staff meeting.

## The time grid

Appointments start on a 15 minute grid counted from the time the provider starts that day. A provider who starts at
08:10 offers 08:10, 08:25 and so on.

## Length and buffer

- Each type has `minutes` and `buffer`. The buffer is cleaning and notes time after the appointment.
- The appointment itself must end by the end of the provider's day. The buffer may run past the end of the day.
- Neither the appointment nor its buffer may overlap lunch.
- Neither the appointment nor its buffer may overlap another appointment or that appointment's buffer.
  Overlapping means sharing time: one thing may start at the very minute another ends.

## Which existing appointments block time

- Only appointments of the same provider on the same day matter.
- A cancelled appointment blocks nothing.
- A tentative appointment blocks time for 48 hours from `held_at`. After that it has expired and blocks nothing.

## Vaccines in pairs

Vaccinations are run two at a time. A `vaccine` slot is still open when exactly one vaccine appointment starts at that
same time. It does not overlap with a vaccine in any other way: a vaccine that starts at a different time blocks as
usual, and two vaccines at the same time fill the slot.

## New patients

- A `new_patient` appointment must start more than 60 minutes before the end of the provider's day.
- A provider takes at most 2 new patients per day. Cancelled and expired ones do not count.

## Notice and horizon

- A slot must start at least 120 minutes after `now`.
- A slot must be at most 90 days after the date of `now`.
- The type `urgent` needs no notice: it may start at any time that is not before `now`.
'''

CONF = {"hours": {"mon": ["08:00", "17:00"], "tue": ["08:00", "17:00"], "wed": ["08:00", "17:00"],
                  "thu": ["08:00", "19:00"], "fri": ["08:00", "17:00"]},
        "lunch": ["12:30", "13:15"],
        "holidays": ["2026-05-25", "2026-07-03"],
        "half_days": ["2026-12-24", "2026-12-31"],
        "providers": {"ng": {}, "ruiz": {"hours": {"mon": ["09:00", "13:00"], "thu": ["12:10", "20:00"],
                                                   "sat": ["09:00", "12:00"]}}},
        "types": {"checkup": {"minutes": 30, "buffer": 0}, "new_patient": {"minutes": 45, "buffer": 15},
                  "vaccine": {"minutes": 15, "buffer": 0}, "procedure": {"minutes": 60, "buffer": 30},
                  "urgent": {"minutes": 15, "buffer": 0}}}

files = {
    "docs/booking_rules.md": SPEC,
    "data/clinic.json": json.dumps(CONF, indent=2) + "\n",
    "clinic/__init__.py": "",
    "clinic/times.py": '''"""Times of day as minutes."""


def minutes(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def hhmm(t):
    return "%02d:%02d" % divmod(t, 60)


def overlaps(a, b, c, d):
    """Do [a, b] and [c, d] touch? Closed on both ends, so nothing is ever booked back to back by accident."""
    return a <= d and c <= b
''',
    "clinic/slots.py": '''"""Open appointment times. The rules are in docs/booking_rules.md."""


def open_slots(day, provider, kind, appointments, now):
    raise NotImplementedError
''',
    "tests/test_slots.py": '''import unittest

from clinic.slots import open_slots


class T(unittest.TestCase):
    def test_empty_day(self):
        got = open_slots("2026-03-03", "ng", "checkup", [], "2026-03-01T08:00")
        self.assertEqual(got[:3], ["08:00", "08:15", "08:30"])
        self.assertIn("16:30", got)

    def test_weekend_is_closed(self):
        self.assertEqual(open_slots("2026-03-08", "ng", "checkup", [], "2026-03-01T08:00"), [])
''',
}

SLOTS = '''"""Open appointment times. The rules are in docs/booking_rules.md."""
import json
from datetime import date, datetime, timedelta
from pathlib import Path

from .times import hhmm, minutes

CONF = json.loads((Path(__file__).resolve().parents[1] / "data/clinic.json").read_text())


def hit(a, b, c, d):
    return a < d and c < b


def open_slots(day, provider, kind, appointments, now):
    if provider not in CONF["providers"] or kind not in CONF["types"]:
        raise ValueError("unknown")
    d, at = date.fromisoformat(day), datetime.fromisoformat(now)
    wd = d.strftime("%a").lower()
    if wd not in CONF["hours"] or day in CONF["holidays"] or (d - at.date()).days > 90:
        return []
    opens, closes = (minutes(x) for x in CONF["hours"][wd])
    own = CONF["providers"][provider].get("hours")
    start, end = opens, closes
    if own is not None:
        if wd not in own:
            return []
        start, end = (minutes(x) for x in own[wd])
    lunch = tuple(minutes(x) for x in CONF["lunch"])
    if day in CONF["half_days"]:
        closes, lunch = minutes("12:30"), (0, 0)
    if d.weekday() == 4 and (d + timedelta(days=7)).month != d.month:
        closes = min(closes, minutes("15:00"))
    first, end = max(start, opens), min(end, closes)
    live = []
    for a in appointments:
        if a["provider"] != provider or a["day"] != day or a["status"] == "cancelled":
            continue
        if a["status"] == "tentative" and at - datetime.fromisoformat(a["held_at"]) >= timedelta(hours=48):
            continue
        live.append(a)
    if kind == "new_patient" and sum(a["kind"] == "new_patient" for a in live) >= 2:
        return []
    t_, out = CONF["types"][kind], []
    for t in range(first, end, 15):
        stop, clear = t + t_["minutes"], t + t_["minutes"] + t_["buffer"]
        when = datetime.combine(d, datetime.min.time()) + timedelta(minutes=t)
        notice = 0 if kind == "urgent" else 120
        if stop > end or when - at < timedelta(minutes=notice) or (lunch[1] and hit(t, clear, *lunch)):
            continue
        if kind == "new_patient" and t >= end - 60:
            continue
        pair, busy = 0, False
        for a in live:
            s = minutes(a["start"])
            if kind == "vaccine" and a["kind"] == "vaccine" and s == t:
                pair += 1
                continue
            o = CONF["types"][a["kind"]]
            busy = busy or hit(t, clear, s, s + o["minutes"] + o["buffer"])
        if not busy and pair < 2:
            out.append(hhmm(t))
    return out
'''

T = Task("spec_clinic", "scheduling",
         "Implement clinic.slots.open_slots from docs/booking_rules.md and data/clinic.json.",
         files, {"clinic/slots.py": SLOTS},
         [("own_hours_cut_to_clinic", "clinic/slots.py", "first, end = max(start, opens), min(end, closes)",
           "first, end = start, min(end, closes) if day in CONF['half_days'] or d.weekday() == 4 else end"),
          ("half_day", "clinic/slots.py", 'closes, lunch = minutes("12:30"), (0, 0)', 'closes = minutes("12:30")'),
          ("last_friday", "clinic/slots.py", "closes = min(closes, minutes(\"15:00\"))", "pass"),
          ("tentative_expires", "clinic/slots.py", "timedelta(hours=48):\n            continue", "timedelta(hours=48):\n            pass"),
          ("vaccines_in_pairs", "clinic/slots.py", "pair += 1\n                continue", "pair += 2\n                continue"),
          ("urgent_needs_no_notice", "clinic/slots.py", 'notice = 0 if kind == "urgent" else 120', "notice = 120")])


def slots(day="2026-03-03", provider="ng", kind="checkup", appts=(), now="2026-03-01T08:00"):
    from clinic.slots import open_slots
    return open_slots(day, provider, kind, list(appts), now)


def ap(start, kind="checkup", status="booked", day="2026-03-03", provider="ng", **kw):
    return dict(provider=provider, day=day, start=start, kind=kind, status=status, **kw)


@T.check("An unknown provider or type raises `ValueError`.")
def unknown_raises():
    for kw in ({"provider": "zed"}, {"kind": "massage"}):
        try:
            slots(**kw)
        except ValueError:
            continue
        raise AssertionError


@T.check("A provider with `hours` of their own works those hours instead")
def own_hours():
    got = slots("2026-03-02", "ruiz")
    assert got[0] == "09:00" and got[-1] == "12:00"  # 12:30 is lunch
    assert slots("2026-03-03", "ruiz") == [] and slots("2026-03-07", "ruiz") == []


@T.check("A provider never works when the clinic is closed, and never outside the clinic's hours")
def own_hours_cut_to_clinic():
    assert slots("2026-03-05", "ruiz")[-1] == "18:25"  # grid from 12:10, clinic shuts at 19:00


@T.check("Appointments start on a 15 minute grid counted from the time the provider starts that day.")
def grid_from_provider_start():
    got = slots("2026-03-05", "ruiz")
    assert got[0] == "13:25" and "13:40" in got  # 12:10 + 15 k, after lunch


@T.check("On the dates in `holidays` the clinic is closed.")
def holiday():
    assert slots("2026-05-25", now="2026-05-01T08:00") == []


@T.check("On the dates in `half_days` the clinic closes at 12:30 and there is no lunch break.")
def half_day():
    got = slots("2026-12-24", now="2026-12-01T08:00")
    assert got[-1] == "12:00"
    assert slots("2026-12-24", kind="procedure", now="2026-12-01T08:00")[-1] == "11:30"


@T.check("On the last Friday of each month the clinic closes at 15:00 for the staff meeting.")
def last_friday():
    assert slots("2026-03-27")[-1] == "14:30" and slots("2026-03-20")[-1] == "16:30"


@T.check("The appointment itself must end by the end of the provider's day. The buffer may run past the end of the day.")
def buffer_may_pass_closing():
    assert slots(kind="procedure")[-1] == "16:00"


@T.check("Neither the appointment nor its buffer may overlap lunch.")
def buffer_clear_of_lunch():
    got = slots(kind="procedure")
    assert "11:00" in got and "11:15" not in got


@T.check("Neither the appointment nor its buffer may overlap another appointment or that appointment's buffer.")
def buffers_of_both_sides():
    got = slots(kind="new_patient", appts=[ap("10:00", "procedure")])  # blocks 10:00-11:30
    assert "09:00" in got and "09:15" not in got and "11:15" not in got and "11:30" in got
    got = slots(appts=[ap("10:00")])
    assert "09:30" in got and "10:30" in got and "10:15" not in got


@T.check("Only appointments of the same provider on the same day matter.")
def other_provider_or_day():
    assert "10:00" in slots(appts=[ap("10:00", provider="ruiz"), ap("10:00", day="2026-03-04")])


@T.check("A cancelled appointment blocks nothing.")
def cancelled():
    assert "10:00" in slots(appts=[ap("10:00", status="cancelled")])


@T.check("A tentative appointment blocks time for 48 hours from `held_at`.")
def tentative_expires():
    held = ap("10:00", status="tentative", held_at="2026-02-27T07:00")
    assert "10:00" in slots(appts=[held])
    assert "10:00" not in slots(appts=[dict(held, held_at="2026-02-28T12:00")])


@T.check("A `vaccine` slot is still open when exactly one vaccine appointment starts at that")
def vaccines_in_pairs():
    assert "10:00" in slots(kind="vaccine", appts=[ap("10:00", "vaccine")])
    assert "10:00" not in slots(kind="vaccine", appts=[ap("10:00", "vaccine")] * 2)
    assert "10:00" not in slots(kind="checkup", appts=[ap("10:00", "vaccine")])
    assert "10:00" not in slots(kind="vaccine", appts=[ap("10:00", "checkup")])


@T.check("A `new_patient` appointment must start more than 60 minutes before the end of the provider's day.")
def new_patient_not_last_hour():
    assert slots(kind="new_patient")[-1] == "15:45"


@T.check("A provider takes at most 2 new patients per day. Cancelled and expired ones do not count.")
def two_new_patients():
    two = [ap("08:00", "new_patient"), ap("09:00", "new_patient")]
    assert slots(kind="new_patient", appts=two) == []
    assert slots(kind="new_patient", appts=[two[0], dict(two[1], status="cancelled")])
    assert slots(kind="checkup", appts=two)


@T.check("A slot must start at least 120 minutes after `now`.")
def notice():
    assert slots(now="2026-03-03T09:00")[0] == "11:00"
    assert slots(now="2026-03-02T23:00")[0] == "08:00"


@T.check("The type `urgent` needs no notice: it may start at any time that is not before `now`.")
def urgent_needs_no_notice():
    assert slots(kind="urgent", now="2026-03-03T09:05")[0] == "09:15"


@T.check("A slot must be at most 90 days after the date of `now`.")
def horizon():
    assert slots("2026-05-29", now="2026-02-28T08:00")  # day 90
    assert slots("2026-06-01", now="2026-02-28T08:00") == []
