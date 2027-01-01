import json

from . import Task

SPEC = '''# Door decisions

`access.decide.decide(badge_id, door_id, when, log, site)` returns `(allowed, reason)`: whether the badge may open the
door at `when` ("YYYY-MM-DDTHH:MM"), and a reason code.

- `site` has the form of `data/site.json`.
- `log` is the list of earlier events, oldest first: dicts with `time`, `badge`, `door` and `allowed` (bool). Events
  later than `when` never occur.

## Site data

- `badges`: id -> `role` ("staff", "visitor" or "security"), `groups`, `expires` (date), and optionally `revoked` and
  `certificates` (name -> expiry date).
- `groups`: name -> `zones`, `schedule`, and optionally `includes` (other groups). A member of a group also has
  everything the included groups give, to any depth. Each group's zones go with that group's own schedule.
- `schedules`: name -> weekday (`mon` to `sun`, or `holiday`) -> list of `["HH:MM", "HH:MM"]` windows.
- `doors`: id -> `zone` (the zone it leads into), `direction` ("in" or "out"), and optionally `requires` (a
  certificate name).
- `zones`: name -> optionally `capacity`.

## Schedules

- A window includes its start time and excludes its end time.
- A window whose end is not later than its start crosses midnight. The whole window belongs to the day it starts on:
  `["22:00", "06:00"]` under `fri` covers Saturday 05:00.
- On a date in `holidays` the `holiday` entry is used instead of the weekday. A schedule with no entry for a day has no
  window that day.

## Presence

A badge is inside a zone when its latest allowed event at any door of that zone was at an `in` door, and that event is
less than 12 hours old. Denied events never change presence.

## Decision

The checks run in this order; the first that fails gives the reason.

1. `UNKNOWN_BADGE`, `UNKNOWN_DOOR`.
2. `REVOKED`: the badge has `revoked` true.
3. `EXPIRED`: `when` is after the `expires` date. The badge works through the whole of that date.
4. `LOCKED_OUT`: see below.

Doors with direction `out` then open at once with reason `OK`: nobody is kept in. Nothing below applies to them.

5. `LOCKDOWN`: `site.lockdown` is true and the role is not `security`.
6. `NO_ZONE`: none of the badge's groups, included ones too, has the door's zone.
7. `OFF_SCHEDULE`: groups have the zone, but none of them has a window open at `when`.
8. `NO_CERTIFICATE`: the door requires a certificate that the badge lacks, or that has expired. Like a badge, a
   certificate works through the whole of its expiry date.
9. `ALREADY_INSIDE`: the badge is already inside that zone (anti-passback).
10. `NEEDS_ESCORT`: a visitor may enter only when a staff or security badge had an allowed event at the same door within
    the last 5 minutes (5 minutes exactly still counts) and is inside that zone.
11. `ZONE_FULL`: the zone has a `capacity` and that many badges are already inside. Security badges are never kept out
    by this and still count towards the number inside.

Otherwise the reason is `OK`.

## Lockout

Three denied events of one badge, at any doors, within 5 minutes (first and third at most 5 minutes apart) lock that
badge for 15 minutes from the third. Denied events during a lockout, the `LOCKED_OUT` ones themselves, do not count
towards a new lockout and do not extend the current one. The badge is free again when 15 minutes have passed exactly.
Security badges are never locked out.
'''

