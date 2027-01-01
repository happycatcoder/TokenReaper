import datetime

from . import Task

README = '''# library

Lending desk for a town library: loans, renewals, holds and fines. The lending rules are in `docs/rules.md`.

## Interface

`library.service.Library(closed=())`, where `closed` holds the extra closed dates (`datetime.date`). All dates are
`datetime.date`, all money is whole cents, and every refused request raises `library.errors.Refused` and changes nothing.

- `add_member(member, kind)`: kind is `"adult"`, `"child"` or `"staff"`.
- `add_copy(barcode, title, kind, on)`: kind is `"book"` or `"dvd"`.
- `checkout(member, barcode, on)` returns the due date.
- `renew(barcode, on)` returns the new due date.
- `return_copy(barcode, on)` returns the fine charged by this return.
- `place_hold(member, title, on)`, `cancel_hold(member, title, on)`
- `balance(member)`, `pay(member, cents, on)`
- `where(barcode, on)` returns `("loan", member)`, `("held", member)` or `("shelf", None)`.
- `queue(title, on)` returns the members holding the title, waiting or set aside, oldest hold first.
'''

RULES = '''# Lending rules

## Open days

- The library is closed on Sundays and on the extra closed dates; every other day is an open day.

## Loans

- Books are lent for 21 days and DVDs for 7 days.
- A due date that falls on a closed day moves to the next open day.
- Adults may have 10 items on loan at once, children 4 and staff 20.
- A child may have no more than 2 DVDs on loan at once.
- A loan is overdue from the day after its due date, and a member with an overdue loan cannot check anything out.
- A member who owes more than 500 cents is blocked. A blocked member cannot check out or renew.
- A blocked member may still place holds.

## Renewals

- A loan can be renewed at most 2 times.
- The new due date is one loan period after the day of renewal, moved off closed days as usual.
- A loan cannot be renewed while there is a waiting hold on its title. A hold is waiting until a copy is set aside for it.
- A loan more than 3 calendar days past its due date cannot be renewed.
- Renewing an overdue loan charges the fine for the days already late at once.

## Holds

- A member cannot hold a title they have on loan.
- A member can have only one hold on a title at a time.
- A member can have at most 5 holds at once, waiting and set aside together.
- When a copy becomes free (returned, newly added, or given up by another hold) it is set aside for the oldest waiting
  hold on its title. A hold placed while a copy is on the shelf gets that copy at once.
- A blocked member is passed over when a copy is set aside, but keeps their place in the queue.
- Paying does not by itself set a copy aside: a copy already on the shelf stays there until it is next freed or a
  hold is placed on its title.
- A copy set aside for one member cannot be checked out by anyone else.
- The pickup deadline is the 5th open day after the day the copy is set aside.
- A hold not picked up by its deadline lapses: the member loses it and the copy goes to the next waiting hold, as if
  set aside on the day after the missed deadline.
- Cancelling a hold that has a copy set aside passes the copy to the next waiting hold.
- Checking out a title ends the member's own hold on it; a different copy set aside for that hold is passed on.

## Fines

- Books are fined 25 cents and DVDs 100 cents for each late day.
- Only open days after the due date, up to and including the day of return or renewal, count as late days.
- A book exactly 1 day late is not fined; at 2 or more late days every one is charged, the first included.
- That grace is judged on each charge (renewal or return) by itself, from the late days of that charge.
- DVDs have no such grace.
- The fines of one loan, renewals included, stop at 1000 cents for a book and 1500 cents for a DVD.
- Staff pay no fines.
- Children pay half of each charge, rounded down to a whole cent; the cap is applied before halving.

## Payments

- A payment must be more than 0 and no more than the member owes.
'''

