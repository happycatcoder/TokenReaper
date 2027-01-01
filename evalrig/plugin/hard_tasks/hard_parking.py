from . import Task

README = '''# garage

The software at the barrier of a town-centre car park. `docs/rules.md` has the rules that hold everywhere,
`docs/tariff.md` the prices.

```python
from parking.garage import Garage
g = Garage(capacity=60, blocked=(), badges=(), residents=())   # the last three are lists of plates
g.enter(plate, at)        # at is a datetime.datetime, local time
g.exit(plate, at)         # -> {"plate", "entered", "left", "fee"}
g.occupancy()             # -> number of cars inside
g.takings(day)            # day is a datetime.date -> cents
g.log                     # list of str
```
'''

RULES = '''# Rules that hold everywhere

## Money
- All amounts are whole cents (`int`).
- Every amount charged or paid back is a multiple of 10 cents. A charge that falls in between is rounded down and a
  refund that falls in between is rounded up: always in the customer's favour.
- Rounding is done once, on the final amount of an operation, never on its parts.
- The day's takings are every amount taken that day minus every amount paid out that day.

## Plates and times
- Plates are compared, shown and logged in their standard form: capitals, without spaces or hyphens.
- A plate has 2 to 8 letters or digits in standard form; anything else is refused with code `bad_plate`.
- Seconds are dropped from every time before it is used.
- Operations arrive in time order: one dated earlier than the latest accepted operation is refused with code
  `bad_time`.

## Refusals and the log
- A refused operation raises `ParkingError`, whose `code` says why; it changes nothing and writes no log line.
- Every accepted operation that changes anything appends one line to the log: `<time> <action> <plate> <amount>`,
  with the time as `YYYY-MM-DDTHH:MM`. The actions so far are `enter` and `exit`.
- The amount in a log line is what was taken; money paid out is written as a negative amount.

## Who is treated differently
- A blocked plate (unpaid debts) is refused any new service, with code `blocked`. It may still leave, and pays as
  usual.
- Emergency vehicles (standard plate beginning `EMG`) are never charged anything.
- Emergency vehicles are admitted even when the car park is full.

## Lists
- Every list the software returns is sorted by month, where there is one, and then by plate.
'''

TARIFF = '''# Tariff

## A visit
- A visit of 15 minutes or less is free. The grace period is given to a visit as a whole, never to a part of one.
- A stay costs 300 for the first hour and 150 for every further half hour or part of one.
- A stay is priced in periods of 24 hours counted from its start: each period is priced on its own as above and
  costs at most 2000.

## Discounts
- Badge holders pay 50% less on everything they are charged; residents pay 25% less.
- Discounts do not add up: a plate entitled to both gets only the larger one.

## The barrier
- When there is no space for it, a car is refused with code `full`.
- A car already inside is refused at entry with code `already_inside`; exit of a car not inside is refused with
  code `not_inside`.
'''

PERMITS_PROMPT = '''Add prepaid monthly permits to the car park software in this folder. Regulars pay once for a calendar month and then
park without paying at the barrier.

The new methods of `Garage`:

- `buy_permit(plate, month, at, kind="standard")` -> `{"permit_id", "plate", "month", "kind", "price"}`.
  `month` is `"YYYY-MM"`, `kind` is `"standard"` or `"night"`, `price` is what is charged now.
- `cancel_permit(permit_id, at)` -> the refund in cents (`int`).
- `permits(month=None)` -> a list of `{"permit_id", "plate", "month", "kind", "price", "status"}`, all months or one,
  with `status` `"active"` or `"cancelled"`.

What a permit does:

- Permit ids are `"P1"`, `"P2"`, ... in the order of purchase.
- A standard permit costs 9000 a month and covers its month day and night. A night permit costs 4000 and covers
  00:00 to 08:00 and 18:00 to 24:00 of each day of its month.
- A permit can be bought for the current month or one of the two months after it; any other month, or a value that
  is not a month, is refused with code `bad_month`. An unknown kind is refused with code `bad_kind`.
- A permit for the current month is charged pro rata: price x days from today to the end of the month (today
  included) / days in the month. It covers the days of its month from the day it is bought.
- A plate holds at most one permit that is not cancelled per month, of either kind; a second is refused with code
  `duplicate`.
- No more standard permits may be active in one month than 40% of the capacity, rounded down; one more is refused
  with code `sold_out`. Night permits do not count. Emergency vehicles' standard
  permits count towards the limit like any other.
- A space is held for every standard permit that covers today and whose car is not inside; a car without such a
  permit is let in only if a space is left over after those.
- Time covered by a permit is free. Each unbroken stretch of a visit that no permit covers is priced as a stay of
  its own, and the fee is the sum of the stretches.
- The exit receipt gains `permit_id`: the permit that first covered any part of the visit, or `None`.
  Where two permits cover that same moment, it is the one bought first.
- Cancelling before the month starts refunds the whole price paid. Cancelling during the month refunds price paid x
  days after today / days that were paid for, less a fee of 500, and never less than nothing.
  The fee is flat: no discount applies to it.
- A cancelled permit still covers the rest of the day it is cancelled on.
- Cancelling an unknown or already cancelled permit is refused with code `not_found`; cancelling after its month is
  over, with code `expired`.
- The new log actions are `permit_buy` and `permit_cancel`.

The files in `docs/` hold for permits as they do for everything else.
'''