SITE = {"lockdown": False, "holidays": ["2026-05-01"],
        "badges": {"s1": {"role": "staff", "groups": ["lab"], "expires": "2026-12-31",
                          "certificates": {"biosafety": "2026-03-31"}},
                   "s2": {"role": "staff", "groups": ["office"], "expires": "2026-12-31"},
                   "v1": {"role": "visitor", "groups": ["office"], "expires": "2026-06-30"},
                   "g1": {"role": "security", "groups": ["guard"], "expires": "2026-12-31"},
                   "old": {"role": "staff", "groups": ["office"], "expires": "2026-12-31", "revoked": True}},
        "groups": {"office": {"zones": ["lobby", "offices"], "schedule": "day"},
                   "lab": {"zones": ["labs"], "schedule": "long", "includes": ["office"]},
                   "guard": {"zones": ["server"], "schedule": "always", "includes": ["lab"]}},
        "schedules": {"day": {d: [["08:00", "18:00"]] for d in ("mon", "tue", "wed", "thu", "fri")},
                      "long": {"mon": [["07:00", "22:00"]], "tue": [["07:00", "22:00"]], "wed": [["07:00", "22:00"]],
                               "thu": [["07:00", "22:00"]], "fri": [["07:00", "22:00"], ["23:00", "02:00"]],
                               "holiday": [["10:00", "14:00"]]},
                      "always": {d: [["00:00", "00:00"]] for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun",
                                                                    "holiday")}},
        "doors": {"front": {"zone": "lobby", "direction": "in"}, "front-out": {"zone": "lobby", "direction": "out"},
                  "lab-a": {"zone": "labs", "direction": "in", "requires": "biosafety"},
                  "lab-b": {"zone": "labs", "direction": "in"}, "lab-out": {"zone": "labs", "direction": "out"},
                  "office": {"zone": "offices", "direction": "in"}, "rack": {"zone": "server", "direction": "in"}},
        "zones": {"lobby": {}, "offices": {"capacity": 2}, "labs": {}, "server": {}}}

files = {
    "docs/door_rules.md": SPEC,
    "data/site.json": json.dumps(SITE, indent=2) + "\n",
    "access/__init__.py": "",
    "access/schedule.py": '''"""Is a schedule open?"""
from datetime import datetime


def is_open(schedule, when):
    at = datetime.fromisoformat(when)
    hm = at.strftime("%H:%M")
    for start, end in schedule.get(at.strftime("%a").lower(), []):
        if start <= hm <= end:
            return True
    return False
''',
    "access/decide.py": '''"""Door decisions. The rules are in docs/door_rules.md."""


def decide(badge_id, door_id, when, log, site):
    raise NotImplementedError
''',
    "tests/test_decide.py": '''import json
import unittest

from access.decide import decide


class T(unittest.TestCase):
    def test_staff_in_office_hours(self):
        site = json.load(open("data/site.json"))
        self.assertEqual(decide("s2", "front", "2026-03-04T09:00", [], site), (True, "OK"))

    def test_unknown(self):
        site = json.load(open("data/site.json"))
        self.assertEqual(decide("zz", "front", "2026-03-04T09:00", [], site), (False, "UNKNOWN_BADGE"))
''',
}

DECIDE = '''"""Door decisions. The rules are in docs/door_rules.md."""
from datetime import datetime, timedelta

ts = datetime.fromisoformat


def is_open(schedule, at, holidays):
    for back in (0, 1):
        day = at.date() - timedelta(days=back)
        key = "holiday" if day.isoformat() in holidays else day.strftime("%a").lower()
        for start, end in schedule.get(key, []):
            a = ts("%sT%s" % (day, start))
            b = ts("%sT%s" % (day, end))
            if b <= a:
                b += timedelta(days=1)
            if a <= at < b:
                return True
    return False


def inside(badge, zone, at, log, site):
    for e in reversed(log):
        door = site["doors"].get(e["door"])
        if e["badge"] == badge and e["allowed"] and door and door["zone"] == zone:
            return door["direction"] == "in" and at - ts(e["time"]) < timedelta(hours=12)
    return False


def locked(badge, at, log):
    recent, until = [], None
    for e in log:
        if e["badge"] != badge or e["allowed"]:
            continue
        t = ts(e["time"])
        if until and t < until:
            continue
        recent = [x for x in recent if t - x <= timedelta(minutes=5)] + [t]
        if len(recent) >= 3:
            until, recent = t + timedelta(minutes=15), []
    return bool(until and at < until)


def groups_of(badge, site):
    todo, seen = list(badge["groups"]), []
    while todo:
        g = todo.pop()
        if g not in seen:
            seen.append(g)
            todo += site["groups"][g].get("includes", [])
    return [site["groups"][g] for g in seen]


def decide(badge_id, door_id, when, log, site):
    at = ts(when)
    badge, door = site["badges"].get(badge_id), site["doors"].get(door_id)
    if badge is None:
        return False, "UNKNOWN_BADGE"
    if door is None:
        return False, "UNKNOWN_DOOR"
    if badge.get("revoked"):
        return False, "REVOKED"
    if at.date().isoformat() > badge["expires"]:
        return False, "EXPIRED"
    security = badge["role"] == "security"
    if not security and locked(badge_id, at, log):
        return False, "LOCKED_OUT"
    if door["direction"] == "out":
        return True, "OK"
    zone = door["zone"]
    if site["lockdown"] and not security:
        return False, "LOCKDOWN"
    have = [g for g in groups_of(badge, site) if zone in g["zones"]]
    if not have:
        return False, "NO_ZONE"
    if not any(is_open(site["schedules"][g["schedule"]], at, site["holidays"]) for g in have):
        return False, "OFF_SCHEDULE"
    need = door.get("requires")
    if need and badge.get("certificates", {}).get(need, "") < at.date().isoformat():
        return False, "NO_CERTIFICATE"
    if inside(badge_id, zone, at, log, site):
        return False, "ALREADY_INSIDE"
    if badge["role"] == "visitor" and not any(
            e["allowed"] and e["door"] == door_id and at - ts(e["time"]) <= timedelta(minutes=5)
            and site["badges"].get(e["badge"], {}).get("role") in ("staff", "security")
            and inside(e["badge"], zone, at, log, site) for e in log):
        return False, "NEEDS_ESCORT"
    cap = site["zones"][zone].get("capacity")
    if cap is not None and not security and sum(inside(b, zone, at, log, site) for b in site["badges"]) >= cap:
        return False, "ZONE_FULL"
    return True, "OK"
'''

