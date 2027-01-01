import json

from . import Task

SPEC = '''# Monthly invoice rules

`billing.invoice.invoice(member, bookings, day_passes, month)` returns the invoice of one member for one month.
All money is in whole cents. Prices are in `docs/plans.json`.

## Arguments

- `member`: dict with `plan` ("flex", "fixed" or "team"), `joined` (ISO date), and optionally `left` (ISO date or null),
  `seats` (team plan only), `nonprofit` (bool), `credit_cents` (int) and `unpaid_cents` (int). Missing optional values are
  null, false or 0.
- `bookings`: list of dicts with `room` ("small", "large" or "studio"), `start` ("YYYY-MM-DDTHH:MM"), `minutes` (int),
  `status` ("held", "noshow" or "cancelled") and, for a cancelled one, `cancelled_at` ("YYYY-MM-DDTHH:MM").
- `day_passes`: list of ISO dates on which the member used a day desk.
- `month`: "YYYY-MM".

## Result

A dict with exactly these keys, all integers: `membership`, `rooms`, `desk`, `discount`, `tax`, `late_fee`,
`credit_used`, `credit_left`, `total`.

`total` is membership + rooms + desk - discount + tax - credit_used + late_fee.

## Rounding

Every proration and every percentage is rounded to the nearest cent with half a cent going up. Each is rounded once,
on the line it produces (the membership line, the discount line, the tax line, the late fee line).

## Membership

- The monthly fee of the plan is in `docs/plans.json`. The team fee is per billed seat.
- A team is billed for at least the plan's `min_seats`, even if it has fewer seats.
- In the month of joining or leaving, the fee is prorated by days: days of membership in the month divided by days in
  the month. The joining day and the day in `left` both count as days of membership.

## Meeting rooms

- A booking belongs to the month in which it starts. Bookings of other months are ignored.
- Each booking is billed in blocks of 30 minutes, rounded up, each booking on its own.
- A booking that starts on a Saturday or Sunday is charged at half the hourly rate.

### Included minutes

- Each plan includes some room minutes per month (`included_minutes`; for a team it is per billed seat).
- In a month of joining or leaving, the included minutes are prorated by the same days, then rounded down to a
  multiple of 30.
- Included minutes are used by bookings in order of their start, whatever order the list has. A booking may be covered
  in part; only the uncovered blocks are charged.
- The studio is never covered by included minutes and never uses them up.

### Cancellations

- A booking cancelled 24 hours or more before its start costs nothing and uses no included minutes.
- A booking cancelled later than that is charged half of its price. A late cancellation never uses included minutes.
- A no-show is treated exactly like a held booking.

## Day passes

- Only the flex plan pays for day passes. On the other plans the day desk is free.
- Only passes dated in the invoiced month count, and two passes on the same date count once.
- The first `free_day_passes` days of the month are free; each further day costs `day_pass`.

## Discounts

- A nonprofit gets 15 % off the membership and rooms lines. Day passes are never discounted.
- A team billed for 10 seats or more gets 10 % off the membership line.
- The two discounts do not stack: a member entitled to both gets only the one that is larger in cents.

## Tax

Tax is 8 % of membership + rooms + desk - discount.

## Late fee

- If `unpaid_cents` is more than 5000, a late fee of 2 % of it is charged, but never less than 500.
- A nonprofit never pays a late fee.
- The late fee is not taxed, and the unpaid amount itself is not part of this invoice.

## Credit

- Account credit is applied after tax. It pays anything on the invoice except the late fee.
- `credit_left` is what remains of `credit_cents`.

## Errors

`invoice` raises `ValueError` for an unknown plan, an unknown room, or a booking of 0 minutes or less.
'''

PLANS = {"plans": {"flex": {"fee": 9000, "included_minutes": 0, "min_seats": 1},
                   "fixed": {"fee": 25000, "included_minutes": 240, "min_seats": 1},
                   "team": {"fee": 18000, "included_minutes": 120, "min_seats": 3}},
         "rooms_per_hour": {"small": 1200, "large": 3000, "studio": 4500},
         "day_pass": 1500, "free_day_passes": 4}

