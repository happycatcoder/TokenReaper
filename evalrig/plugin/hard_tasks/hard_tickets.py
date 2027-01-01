from . import Task

README = '''# boxoffice

Seat sales for a small group of venues. All state lives in one `boxoffice.office.Office`.

## Set-up

`Office(events, customers, vouchers=None)`:

- an event is `{"id", "promoter", "start", "doors", "prices", "seats", "wheelchair", "concessions", "early_bird",
  "final_sale", "limit"}`: `doors` is how many minutes before `start` the doors open, `prices` maps a tier to pence,
  `seats` maps a seat name to its tier, `wheelchair` lists the wheelchair spaces, `limit` is the ticket limit;
- `customers` maps an id to `{"member", "access", "credit"}` (`credit` is store credit in pence);
- `vouchers` maps a code to its value in pence.

Times are strings `"YYYY-MM-DDTHH:MM"`.

## Operations

- `office.hold(customer, event_id, seat, now)`
- `office.sell(customer, event_id, seat, now, concession=None, voucher=None, pay="card")` returns the ticket
- `office.cancel(customer, ticket_id, now)` returns `{"amount", "card", "credit"}`
- `office.check_in(ticket_id, now)`, `office.call_off(event_id, now)`
- `office.ticket(ticket_id)`, `office.credit(customer)`, `office.audit` (a list of entries)

The rules of the box office are in docs/policies.md; seats and entry are in docs/venue.md.
'''

POLICIES = '''# Policies

## General (every operation)

- All money is whole pence.
- A refused operation raises `boxoffice.errors.BoxOfficeError`, whose `code` says why, and changes nothing.
- When several reasons apply, the code reported is the first of: `unknown_ticket`, `not_owner`, `not_active`,
  `unknown_event`, `unknown_seat`, `final_sale`, `exchange_limit`, `promoter`, `closed`, `voucher`, `concession`,
  `seat_taken`, `access_only`, `limit`.
- Each operation that changes something writes exactly one audit entry
  `{"at", "action", "customer", "amount", "tickets"}`; refusals and price enquiries write none.
- `amount` is positive for money taken from the customer and negative for money given back.
- The booking fee and the exchange fee are the handling charges. Members pay no handling charges.
- No ticket can be issued, given up or changed for an event once its doors have opened (`closed`).
- No money is returned to anyone who gives up a ticket less than 48 hours before its event's doors open.

## Tickets

- A ticket is `{"id", "event", "seat", "customer", "concession", "voucher", "paid", "fee", "credit_used",
  "exchanges", "status"}`, and `status` is `active`, `used`, `cancelled` or `exchanged`.
- Only an `active` ticket can be used, cancelled or exchanged (`not_active`), and only by its customer (`not_owner`).
- `paid` is the admission price of the ticket, `fee` the booking fee paid on it, `voucher` the voucher pence on it.

## Prices and payment

- The admission price starts from the price of the seat's tier.
- An event with `early_bird` takes 10% off for anything bought more than 30 days before its start.
- Concessions are `child` 50%, `senior` 20% and `student` 10% off, only at events with `concessions`; other events
  charge the concession holder the full price.
- Discounts apply one after the other, early bird first; each is rounded to the nearest penny, half a penny upwards.
- A voucher comes off last and never takes a price below zero. Each voucher code can be used in one sale.
- The booking fee is 150 pence a ticket.
- With `pay="credit"` store credit is used as far as it goes and the card pays the rest.
- `credit_used` is the store credit that went into the admission price; credit counts towards admission before any
  handling charge.
- Money given back goes to store credit first, up to the ticket's `credit_used`, and the rest to the card.

## Cancelling

- The customer gets back `paid`. The booking fee is not returned.
- Tickets of a `final_sale` event cannot be cancelled or exchanged (`final_sale`).

## Exchanges

- An exchange gives up one ticket for a new ticket to any seat, of the same event or another.
- Exchanging a ticket for the very seat it holds is refused (`seat_taken`).
- `final_sale` stops only giving a ticket up: exchanging into a final-sale event is allowed.
- Both events must belong to the same promoter (`promoter`).
- The new ticket is priced as a sale made at the moment of the exchange.
- The ticket's concession and voucher travel with it to the new ticket.
- The customer pays, or gets back, the difference between the new admission price and the old ticket's `paid`.
- The exchange fee is 200 pence. No booking fee is charged on an exchange.
- A charge and a refund arising from one exchange are netted into one amount.
- A difference that is not returned is forfeited before netting: it cannot pay the exchange fee.
- The new ticket's `paid` is its own admission price, also when money was forfeited.
- The new ticket's `fee` is the booking fee carried over from the old one.
- The new ticket's `credit_used` is the old one's, less any credit given back, plus any credit spent now, but never
  more than its `paid`.
- `exchanges` counts the exchanges that led to a ticket. A ticket that has been exchanged twice cannot be exchanged
  again (`exchange_limit`).
- An exchange writes one audit entry with action `exchange` and `tickets` `[old id, new id]`.

## Called-off events

- Nothing can be issued for a called-off event (`closed`).
- A holder of a ticket for a called-off event may cancel or exchange it at any time, `final_sale` or not: neither
  the doors rule nor the 48-hour rule applies to giving it up.
- Then the booking fee is returned too, and a replacement ticket records a `fee` of 0.
- Such an exchange has no exchange fee, is never refused as `exchange_limit` and is not counted in `exchanges`.
'''