T = Task("spec_access", "access control",
         "Implement access.decide.decide following docs/door_rules.md. data/site.json is an example site.",
         files, {"access/decide.py": DECIDE},
         [("overnight_window", "access/decide.py", "for back in (0, 1):", "for back in (0,):"),
          ("window_end_excluded", "access/decide.py", "if a <= at < b:", "if a <= at <= b:"),
          ("exit_always_opens", "access/decide.py", '    if door["direction"] == "out":\n        return True, "OK"\n', ""),
          ("presence_lapses_12h", "access/decide.py", " and at - ts(e[\"time\"]) < timedelta(hours=12)", ""),
          ("lockout_not_extended", "access/decide.py", "if until and t < until:\n            continue",
           "if until and t < until:\n            pass"),
          ("security_never_locked", "access/decide.py", "if not security and locked(", "if locked(")])


def ask(badge="s2", door="front", when="2026-03-04T09:00", log=(), **site):
    from access.decide import decide
    s = json.loads(json.dumps(SITE))
    s.update(site)
    return decide(badge, door, when, [dict(e) for e in log], s)


def ev(time, badge="s2", door="front", allowed=True):
    return {"time": time if "T" in time else "2026-03-04T" + time, "badge": badge, "door": door, "allowed": allowed}


def yes(*a, **kw):
    assert ask(*a, **kw) == (True, "OK"), ask(*a, **kw)


def no(reason, *a, **kw):
    assert ask(*a, **kw) == (False, reason), ask(*a, **kw)


THREE = [ev("08:50", allowed=False), ev("08:53", allowed=False), ev("08:55", allowed=False)]


@T.check("1. `UNKNOWN_BADGE`, `UNKNOWN_DOOR`.")
def unknown():
    no("UNKNOWN_BADGE", "zz")
    no("UNKNOWN_DOOR", door="roof")


@T.check("2. `REVOKED`: the badge has `revoked` true.")
def revoked():
    no("REVOKED", "old")
    no("REVOKED", "old", "front-out")


@T.check("The badge works through the whole of that date.")
def expiry_inclusive():
    yes("s2", when="2026-12-31T09:00")
    no("EXPIRED", "v1", when="2026-07-01T09:00")


@T.check("A member of a group also has")
def included_groups():
    yes("g1", "office")
    no("NO_ZONE", "s2", "lab-b")


@T.check("Each group's zones go with that group's own schedule.")
def schedule_of_the_group():
    no("OFF_SCHEDULE", "s1", "front", "2026-03-04T20:00")  # offices come from `day`, not from `long`
    yes("s1", "lab-b", "2026-03-04T20:00")