GARAGE = '''"""The barrier: who is inside, what they pay, and the log."""
from . import plates, tariff
from .errors import ParkingError


class Garage:
    def __init__(self, capacity, blocked=(), badges=(), residents=()):
        self.capacity = capacity
        self.blocked = {plates.standard(p) for p in blocked}
        self.badges = {plates.standard(p) for p in badges}
        self.residents = {plates.standard(p) for p in residents}
        self.inside = {}
        self.log = []
        self._last = None

    def _clock(self, at):
        at = at.replace(second=0, microsecond=0)
        if self._last is not None and at < self._last:
            raise ParkingError("bad_time")
        return at

    def _write(self, at, action, plate, amount):
        self._last = at
        self.log.append("%s %s %s %d" % (at.isoformat(timespec="minutes"), action, plate, amount))

    def _discount(self, plate):
        """Percent off for this plate."""
        return max(50 if plate in self.badges else 0, 25 if plate in self.residents else 0)

    def enter(self, plate, at):
        plate = plates.checked(plate)
        at = self._clock(at)
        if plate in self.blocked:
            raise ParkingError("blocked")
        if plate in self.inside:
            raise ParkingError("already_inside")
        if len(self.inside) >= self.capacity and not plates.is_emergency(plate):
            raise ParkingError("full")
        self.inside[plate] = at
        self._write(at, "enter", plate, 0)

    def exit(self, plate, at):
        plate = plates.checked(plate)
        at = self._clock(at)
        if plate not in self.inside:
            raise ParkingError("not_inside")
        entered = self.inside.pop(plate)
        fee = 0
        if not plates.is_emergency(plate):
            fee = tariff.charge(tariff.visit_price(entered, at), self._discount(plate))
        self._write(at, "exit", plate, fee)
        return {"plate": plate, "entered": entered, "left": at, "fee": fee}

    def occupancy(self):
        return len(self.inside)

    def takings(self, day):
        total = 0
        for line in self.log:
            stamp, action, _, amount = line.split()
            if action == "exit" and stamp.startswith(day.isoformat()):
                total += int(amount)
        return total
'''

TARIFF_PY = '''"""Prices, before and after discounts."""
from datetime import timedelta

GRACE = timedelta(minutes=15)
DAY = timedelta(hours=24)


def _period(length):
    minutes = int(length.total_seconds()) // 60
    extra = max(0, minutes - 60)
    return min(2000, 300 + 150 * -(-extra // 30))


def visit_price(start, end):
    """Full price of a visit from start to end."""
    if end - start <= GRACE:
        return 0
    total = 0
    while start < end:
        total += _period(min(DAY, end - start))
        start += DAY
    return total


def charge(cents, percent_off=0):
    """What is actually charged: discount, then down to 10 cents."""
    return cents * (100 - percent_off) // 1000 * 10
'''

files = {
    "README.md": README, "docs/rules.md": RULES, "docs/tariff.md": TARIFF,
    "parking/__init__.py": "",
    "parking/errors.py": '''class ParkingError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
''',
    "parking/plates.py": '''"""Number plates."""
from .errors import ParkingError


def standard(plate):
    return plate.upper().replace(" ", "").replace("-", "")


def checked(plate):
    p = standard(plate)
    if not (2 <= len(p) <= 8 and p.isascii() and p.isalnum()):
        raise ParkingError("bad_plate")
    return p


def is_emergency(plate):
    return plate.startswith("EMG")
''',
    "parking/tariff.py": TARIFF_PY,
    "parking/garage.py": GARAGE,
    "tests/test_garage.py": '''import unittest
from datetime import datetime

from parking.garage import Garage


class T(unittest.TestCase):
    def test_visit(self):
        g = Garage(capacity=10)
        g.enter("AB 123", datetime(2027, 3, 1, 9, 0))
        self.assertEqual(g.exit("ab-123", datetime(2027, 3, 1, 10, 30))["fee"], 450)
        self.assertEqual(g.occupancy(), 0)
''',
}

# ---- reference: interval subtraction ----

