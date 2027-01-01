import json

from . import Task

README = '''# parcels

Quotes, delivery dates and tracking for a small carrier. Data is in `data/`.

## Quotes: `parcels.quote.quote(parcel, postcode)`

`parcel` has `weight_kg`, `length_cm`, `width_cm`, `height_cm`. The result has `depot`, `chargeable_kg`, `price`
(cents).

- The chargeable weight is the greater of the actual weight and the volumetric weight (length * width * height /
  5000), rounded up to the next half kilogram.
- The price is that of the first band in `data/rates.json` whose `up_to_kg` is not below the chargeable weight. Above
  the last band it is the last band's price plus `per_extra_kg` for each started kilogram over it.
- A parcel whose longest side is more than 120 cm pays `long_surcharge` on top.
- The depot is that of the longest prefix in `data/zones.json` that the postcode starts with. Postcodes may be typed
  in lower case and with spaces anywhere. A postcode that matches no prefix raises `ValueError`.

## Delivery date: `parcels.eta.delivery_date(accepted_at, postcode)`

`accepted_at` is "YYYY-MM-DDTHH:MM"; the result is a date string.

- Business days are Monday to Friday except the dates in `data/holidays.json`.
- A parcel accepted at or after 16:00, or on a day that is not a business day, is handled as accepted on the next
  business day.
- It is delivered `transit_days` business days after the day it is handled. Zones marked `remote` take one more.

## Tracking: `parcels.tracking`

Events are dicts with `code` and `at`, an ISO time with a UTC offset, from scanners in several time zones, in the
order they were uploaded.

- `history(events)` returns the events in the order they happened; events that happened at the same instant keep the
  order they were uploaded in. An event uploaded twice (same code, same instant) is listed once.
- `status(events)` is the code of the last event in that order, except that a parcel that has been `DELIVERED` stays
  `DELIVERED` unless a `RETURNED` event follows the delivery, which makes it `RETURNED`. With no events it is
  `UNKNOWN`.
'''

ZONES = {"S": {"depot": "SOUTH", "transit_days": 2}, "SE": {"depot": "EAST", "transit_days": 1},
         "SE9": {"depot": "KENT", "transit_days": 2}, "N": {"depot": "NORTH", "transit_days": 2},
         "IV": {"depot": "HIGHLAND", "transit_days": 3, "remote": True}}
RATES = {"bands": [{"up_to_kg": 1, "price": 450}, {"up_to_kg": 2, "price": 600}, {"up_to_kg": 5, "price": 900},
                   {"up_to_kg": 10, "price": 1400}],
         "per_extra_kg": 110, "long_surcharge": 800}
HOLIDAYS = ["2026-04-03", "2026-04-06", "2026-05-04", "2026-12-25", "2026-12-28"]

files = {"README.md": README, "parcels/__init__.py": "",
         "data/zones.json": json.dumps(ZONES, indent=2) + "\n",
         "data/rates.json": json.dumps(RATES, indent=2) + "\n",
         "data/holidays.json": json.dumps(HOLIDAYS) + "\n",
         "parcels/data.py": '''import json
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "data"


def load(name):
    return json.loads((DATA / (name + ".json")).read_text())
''',
         "parcels/zones.py": '''"""Postcode to zone."""
from .data import load

ZONES = load("zones")


def normalise(postcode):
    return postcode.strip().replace(" ", "")


def zone(postcode):
    p = normalise(postcode)
    for prefix in sorted(ZONES):  # sorted so that the match is deterministic
        if p.startswith(prefix):
            return ZONES[prefix]
    raise ValueError("unknown postcode")
''',
         "parcels/weight.py": '''"""Chargeable weight."""


def chargeable(parcel):
    volumetric = parcel["length_cm"] * parcel["width_cm"] * parcel["height_cm"] // 5000
    heavier = max(parcel["weight_kg"], volumetric)
    return round(heavier * 2) / 2
''',
         "parcels/rates.py": '''"""Price of a chargeable weight."""
from bisect import bisect_right

from .data import load

RATES = load("rates")


def price(kg):
    bands = RATES["bands"]
    i = bisect_right([b["up_to_kg"] for b in bands], kg)
    if i < len(bands):
        return bands[i]["price"]
    return bands[-1]["price"] + int(kg - bands[-1]["up_to_kg"]) * RATES["per_extra_kg"]
''',
         "parcels/quote.py": '''"""A quote."""
from .rates import RATES, price
from .weight import chargeable
from .zones import zone


def quote(parcel, postcode):
    kg = chargeable(parcel)
    total = price(kg)
    if parcel["length_cm"] > 120:
        total += RATES["long_surcharge"]
    return {"depot": zone(postcode)["depot"], "chargeable_kg": kg, "price": total}
''',
         "parcels/calendar.py": '''"""Business days."""
from datetime import timedelta

from .data import load

HOLIDAYS = set(load("holidays"))


def is_business(day):
    return day.weekday() < 5 and day.isoformat() not in HOLIDAYS


def next_business(day):
    day += timedelta(days=1)
    while not is_business(day):
        day += timedelta(days=1)
    return day
''',
         "parcels/eta.py": '''"""Promised delivery date."""
from datetime import datetime, timedelta

from .calendar import next_business
from .zones import zone


def delivery_date(accepted_at, postcode):
    at = datetime.fromisoformat(accepted_at)
    day = at.date()
    if at.hour > 16:
        day = next_business(day)
    z = zone(postcode)
    day += timedelta(days=z["transit_days"])
    return day.isoformat()
''',
         "parcels/tracking.py": '''"""Tracking events."""

# a parcel only moves forward, so the furthest stage it has reached is its status
STAGES = ["ACCEPTED", "AT_DEPOT", "OUT_FOR_DELIVERY", "DELIVERED", "RETURNED"]


def history(events):
    return sorted(events, key=lambda e: e["at"])


def status(events):
    if not events:
        return "UNKNOWN"
    return max((e["code"] for e in events), key=STAGES.index)
''',
         "tests/test_parcels.py": '''import unittest

from parcels.eta import delivery_date
from parcels.quote import quote


class T(unittest.TestCase):
    def test_small_parcel(self):
        p = {"weight_kg": 0.4, "length_cm": 20, "width_cm": 10, "height_cm": 10}
        self.assertEqual(quote(p, "N1 2AB"), {"depot": "NORTH", "chargeable_kg": 0.5, "price": 450})

    def test_midweek(self):
        self.assertEqual(delivery_date("2026-03-03T10:00", "N1 2AB"), "2026-03-05")
'''}