VENUE = '''# Seats and entry

- A seat with an active or used ticket is taken (`seat_taken`).
- A hold reserves a seat for one customer for 15 minutes; from the fifteenth minute on it has lapsed.
- Another customer's live hold makes a seat taken. A customer's own hold does not block them, and it ends when the
  seat is issued to them.
- A seat that is given up is free again at once.
- Wheelchair spaces are issued only to customers with `access` (`access_only`).
- A customer may have at most `limit` active or used tickets for one event at a time (`limit`).
- Checking a ticket in makes it `used`.
'''

PRICING = '''"""Admission prices and handling charges."""
from .catalog import parse
from .errors import BoxOfficeError
from .money import percent

CONCESSIONS = {"child": 50, "senior": 20, "student": 10}
BOOKING_FEE = 150


def admission(event, seat, concession, voucher_pence, now):
    price = event["prices"][event["seats"][seat]]
    if event.get("early_bird") and (parse(event["start"]) - parse(now)).total_seconds() > 30 * 86400:
        price -= percent(price, 10)
    if concession is not None:
        if concession not in CONCESSIONS:
            raise BoxOfficeError("concession")
        if event.get("concessions"):
            price -= percent(price, CONCESSIONS[concession])
    return max(0, price - voucher_pence)


def booking_fee(customer):
    return 0 if customer["member"] else BOOKING_FEE
'''