PERMITS = '''"""Monthly permits: prices, refunds and what they cover."""
import re
from datetime import date, datetime, time, timedelta

PRICE = {"standard": 9000, "night": 4000}
HOURS = {"standard": [(0, 24)], "night": [(0, 8), (18, 24)]}
FEE = 500


def month_start(month):
    if not isinstance(month, str) or not re.fullmatch(r"\\d{4}-(0[1-9]|1[0-2])", month):
        return None
    return date(int(month[:4]), int(month[5:]), 1)


def next_month(first):
    return (first + timedelta(days=32)).replace(day=1)


def months_ahead(first, today):
    return (first.year - today.year) * 12 + first.month - today.month


class Permit:
    def __init__(self, number, plate, month, kind, today):
        self.id, self.plate, self.month, self.kind = "P%d" % number, plate, month, kind
        self.first, self.end = month_start(month), next_month(month_start(month))
        self.since = max(self.first, today)
        self.cancelled = None
        self.price = 0

    @property
    def days_in_month(self):
        return (self.end - self.first).days

    @property
    def days_paid(self):
        return (self.end - self.since).days

    @property
    def until(self):
        """First day no longer covered."""
        if self.cancelled is None:
            return self.end
        return max(self.since, min(self.end, self.cancelled + timedelta(days=1)))

    def covers_day(self, day):
        return self.since <= day < self.until

    def spans(self):
        day = self.since
        while day < self.until:
            midnight = datetime.combine(day, time())
            for a, b in HOURS[self.kind]:
                yield midnight + timedelta(hours=a), midnight + timedelta(hours=b)
            day += timedelta(days=1)

    def as_dict(self):
        return {"permit_id": self.id, "plate": self.plate, "month": self.month, "kind": self.kind, "price": self.price}


def uncovered(start, end, permits):
    """(unbroken stretches of start..end that no permit covers, the first permit that covered anything or None)."""
    spans = sorted(((a, b, p) for p in permits for a, b in p.spans() if a < end and b > start), key=lambda s: s[0])
    gaps, at = [], start
    for a, b, _ in spans:
        if a > at:
            gaps.append((at, a))
        at = max(at, b)
    if at < end:
        gaps.append((at, end))
    return gaps, (spans[0][2] if spans else None)
'''

ref_garage = GARAGE.replace('''from . import plates, tariff
''', '''from . import permits as passes, plates, tariff
''').replace('''        self.log = []
''', '''        self.log = []
        self._permits = []
''').replace('''        if len(self.inside) >= self.capacity and not plates.is_emergency(plate):
''', '''        today = at.date()
        holders = {p.plate for p in self._permits if p.kind == "standard" and p.covers_day(today)}
        held = 0 if plate in holders else len(holders - set(self.inside))
        if len(self.inside) + held >= self.capacity and not plates.is_emergency(plate):
''').replace('''        fee = 0
        if not plates.is_emergency(plate):
            fee = tariff.charge(tariff.visit_price(entered, at), self._discount(plate))
        self._write(at, "exit", plate, fee)
        return {"plate": plate, "entered": entered, "left": at, "fee": fee}
''', '''        gaps, used = passes.uncovered(entered, at, [p for p in self._permits if p.plate == plate])
        fee = 0
        if not plates.is_emergency(plate) and at - entered > tariff.GRACE:
            fee = tariff.charge(sum(tariff.stay_price(a, b) for a, b in gaps), self._discount(plate))
        self._write(at, "exit", plate, fee)
        return {"plate": plate, "entered": entered, "left": at, "fee": fee, "permit_id": used.id if used else None}

    def buy_permit(self, plate, month, at, kind="standard"):
        plate = plates.checked(plate)
        at = self._clock(at)
        if plate in self.blocked:
            raise ParkingError("blocked")
        if kind not in passes.PRICE:
            raise ParkingError("bad_kind")
        first = passes.month_start(month)
        if first is None or not 0 <= passes.months_ahead(first, at.date()) <= 2:
            raise ParkingError("bad_month")
        live = [p for p in self._permits if p.month == month and p.cancelled is None]
        if any(p.plate == plate for p in live):
            raise ParkingError("duplicate")
        if kind == "standard" and sum(p.kind == "standard" for p in live) >= self.capacity * 40 // 100:
            raise ParkingError("sold_out")
        permit = passes.Permit(len(self._permits) + 1, plate, month, kind, at.date())
        if not plates.is_emergency(plate):
            permit.price = tariff.charge(passes.PRICE[kind] * permit.days_paid, self._discount(plate),
                                         permit.days_in_month)
        self._permits.append(permit)
        self._write(at, "permit_buy", plate, permit.price)
        return permit.as_dict()

    def cancel_permit(self, permit_id, at):
        at = self._clock(at)
        today = at.date()
        permit = next((p for p in self._permits if p.id == permit_id and p.cancelled is None), None)
        if permit is None:
            raise ParkingError("not_found")
        if today >= permit.end:
            raise ParkingError("expired")
        if today < permit.first:
            refund = permit.price
        else:
            after = (permit.end - today).days - 1
            net = permit.price * after - passes.FEE * permit.days_paid
            refund = max(0, -(-net // (permit.days_paid * 10)) * 10)
        permit.cancelled = today
        self._write(at, "permit_cancel", permit.plate, -refund)
        return refund

    def permits(self, month=None):
        chosen = [p for p in self._permits if month in (None, p.month)]
        return [dict(p.as_dict(), status="active" if p.cancelled is None else "cancelled")
                for p in sorted(chosen, key=lambda p: (p.month, p.plate))]
''').replace('''            if action == "exit" and stamp.startswith''', '''            if stamp.startswith''')