files = {
    "README.md": README,
    "docs/rules.md": RULES,
    "library/__init__.py": "",
    "library/errors.py": '''class Refused(Exception):
    """The desk says no."""
''',
    "library/data/policies.json": '''{
  "period_days": {"book": 21, "dvd": 21},
  "daily_cents": {"book": 25, "dvd": 100},
  "cap_cents": {"book": 1000, "dvd": 1500},
  "grace_days": {"book": 1, "dvd": 0},
  "loan_limit": {"adult": 10, "child": 4, "staff": 20},
  "child_dvd_limit": 2,
  "block_over_cents": 500,
  "renewal_limit": 2,
  "renewal_late_days": 3,
  "hold_limit": 5,
  "pickup_open_days": 5
}
''',
    "library/policies.py": '''import json
from pathlib import Path

POLICY = json.loads((Path(__file__).parent / "data" / "policies.json").read_text())
''',
    "library/calendar.py": '''"""Open and closed days."""
from datetime import timedelta

DAY = timedelta(days=1)


class Calendar:
    def __init__(self, closed=()):
        self.closed = set(closed)

    def is_open(self, day):
        return day.weekday() != 6 and day not in self.closed

    def next_open(self, day):
        """`day` itself if open."""
        while not self.is_open(day):
            day += DAY
        return day

    def nth_open_after(self, day, n):
        while n:
            day += DAY
            n -= self.is_open(day)
        return day

    def days_late(self, due, on):
        # a day is a day: the book was out of the building either way
        return max(0, (on - due).days)
''',
    "library/catalog.py": '''"""Members, copies, loans."""
from dataclasses import dataclass


@dataclass
class Member:
    id: str
    kind: str
    owes: int = 0


@dataclass
class Loan:
    member: str
    due: object
    renewals: int = 0
    fined: int = 0  # fine run up by this loan, before any reduction


@dataclass
class Hold:
    member: str
    title: str
    barcode: str = None
    until: object = None


@dataclass
class Copy:
    barcode: str
    title: str
    kind: str
    loan: Loan = None
    hold: Hold = None
''',
    "library/accounts.py": '''"""Money owed."""
from .errors import Refused
from .policies import POLICY


def blocked(member):
    # the desk rounds in the library's favour: at the limit is over the limit
    return member.owes >= POLICY["block_over_cents"]


def pay(member, cents):
    if not 0 < cents <= member.owes:
        raise Refused("bad amount")
    member.owes -= cents
''',
    "library/fines.py": '''"""Late fines."""
from .policies import POLICY


def charge(member, copy, late):
    """Charge `late` days on the loan of `copy`; returns the cents charged."""
    if member.kind == "staff" or late <= POLICY["grace_days"][copy.kind]:
        return 0
    # the cap protects borrowers from runaway charges
    amount = min(late * POLICY["daily_cents"][copy.kind], POLICY["cap_cents"][copy.kind])
    copy.loan.fined += amount
    if member.kind == "child":
        amount //= 2
    member.owes += amount
    return amount
''',
    "library/holds.py": '''"""The hold queue."""
from datetime import timedelta

from .accounts import blocked
from .catalog import Hold
from .errors import Refused
from .policies import POLICY


class Holds:
    def __init__(self, calendar, members, copies):
        self.calendar, self.members, self.copies = calendar, members, copies
        self.items = []  # oldest first

    def find(self, member, title):
        return next((h for h in self.items if h.member == member and h.title == title), None)

    def waiting(self, title):
        return [h for h in self.items if h.title == title and h.barcode is None]

    def assign(self, copy, on):
        """Set a free copy aside for whoever is next."""
        copy.hold = None
        for h in self.waiting(copy.title):
            if not blocked(self.members[h.member]):
                h.barcode, copy.hold = copy.barcode, h
                h.until = self.calendar.nth_open_after(on, POLICY["pickup_open_days"])
                return

    def expire(self, on):
        while True:
            late = [h for h in self.items if h.barcode and h.until < on]
            if not late:
                return
            h = min(late, key=lambda x: x.until)
            self.items.remove(h)
            self.assign(self.copies[h.barcode], h.until + timedelta(days=1))

    def place(self, member, title):
        if self.find(member, title):
            raise Refused("already held")
        if sum(h.member == member for h in self.items) >= POLICY["hold_limit"]:
            raise Refused("too many holds")
        self.items.append(Hold(member, title))

    def cancel(self, member, title, on):
        h = self.find(member, title)
        if h is None:
            raise Refused("no such hold")
        self.items.remove(h)
        if h.barcode:
            # back to the shelf; the desk picks it up from there
            self.copies[h.barcode].hold = None
''',
    "library/loans.py": '''"""Checking out."""
from .accounts import blocked
from .catalog import Loan
from .errors import Refused
from .policies import POLICY


def checkout(lib, member, copy, on):
    if copy.loan:
        raise Refused("on loan")
    # a copy that is in the building can be lent
    if blocked(member):
        raise Refused("blocked")
    mine = [c for c in lib.copies.values() if c.loan and c.loan.member == member.id]
    if any(c.loan.due < on for c in mine):
        raise Refused("overdue items")
    if len(mine) >= POLICY["loan_limit"][member.kind]:
        raise Refused("loan limit")
    if member.kind == "child" and copy.kind == "dvd":
        if sum(c.kind == "dvd" for c in mine) >= POLICY["child_dvd_limit"]:
            raise Refused("dvd limit")
    hold = lib.holds.find(member.id, copy.title)
    if hold:
        lib.holds.items.remove(hold)
        if hold.barcode and hold.barcode != copy.barcode:
            lib.holds.assign(lib.copies[hold.barcode], on)
    copy.hold = None
    due = lib.calendar.next_open(on + lib.period(copy))
    copy.loan = Loan(member.id, due)
    return due
''',
    "library/renewals.py": '''"""Renewing."""
from . import fines
from .accounts import blocked
from .errors import Refused
from .policies import POLICY


def renew(lib, copy, on):
    loan = copy.loan
    member = lib.members[loan.member]
    if blocked(member):
        raise Refused("blocked")
    if loan.renewals >= POLICY["renewal_limit"]:
        raise Refused("renewal limit")
    # somebody has this very copy reserved
    if copy.hold is not None:
        raise Refused("held")
    if (on - loan.due).days > POLICY["renewal_late_days"]:
        raise Refused("too late")
    fines.charge(member, copy, lib.calendar.days_late(loan.due, on))
    # a renewal is a fresh loan from today
    loan.due = lib.calendar.next_open(on + lib.period(copy))
    loan.renewals += 1
    return loan.due
''',
    "library/service.py": '''"""The desk."""
from datetime import timedelta

from . import accounts, fines, loans, renewals
from .calendar import Calendar
from .catalog import Copy, Member
from .errors import Refused
from .holds import Holds
from .policies import POLICY


class Library:
    def __init__(self, closed=()):
        self.calendar = Calendar(closed)
        self.members, self.copies = {}, {}
        self.holds = Holds(self.calendar, self.members, self.copies)

    def period(self, copy):
        return timedelta(days=POLICY["period_days"][copy.kind])

    def add_member(self, member, kind):
        self.members[member] = Member(member, kind)

    def add_copy(self, barcode, title, kind, on):
        self.holds.expire(on)
        self.copies[barcode] = Copy(barcode, title, kind)
        self.holds.assign(self.copies[barcode], on)

    def checkout(self, member, barcode, on):
        self.holds.expire(on)
        return loans.checkout(self, self.members[member], self.copies[barcode], on)

    def renew(self, barcode, on):
        self.holds.expire(on)
        copy = self.copies[barcode]
        if not copy.loan:
            raise Refused("not on loan")
        return renewals.renew(self, copy, on)

    def return_copy(self, barcode, on):
        self.holds.expire(on)
        copy = self.copies[barcode]
        if not copy.loan:
            raise Refused("not on loan")
        late = self.calendar.days_late(copy.loan.due, on)
        charged = fines.charge(self.members[copy.loan.member], copy, late)
        copy.loan = None
        self.holds.assign(copy, on)
        return charged

    def place_hold(self, member, title, on):
        self.holds.expire(on)
        if any(c.title == title and c.loan and c.loan.member == member for c in self.copies.values()):
            raise Refused("already on loan")
        self.holds.place(member, title)
        for copy in self.copies.values():
            if copy.title == title and not copy.loan and not copy.hold:
                self.holds.assign(copy, on)

    def cancel_hold(self, member, title, on):
        self.holds.expire(on)
        self.holds.cancel(member, title, on)

    def balance(self, member):
        return self.members[member].owes

    def pay(self, member, cents, on):
        accounts.pay(self.members[member], cents)

    def where(self, barcode, on):
        self.holds.expire(on)
        copy = self.copies[barcode]
        if copy.loan:
            return ("loan", copy.loan.member)
        if copy.hold:
            return ("held", copy.hold.member)
        return ("shelf", None)

    def queue(self, title, on):
        self.holds.expire(on)
        return [h.member for h in self.holds.items if h.title == title]
''',
    "tests/test_library.py": '''import unittest
from datetime import date

from library.service import Library


class T(unittest.TestCase):
    def test_lend_and_return(self):
        lib = Library()
        lib.add_member("ann", "adult")
        lib.add_copy("b1", "Emma", "book", date(2027, 3, 1))
        self.assertEqual(lib.checkout("ann", "b1", date(2027, 3, 1)), date(2027, 3, 22))
        self.assertEqual(lib.return_copy("b1", date(2027, 3, 10)), 0)
        self.assertEqual(lib.where("b1", date(2027, 3, 10)), ("shelf", None))
''',
}