OFFICE = '''"""Box office state and the operations on it."""
from datetime import timedelta

from . import catalog, pricing
from .audit import entry
from .errors import BoxOfficeError

HOLD = timedelta(minutes=15)


class Office:
    def __init__(self, events, customers, vouchers=None):
        self.events = {e["id"]: dict(e) for e in events}
        self.customers = {k: dict(v) for k, v in customers.items()}
        self.vouchers = dict(vouchers or {})
        self.tickets = {}
        self.holds = {}  # (event, seat) -> (customer, datetime)
        self.audit = []

    # lookups

    def event(self, event_id):
        if event_id not in self.events:
            raise BoxOfficeError("unknown_event")
        return self.events[event_id]

    def ticket(self, ticket_id):
        return dict(self._ticket(ticket_id))

    def _ticket(self, ticket_id):
        if ticket_id not in self.tickets:
            raise BoxOfficeError("unknown_ticket")
        return self.tickets[ticket_id]

    def owned(self, customer, ticket_id):
        """The ticket, if `customer` may act on it."""
        ticket = self._ticket(ticket_id)
        if ticket["customer"] != customer:
            raise BoxOfficeError("not_owner")
        if ticket["status"] != "active":
            raise BoxOfficeError("not_active")
        return ticket

    def credit(self, customer):
        return self.customers[customer]["credit"]

    def is_sold(self, event_id, seat):
        """Is there a ticket on this seat?"""
        return any(t["event"] == event_id and t["seat"] == seat and t["status"] in ("active", "used")
                   for t in self.tickets.values())

    def is_free(self, customer, event_id, seat, now):
        hold = self.holds.get((event_id, seat))
        held = hold and hold[0] != customer and catalog.parse(now) - hold[1] < HOLD
        return not held and not self.is_sold(event_id, seat)

    def count_held(self, customer, event_id):
        return sum(t["customer"] == customer and t["event"] == event_id and t["status"] in ("active", "used")
                   for t in self.tickets.values())

    # operations

    def hold(self, customer, event_id, seat, now):
        event = self.event(event_id)
        if seat not in event["seats"]:
            raise BoxOfficeError("unknown_seat")
        if catalog.closed(event, now):
            raise BoxOfficeError("closed")
        if not self.is_free(customer, event_id, seat, now):
            raise BoxOfficeError("seat_taken")
        self.holds[event_id, seat] = (customer, catalog.parse(now))
        self.audit.append(entry(now, "hold", customer, 0, []))

    def sell(self, customer, event_id, seat, now, concession=None, voucher=None, pay="card"):
        event = self.event(event_id)
        if seat not in event["seats"]:
            raise BoxOfficeError("unknown_seat")
        if catalog.closed(event, now):
            raise BoxOfficeError("closed")
        if voucher is not None and voucher not in self.vouchers:
            raise BoxOfficeError("voucher")
        value = self.vouchers.get(voucher, 0)
        price = pricing.admission(event, seat, concession, value, now)
        person = self.customers[customer]
        if not self.is_free(customer, event_id, seat, now):
            raise BoxOfficeError("seat_taken")
        if seat in event.get("wheelchair", ()) and not person["access"]:
            raise BoxOfficeError("access_only")
        if self.count_held(customer, event_id) >= event.get("limit", 4):
            raise BoxOfficeError("limit")
        fee = pricing.booking_fee(person)
        spent = min(person["credit"], price + fee) if pay == "credit" else 0
        person["credit"] -= spent
        self.vouchers.pop(voucher, None)
        ticket = self.issue(customer, event_id, seat, concession=concession, voucher=value, paid=price, fee=fee,
                            credit_used=min(spent, price), exchanges=0)
        self.audit.append(entry(now, "sale", customer, price + fee, [ticket["id"]]))
        return dict(ticket)

    def issue(self, customer, event_id, seat, **fields):
        ticket = {"id": "T%d" % (len(self.tickets) + 1), "event": event_id, "seat": seat, "customer": customer,
                  "status": "active", **fields}
        self.tickets[ticket["id"]] = ticket
        self.holds.pop((event_id, seat), None)
        return ticket

    def cancel(self, customer, ticket_id, now):
        ticket = self.owned(customer, ticket_id)
        event = self.events[ticket["event"]]
        off = event.get("called_off", False)
        if not off:
            if event.get("final_sale"):
                raise BoxOfficeError("final_sale")
            if catalog.closed(event, now):
                raise BoxOfficeError("closed")
        back = ticket["paid"] + ticket["fee"] if off else (0 if catalog.late(event, now) else ticket["paid"])
        credit = min(back, ticket["credit_used"])
        self.customers[customer]["credit"] += credit
        ticket["status"] = "cancelled"
        self.audit.append(entry(now, "cancel", customer, -back, [ticket_id]))
        return {"amount": -back, "card": credit - back, "credit": -credit}

    def check_in(self, ticket_id, now):
        ticket = self._ticket(ticket_id)
        if ticket["status"] != "active":
            raise BoxOfficeError("not_active")
        ticket["status"] = "used"
        self.audit.append(entry(now, "check_in", ticket["customer"], 0, [ticket_id]))

    def call_off(self, event_id, now):
        self.event(event_id)["called_off"] = True
        self.audit.append(entry(now, "call_off", None, 0, []))
'''

CATALOG = '''"""Event times."""
from datetime import datetime, timedelta


def parse(stamp):
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M")


def doors_open(event):
    return parse(event["start"]) - timedelta(minutes=event["doors"])


def started(event, now):
    """Has the show itself begun?"""
    return parse(now) >= parse(event["start"])


def closed(event, now):
    """May tickets for this event no longer be issued?"""
    return bool(event.get("called_off")) or parse(now) >= doors_open(event)


def late(event, now):
    """Inside the no-money-back period."""
    return doors_open(event) - parse(now) < timedelta(hours=48)
'''

files = {
    "README.md": README, "docs/policies.md": POLICIES, "docs/venue.md": VENUE,
    "boxoffice/__init__.py": "",
    "boxoffice/errors.py": '''class BoxOfficeError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
''',
    "boxoffice/money.py": '''"""Whole-pence arithmetic."""


def percent(pence, pct):
    """pct percent of pence, half a penny upwards."""
    return (pence * pct + 50) // 100
''',
    "boxoffice/audit.py": '''def entry(at, action, customer, amount, tickets):
    return {"at": at, "action": action, "customer": customer, "amount": amount, "tickets": list(tickets)}
''',
    "boxoffice/catalog.py": CATALOG, "boxoffice/pricing.py": PRICING, "boxoffice/office.py": OFFICE,
    "tests/test_office.py": '''import unittest

from boxoffice.office import Office

EVENT = {"id": "e1", "promoter": "p", "start": "2027-06-10T20:00", "doors": 45, "prices": {"a": 2000},
         "seats": {"A1": "a"}, "wheelchair": [], "concessions": True, "early_bird": False, "final_sale": False,
         "limit": 4}


class T(unittest.TestCase):
    def test_sell_and_cancel(self):
        o = Office([EVENT], {"c": {"member": False, "access": False, "credit": 0}})
        t = o.sell("c", "e1", "A1", "2027-05-01T10:00")
        self.assertEqual((t["paid"], t["fee"]), (2000, 150))
        self.assertEqual(o.cancel("c", t["id"], "2027-05-02T10:00")["amount"], -2000)
''',
}