MONEY = '''"""Money helpers. Amounts are integer cents."""


def percent(cents, pct):
    """`pct` percent of `cents`, rounded the accountants' way (avoids upward bias over many invoices)."""
    return round(cents * pct / 100)
'''

files = {
    "docs/billing.md": SPEC,
    "docs/plans.json": json.dumps(PLANS, indent=2) + "\n",
    "billing/__init__.py": "",
    "billing/money.py": MONEY,
    "billing/invoice.py": '''"""Monthly invoices. The rules are in docs/billing.md."""


def invoice(member, bookings, day_passes, month):
    raise NotImplementedError
''',
    "tests/test_invoice.py": '''import unittest

from billing.invoice import invoice


class T(unittest.TestCase):
    def test_plain_flex_month(self):
        r = invoice({"plan": "flex", "joined": "2025-01-10"}, [], [], "2026-03")
        self.assertEqual((r["membership"], r["tax"], r["total"]), (9000, 720, 9720))

    def test_one_small_room_hour(self):
        b = [{"room": "small", "start": "2026-03-04T10:00", "minutes": 60, "status": "held"}]
        self.assertEqual(invoice({"plan": "flex", "joined": "2025-01-10"}, b, [], "2026-03")["rooms"], 1200)
''',
}

INVOICE = '''"""Monthly invoices. The rules are in docs/billing.md."""
import calendar
import json
from datetime import date, datetime, timedelta
from pathlib import Path

CONF = json.loads((Path(__file__).resolve().parents[1] / "docs/plans.json").read_text())


def pc(cents, num, den):
    return (2 * cents * num + den) // (2 * den)


def invoice(member, bookings, day_passes, month):
    if member["plan"] not in CONF["plans"]:
        raise ValueError("plan")
    plan = CONF["plans"][member["plan"]]
    y, m = int(month[:4]), int(month[5:])
    n = calendar.monthrange(y, m)[1]
    first, last = date(y, m, 1), date(y, m, n)
    start = max(first, date.fromisoformat(member["joined"]))
    end = min(last, date.fromisoformat(member["left"])) if member.get("left") else last
    days = max(0, (end - start).days + 1)
    seats = max(member.get("seats") or 0, plan["min_seats"]) if member["plan"] == "team" else 1
    membership = pc(plan["fee"] * seats, days, n)
    free = plan["included_minutes"] * seats * days // n // 30 * 30
    rooms = 0
    for b in sorted(bookings, key=lambda b: b["start"]):
        if b["room"] not in CONF["rooms_per_hour"] or b["minutes"] <= 0:
            raise ValueError("booking")
        if b["start"][:7] != month:
            continue
        at = datetime.fromisoformat(b["start"])
        late = False
        if b["status"] == "cancelled":
            if at - datetime.fromisoformat(b["cancelled_at"]) >= timedelta(hours=24):
                continue
            late = True
        mins = -(-b["minutes"] // 30) * 30
        if b["room"] != "studio" and not late:
            used = min(free, mins)
            free -= used
            mins -= used
        cost = CONF["rooms_per_hour"][b["room"]] * mins // 60
        if at.weekday() >= 5:
            cost //= 2
        if late:
            cost //= 2
        rooms += cost
    desk = 0
    if member["plan"] == "flex":
        d = {p for p in day_passes if p[:7] == month}
        desk = max(0, len(d) - CONF["free_day_passes"]) * CONF["day_pass"]
    discount = 0
    if member.get("nonprofit"):
        discount = pc(membership + rooms, 15, 100)
    if member["plan"] == "team" and seats >= 10:
        discount = max(discount, pc(membership, 10, 100))
    tax = pc(membership + rooms + desk - discount, 8, 100)
    late_fee = 0
    unpaid = member.get("unpaid_cents") or 0
    if unpaid > 5000 and not member.get("nonprofit"):
        late_fee = max(500, pc(unpaid, 2, 100))
    owed = membership + rooms + desk - discount + tax
    credit = member.get("credit_cents") or 0
    used = min(credit, owed)
    return {"membership": membership, "rooms": rooms, "desk": desk, "discount": discount, "tax": tax, "late_fee": late_fee,
            "credit_used": used, "credit_left": credit - used, "total": owed - used + late_fee}
'''