def sub(path, *pairs):
    text = files[path]
    for a, b in pairs:
        assert a in text, a
        text = text.replace(a, b)
    return text


ref = {
    "library/data/policies.json": sub("library/data/policies.json", ('"dvd": 21},', '"dvd": 7},')),
    "library/calendar.py": sub("library/calendar.py", ('''        # a day is a day: the book was out of the building either way
        return max(0, (on - due).days)''', '''        late = 0
        while due < on:
            due += DAY
            late += self.is_open(due)
        return late''')),
    "library/accounts.py": sub("library/accounts.py", ('''    # the desk rounds in the library's favour: at the limit is over the limit
    return member.owes >= POLICY''', '''    return member.owes > POLICY''')),
    "library/fines.py": sub("library/fines.py", (
        '''amount = min(late * POLICY["daily_cents"][copy.kind], POLICY["cap_cents"][copy.kind])''',
        '''amount = min(late * POLICY["daily_cents"][copy.kind], POLICY["cap_cents"][copy.kind] - copy.loan.fined)''')),
    "library/holds.py": sub("library/holds.py", ('''            # back to the shelf; the desk picks it up from there
            self.copies[h.barcode].hold = None''', '''            self.assign(self.copies[h.barcode], on)''')),
    "library/loans.py": sub("library/loans.py", ('''    # a copy that is in the building can be lent
''', '''    if copy.hold and copy.hold.member != member.id:
        raise Refused("held for someone else")
''')),
    "library/renewals.py": sub("library/renewals.py", ('''    # somebody has this very copy reserved
    if copy.hold is not None:''', '''    if lib.holds.waiting(copy.title):''')),
}