EXCHANGE = '''"""Swapping a ticket for another seat."""
from . import catalog, pricing
from .audit import entry
from .errors import BoxOfficeError

EXCHANGE_FEE = 200


def _plan(office, customer, ticket_id, event_id, seat, now, pay):
    old = office.owned(customer, ticket_id)
    source = office.events[old["event"]]
    target = office.event(event_id)
    if seat not in target["seats"]:
        raise BoxOfficeError("unknown_seat")
    off = source.get("called_off", False)
    if not off:
        if source.get("final_sale"):
            raise BoxOfficeError("final_sale")
        if old["exchanges"] >= 2:
            raise BoxOfficeError("exchange_limit")
    if source["promoter"] != target["promoter"]:
        raise BoxOfficeError("promoter")
    if catalog.closed(target, now) or (not off and catalog.closed(source, now)):
        raise BoxOfficeError("closed")
    person = office.customers[customer]
    if not office.is_free(customer, event_id, seat, now):
        raise BoxOfficeError("seat_taken")
    if seat in target.get("wheelchair", ()) and not person["access"]:
        raise BoxOfficeError("access_only")
    held = office.count_held(customer, event_id) - (old["event"] == event_id)
    if held >= target.get("limit", 4):
        raise BoxOfficeError("limit")
    price = pricing.admission(target, seat, old["concession"], old["voucher"], now)
    difference = price - old["paid"]
    if difference < 0 and not off and catalog.late(source, now):
        difference = 0
    fee = 0 if off or person["member"] else EXCHANGE_FEE
    returned_fee = old["fee"] if off else 0
    amount = difference + fee - returned_fee
    if amount > 0:
        credit = min(person["credit"], amount) if pay == "credit" else 0
    else:
        credit = -min(-amount, old["credit_used"])
    return {"old": old, "price": price, "fee": fee, "amount": amount, "credit": credit, "card": amount - credit,
            "kept_fee": old["fee"] - returned_fee, "count": old["exchanges"] + (not off)}


def _public(plan):
    return {k: plan[k] for k in ("price", "fee", "amount", "card", "credit")}


def quote(office, customer, ticket_id, event_id, seat, now, pay="card"):
    return _public(_plan(office, customer, ticket_id, event_id, seat, now, pay))


def exchange(office, customer, ticket_id, event_id, seat, now, pay="card"):
    plan = _plan(office, customer, ticket_id, event_id, seat, now, pay)
    old, credit = plan["old"], plan["credit"]
    office.customers[customer]["credit"] -= credit
    old["status"] = "exchanged"
    new = office.issue(customer, event_id, seat, concession=old["concession"], voucher=old["voucher"],
                       paid=plan["price"], fee=plan["kept_fee"],
                       credit_used=min(old["credit_used"] + credit, plan["price"]), exchanges=plan["count"])
    office.audit.append(entry(now, "exchange", customer, plan["amount"], [ticket_id, new["id"]]))
    return {**_public(plan), "ticket": new["id"]}
'''

ref = {"boxoffice/exchange.py": EXCHANGE}