ref_tariff = TARIFF_PY.replace('''def visit_price(start, end):
    """Full price of a visit from start to end."""
    if end - start <= GRACE:
        return 0
    total = 0''', '''def visit_price(start, end):
    """Full price of a visit from start to end."""
    return 0 if end - start <= GRACE else stay_price(start, end)


def stay_price(start, end):
    """Full price of a stretch of time, without the grace period."""
    total = 0''').replace('''def charge(cents, percent_off=0):
    """What is actually charged: discount, then down to 10 cents."""
    return cents * (100 - percent_off) // 1000 * 10''', '''def charge(cents, percent_off=0, per=1):
    """What is actually charged: discount and share (cents / per), then down to 10 cents."""
    return cents * (100 - percent_off) // (1000 * per) * 10''')

ref = {"parking/permits.py": PERMITS, "parking/garage.py": ref_garage, "parking/tariff.py": ref_tariff}

# ---- second reference: dict records, minute-by-minute walk, Fractions ----

ref2 = {"parking/garage.py": '''"""The barrier: who is inside, what they pay, and the log."""
import calendar
import math
from datetime import date, timedelta
from fractions import Fraction

from . import plates, tariff
from .errors import ParkingError

COST = {"standard": 9000, "night": 4000}
MINUTE = timedelta(minutes=1)


def _covers(permit, moment):
    day = moment.date()
    if "%04d-%02d" % (day.year, day.month) != permit["month"] or day < permit["bought"]:
        return False
    if permit["cancelled"] and day > permit["cancelled"]:
        return False
    return permit["kind"] == "standard" or not 8 <= moment.hour < 18


class Garage:
    def __init__(self, capacity, blocked=(), badges=(), residents=()):
        self.capacity = capacity
        self.blocked, self.badges, self.residents = [set(map(plates.standard, x)) for x in (blocked, badges, residents)]
        self.inside, self.log, self.book, self.money = {}, [], {}, []
        self._last = None

    def _clock(self, at):
        at = at.replace(second=0, microsecond=0)
        if self._last and at < self._last:
            raise ParkingError("bad_time")
        return at

    def _write(self, at, action, plate, amount):
        self._last = at
        self.money.append((at.date(), amount))
        self.log.append(f"{at:%Y-%m-%dT%H:%M} {action} {plate} {amount}")

    def _share(self, plate):
        if plate in self.badges:
            return Fraction(1, 2)
        return Fraction(3, 4) if plate in self.residents else Fraction(1)

    def _pay(self, plate, amount):
        if plates.is_emergency(plate):
            return 0
        return 10 * math.floor(Fraction(amount) * self._share(plate) / 10)

    def enter(self, plate, at):
        plate = plates.checked(plate)
        at = self._clock(at)
        for bad, code in ((plate in self.blocked, "blocked"), (plate in self.inside, "already_inside")):
            if bad:
                raise ParkingError(code)
        waiting = set()
        for p in self.book.values():
            day = at.date()
            if (p["kind"] == "standard" and p["month"] == f"{day:%Y-%m}" and p["bought"] <= day
                    and (not p["cancelled"] or p["cancelled"] >= day) and p["plate"] not in self.inside):
                waiting.add(p["plate"])
        free = self.capacity - len(self.inside)
        if not plates.is_emergency(plate) and free <= (0 if plate in waiting else len(waiting)):
            raise ParkingError("full")
        self.inside[plate] = at
        self._write(at, "enter", plate, 0)

    def exit(self, plate, at):
        plate = plates.checked(plate)
        at = self._clock(at)
        if plate not in self.inside:
            raise ParkingError("not_inside")
        entered = self.inside.pop(plate)
        mine = [(k, p) for k, p in self.book.items() if p["plate"] == plate]
        moment, begun, first, total = entered, None, None, 0
        while moment < at:
            hit = next((k for k, p in mine if _covers(p, moment)), None)
            if hit:
                first = first or hit
                if begun:
                    total += tariff.visit_price(begun, moment) or 300
                    begun = None
            elif begun is None:
                begun = moment
            moment += MINUTE
        if begun:
            total += tariff.visit_price(begun, at) or 300
        if at - entered <= tariff.GRACE:
            total = 0
        fee = self._pay(plate, total)
        self._write(at, "exit", plate, fee)
        return {"plate": plate, "entered": entered, "left": at, "fee": fee, "permit_id": first}

    def occupancy(self):
        return len(self.inside)

    def takings(self, day):
        return sum(amount for d, amount in self.money if d == day)

    def buy_permit(self, plate, month, at, kind="standard"):
        plate = plates.checked(plate)
        at = self._clock(at)
        today = at.date()
        if plate in self.blocked:
            raise ParkingError("blocked")
        try:
            year, number = month.split("-")
            assert len(year) == 4 and len(number) == 2
            first = date(int(year), int(number), 1)
        except (AttributeError, ValueError, AssertionError):
            raise ParkingError("bad_month")
        if (first.year * 12 + first.month) - (today.year * 12 + today.month) not in (0, 1, 2):
            raise ParkingError("bad_month")
        if kind not in COST:
            raise ParkingError("bad_kind")
        live = [p for p in self.book.values() if p["month"] == month and not p["cancelled"]]
        if plate in [p["plate"] for p in live]:
            raise ParkingError("duplicate")
        if kind == "standard" and [p["kind"] for p in live].count("standard") + 1 > int(self.capacity * 0.4):
            raise ParkingError("sold_out")
        days = calendar.monthrange(first.year, first.month)[1]
        bought = max(today, first)
        paid_days = days - bought.day + 1
        price = self._pay(plate, Fraction(COST[kind] * paid_days, days))
        key = "P%d" % (len(self.book) + 1)
        self.book[key] = {"plate": plate, "month": month, "kind": kind, "price": price, "bought": bought,
                          "first": first, "last": date(first.year, first.month, days), "paid_days": paid_days,
                          "cancelled": None}
        self._write(at, "permit_buy", plate, price)
        return self._public(key)

    def _public(self, key):
        p = self.book[key]
        return {"permit_id": key, "plate": p["plate"], "month": p["month"], "kind": p["kind"], "price": p["price"]}

    def cancel_permit(self, permit_id, at):
        at = self._clock(at)
        today = at.date()
        p = self.book.get(permit_id)
        if not p or p["cancelled"]:
            raise ParkingError("not_found")
        if today > p["last"]:
            raise ParkingError("expired")
        refund = p["price"]
        if today >= p["first"]:
            part = Fraction(p["price"] * (p["last"] - today).days, p["paid_days"]) - 500
            refund = max(0, 10 * math.ceil(part / 10))
        p["cancelled"] = today
        self._write(at, "permit_cancel", p["plate"], -refund)
        return refund

    def permits(self, month=None):
        keys = [k for k, p in self.book.items() if month is None or p["month"] == month]
        keys.sort(key=lambda k: (self.book[k]["month"], self.book[k]["plate"]))
        return [{**self._public(k), "status": "cancelled" if self.book[k]["cancelled"] else "active"} for k in keys]
'''}