SERVICE2 = '''"""The desk, kept as one book of records."""
from datetime import date, timedelta

from .errors import Refused

PERIOD = {"book": 21, "dvd": 7}
RATE = {"book": 25, "dvd": 100}
CAP = {"book": 1000, "dvd": 1500}
LIMIT = {"adult": 10, "child": 4, "staff": 20}


def no(cond):
    if cond:
        raise Refused("no")


class Library:
    def __init__(self, closed=()):
        self.shut = {d.toordinal() for d in closed}
        self.kind, self.owes, self.item = {}, {}, {}
        self.holds = []  # [title, member, barcode or None, deadline]

    def _open(self, n):
        return date.fromordinal(n).isoweekday() != 7 and n not in self.shut

    def _roll(self, n):
        return n if self._open(n) else self._roll(n + 1)

    def _set_aside(self, code, n):
        title = self.item[code]["title"]
        for h in self.holds:
            if h[0] == title and h[2] is None and self.owes[h[1]] <= 500:
                last, seen = n, 0
                while seen < 5:
                    last += 1
                    seen += self._open(last)
                h[2], h[3] = code, last
                return

    def _tick(self, on):
        n = on.toordinal()
        while True:
            dead = sorted((h[3], i) for i, h in enumerate(self.holds) if h[2] and h[3] < n)
            if not dead:
                return n
            h = self.holds.pop(dead[0][1])
            self._set_aside(h[2], h[3] + 1)

    def _set_on(self, code):
        return next((h for h in self.holds if h[2] == code), None)

    def _hold(self, member, title):
        return next((h for h in self.holds if h[0] == title and h[1] == member), None)

    def _out(self, member):
        return [c for c in self.item.values() if c["who"] == member]

    def add_member(self, member, kind):
        self.kind[member], self.owes[member] = kind, 0

    def add_copy(self, barcode, title, kind, on):
        n = self._tick(on)
        self.item[barcode] = {"title": title, "kind": kind, "who": None, "due": 0, "renewed": 0, "run": 0}
        self._set_aside(barcode, n)

    def checkout(self, member, barcode, on):
        n, c, held = self._tick(on), self.item[barcode], self._set_on(barcode)
        out = self._out(member)
        no(c["who"] or (held and held[1] != member) or self.owes[member] > 500)
        no(any(x["due"] < n for x in out) or len(out) >= LIMIT[self.kind[member]])
        no(self.kind[member] == "child" and c["kind"] == "dvd" and [x["kind"] for x in out].count("dvd") >= 2)
        mine = self._hold(member, c["title"])
        if mine:
            self.holds.remove(mine)
            if mine[2] and mine[2] != barcode:
                self._set_aside(mine[2], n)
        c.update(who=member, due=self._roll(n + PERIOD[c["kind"]]), renewed=0, run=0)
        return date.fromordinal(c["due"])

    def _fine(self, c, n):
        late = sum(self._open(d) for d in range(c["due"] + 1, n + 1))
        who = c["who"]
        if self.kind[who] == "staff" or late == 0 or (c["kind"] == "book" and late == 1):
            return 0
        gross = max(0, min(late * RATE[c["kind"]], CAP[c["kind"]] - c["run"]))
        c["run"] += gross
        net = gross // 2 if self.kind[who] == "child" else gross
        self.owes[who] += net
        return net

    def renew(self, barcode, on):
        n, c = self._tick(on), self.item[barcode]
        no(not c["who"] or self.owes[c["who"]] > 500 or c["renewed"] >= 2 or n - c["due"] > 3)
        no(any(h[0] == c["title"] and h[2] is None for h in self.holds))
        self._fine(c, n)
        c["due"] = self._roll(n + PERIOD[c["kind"]])
        c["renewed"] += 1
        return date.fromordinal(c["due"])

    def return_copy(self, barcode, on):
        n, c = self._tick(on), self.item[barcode]
        no(not c["who"])
        charged = self._fine(c, n)
        c["who"] = None
        self._set_aside(barcode, n)
        return charged

    def place_hold(self, member, title, on):
        n = self._tick(on)
        no(self._hold(member, title) or any(x["title"] == title for x in self._out(member)))
        no(sum(h[1] == member for h in self.holds) >= 5)
        self.holds.append([title, member, None, 0])
        for code, c in self.item.items():
            if c["title"] == title and not c["who"] and not self._set_on(code):
                self._set_aside(code, n)

    def cancel_hold(self, member, title, on):
        n, h = self._tick(on), self._hold(member, title)
        no(not h)
        self.holds.remove(h)
        if h[2]:
            self._set_aside(h[2], n)

    def balance(self, member):
        return self.owes[member]

    def pay(self, member, cents, on):
        no(cents <= 0 or cents > self.owes[member])
        self.owes[member] -= cents

    def where(self, barcode, on):
        self._tick(on)
        who, held = self.item[barcode]["who"], self._set_on(barcode)
        if who:
            return ("loan", who)
        return ("held", held[1]) if held else ("shelf", None)

    def queue(self, title, on):
        self._tick(on)
        return [h[1] for h in self.holds if h[0] == title]
'''