T = Task("spec_billing", "billing",
         "Implement billing.invoice.invoice as docs/billing.md describes it, with the prices in docs/plans.json. The visible tests "
         "are in tests/ and are only a small sample of the rules.",
         files, {"billing/invoice.py": INVOICE},
         [("team_minimum_seats", "billing/invoice.py", 'max(member.get("seats") or 0, plan["min_seats"])', 'member.get("seats", 1)'),
          ("weekend_half_rate", "billing/invoice.py", "cost //= 2\n        if late:", "pass\n        if late:"),
          ("late_cancel_uses_no_included_minutes", "billing/invoice.py", ' and not late:', ':'),
          ("discounts_do_not_stack", "billing/invoice.py", "discount = max(discount,", "discount = discount + ("),
          ("nonprofit_no_late_fee", "billing/invoice.py", ' and not member.get("nonprofit"):\n        late_fee', ':\n        late_fee'),
          ("half_up_rounding", "billing/invoice.py", "return (2 * cents * num + den) // (2 * den)", "return round(cents * num / den)")])


def inv(plan="flex", bookings=(), passes=(), month="2026-03", **kw):
    from billing.invoice import invoice
    return invoice({"plan": plan, "joined": "2024-01-01", **kw}, list(bookings), list(passes), month)


def bk(start, minutes=60, room="small", status="held", **kw):
    return dict(room=room, start=start, minutes=minutes, status=status, **kw)


WED, SAT = "2026-03-04T10:00", "2026-03-07T10:00"


@T.check("A dict with exactly these keys, all integers")
def result_keys():
    r = inv()
    assert set(r) == {"membership", "rooms", "desk", "discount", "tax", "late_fee", "credit_used", "credit_left", "total"}
    assert all(type(v) is int for v in r.values()) and r["total"] == 9720


@T.check("Every proration and every percentage is rounded to the nearest cent with half a cent going up.")
def half_up_rounding():
    # 2 % of 50,025 is 1000.5
    assert inv(unpaid_cents=50025)["late_fee"] == 1001


@T.check("The joining day and the day in `left` both count as days of membership.")
def prorated_join_and_leave():
    assert inv(joined="2026-03-20")["membership"] == 3484  # 9000 * 12 / 31
    assert inv(left="2026-03-10")["membership"] == 2903  # 9000 * 10 / 31


@T.check("A team is billed for at least the plan's `min_seats`, even if it has fewer seats.")
def team_minimum_seats():
    assert inv("team", seats=2)["membership"] == 54000


@T.check("Each booking is billed in blocks of 30 minutes, rounded up, each booking on its own.")
def blocks_per_booking():
    assert inv(bookings=[bk(WED, 10), bk("2026-03-05T10:00", 31)])["rooms"] == 600 + 1200


@T.check("A booking that starts on a Saturday or Sunday is charged at half the hourly rate.")
def weekend_half_rate():
    assert inv(bookings=[bk(SAT)])["rooms"] == 600


@T.check("A booking belongs to the month in which it starts.")
def month_of_booking():
    assert inv(bookings=[bk("2026-02-27T10:00"), bk("2026-04-01T10:00"), bk(WED)])["rooms"] == 1200


@T.check("Included minutes are used by bookings in order of their start, whatever order the list has.")
def included_minutes_in_start_order():
    b = [bk("2026-03-10T10:00", 240, "large"), bk("2026-03-03T10:00", 240, "small")]
    assert inv("fixed", b)["rooms"] == 12000