ref2 = {"boxoffice/exchange.py": '''from dataclasses import dataclass

from .audit import entry
from .catalog import closed, late
from .errors import BoxOfficeError
from .pricing import admission


@dataclass
class Deal:
    price: int
    fee: int
    amount: int
    credit: int
    booking: int
    count: int

    def view(self):
        return dict(price=self.price, fee=self.fee, amount=self.amount, credit=self.credit,
                    card=self.amount - self.credit)


def refuse_if(*rules):
    for code, test in rules:
        if test():
            raise BoxOfficeError(code)


def work_out(office, who, tid, eid, seat, now, pay):
    old = office.owned(who, tid)
    src, dst, person = office.events[old["event"]], office.event(eid), office.customers[who]
    off = bool(src.get("called_off"))
    others = [t for k, t in office.tickets.items()
              if k != tid and t["customer"] == who and t["event"] == eid and t["status"] in ("active", "used")]
    refuse_if(("unknown_seat", lambda: seat not in dst["seats"]),
              ("final_sale", lambda: not off and src.get("final_sale")),
              ("exchange_limit", lambda: not off and old["exchanges"] > 1),
              ("promoter", lambda: dst["promoter"] != src["promoter"]),
              ("closed", lambda: closed(dst, now)),
              ("closed", lambda: not off and closed(src, now)),
              ("seat_taken", lambda: not office.is_free(who, eid, seat, now)),
              ("access_only", lambda: seat in dst["wheelchair"] and not person["access"]),
              ("limit", lambda: len(others) >= dst["limit"]))
    price = admission(dst, seat, old["concession"], old["voucher"], now)
    due = price - old["paid"]
    if not off and late(src, now):
        due = max(due, 0)
    fee = 200
    if off or person["member"]:
        fee = 0
    due += fee
    if off:
        due -= old["fee"]
    if due < 0:
        credit = max(due, -old["credit_used"])
    elif pay == "credit":
        credit = min(due, person["credit"])
    else:
        credit = 0
    return old, Deal(price, fee, due, credit, 0 if off else old["fee"], old["exchanges"] if off else old["exchanges"] + 1)


def quote(office, customer, ticket_id, event_id, seat, now, pay="card"):
    return work_out(office, customer, ticket_id, event_id, seat, now, pay)[1].view()


def exchange(office, customer, ticket_id, event_id, seat, now, pay="card"):
    old, deal = work_out(office, customer, ticket_id, event_id, seat, now, pay)
    office.tickets[ticket_id]["status"] = "exchanged"
    office.customers[customer]["credit"] -= deal.credit
    used = old["credit_used"] + deal.credit
    new = office.issue(customer, event_id, seat, concession=old["concession"], voucher=old["voucher"],
                       paid=deal.price, fee=deal.booking, credit_used=used if used < deal.price else deal.price,
                       exchanges=deal.count)
    office.audit.append(entry(now, "exchange", customer, deal.amount, (ticket_id, new["id"])))
    result = deal.view()
    result["ticket"] = new["id"]
    return result
'''}

PROMPT = '''Add ticket exchanges to the box office in this folder: a customer gives up a ticket for a seat at another event
(or another seat at the same one) and pays, or gets back, what is due. The rules are in docs/.

Put it in `boxoffice/exchange.py` with two functions:
- `quote(office, customer, ticket_id, event_id, seat, now, pay="card")` changes nothing and returns
  `{"price", "fee", "amount", "card", "credit"}`: the new admission price, the exchange fee, the net amount due
  (negative when money goes back) and how that amount splits between card and store credit (same signs, adding up to
  `amount`). It refuses whatever the exchange would refuse.
- `exchange(office, customer, ticket_id, event_id, seat, now, pay="card")` does it and returns the same dict plus
  `"ticket"`, the new ticket's id.'''

T = Task("hard_tickets", "event ticketing", PROMPT, files, ref, [
    ("same_event_swap_at_limit", "boxoffice/exchange.py", ' - (old["event"] == event_id)', ""),
    ("old_doors_closed", "boxoffice/exchange.py", " or (not off and catalog.closed(source, now))", ""),
    ("late_downgrade_forfeits_money", "boxoffice/exchange.py", "        difference = 0\n", "        pass\n"),
    ("voucher_travels", "boxoffice/exchange.py", 'voucher=old["voucher"],', "voucher=0,"),
    ("member_pays_no_exchange_fee", "boxoffice/exchange.py", 'off or person["member"]', "off"),
    ("refund_goes_to_credit_first", "boxoffice/exchange.py", 'credit = -min(-amount, old["credit_used"])', "credit = 0"),
    ("called_off_returns_booking_fee", "boxoffice/exchange.py", 'amount = difference + fee - returned_fee', "amount = difference + fee"),
    ("called_off_exchange_not_counted", "boxoffice/exchange.py", 'old["exchanges"] + (not off)', 'old["exchanges"] + 1'),
    ("others_hold_blocks", "boxoffice/exchange.py", "not office.is_free(customer, event_id, seat, now)", "office.is_sold(event_id, seat)")])
T.kind, T.ref2, T.silent = "extension", ref2, []


NOW = "2027-05-01T10:00"