G, P = "parking/garage.py", "parking/permits.py"
T = Task("hard_parking", "car parking", PERMITS_PROMPT, files, ref, [
    ("no_grace_for_a_part_of_a_visit", G, "sum(tariff.stay_price(a, b) for a, b in gaps)",
     "sum(tariff.visit_price(a, b) for a, b in gaps)"),
    ("stretches_are_summed_then_rounded_once", G,
     "tariff.charge(sum(tariff.stay_price(a, b) for a, b in gaps), self._discount(plate))",
     "sum(tariff.charge(tariff.stay_price(a, b), self._discount(plate)) for a, b in gaps)"),
    ("refund_is_rounded_up", G, "-(-net // (permit.days_paid * 10)) * 10", "net // (permit.days_paid * 10) * 10"),
    ("blocked_plate_cannot_buy", G, '''        if plate in self.blocked:
            raise ParkingError("blocked")
        if kind''', "        if kind"),
    ("emergency_permit_is_free", G, '''        if not plates.is_emergency(plate):
            permit.price''', '''        if True:
            permit.price'''),
    ("cancelled_permit_covers_rest_of_day", P, "self.cancelled + timedelta(days=1)", "self.cancelled"),
    ("cancelled_permits_do_not_count_to_the_limit", G, '''sum(p.kind == "standard" for p in live)''',
     '''sum(p.kind == "standard" and p.month == month for p in self._permits)'''),
    ("holder_inside_holds_no_second_space", G, "len(holders - set(self.inside))", "len(holders)"),
    ("takings_include_permits_and_refunds", G, "            if stamp.startswith",
     '''            if action in ("exit", "permit_buy") and stamp.startswith'''),
])


def at(month, day, hour=9, minute=0, year=2027, second=0):
    from datetime import datetime
    return datetime(year, month, day, hour, minute, second)


def garage(capacity=10, **kw):
    from parking.garage import Garage
    return Garage(capacity, **kw)


def refused(code, fn, *a, **kw):
    from parking.errors import ParkingError
    try:
        fn(*a, **kw)
    except ParkingError as e:
        assert e.code == code, (e.code, code)
    else:
        raise AssertionError("not refused: " + code)


def fee(g, plate, start, end):
    g.enter(plate, start)
    return g.exit(plate, end)["fee"]


def march(g, plate="AB12", kind="standard", when=None):
    """A permit for March 2027, bought in February unless said otherwise."""
    return g.buy_permit(plate, "2027-03", when or at(2, 20), kind)