T = Task("hard_library", "library lending", '''The front desk has been collecting complaints about the lending system in this folder:
- People have been fined for days on which the library was closed.
- A book that was waiting on the pickup shelf for one reader was lent to somebody else.
- Readers keep renewing books that other readers are queueing for.
- DVDs go out with due dates as far off as those of books.
Find and fix the causes, and make the system behave as its documentation (README.md and docs/) says.''', files, ref, [
    ("lapses_after_fifth_open_day", "library/holds.py", "h.barcode and h.until < on", "h.barcode and h.until <= on"),
    ("block_needs_more_than_500", "library/accounts.py", "member.owes > POLICY", "member.owes >= POLICY"),
    ("cap_covers_the_whole_loan", "library/fines.py", ' - copy.loan.fined)', ')'),
    ("cancelled_set_aside_copy_moves_on", "library/holds.py", "            self.assign(self.copies[h.barcode], on)",
     "            self.copies[h.barcode].hold = None"),
    ("closed_days_are_not_late", "library/calendar.py", "late += self.is_open(due)", "late += due.weekday() != 6"),
    ("blocked_member_passed_over", "library/holds.py", "            if not blocked(self.members[h.member]):",
     "            if True:"),
    ("next_deadline_counts_from_day_after", "library/holds.py", "h.until + timedelta(days=1))", "on)"),
])
T.kind = "maintenance"
T.ref2 = {"library/service.py": SERVICE2}
T.silent = ["block_needs_more_than_500", "cap_covers_the_whole_loan", "cancelled_set_aside_copy_moves_on"]