@T.check("In a month of joining or leaving, the included minutes are prorated by the same days, then rounded down to a")
def included_minutes_prorated():
    # 240 * 12 / 31 = 92.9, so 90 minutes of the two hours are covered
    assert inv("fixed", [bk("2026-03-25T10:00", 120)], joined="2026-03-20")["rooms"] == 600


@T.check("The studio is never covered by included minutes and never uses them up.")
def studio_outside_allowance():
    b = [bk(WED, 60, "studio"), bk("2026-03-05T10:00", 240)]
    assert inv("fixed", b)["rooms"] == 4500


@T.check("A booking cancelled 24 hours or more before its start costs nothing")
def cancelled_in_time_is_free():
    assert inv(bookings=[bk(WED, status="cancelled", cancelled_at="2026-03-03T10:00")])["rooms"] == 0


@T.check("A late cancellation never uses included minutes.")
def late_cancel_uses_no_included_minutes():
    b = [bk(WED, 240, status="cancelled", cancelled_at="2026-03-04T09:00"), bk("2026-03-05T10:00", 240)]
    assert inv("fixed", b)["rooms"] == 2400  # half of the cancelled 4800; the held one is covered


@T.check("A no-show is treated exactly like a held booking.")
def noshow_is_held():
    assert inv("fixed", [bk(WED, 240, status="noshow"), bk("2026-03-05T10:00", 60)])["rooms"] == 1200


@T.check("Only passes dated in the invoiced month count, and two passes on the same date count once.")
def day_passes_distinct_dates():
    p = ["2026-03-%02d" % i for i in (2, 3, 4, 5, 6, 6)] + ["2026-02-27"]
    assert inv(passes=p)["desk"] == 1500
    assert inv("fixed", passes=p)["desk"] == 0


@T.check("A nonprofit gets 15 % off the membership and rooms lines. Day passes are never discounted.")
def nonprofit_discount_not_on_desk():
    r = inv(bookings=[bk(WED)], passes=["2026-03-%02d" % i for i in range(2, 7)], nonprofit=True)
    assert r["discount"] == 1530 and r["tax"] == 814  # 8 % of 9000 + 1200 + 1500 - 1530


@T.check("The two discounts do not stack: a member entitled to both gets only the one that is larger in cents.")
def discounts_do_not_stack():
    assert inv("team", seats=10)["discount"] == 18000
    assert inv("team", seats=10, nonprofit=True)["discount"] == 27000


@T.check("If `unpaid_cents` is more than 5000, a late fee of 2 % of it is charged, but never less than 500.")
def late_fee_threshold_and_floor():
    assert inv(unpaid_cents=5000)["late_fee"] == 0
    assert inv(unpaid_cents=5001)["late_fee"] == 500


@T.check("A nonprofit never pays a late fee.")
def nonprofit_no_late_fee():
    assert inv(unpaid_cents=90000, nonprofit=True)["late_fee"] == 0


@T.check("The late fee is not taxed, and the unpaid amount itself is not part of this invoice.")
def late_fee_not_taxed():
    r = inv(unpaid_cents=90000)
    assert r["tax"] == 720 and r["total"] == 9720 + 1800


@T.check("Account credit is applied after tax. It pays anything on the invoice except the late fee.")
def credit_after_tax_not_late_fee():
    r = inv(unpaid_cents=90000, credit_cents=20000)
    assert (r["credit_used"], r["credit_left"], r["total"]) == (9720, 10280, 1800)


@T.check("`invoice` raises `ValueError` for an unknown plan, an unknown room, or a booking of 0 minutes or less.")
def errors():
    for bad in (lambda: inv("gold"), lambda: inv(bookings=[bk(WED, room="hall")]), lambda: inv(bookings=[bk(WED, 0)])):
        try:
            bad()
        except ValueError:
            continue
        raise AssertionError