@T.check("A visit of 15 minutes or less is free.")
def grace_period():
    g = garage()
    assert fee(g, "AB12", at(3, 1, 9), at(3, 1, 9, 15)) == 0
    assert fee(g, "AB12", at(3, 1, 10), at(3, 1, 10, 16)) == 300


@T.check("A stay costs 300 for the first hour and 150 for every further half hour or part of one.")
def first_hour_and_half_hours():
    g = garage()
    assert fee(g, "AB12", at(3, 1, 9), at(3, 1, 11, 1)) == 750


@T.check("each period is priced on its own as above and costs at most 2000.")
def daily_cap():
    g = garage()
    assert fee(g, "AB12", at(3, 1, 9), at(3, 2, 10)) == 2300


@T.check("Discounts do not add up: a plate entitled to both gets only the larger one.")
def larger_discount_only():
    g = garage(badges=["AB12"], residents=["AB12"])
    assert fee(g, "AB12", at(3, 1, 9), at(3, 1, 10, 30)) == 220


@T.check("A car already inside is refused at entry with code `already_inside`")
def barrier_refusals():
    g = garage()
    g.enter("AB12", at(3, 1))
    refused("already_inside", g.enter, "ab 12", at(3, 1))
    refused("not_inside", g.exit, "CD34", at(3, 1))
    assert len(g.log) == 1


@T.check("Permit ids are `\"P1\"`, `\"P2\"`, ... in the order of purchase.")
def buy_returns_the_permit():
    g = garage()
    assert march(g) == {"permit_id": "P1", "plate": "AB12", "month": "2027-03", "kind": "standard", "price": 9000}
    assert march(g, "CD34")["permit_id"] == "P2"


@T.check("A night permit costs 4000")
def night_permit_price():
    assert march(garage(), kind="night")["price"] == 4000


@T.check("A refused operation raises `ParkingError`, whose `code` says why; it changes nothing and writes no log line.")
def refused_purchase_leaves_no_trace():
    g = garage()
    refused("bad_kind", march, g, kind="weekly")
    refused("bad_month", g.buy_permit, "AB12", "2027-01", at(2, 20))
    assert g.log == [] and g.permits() == []
    assert march(g)["permit_id"] == "P1"


@T.check("Plates are compared, shown and logged in their standard form: capitals, without spaces or hyphens.")
def permit_plate_standard_form():
    g = garage()
    assert march(g, "ab-1 2")["plate"] == "AB12"
    refused("duplicate", march, g, "AB12")
    g.enter("Ab 12", at(3, 1, 9))
    got = g.exit("aB-12", at(3, 1, 12))
    assert (got["fee"], got["permit_id"]) == (0, "P1")


@T.check("A plate has 2 to 8 letters or digits in standard form")
def bad_plate_cannot_buy():
    g = garage()
    refused("bad_plate", march, g, "A")
    refused("bad_plate", march, g, "ABCDE12345")


@T.check("price x days from today to the end of the month (today included) / days in the month.")
def current_month_pro_rata():
    assert march(garage(), when=at(3, 10))["price"] == 6380


@T.check("A charge that falls in between is rounded down")
def permit_price_rounded_down():
    # April: 4000 x 7 / 30 = 933.3
    g = garage()
    assert g.buy_permit("AB12", "2027-04", at(4, 24), "night")["price"] == 930


@T.check("Badge holders pay 50% less on everything they are charged; residents pay 25% less.")
def discounts_on_permits():
    g = garage(badges=["BB1"], residents=["RR1"])
    assert march(g, "BB1")["price"] == 4500
    assert march(g, "RR1")["price"] == 6750


@T.check("Rounding is done once, on the final amount of an operation, never on its parts.")
def pro_rata_and_discount_rounded_once():
    # 9000 x 22 / 31 x 0.75 = 4790.3
    g = garage(residents=["RR1"])
    assert march(g, "RR1", when=at(3, 10))["price"] == 4790


@T.check("Emergency vehicles (standard plate beginning `EMG`) are never charged anything.")
def emergency_permit_is_free():
    g = garage()
    assert march(g, "EMG 7")["price"] == 0
    assert g.log[-1].endswith(" permit_buy EMG7 0")


@T.check("A permit can be bought for the current month or one of the two months after it")
def month_window():
    g = garage()
    g.buy_permit("AB12", "2027-02", at(12, 20, year=2026))
    refused("bad_month", g.buy_permit, "AB12", "2027-03", at(12, 20, year=2026))
    refused("bad_month", g.buy_permit, "AB12", "2026-11", at(12, 20, year=2026))


@T.check("or a value that is not a month, is refused with code `bad_month`. An unknown kind is refused with code `bad_kind`.")
def bad_month_and_kind():
    g = garage()
    refused("bad_month", g.buy_permit, "AB12", "2027-13", at(2, 20))
    refused("bad_month", g.buy_permit, "AB12", "March", at(2, 20))
    refused("bad_kind", march, g, kind="weekly")