def ev(i="e1", start="2027-06-10T20:00", **over):
    return {"id": i, "promoter": "p", "start": start, "doors": 45, "prices": {"a": 3000, "b": 2000, "c": 5000},
            "seats": {"A1": "a", "A2": "a", "B1": "b", "B2": "b", "C1": "c", "W1": "a"}, "wheelchair": ["W1"],
            "concessions": True, "early_bird": False, "final_sale": False, "limit": 4, **over}


def office(*events, **over):
    from boxoffice.office import Office
    people = {"c": {"member": False, "access": False, "credit": 0, **over},
              "d": {"member": False, "access": False, "credit": 0}}
    return Office(events or (ev(), ev("e2", "2027-06-20T20:00")), people, {"V": 1000, "BIG": 4000})


def sell(o, seat="A1", event="e1", now=NOW, **kw):
    return o.sell("c", event, seat, now, **kw)["id"]


def swap(o, t, seat="A1", event="e2", now=NOW, **kw):
    from boxoffice.exchange import exchange
    return exchange(o, "c", t, event, seat, now, **kw)


def ask(o, t, seat="A1", event="e2", now=NOW, who="c", **kw):
    from boxoffice.exchange import quote
    return quote(o, who, t, event, seat, now, **kw)


def refused(code, f, *a, **kw):
    from boxoffice.errors import BoxOfficeError
    try:
        f(*a, **kw)
    except BoxOfficeError as e:
        assert e.code == code, (e.code, code)
    else:
        raise AssertionError("not refused: " + code)


def state(o, t):
    return (o.ticket(t), o.credit("c"), len(o.audit), dict(o.vouchers))


@T.check("The booking fee is 150 pence a ticket.")
def sale_adds_booking_fee():
    o = office()
    sell(o)
    assert o.audit[-1]["amount"] == 3150


@T.check("The customer gets back `paid`. The booking fee is not returned.")
def cancel_keeps_booking_fee():
    o = office()
    assert o.cancel("c", sell(o), NOW)["amount"] == -3000


@T.check("No money is returned to anyone who gives up a ticket less than 48 hours before its event's doors open.")
def late_cancel_gets_nothing():
    o = office()
    assert o.cancel("c", sell(o), "2027-06-09T20:00")["amount"] == 0


@T.check("Another customer's live hold makes a seat taken.")
def hold_blocks_sale():
    o = office()
    o.hold("d", "e1", "A1", NOW)
    refused("seat_taken", sell, o)


@T.check("The customer pays, or gets back, the difference between the new admission price and the old ticket's `paid`.")
def upgrade_charges_difference():
    o = office()
    got = swap(o, sell(o), "C1")
    assert (got["price"], got["amount"], got["card"], got["credit"]) == (5000, 2200, 2200, 0), got
    assert o.ticket(got["ticket"])["paid"] == 5000


@T.check("A charge and a refund arising from one exchange are netted into one amount.")
def downgrade_nets_fee_against_refund():
    o = office()
    got = swap(o, sell(o), "B1")
    assert (got["amount"], got["fee"]) == (-800, 200), got
    assert o.audit[-1]["amount"] == -800


@T.check("Members pay no handling charges.")
def member_pays_no_exchange_fee():
    o = office(member=True)
    got = swap(o, sell(o), "C1")
    assert (got["fee"], got["amount"]) == (0, 2000), got


@T.check("The new ticket is priced as a sale made at the moment of the exchange.")
def early_bird_judged_at_exchange():
    o = office(ev(early_bird=True), ev("e2", "2027-06-20T20:00", early_bird=True))
    t = sell(o, now="2027-04-01T10:00")  # early: paid 2700
    got = swap(o, t, now="2027-06-01T10:00")
    assert (got["price"], got["amount"]) == (3000, 500), got


@T.check("The ticket's concession and voucher travel with it to the new ticket.")
def concession_travels():
    o = office()
    got = swap(o, sell(o, concession="child"), "C1")
    assert (got["price"], got["amount"]) == (2500, 1200), got
    assert o.ticket(got["ticket"])["concession"] == "child"


@T.check("charge the concession holder the full price.")
def concession_not_offered():
    o = office(ev(), ev("e2", concessions=False))
    assert swap(o, sell(o, concession="child"))["price"] == 3000


@T.check("The ticket's concession and voucher travel with it to the new ticket.")
def voucher_travels():
    o = office()
    got = swap(o, sell(o, voucher="V"), "C1")
    assert (got["price"], got["amount"]) == (4000, 2200), got
    assert o.ticket(got["ticket"])["voucher"] == 1000