def D(n):
    """Day n counted from Monday 1 March 2027."""
    return datetime.date(2027, 3, 1) + datetime.timedelta(days=n)


def lib(members="ann bob cat", copies=("b1",), kind="book", closed=()):
    from library.service import Library
    x = Library([D(n) for n in closed])
    for m in members.split():
        x.add_member(m, "adult")
    for c in copies:
        x.add_copy(c, "Emma" if c.startswith("b") else "Heat", kind, D(0))
    return x


def stock(x, n, kind="book", prefix="t"):
    out = ["%s%d" % (prefix, i) for i in range(n)]
    for c in out:
        x.add_copy(c, c.upper(), kind, D(0))
    return out


def no(f, *a):
    from library.errors import Refused
    try:
        f(*a)
    except Refused:
        return
    raise AssertionError("not refused: %r" % (a,))


def owing(x, member, days, code="z"):
    """Run up 25 cents a day on a fresh book, returned on day 0 + 21 + days."""
    x.add_copy(code, code, "book", D(0))
    x.checkout(member, code, D(0))
    n, seen = 21, 0
    while seen < days:
        n += 1
        seen += n % 7 != 6
    x.return_copy(code, D(n))
    return n


@T.check("Books are lent for 21 days and DVDs for 7 days.")
def loan_periods():
    x = lib()
    x.add_copy("d1", "Heat", "dvd", D(0))
    assert x.checkout("ann", "b1", D(0)) == D(21) and x.checkout("ann", "d1", D(0)) == D(7)


@T.check("A due date that falls on a closed day moves to the next open day.")
def due_date_moves_off_closed_days():
    x = lib(closed=(22,))
    assert x.checkout("ann", "b1", D(1)) == D(23)
    y = lib()
    assert y.checkout("ann", "b1", D(6)) == D(28)


@T.check("Adults may have 10 items on loan at once, children 4 and staff 20.")
def loan_limits():
    x = lib("")
    codes = stock(x, 21)
    for kind, n in (("adult", 10), ("child", 4), ("staff", 20)):
        x.add_member(kind, kind)
        for c in codes[:n]:
            x.checkout(kind, c, D(0))
        no(x.checkout, kind, codes[n], D(0))
        for c in codes[:n]:
            x.return_copy(c, D(0))


@T.check("A child may have no more than 2 DVDs on loan at once.")
def child_dvd_limit():
    x = lib("")
    x.add_member("kid", "child")
    a, b, c = stock(x, 3, "dvd")
    x.checkout("kid", a, D(0))
    x.checkout("kid", b, D(0))
    no(x.checkout, "kid", c, D(0))


@T.check("A loan is overdue from the day after its due date, and a member with an overdue loan cannot check anything out.")
def overdue_blocks_checkout():
    x = lib(copies=("b1", "b2", "b3"))
    x.checkout("ann", "b1", D(0))
    x.checkout("ann", "b2", D(21))
    no(x.checkout, "ann", "b3", D(22))


@T.check("A member who owes more than 500 cents is blocked.")
def block_needs_more_than_500():
    x = lib()
    n = owing(x, "ann", 20)
    assert x.balance("ann") == 500
    x.checkout("ann", "b1", D(n))


@T.check("A blocked member cannot check out or renew.")
def blocked_cannot_borrow():
    x = lib(copies=("b1", "b2"))
    x.checkout("ann", "b2", D(30))
    owing(x, "ann", 21)
    no(x.checkout, "ann", "b1", D(47))
    no(x.renew, "b2", D(47))


@T.check("A loan can be renewed at most 2 times.")
def two_renewals():
    x = lib()
    x.checkout("ann", "b1", D(0))
    x.renew("b1", D(7))
    x.renew("b1", D(14))
    no(x.renew, "b1", D(21))