@T.check("A window includes its start time and excludes its end time.")
def window_end_excluded():
    yes(when="2026-03-04T08:00")
    no("OFF_SCHEDULE", when="2026-03-04T18:00")


@T.check("The whole window belongs to the day it starts on:")
def overnight_window():
    yes("s1", "lab-b", "2026-03-07T01:00")  # Saturday, from Friday's window
    no("OFF_SCHEDULE", "s1", "lab-b", "2026-03-05T01:00")


@T.check("On a date in `holidays` the `holiday` entry is used instead of the weekday.")
def holiday_schedule():
    yes("s1", "lab-b", "2026-05-01T11:00")
    no("OFF_SCHEDULE", "s1", "lab-b", "2026-05-01T15:00")
    no("OFF_SCHEDULE", "s2", "front", "2026-05-01T11:00")


@T.check("certificate works through the whole of its expiry date.")
def certificate_expiry():
    yes("s1", "lab-a", "2026-03-31T09:00")
    no("NO_CERTIFICATE", "s1", "lab-a", "2026-04-01T09:00")


@T.check("Doors with direction `out` then open at once with reason `OK`: nobody is kept in.")
def exit_always_opens():
    yes("s2", "lab-out", "2026-03-04T03:00", lockdown=True)


@T.check("5. `LOCKDOWN`: `site.lockdown` is true and the role is not `security`.")
def lockdown():
    no("LOCKDOWN", lockdown=True)
    yes("g1", lockdown=True)


@T.check("A badge is inside a zone when its latest allowed event at any door of that zone was at an `in` door")
def passback_until_exit():
    no("ALREADY_INSIDE", log=[ev("08:30")])
    yes(log=[ev("08:30"), ev("08:40", door="front-out")])
    no("ALREADY_INSIDE", "s1", "lab-b", log=[ev("08:30", "s1", "lab-a")])


@T.check("less than 12 hours old.")
def presence_lapses_12h():
    yes(log=[ev("2026-03-03T20:00")], when="2026-03-04T08:00")


@T.check("Denied events never change presence.")
def denied_keeps_presence():
    yes(log=[ev("08:30", allowed=False)])


@T.check("a visitor may enter only when a staff or security badge had an allowed event at the same door within")
def escort():
    no("NEEDS_ESCORT", "v1")
    yes("v1", log=[ev("08:55")])
    no("NEEDS_ESCORT", "v1", log=[ev("08:54")])
    no("NEEDS_ESCORT", "v1", log=[ev("08:58", door="office")])


@T.check("and is inside that zone.")
def escort_must_still_be_inside():
    no("NEEDS_ESCORT", "v1", log=[ev("08:57"), ev("08:58", door="front-out")])


@T.check("Security badges are never kept out")
def capacity():
    two = [ev("08:10", "s1", "office"), ev("08:11", "g1", "office")]
    no("ZONE_FULL", "s2", "office", log=two)
    yes("g1", "office", log=[ev("08:10", "s1", "office"), ev("08:11", "s2", "office")])


@T.check("Three denied events of one badge, at any doors, within 5 minutes")
def lockout():
    no("LOCKED_OUT", log=THREE)
    no("LOCKED_OUT", door="front-out", log=THREE)
    yes(log=[ev("08:49", allowed=False)] + THREE[1:])


@T.check("The badge is free again when 15 minutes have passed exactly.")
def lockout_ends():
    no("LOCKED_OUT", when="2026-03-04T09:09", log=THREE)
    yes(when="2026-03-04T09:10", log=THREE)


@T.check("towards a new lockout and do not extend the current one.")
def lockout_not_extended():
    log = THREE + [ev(t, allowed=False) for t in ("09:05", "09:07", "09:09")]
    yes(when="2026-03-04T09:10", log=log)


@T.check("Security badges are never locked out.")
def security_never_locked():
    yes("g1", log=[dict(e, badge="g1") for e in THREE])


@T.check("The checks run in this order; the first that fails gives the reason.")
def order_of_reasons():
    no("LOCKED_OUT", log=THREE, lockdown=True)
    no("NO_ZONE", "s2", "lab-a", "2026-03-04T03:00")
    no("ALREADY_INSIDE", "v1", log=[ev("08:30", "v1")])