@T.check("A voucher comes off last and never takes a price below zero.")
def voucher_never_below_zero():
    o = office()
    got = swap(o, sell(o, "C1", voucher="BIG"), "B1")  # paid 1000
    assert (got["price"], got["amount"]) == (0, -800), got


@T.check("each is rounded to the nearest penny, half a penny upwards.")
def discounts_rounded_half_up():
    o = office(ev(), ev("e2", prices={"a": 2005}))
    assert swap(o, sell(o, concession="student"))["price"] == 1804


@T.check("No booking fee is charged on an exchange.")
def no_second_booking_fee():
    o = office()
    got = swap(o, sell(o))
    assert (got["amount"], o.ticket(got["ticket"])["fee"]) == (200, 150), got


@T.check("The new ticket's `fee` is the booking fee carried over from the old one.")
def booking_fee_follows_ticket():
    o = office()
    new = swap(o, sell(o))["ticket"]
    o.call_off("e2", NOW)
    assert o.cancel("c", new, NOW)["amount"] == -3150


@T.check("A seat that is given up is free again at once.")
def old_ticket_given_up():
    o = office()
    t = sell(o)
    swap(o, t)
    assert o.ticket(t)["status"] == "exchanged"
    o.sell("d", "e1", "A1", NOW)


@T.check("An exchange writes one audit entry with action `exchange` and `tickets` `[old id, new id]`.")
def one_audit_entry():
    o = office()
    t = sell(o)
    before = len(o.audit)
    new = swap(o, t, "C1")["ticket"]
    assert len(o.audit) == before + 1, o.audit
    assert o.audit[-1] == {"at": NOW, "action": "exchange", "customer": "c", "amount": 2200, "tickets": [t, new]}


@T.check("changes nothing and returns")
def quote_changes_nothing():
    o = office(credit=9000)
    t = sell(o)
    before = state(o, t)
    first = ask(o, t, "C1", pay="credit")
    assert state(o, t) == before and ask(o, t, "C1", pay="credit") == first
    got = swap(o, t, "C1", pay="credit")
    assert {k: got[k] for k in first} == first


@T.check("A refused operation raises `boxoffice.errors.BoxOfficeError`, whose `code` says why, and changes nothing.")
def refusal_changes_nothing():
    o = office(credit=9000)
    t = sell(o)
    o.sell("d", "e2", "C1", NOW)
    before = state(o, t)
    refused("seat_taken", swap, o, t, "C1", pay="credit")
    assert state(o, t) == before


@T.check("and only by its customer (`not_owner`).")
def only_the_owner():
    o = office()
    refused("not_owner", ask, o, sell(o), who="d")


@T.check("Only an `active` ticket can be used, cancelled or exchanged (`not_active`)")
def used_ticket_refused():
    o = office()
    t = sell(o)
    o.check_in(t, "2027-06-10T19:30")
    refused("not_active", ask, o, t)


@T.check("No ticket can be issued, given up or changed for an event once its doors have opened (`closed`).")
def new_doors_closed():
    o = office(ev(), ev("e2", "2027-05-02T20:00"))
    t = sell(o)
    refused("closed", swap, o, t, now="2027-05-02T19:30")


@T.check("No ticket can be issued, given up or changed for an event once its doors have opened (`closed`).")
def old_doors_closed():
    o = office()
    t = sell(o)
    refused("closed", swap, o, t, now="2027-06-10T19:15")


@T.check("Another customer's live hold makes a seat taken.")
def others_hold_blocks():
    o = office()
    t = sell(o)
    o.hold("d", "e2", "A1", NOW)
    refused("seat_taken", swap, o, t, now="2027-05-01T10:14")


@T.check("from the fifteenth minute on it has lapsed.")
def lapsed_hold_ignored():
    o = office()
    t = sell(o)
    o.hold("d", "e2", "A1", NOW)
    swap(o, t, now="2027-05-01T10:15")


@T.check("A customer's own hold does not block them")
def own_hold_allowed():
    o = office()
    t = sell(o)
    o.hold("c", "e2", "A1", NOW)
    swap(o, t)


@T.check("Wheelchair spaces are issued only to customers with `access` (`access_only`).")
def wheelchair_needs_access():
    o = office()
    refused("access_only", swap, o, sell(o), "W1")


@T.check("A customer may have at most `limit` active or used tickets for one event at a time (`limit`).")
def limit_at_new_event():
    o = office(ev(), ev("e2", limit=1))
    t = sell(o)
    sell(o, "B1", "e2")
    refused("limit", swap, o, t)