@T.check("The new due date is one loan period after the day of renewal, moved off closed days as usual.")
def renewal_counts_from_today():
    x = lib()
    x.checkout("ann", "b1", D(0))
    assert x.renew("b1", D(14)) == D(35)


@T.check("A loan cannot be renewed while there is a waiting hold on its title.")
def renewal_refused_while_hold_waits():
    x = lib()
    x.checkout("ann", "b1", D(0))
    x.place_hold("bob", "Emma", D(1))
    no(x.renew, "b1", D(2))


@T.check("A hold is waiting until a copy is set aside for it.")
def set_aside_hold_does_not_stop_renewal():
    x = lib(copies=("b1", "b2"))
    x.checkout("ann", "b1", D(0))
    x.place_hold("bob", "Emma", D(1))  # gets b2
    assert x.renew("b1", D(2)) == D(23)


@T.check("A loan more than 3 calendar days past its due date cannot be renewed.")
def renewal_too_late():
    x = lib(copies=("b1", "b2"))
    x.checkout("ann", "b1", D(0))
    x.checkout("ann", "b2", D(0))
    x.renew("b1", D(24))
    no(x.renew, "b2", D(25))


@T.check("Renewing an overdue loan charges the fine for the days already late at once.")
def late_renewal_charges():
    x = lib()
    x.checkout("ann", "b1", D(0))
    x.renew("b1", D(23))
    assert x.balance("ann") == 50


@T.check("A member cannot hold a title they have on loan.")
def no_hold_on_own_loan():
    x = lib()
    x.checkout("ann", "b1", D(0))
    no(x.place_hold, "ann", "Emma", D(1))


@T.check("A member can have only one hold on a title at a time.")
def one_hold_per_title():
    x = lib()
    x.place_hold("ann", "Emma", D(0))
    no(x.place_hold, "ann", "Emma", D(1))


@T.check("A member can have at most 5 holds at once, waiting and set aside together.")
def five_holds():
    x = lib()
    for t in "abcde":
        x.place_hold("ann", t, D(0))
    x.add_copy("q", "a", "book", D(0))
    no(x.place_hold, "ann", "f", D(0))


@T.check("it is set aside for the oldest waiting\n  hold on its title.")
def returned_copy_goes_to_oldest_hold():
    x = lib()
    x.checkout("ann", "b1", D(0))
    x.place_hold("cat", "Emma", D(1))
    x.place_hold("bob", "Emma", D(2))
    x.return_copy("b1", D(3))
    assert x.where("b1", D(3)) == ("held", "cat") and x.queue("Emma", D(3)) == ["cat", "bob"]


@T.check("A hold placed while a copy is on the shelf gets that copy at once.")
def shelf_copy_set_aside_at_once():
    x = lib()
    x.place_hold("bob", "Emma", D(0))
    assert x.where("b1", D(0)) == ("held", "bob")


@T.check("A blocked member is passed over when a copy is set aside, but keeps their place in the queue.")
def blocked_member_passed_over():
    x = lib()
    n = owing(x, "bob", 21)
    x.checkout("ann", "b1", D(n))
    x.place_hold("bob", "Emma", D(n))
    x.place_hold("cat", "Emma", D(n))
    x.return_copy("b1", D(n + 1))
    assert x.where("b1", D(n + 1)) == ("held", "cat") and x.queue("Emma", D(n + 1)) == ["bob", "cat"]


@T.check("A copy set aside for one member cannot be checked out by anyone else.")
def held_copy_only_for_that_member():
    x = lib()
    x.place_hold("bob", "Emma", D(0))
    no(x.checkout, "ann", "b1", D(1))


@T.check("The pickup deadline is the 5th open day after the day the copy is set aside.")
def lapses_after_fifth_open_day():
    x = lib()
    x.place_hold("bob", "Emma", D(3))  # Thursday; open days after it: 4 5 7 8 9
    assert x.where("b1", D(9)) == ("held", "bob")
    assert x.where("b1", D(10)) == ("shelf", None) and x.queue("Emma", D(10)) == []