@T.check("A plate holds at most one permit that is not cancelled per month, of either kind")
def one_permit_per_month():
    g = garage()
    first = march(g)
    refused("duplicate", march, g, kind="night")
    g.buy_permit("AB12", "2027-04", at(2, 20))
    g.cancel_permit(first["permit_id"], at(2, 21))
    assert march(g, kind="night", when=at(2, 22))["price"] == 4000


@T.check("A blocked plate (unpaid debts) is refused any new service, with code `blocked`.")
def blocked_plate_cannot_buy():
    refused("blocked", march, garage(blocked=["AB 12"]))


@T.check("No more standard permits may be active in one month than 40% of the capacity, rounded down")
def standard_permit_limit():
    g = garage(capacity=7)
    march(g, "AA1")
    march(g, "AA2")
    refused("sold_out", march, g, "AA3")
    march(g, "NN1", kind="night")
    g.buy_permit("AA3", "2027-04", at(2, 20))


@T.check("Night permits do not count.")
def night_permits_do_not_count_to_the_limit():
    g = garage(capacity=5)
    for plate in ("NN1", "NN2", "NN3"):
        march(g, plate, kind="night")
    march(g, "AA1")
    march(g, "AA2")


@T.check("No more standard permits may be active in one month")
def cancelled_permits_do_not_count_to_the_limit():
    g = garage(capacity=5)
    first = march(g, "AA1")
    march(g, "AA2")
    g.cancel_permit(first["permit_id"], at(2, 21))
    march(g, "AA3", when=at(2, 22))


@T.check("Operations arrive in time order: one dated earlier than the latest accepted operation is refused with code `bad_time`.")
def permits_keep_time_order():
    g = garage()
    g.enter("CD34", at(2, 25))
    refused("bad_time", march, g, when=at(2, 24))
    p = march(g, when=at(2, 26))
    refused("bad_time", g.enter, "EF56", at(2, 25))
    g.enter("EF56", at(2, 27))
    refused("bad_time", g.cancel_permit, p["permit_id"], at(2, 26))


@T.check("The new log actions are `permit_buy` and `permit_cancel`.")
def purchase_is_logged():
    g = garage()
    march(g, "ab 12", when=at(2, 20, 9, 5, second=40))
    assert g.log == ["2027-02-20T09:05 permit_buy AB12 9000"]


@T.check("The amount in a log line is what was taken; money paid out is written as a negative amount.")
def refund_is_logged_negative():
    g = garage()
    p = march(g)
    g.cancel_permit(p["permit_id"], at(2, 21, 8, 30))
    assert g.log[-1] == "2027-02-21T08:30 permit_cancel AB12 -9000"


@T.check("Time covered by a permit is free.")
def covered_visit_is_free():
    g = garage()
    march(g)
    g.enter("AB12", at(3, 3))
    got = g.exit("AB12", at(3, 8, 17))
    assert (got["fee"], got["permit_id"]) == (0, "P1")
    assert g.log[-1].endswith(" exit AB12 0")


@T.check("the permit that first covered any part of the visit, or `None`.")
def receipt_names_the_permit():
    g = garage()
    g.enter("CD34", at(3, 1, 9))
    assert g.exit("CD34", at(3, 1, 10))["permit_id"] is None
    march(g, when=at(3, 1, 11))
    g.buy_permit("AB12", "2027-04", at(3, 1, 11))
    g.enter("AB12", at(3, 31))
    assert g.exit("AB12", at(4, 1))["permit_id"] == "P1"


@T.check("It covers the days of its month from the day it is bought.")
def nothing_covered_before_the_purchase_day():
    g = garage()
    g.enter("AB12", at(3, 9, 23, 0))
    march(g, when=at(3, 10, 12))
    got = g.exit("AB12", at(3, 10, 13))
    assert (got["fee"], got["permit_id"]) == (300, "P1")


@T.check("Each unbroken stretch of a visit that no permit covers is priced as a stay of its own")
def time_past_the_month_is_charged():
    g = garage()
    march(g)
    g.enter("AB12", at(3, 30, 12))
    # 1 April 00:00 to 2 April 02:00: one full period and two hours more
    assert g.exit("AB12", at(4, 2, 2))["fee"] == 2600


@T.check("The grace period is given to a visit as a whole, never to a part of one.")
def no_grace_for_a_part_of_a_visit():
    g = garage()
    march(g)
    assert fee(g, "AB12", at(3, 31, 22), at(4, 1, 0, 10)) == 300


@T.check("00:00 to 08:00 and 18:00 to 24:00 of each day of its month.")
def night_permit_charges_the_day():
    g = garage()
    march(g, kind="night")
    g.enter("AB12", at(3, 1, 18))
    assert g.exit("AB12", at(3, 2, 8))["fee"] == 0
    g.enter("AB12", at(3, 2, 17))
    assert g.exit("AB12", at(3, 2, 19))["fee"] == 300