ref = {
    "parcels/zones.py": files["parcels/zones.py"].replace('return postcode.strip().replace(" ", "")', 'return "".join(postcode.split()).upper()')
    .replace("for prefix in sorted(ZONES):  # sorted so that the match is deterministic",
             "for prefix in sorted(ZONES, key=len, reverse=True):"),
    "parcels/weight.py": '''"""Chargeable weight."""
import math


def chargeable(parcel):
    volumetric = parcel["length_cm"] * parcel["width_cm"] * parcel["height_cm"] / 5000
    heavier = max(parcel["weight_kg"], volumetric)
    return math.ceil(heavier * 2 - 1e-9) / 2
''',
    "parcels/rates.py": files["parcels/rates.py"].replace("bisect_right", "bisect_left")
    .replace('int(kg - bands[-1]["up_to_kg"])', 'math.ceil(kg - bands[-1]["up_to_kg"])')
    .replace('from bisect import bisect_left\n', 'import math\nfrom bisect import bisect_left\n'),
    "parcels/quote.py": files["parcels/quote.py"].replace('if parcel["length_cm"] > 120:',
                                                          'if max(parcel["length_cm"], parcel["width_cm"], parcel["height_cm"]) > 120:'),
    "parcels/eta.py": '''"""Promised delivery date."""
from datetime import datetime

from .calendar import is_business, next_business
from .zones import zone


def delivery_date(accepted_at, postcode):
    at = datetime.fromisoformat(accepted_at)
    day = at.date()
    if at.hour >= 16 or not is_business(day):
        day = next_business(day)
    z = zone(postcode)
    for _ in range(z["transit_days"] + bool(z.get("remote"))):
        day = next_business(day)
    return day.isoformat()
''',
    "parcels/tracking.py": '''"""Tracking events."""
from datetime import datetime


def instant(e):
    return datetime.fromisoformat(e["at"])


def history(events):
    out, seen = [], set()
    for e in sorted(events, key=instant):
        if (e["code"], instant(e)) not in seen:
            seen.add((e["code"], instant(e)))
            out.append(e)
    return out


def status(events):
    now = "UNKNOWN"
    for e in history(events):
        if now == "DELIVERED" and e["code"] != "RETURNED":
            continue
        if now != "RETURNED" or e["code"] != "DELIVERED":
            now = e["code"]
    return now
''',
}
# after RETURNED the last event is the status, as for any other parcel
ref["parcels/tracking.py"] = ref["parcels/tracking.py"].replace(
    '        if now != "RETURNED" or e["code"] != "DELIVERED":\n            now = e["code"]\n', '        now = e["code"]\n')

T = Task("repair_parcels", "logistics", '''Customers and depot staff report about the carrier code in this folder:
- Some bulky or heavy parcels are quoted too cheaply, and some light ones right on a price limit too dearly.
- Delivery dates are promised on weekends and holidays, or a day too early.
- Some postcodes are sent to the wrong depot.
- Tracking shows timelines out of order, and a delivered parcel can show as still on its way.
Find and fix the causes. README.md says how it should behave.''', files, ref,
         [("long_side_any_dimension", "parcels/quote.py", 'max(parcel["length_cm"], parcel["width_cm"], parcel["height_cm"]) > 120',
           'parcel["length_cm"] > 120'),
          ("postcode_typing", "parcels/zones.py", '"".join(postcode.split()).upper()', '"".join(postcode.split())'),
          ("cutoff_at_four", "parcels/eta.py", "at.hour >= 16", "at.hour > 16"),
          ("remote_one_more", "parcels/eta.py", ' + bool(z.get("remote"))', ""),
          ("uploaded_twice", "parcels/tracking.py", '        if (e["code"], instant(e)) not in seen:', '        if True:'),
          ("returned_after_delivery", "parcels/tracking.py", ' and e["code"] != "RETURNED":', ':')])