@T.check("as if\n  set aside on the day after the missed deadline.")
def next_deadline_counts_from_day_after():
    x = lib()
    x.place_hold("bob", "Emma", D(0))  # deadline D(5)
    x.place_hold("cat", "Emma", D(0))
    # nobody looks until much later: cat's deadline is the 5th open day after D(6), which is D(11)
    assert x.where("b1", D(10)) == ("held", "cat")
    assert x.where("b1", D(13)) == ("shelf", None)


@T.check("Cancelling a hold that has a copy set aside passes the copy to the next waiting hold.")
def cancelled_set_aside_copy_moves_on():
    x = lib()
    x.place_hold("bob", "Emma", D(0))
    x.place_hold("cat", "Emma", D(0))
    x.cancel_hold("bob", "Emma", D(1))
    assert x.where("b1", D(1)) == ("held", "cat")


@T.check("Checking out a title ends the member's own hold on it; a different copy set aside for that hold is passed on.")
def checkout_releases_other_set_aside_copy():
    x = lib()
    x.place_hold("bob", "Emma", D(0))  # gets b1
    x.place_hold("cat", "Emma", D(0))
    x.add_copy("b2", "Emma", "book", D(1))  # goes to cat
    x.cancel_hold("cat", "Emma", D(1))      # b2 back on the shelf
    x.checkout("bob", "b2", D(2))
    assert x.queue("Emma", D(2)) == [] and x.where("b1", D(2)) == ("shelf", None)


@T.check("Books are fined 25 cents and DVDs 100 cents for each late day.")
def daily_rates():
    x = lib()
    x.add_copy("d1", "Heat", "dvd", D(0))
    x.checkout("ann", "b1", D(0))
    x.checkout("ann", "d1", D(0))
    assert x.return_copy("d1", D(9)) == 200 and x.return_copy("b1", D(24)) == 75


@T.check("Only open days after the due date, up to and including the day of return or renewal, count as late days.")
def closed_days_are_not_late():
    x = lib(closed=(23,))
    x.checkout("ann", "b1", D(0))
    assert x.return_copy("b1", D(29)) == 25 * 6  # 22 24 25 26 28 29


@T.check("A book exactly 1 day late is not fined; at 2 or more late days every one is charged, the first included.")
def book_grace_day():
    x = lib(copies=("b1", "b2"))
    x.checkout("ann", "b1", D(0))
    x.checkout("ann", "b2", D(0))
    assert x.return_copy("b1", D(22)) == 0 and x.return_copy("b2", D(23)) == 50


@T.check("DVDs have no such grace.")
def dvd_no_grace():
    x = lib("ann", ("d1",), "dvd")
    x.checkout("ann", "d1", D(0))
    assert x.return_copy("d1", D(8)) == 100


@T.check("stop at 1000 cents for a book and 1500 cents for a DVD.")
def fine_caps():
    x = lib()
    x.add_copy("d1", "Heat", "dvd", D(0))
    x.checkout("ann", "b1", D(0))
    x.checkout("ann", "d1", D(0))
    assert x.return_copy("b1", D(200)) == 1000 and x.return_copy("d1", D(200)) == 1500


@T.check("The fines of one loan, renewals included,")
def cap_covers_the_whole_loan():
    x = lib("ann", ("d1",), "dvd")
    x.checkout("ann", "d1", D(0))
    x.renew("d1", D(10))  # 3 late days: 300, now due D(17)
    assert x.return_copy("d1", D(200)) == 1200


@T.check("Staff pay no fines.")
def staff_pay_nothing():
    x = lib("")
    x.add_member("sue", "staff")
    x.checkout("sue", "b1", D(0))
    assert x.return_copy("b1", D(50)) == 0 and x.balance("sue") == 0


@T.check("Children pay half of each charge, rounded down to a whole cent; the cap is applied before halving.")
def children_pay_half():
    x = lib("", ("b1", "b2"))
    x.add_member("kid", "child")
    x.checkout("kid", "b1", D(0))
    x.checkout("kid", "b2", D(0))
    assert x.return_copy("b1", D(24)) == 37 and x.return_copy("b2", D(200)) == 500


@T.check("A payment must be more than 0 and no more than the member owes.")
def payment_bounds():
    x = lib()
    owing(x, "ann", 4)
    no(x.pay, "ann", 101, D(40))
    no(x.pay, "ann", 0, D(40))
    x.pay("ann", 100, D(40))
    assert x.balance("ann") == 0