@T.check("and the fee is the sum of the stretches.")
def stretches_are_summed_then_rounded_once():
    # two stretches of 450, together 900, a quarter off: 675
    g = garage(residents=["AB12"])
    march(g, kind="night")
    assert fee(g, "AB12", at(3, 1, 16, 30), at(3, 2, 9, 30)) == 670


@T.check("Cancelling before the month starts refunds the whole price paid.")
def cancel_before_the_month():
    g = garage(residents=["AB12"])
    p = march(g)
    assert g.cancel_permit(p["permit_id"], at(2, 28, 23)) == 6750


@T.check("days after today / days that were paid for, less a fee of 500")
def cancel_during_the_month():
    g = garage()
    p = march(g, when=at(3, 10))  # 6380 for 22 days
    assert g.cancel_permit(p["permit_id"], at(3, 20)) == 2690


@T.check("a refund that falls in between is rounded up")
def refund_is_rounded_up():
    # 9000 x 21 / 31 - 500 = 5596.8
    g = garage()
    p = march(g)
    assert g.cancel_permit(p["permit_id"], at(3, 10)) == 5600


@T.check("less a fee of 500, and never less than nothing.")
def refund_is_never_negative():
    g = garage()
    p = march(g)
    assert g.cancel_permit(p["permit_id"], at(3, 30)) == 0


@T.check("A cancelled permit still covers the rest of the day it is cancelled on.")
def cancelled_permit_covers_rest_of_day():
    g = garage()
    p = march(g)
    g.enter("AB12", at(3, 5, 8))
    g.cancel_permit(p["permit_id"], at(3, 5, 9))
    assert g.exit("AB12", at(3, 5, 23, 0))["fee"] == 0
    assert fee(g, "AB12", at(3, 6, 9), at(3, 6, 10)) == 300


@T.check("Cancelling an unknown or already cancelled permit is refused with code `not_found`")
def cancel_twice_or_unknown():
    g = garage()
    p = march(g)
    refused("not_found", g.cancel_permit, "P9", at(2, 21))
    g.cancel_permit(p["permit_id"], at(2, 21))
    refused("not_found", g.cancel_permit, p["permit_id"], at(2, 21))


@T.check("cancelling after its month is over, with code `expired`.")
def cancel_after_the_month():
    g = garage()
    p = march(g)
    refused("expired", g.cancel_permit, p["permit_id"], at(4, 1, 0, 0))


@T.check("The day's takings are every amount taken that day minus every amount paid out that day.")
def takings_include_permits_and_refunds():
    from datetime import date
    g = garage(residents=["AB12"])
    p = g.buy_permit("AB12", "2027-04", at(2, 20))
    march(g, "CD34", when=at(3, 1, 9))
    fee(g, "EF56", at(3, 1, 10), at(3, 1, 11))
    g.cancel_permit(p["permit_id"], at(3, 1, 12))
    assert g.takings(date(2027, 3, 1)) == 9000 + 300 - 6750


@T.check("A space is held for every standard permit that covers today and whose car is not inside")
def spaces_are_held_for_holders():
    g = garage(capacity=5)
    march(g, "AA1")
    march(g, "AA2")
    march(g, "NN1", kind="night")
    for plate in ("C1", "C2", "C3"):
        g.enter(plate, at(3, 2))
    refused("full", g.enter, "C4", at(3, 2))
    refused("full", g.enter, "NN1", at(3, 2))
    g.enter("AA1", at(3, 2))
    g.enter("AA2", at(3, 2))


@T.check("standard permit that covers today and whose car is not inside")
def holder_inside_holds_no_second_space():
    g = garage(capacity=5)
    march(g, "AA1")
    march(g, "AA2")
    g.enter("AA1", at(3, 2))
    for plate in ("C1", "C2", "C3"):
        g.enter(plate, at(3, 2))
    refused("full", g.enter, "C4", at(3, 2))


@T.check("Emergency vehicles are admitted even when the car park is full.")
def emergency_ignores_held_spaces():
    g = garage(capacity=5)
    march(g, "AA1")
    march(g, "AA2")
    for plate in ("C1", "C2", "C3", "EMG1"):
        g.enter(plate, at(3, 2))
    assert g.occupancy() == 4


@T.check("Every list the software returns is sorted by month, where there is one, and then by plate.")
def permit_list_sorted_with_status():
    g = garage()
    g.buy_permit("BB1", "2027-04", at(2, 20))
    b = march(g, "BB1")
    march(g, "AA1", kind="night")
    g.cancel_permit(b["permit_id"], at(2, 21))
    got = g.permits()
    assert [(p["month"], p["plate"], p["status"]) for p in got] == [
        ("2027-03", "AA1", "active"), ("2027-03", "BB1", "cancelled"), ("2027-04", "BB1", "active")]
    assert g.permits("2027-04") == [{"permit_id": "P1", "plate": "BB1", "month": "2027-04", "kind": "standard",
                                     "price": 9000, "status": "active"}]


T.kind, T.ref2, T.silent = "extension", ref2, []