def q(weight=0.2, l=10, w=10, h=10, postcode="N1"):
    from parcels.quote import quote
    return quote({"weight_kg": weight, "length_cm": l, "width_cm": w, "height_cm": h}, postcode)


def eta(at, postcode="N1"):
    from parcels.eta import delivery_date
    return delivery_date(at, postcode)


def ev(code, at):
    return {"code": code, "at": at}


@T.check("rounded up to the next half kilogram.")
def rounds_up():
    assert q(1.1)["chargeable_kg"] == 1.5 and q(2.0)["chargeable_kg"] == 2.0 and q(0.2, 30, 30, 28)["chargeable_kg"] == 5.5


@T.check("The chargeable weight is the greater of the actual weight and the volumetric weight")
def volumetric():
    assert q(1, 40, 30, 20) == {"depot": "NORTH", "chargeable_kg": 5.0, "price": 900}


@T.check("The price is that of the first band in `data/rates.json` whose `up_to_kg` is not below the chargeable weight.")
def band_limit_included():
    assert q(1.0)["price"] == 450 and q(10)["price"] == 1400 and q(1.5)["price"] == 600


@T.check("the last band it is the last band's price plus `per_extra_kg` for each started kilogram over it.")
def started_kilograms():
    assert q(10.5)["price"] == 1510 and q(12)["price"] == 1620


@T.check("A parcel whose longest side is more than 120 cm pays `long_surcharge` on top.")
def long_side_any_dimension():
    assert q(0.2, 10, 130, 2)["price"] == 450 + 800 and q(0.2, 120, 10, 2)["price"] == 450


@T.check("The depot is that of the longest prefix in `data/zones.json` that the postcode starts with.")
def longest_prefix():
    assert q(postcode="SE9 1AA")["depot"] == "KENT" and q(postcode="SE1")["depot"] == "EAST" and q(postcode="S7")["depot"] == "SOUTH"


@T.check("in lower case and with spaces anywhere.")
def postcode_typing():
    assert q(postcode=" se 9 1aa ")["depot"] == "KENT"


@T.check("A postcode that matches no prefix raises `ValueError`.")
def unknown_postcode():
    try:
        q(postcode="ZZ1")
    except ValueError:
        return
    raise AssertionError


@T.check("A parcel accepted at or after 16:00")
def cutoff_at_four():
    assert eta("2026-03-03T15:59") == "2026-03-05" and eta("2026-03-03T16:00") == "2026-03-06"


@T.check("or on a day that is not a business day, is handled as accepted on the next")
def weekend_acceptance():
    assert eta("2026-03-07T10:00") == "2026-03-11"  # Saturday: handled Monday


@T.check("It is delivered `transit_days` business days after the day it is handled.")
def transit_skips_holidays():
    assert eta("2026-04-02T10:00") == "2026-04-08"  # Thursday before two holidays and a weekend


@T.check("Zones marked `remote` take one more.")
def remote_one_more():
    assert eta("2026-03-02T10:00", "IV2") == "2026-03-06"


@T.check("`history(events)` returns the events in the order they happened")
def history_by_instant():
    from parcels.tracking import history
    a, b = ev("ACCEPTED", "2026-03-03T10:00+02:00"), ev("AT_DEPOT", "2026-03-03T09:00+00:00")
    assert history([b, a]) == [a, b]


@T.check("An event uploaded twice (same code, same instant) is listed once.")
def uploaded_twice():
    from parcels.tracking import history
    a, b = ev("ACCEPTED", "2026-03-03T10:00+00:00"), ev("ACCEPTED", "2026-03-03T11:00+01:00")
    assert history([a, b, a]) == [a]


@T.check("is the code of the last event in that order")
def last_event_is_status():
    from parcels.tracking import status
    a = [ev("OUT_FOR_DELIVERY", "2026-03-03T08:00+00:00"), ev("AT_DEPOT", "2026-03-03T18:00+00:00")]
    assert status(a) == "AT_DEPOT" and status([]) == "UNKNOWN"


@T.check("that a parcel that has been `DELIVERED` stays")
def delivered_stays():
    from parcels.tracking import status
    a = [ev("DELIVERED", "2026-03-03T12:00+00:00"), ev("OUT_FOR_DELIVERY", "2026-03-03T13:00+00:00")]
    assert status(a) == "DELIVERED"


@T.check("unless a `RETURNED` event follows the delivery, which makes it `RETURNED`.")
def returned_after_delivery():
    from parcels.tracking import status
    a = [ev("DELIVERED", "2026-03-03T12:00+00:00"), ev("RETURNED", "2026-03-04T12:00+00:00")]
    assert status(a) == "RETURNED"