@T.check("A customer may have at most `limit` active or used tickets for one event at a time (`limit`).")
def same_event_swap_at_limit():
    o = office(ev(limit=1))
    swap(o, sell(o), "A2", "e1")


@T.check("Tickets of a `final_sale` event cannot be cancelled or exchanged (`final_sale`).")
def final_sale_refused():
    o = office(ev(final_sale=True), ev("e2"))
    refused("final_sale", swap, o, sell(o))


@T.check("Both events must belong to the same promoter (`promoter`).")
def other_promoter_refused():
    o = office(ev(), ev("e2", promoter="q"))
    refused("promoter", swap, o, sell(o))


@T.check("A ticket that has been exchanged twice cannot be exchanged")
def third_exchange_refused():
    o = office()
    t = sell(o)
    t = swap(o, t)["ticket"]
    t = swap(o, t, "A2")["ticket"]
    assert o.ticket(t)["exchanges"] == 2
    refused("exchange_limit", swap, o, t, "A1", "e1")


@T.check("When several reasons apply, the code reported is the first of:")
def first_reason_wins():
    o = office(ev(final_sale=True), ev("e2", promoter="q"))
    t = sell(o)
    o.sell("d", "e2", "A1", NOW)
    refused("final_sale", swap, o, t)
    refused("unknown_seat", swap, o, t, "Z9")


@T.check("A difference that is not returned is forfeited before netting: it cannot pay the exchange fee.")
def late_downgrade_forfeits_money():
    o = office()
    t = sell(o)
    got = swap(o, t, "B1", now="2027-06-09T20:00")
    assert got["amount"] == 200, got


@T.check("The new ticket's `paid` is its own admission price, also when money was forfeited.")
def forfeited_money_stays_gone():
    o = office()
    new = swap(o, sell(o), "B1", now="2027-06-09T20:00")["ticket"]
    assert o.cancel("c", new, "2027-06-10T10:00")["amount"] == -2000


@T.check("Money given back goes to store credit first, up to the ticket's `credit_used`, and the rest to the card.")
def refund_goes_to_credit_first():
    o = office(credit=500)
    got = swap(o, sell(o, pay="credit"), "B1")
    assert (got["amount"], got["credit"], got["card"]) == (-800, -500, -300), got
    assert o.credit("c") == 500


@T.check("With `pay=\"credit\"` store credit is used as far as it goes and the card pays the rest.")
def upgrade_paid_from_credit():
    o = office(credit=700)
    got = swap(o, sell(o), "C1", pay="credit")
    assert (got["credit"], got["card"], o.credit("c")) == (700, 1500, 0), got
    assert o.ticket(got["ticket"])["credit_used"] == 700


@T.check("The new ticket's `credit_used` is the old one's, less any credit given back")
def credit_portion_carries_over():
    o = office(credit=2500)
    new = swap(o, sell(o, pay="credit"), "A1")["ticket"]
    assert o.cancel("c", new, NOW)["credit"] == -2500


@T.check("Such an exchange has no exchange fee")
def called_off_no_exchange_fee():
    o = office()
    t = sell(o)
    o.call_off("e1", NOW)
    assert swap(o, t)["fee"] == 0


@T.check("Then the booking fee is returned too, and a replacement ticket records a `fee` of 0.")
def called_off_returns_booking_fee():
    o = office()
    t = sell(o)
    o.call_off("e1", NOW)
    got = swap(o, t)
    assert got["amount"] - got["fee"] == -150, got
    assert o.ticket(got["ticket"])["fee"] == 0


@T.check("neither\n  the doors rule nor the 48-hour rule applies to giving it up.")
def called_off_has_no_time_limit():
    o = office(ev(final_sale=True), ev("e2", "2027-06-20T20:00"))
    t = sell(o)
    o.call_off("e1", NOW)
    got = swap(o, t, "B1", now="2027-06-11T12:00")
    assert got["price"] == 2000 and got["amount"] <= -1000, got


@T.check("is never refused as `exchange_limit` and is not counted in `exchanges`.")
def called_off_exchange_not_counted():
    o = office()
    t = sell(o)
    o.call_off("e1", NOW)
    assert o.ticket(swap(o, t)["ticket"])["exchanges"] == 0


@T.check("Nothing can be issued for a called-off event (`closed`).")
def cannot_move_to_called_off():
    o = office()
    t = sell(o)
    o.call_off("e2", NOW)
    refused("closed", swap, o, t)
