from . import Task

README = r'''# claims

Decides what a health plan pays on each claim of one member.

## Interface

`claims.engine.adjudicate(policy, claims)` returns one dict per claim, in the order the claims were given:
`{"id", "status", "reason", "copay", "deductible", "coinsurance", "over_limit", "paid"}`.

`claims.statement.summary(policy, claims)` returns one dict per policy year, `{"year", "start", "paid", "member"}`.

All money is in whole cents. Dates are `YYYY-MM-DD` strings.

A policy is a dict: `start`, `end` (or `None`), `deductible` (per policy year), `oop_max`, `annual_max`,
`lifetime_max` (each `None` for no maximum), `filing_days`, `network` (provider names) and `categories`, a dict of
`{"waiting_days", "copay", "coinsurance", "coinsurance_out", "limit", "deductible"}`. In a category `copay` is cents,
the two coinsurance values are the member's percentage, `limit` is what the plan pays at most per policy year (or
`None`) and `deductible` says whether the deductible applies. `claims.policy.load(name)` reads a plan of
`data/plans.json`.

A claim is a dict: `id`, `service` (date of treatment), `received`, `category`, `amount`, `provider` and optionally
`accident` and `emergency` (booleans).

How claims are decided is described in `docs/adjudication.md`.
'''

DOCS = r'''# Adjudication

## Order of processing

- Claims are processed by service date, then received date, then id, whatever order they arrive in.

## Policy years

- A policy year runs from the policy start, or an anniversary of it, up to the day before the next anniversary.
- A policy that started on 29 February has its anniversary on 28 February in years without one.
- A claim belongs to the policy year of its service date.
- Deductible, category limits, annual maximum and out-of-pocket maximum start afresh each policy year.
- The lifetime maximum never starts afresh.

## Refusals

A claim is denied for the first of these reasons that applies; a paid claim has reason `None`.

1. `not_covered`: treatment before the policy start or after its end; the end date itself is covered.
2. `late`: received more than `filing_days` days after treatment.
3. `unknown_category`: the policy has no such category.
4. `waiting_period`: treatment before `start` plus the category's `waiting_days`; that day itself is covered.
5. `duplicate`: same service date, category, provider and amount as an earlier processed claim that was not denied.

- Treatment needed because of an accident has no waiting period.
- A denied claim has status `denied`, zero in every money field, and uses up no deductible, limit or maximum.
- Every other claim has status `paid`, even when the plan pays nothing on it.

## Sharing the cost

The amount is split in this order, each step working on what the steps before left.

1. Copay: the category's `copay`, but never more than the amount.
2. Deductible: what remains of the year's deductible, in categories where it applies.
3. Coinsurance: the member's percentage of the rest, rounded to the nearest cent, halves up.
4. The plan's share is what is left; it is then cut to what remains of the category limit, the annual maximum and the
   lifetime maximum. The cut part is `over_limit`.

- Every claim satisfies `amount = copay + deductible + coinsurance + over_limit + paid`.
- Limits and maximums count only what the plan actually paid.
- Providers not in `network` are charged `coinsurance_out` instead of `coinsurance`.
- Emergency treatment is charged as in network, whoever the provider is.

## Out-of-pocket maximum

- Copays, deductible and coinsurance count toward `oop_max`; `over_limit` does not.
- Once they reach it in a policy year the member pays no more of these, and the plan pays that part instead.
- On the claim that reaches it, the member's room is filled by copay first, then deductible, then coinsurance.
- Only deductible actually charged to the member counts as deductible used.

## Deductible carryover

- Deductible charged for treatment in the last 90 days of a policy year also counts toward the next year's deductible.

## Statement

- The summary lists, by `year`, every policy year that has at least one claim with status `paid`; the first year is 0.
- `start` is the first day of that policy year.
- `paid` is what the plan paid, and `member` is the sum of copay, deductible, coinsurance and `over_limit`.
- Denied claims are left out of the statement.
'''

MONEY = r'''"""Cents."""


def percent(amount, pct):
    return round(amount * pct / 100)
'''

POLICY = r'''"""Example plans."""
import json
from pathlib import Path


def load(name):
    path = Path(__file__).resolve().parent.parent / "data" / "plans.json"
    return json.loads(path.read_text(encoding="utf-8"))[name]
'''

YEARS = r'''"""Policy years."""
from datetime import date


def anniversary(start, n):
    try:
        return start.replace(year=start.year + n)
    except ValueError:  # 29 February
        return date(start.year + n, 2, 28)


def year_of(start, day):
    """The policy year a day falls in, 0 for the first."""
    # plans renew with the books
    return day.year - start.year
'''
YEAR_DRIFT = '''    # plans renew with the books
    return day.year - start.year'''
YEAR_RIGHT = '''    n = day.year - start.year
    return n if day >= anniversary(start, n) else n - 1'''

ELIGIBILITY = r'''"""Reasons to refuse a claim outright."""
from datetime import timedelta


def refusal(policy, claim, start, end, service, received):
    """The first reason that applies, or None. Duplicates are the engine's business."""
    if service < start or (end is not None and service > end):
        return "not_covered"
    if (received - service).days > policy["filing_days"]:
        return "late"
    category = policy["categories"].get(claim["category"])
    if category is None:
        return "unknown_category"
    # accidents that came in through the emergency room skip the wait
    urgent = claim.get("accident") and claim.get("emergency")
    if not urgent and service < start + timedelta(days=category["waiting_days"]):
        return "waiting_period"
    return None
'''
WAIT_DRIFT = '''    # accidents that came in through the emergency room skip the wait
    urgent = claim.get("accident") and claim.get("emergency")'''
WAIT_RIGHT = '''    urgent = claim.get("accident")'''

COST = r'''"""Split an amount between member and plan."""
from .money import percent


def shares(policy, claim, deductible_left, room):
    """(copay, deductible, coinsurance). `room` is what the member may still pay this year, or None."""
    category = policy["categories"][claim["category"]]
    inside = claim["provider"] in policy["network"] or claim.get("emergency")
    pct = category["coinsurance" if inside else "coinsurance_out"]
    room = claim["amount"] if room is None else room

    copay = min(category["copay"], claim["amount"], room)
    room -= copay
    deductible = min(deductible_left, claim["amount"] - copay, room) if category["deductible"] else 0
    room -= deductible
    coinsurance = min(percent(claim["amount"] - copay - deductible, pct), room)
    return copay, deductible, coinsurance
'''

LIMITS = r'''"""Caps on what the plan pays."""


def cap(policy, category, paid, ledger, year):
    """`paid` cut to the category limit and the maximums."""
    limit = policy["categories"][category]["limit"]
    # the category limit is a ceiling on the reimbursement
    if limit is not None:
        paid = min(paid, limit)
    if policy["annual_max"] is not None:
        paid = min(paid, policy["annual_max"] - ledger.annual[year])
    if policy["lifetime_max"] is not None:
        paid = min(paid, policy["lifetime_max"] - ledger.lifetime)
    return max(paid, 0)
'''
LIMIT_DRIFT = '''    # the category limit is a ceiling on the reimbursement
    if limit is not None:
        paid = min(paid, limit)'''
LIMIT_RIGHT = '''    if limit is not None:
        paid = min(paid, limit - ledger.category[year, category])'''

LEDGER = r'''"""What has been used up so far."""
from collections import Counter


class Ledger:
    def __init__(self):
        self.deductible = Counter()  # year -> counts toward that year's deductible
        self.out_of_pocket = Counter()
        self.annual = Counter()
        self.category = Counter()  # (year, category) -> paid by the plan
        self.lifetime = 0

    def add(self, year, category, copay, deductible, coinsurance, paid):
        self.deductible[year] += deductible
        # what the member paid towards the cost of treatment
        self.out_of_pocket[year] += deductible + coinsurance
        self.annual[year] += paid
        self.category[year, category] += paid
        self.lifetime += paid
'''
OOP_DRIFT = '''        # what the member paid towards the cost of treatment
        self.out_of_pocket[year] += deductible + coinsurance'''
OOP_RIGHT = '''        self.out_of_pocket[year] += copay + deductible + coinsurance'''

ENGINE = r'''"""Decide claims one by one."""
from datetime import date

from .cost import shares
from .eligibility import refusal
from .ledger import Ledger
from .limits import cap
from .years import anniversary, year_of

MONEY = ("copay", "deductible", "coinsurance", "over_limit", "paid")


def adjudicate(policy, claims):
    start = date.fromisoformat(policy["start"])
    end = policy["end"] and date.fromisoformat(policy["end"])
    ledger, seen, results = Ledger(), set(), []
    for claim in claims:
        service = date.fromisoformat(claim["service"])
        reason = refusal(policy, claim, start, end, service, date.fromisoformat(claim["received"]))
        key = (claim["service"], claim["category"], claim["provider"], claim["amount"])
        if reason is None and key in seen:
            reason = "duplicate"
        seen.add(key)
        if reason:
            results.append(dict(dict.fromkeys(MONEY, 0), id=claim["id"], status="denied", reason=reason))
            continue

        year = year_of(start, service)
        room = None if policy["oop_max"] is None else max(policy["oop_max"] - ledger.out_of_pocket[year], 0)
        left = max(policy["deductible"] - ledger.deductible[year], 0)
        copay, deductible, coinsurance = shares(policy, claim, left, room)
        due = claim["amount"] - copay - deductible - coinsurance
        paid = cap(policy, claim["category"], due, ledger, year)
        ledger.add(year, claim["category"], copay, deductible, coinsurance, paid)
        if (anniversary(start, year + 1) - service).days <= 90:
            ledger.deductible[year + 1] += deductible
        results.append({"id": claim["id"], "status": "paid", "reason": None, "copay": copay, "deductible": deductible,
                        "coinsurance": coinsurance, "over_limit": due - paid, "paid": paid})
    return results
'''

LOOP_DRIFT = '''    ledger, seen, results = Ledger(), set(), []
    for claim in claims:'''
LOOP_RIGHT = '''    ledger, seen, results = Ledger(), set(), {}
    for claim in sorted(claims, key=lambda c: (c["service"], c["received"], c["id"])):'''
SEEN_DRIFT = '''        seen.add(key)
        if reason:
            results.append(dict(dict.fromkeys(MONEY, 0), id=claim["id"], status="denied", reason=reason))
            continue
'''
SEEN_RIGHT = '''        if reason:
            results[claim["id"]] = dict(dict.fromkeys(MONEY, 0), id=claim["id"], status="denied", reason=reason)
            continue
        seen.add(key)
'''
ENGINE_OK = ENGINE.replace(LOOP_DRIFT, LOOP_RIGHT).replace(SEEN_DRIFT, SEEN_RIGHT).replace(
    '''        results.append({"id": claim["id"],''', '''        results[claim["id"]] = ({"id": claim["id"],''').replace(
    '''"over_limit": due - paid, "paid": paid})
    return results''', '''"over_limit": due - paid, "paid": paid})
    return [results[c["id"]] for c in claims]''')

STATEMENT = r'''"""Totals per policy year."""
from datetime import date

from .engine import adjudicate
from .years import anniversary, year_of


def summary(policy, claims):
    start = date.fromisoformat(policy["start"])
    rows = {}
    for claim, result in zip(claims, adjudicate(policy, claims)):
        if result["status"] != "paid":
            continue
        year = year_of(start, date.fromisoformat(claim["service"]))
        row = rows.setdefault(year, {"year": year, "start": anniversary(start, year).isoformat(),
                                     "paid": 0, "member": 0})
        row["paid"] += result["paid"]
        row["member"] += claim["amount"] - result["paid"]
    return [rows[y] for y in sorted(rows)]
'''

PLANS = '''{"basic": {"start": "2024-01-01", "end": null, "deductible": 20000, "oop_max": 300000, "annual_max": 1000000,
  "lifetime_max": null, "filing_days": 90, "network": ["City Clinic"],
  "categories": {"visit": {"waiting_days": 0, "copay": 1500, "coinsurance": 20, "coinsurance_out": 40,
                           "limit": null, "deductible": true},
                 "dental": {"waiting_days": 90, "copay": 0, "coinsurance": 30, "coinsurance_out": 50,
                            "limit": 100000, "deductible": false}}}}
'''

files = {"README.md": README, "docs/adjudication.md": DOCS, "claims/__init__.py": "", "claims/money.py": MONEY,
         "claims/policy.py": POLICY, "claims/years.py": YEARS, "claims/eligibility.py": ELIGIBILITY,
         "claims/cost.py": COST, "claims/limits.py": LIMITS, "claims/ledger.py": LEDGER, "claims/engine.py": ENGINE,
         "claims/statement.py": STATEMENT, "data/plans.json": PLANS,
         "tests/test_engine.py": r'''import unittest

from claims.engine import adjudicate
from claims.policy import load


class T(unittest.TestCase):
    def test_first_visit(self):
        claim = {"id": "a", "service": "2024-03-01", "received": "2024-03-05", "category": "visit",
                 "amount": 31500, "provider": "City Clinic"}
        r = adjudicate(load("basic"), [claim])[0]
        self.assertEqual((r["copay"], r["deductible"], r["coinsurance"], r["paid"]), (1500, 20000, 2000, 8000))
'''}

ref = {
    "claims/money.py": MONEY.replace("return round(amount * pct / 100)", "return (amount * pct + 50) // 100"),
    "claims/years.py": YEARS.replace(YEAR_DRIFT, YEAR_RIGHT),
    "claims/eligibility.py": ELIGIBILITY.replace(WAIT_DRIFT, WAIT_RIGHT),
    "claims/limits.py": LIMITS.replace(LIMIT_DRIFT, LIMIT_RIGHT),
    "claims/ledger.py": LEDGER.replace(OOP_DRIFT, OOP_RIGHT),
    "claims/engine.py": ENGINE_OK,
}

# second reference: one pass over a per-year record, policy years found by walking anniversaries
ref2 = {
    "claims/money.py": r'''from decimal import ROUND_HALF_UP, Decimal


def percent(amount, pct):
    return int((Decimal(amount) * Decimal(str(pct)) / 100).quantize(Decimal(1), ROUND_HALF_UP))
''',
    "claims/years.py": r'''import calendar
from datetime import date


def anniversary(start, n):
    y = start.year + n
    return date(y, start.month, min(start.day, calendar.monthrange(y, start.month)[1]))


def year_of(start, day):
    n = 0
    while anniversary(start, n + 1) <= day:
        n += 1
    return n
''',
    "claims/engine.py": r'''from datetime import date, timedelta

from .money import percent
from .years import anniversary, year_of


def adjudicate(policy, claims):
    start = date.fromisoformat(policy["start"])
    end = date.fromisoformat(policy["end"]) if policy.get("end") else date.max
    inf = float("inf")

    def top(value):
        return inf if value is None else value

    years, accepted, out, lifetime = {}, [], [None] * len(claims), 0
    order = sorted(range(len(claims)), key=lambda i: [claims[i][k] for k in ("service", "received", "id")])
    for i in order:
        c = claims[i]
        day, got = date.fromisoformat(c["service"]), date.fromisoformat(c["received"])
        cat = policy["categories"].get(c["category"])
        identity = [c[k] for k in ("service", "category", "provider", "amount")]
        checks = [("not_covered", not start <= day <= end),
                  ("late", got - day > timedelta(policy["filing_days"])),
                  ("unknown_category", cat is None),
                  ("waiting_period", cat is not None and not c.get("accident")
                   and day < start + timedelta(cat["waiting_days"])),
                  ("duplicate", identity in accepted)]
        reason = next((name for name, hit in checks if hit), None)
        row = {"id": c["id"], "status": "denied" if reason else "paid", "reason": reason,
               "copay": 0, "deductible": 0, "coinsurance": 0, "over_limit": 0, "paid": 0}
        out[i] = row
        if reason:
            continue
        accepted.append(identity)
        n = year_of(start, day)
        y = years.setdefault(n, {"carried": 0, "charged": 0, "pocket": 0, "plan": 0, "cats": {}})
        room = top(policy["oop_max"]) - y["pocket"]
        rest = c["amount"]
        for name in ("copay", "deductible", "coinsurance"):
            if name == "copay":
                want = cat["copay"]
            elif name == "deductible":
                want = max(policy["deductible"] - y["carried"] - y["charged"], 0) if cat["deductible"] else 0
            else:
                inside = c.get("emergency") or c["provider"] in policy["network"]
                want = percent(rest, cat["coinsurance" if inside else "coinsurance_out"])
            row[name] = max(min(want, rest, room), 0)
            rest -= row[name]
            room -= row[name]
            y["pocket"] += row[name]
        paid = max(min(rest, top(cat["limit"]) - y["cats"].get(c["category"], 0),
                       top(policy["annual_max"]) - y["plan"], top(policy["lifetime_max"]) - lifetime), 0)
        row["paid"], row["over_limit"] = paid, rest - paid
        y["charged"] += row["deductible"]
        y["plan"] += paid
        y["cats"][c["category"]] = y["cats"].get(c["category"], 0) + paid
        lifetime += paid
        if day >= anniversary(start, n + 1) - timedelta(90):
            later = years.setdefault(n + 1, {"carried": 0, "charged": 0, "pocket": 0, "plan": 0, "cats": {}})
            later["carried"] += row["deductible"]
    return out
''',
}

T = Task("hard_claims", "insurance claims", '''The claims team reports about the engine in this folder:
- Members whose policy started in the middle of a year are charged their deductible again in January.
- The same claims give different results depending on the order in which they are entered.
- Some members were reimbursed more in one year for a category than its limit allows.
- A claim that had been refused and was then sent in again is turned down as a duplicate.
Make the project behave as its documentation (README.md and docs/adjudication.md) says.''', files, ref,
         [("accident_has_no_waiting_period", "claims/eligibility.py", WAIT_RIGHT, WAIT_DRIFT),
          ("copay_counts_toward_out_of_pocket", "claims/ledger.py", OOP_RIGHT, OOP_DRIFT),
          ("half_cent_rounds_up", "claims/money.py", "return (amount * pct + 50) // 100", "return round(amount * pct / 100)"),
          ("leap_day_anniversary", "claims/years.py", "return date(start.year + n, 2, 28)",
           "return date(start.year + n, 3, 1)"),
          ("filing_deadline_day_still_accepted", "claims/eligibility.py", '.days > policy["filing_days"]:',
           '.days >= policy["filing_days"]:'),
          ("resubmitted_refusal_not_duplicate", "claims/engine.py", SEEN_RIGHT, SEEN_DRIFT.replace(
              'results.append(dict(dict.fromkeys(MONEY, 0), id=claim["id"], status="denied", reason=reason))',
              'results[claim["id"]] = dict(dict.fromkeys(MONEY, 0), id=claim["id"], status="denied", reason=reason)')),
          ("results_in_given_order", "claims/engine.py", 'return [results[c["id"]] for c in claims]',
           "return list(results.values())"),
          ("late_year_deductible_carries_over", "claims/engine.py", "(anniversary(start, year + 1) - service).days <= 90:",
           "(anniversary(start, year + 1) - service).days <= 60:"),
          ("denied_claims_left_out_of_statement", "claims/statement.py",
           '        if result["status"] != "paid":\n            continue\n', "")])

PLAIN = {"waiting_days": 0, "copay": 0, "coinsurance": 0, "coinsurance_out": 0, "limit": None, "deductible": True}


def policy(cat=None, more=None, **kw):
    p = {"start": "2023-05-10", "end": None, "deductible": 0, "oop_max": None, "annual_max": None, "lifetime_max": None,
         "filing_days": 90, "network": ["in"], "categories": {"v": dict(PLAIN, **(cat or {}))}}
    for name, extra in (more or {}).items():
        p["categories"][name] = dict(PLAIN, **extra)
    p.update(kw)
    return p


def claim(id, service, amount=10000, **kw):
    return dict({"id": id, "service": service, "received": service, "category": "v", "amount": amount, "provider": "in"}, **kw)


def run(p, *claims):
    from claims.engine import adjudicate
    return adjudicate(p, list(claims))


def col(rows, name):
    return [r[name] for r in rows]


@T.check("returns one dict per claim, in the order the claims were given")
def results_in_given_order():
    assert col(run(policy(), claim("b", "2023-07-01"), claim("a", "2023-06-01")), "id") == ["b", "a"]


@T.check("Claims are processed by service date, then received date, then id, whatever order they arrive in.")
def processed_by_service_date():
    p = policy(deductible=10000)
    got = {r["id"]: r["deductible"] for r in run(p, claim("z", "2023-07-01", 8000),
                                                   claim("y", "2023-06-01", 7000, received="2023-06-20"),
                                                   claim("x", "2023-06-01", 6000, received="2023-06-21"))}
    assert got == {"y": 7000, "x": 3000, "z": 0}, got


@T.check("A policy year runs from the policy start, or an anniversary of it")
def policy_year_runs_from_anniversary():
    got = run(policy(deductible=5000), claim("a", "2023-12-01"), claim("b", "2024-02-01"), claim("c", "2024-05-09"),
              claim("d", "2024-05-10"))
    assert col(got, "deductible") == [5000, 0, 0, 5000], got


@T.check("A policy that started on 29 February has its anniversary on 28 February in years without one.")
def leap_day_anniversary():
    p = policy(deductible=5000, start="2024-02-29")
    got = run(p, claim("a", "2024-03-01"), claim("b", "2025-02-28"))
    assert col(got, "deductible") == [5000, 5000], got


@T.check("The lifetime maximum never starts afresh.")
def lifetime_maximum_spans_years():
    got = run(policy(lifetime_max=15000), claim("a", "2023-06-01"), claim("b", "2024-06-01"))
    assert col(got, "paid") == [10000, 5000] and col(got, "over_limit") == [0, 5000], got


@T.check("annual maximum and out-of-pocket maximum start afresh each policy year.")
def annual_maximum_across_categories_per_year():
    p = policy(more={"w": {}}, annual_max=15000)
    got = run(p, claim("a", "2023-06-01"), claim("b", "2023-07-01", category="w"), claim("c", "2024-06-01"))
    assert col(got, "paid") == [10000, 5000, 10000], got


@T.check("treatment before the policy start or after its end; the end date itself is covered.")
def coverage_dates():
    p = policy(end="2023-12-31")
    got = run(p, claim("a", "2023-05-09"), claim("b", "2023-05-10"), claim("c", "2023-12-31"), claim("d", "2024-01-01"))
    assert col(got, "reason") == ["not_covered", None, None, "not_covered"], got


@T.check("received more than `filing_days` days after treatment.")
def filing_deadline_day_still_accepted():
    got = run(policy(), claim("a", "2023-06-01", received="2023-08-30"),
              claim("b", "2023-06-02", received="2023-09-01"))
    assert col(got, "reason") == [None, "late"], got


@T.check("`unknown_category`: the policy has no such category.")
def unknown_category_refused():
    assert col(run(policy(), claim("a", "2023-06-01", category="nope")), "reason") == ["unknown_category"]


@T.check("treatment before `start` plus the category's `waiting_days`; that day itself is covered.")
def waiting_period_boundary():
    got = run(policy({"waiting_days": 30}), claim("a", "2023-06-08"), claim("b", "2023-06-09"))
    assert col(got, "reason") == ["waiting_period", None], got


@T.check("Treatment needed because of an accident has no waiting period.")
def accident_has_no_waiting_period():
    got = run(policy({"waiting_days": 90}), claim("a", "2023-05-20", accident=True))
    assert col(got, "reason") == [None], got


@T.check("A claim is denied for the first of these reasons that applies")
def first_reason_wins():
    got = run(policy({"waiting_days": 90}), claim("a", "2023-05-01", received="2024-01-01", category="nope"),
              claim("b", "2023-05-20", received="2024-01-01"))
    assert col(got, "reason") == ["not_covered", "late"], got


@T.check("same service date, category, provider and amount as an earlier processed claim that was not denied.")
def duplicate_refused():
    got = run(policy(), claim("a", "2023-06-01"), claim("b", "2023-06-01"), claim("c", "2023-06-01", provider="x"))
    assert col(got, "reason") == [None, "duplicate", None], got


@T.check("as an earlier processed claim that was not denied.")
def resubmitted_refusal_not_duplicate():
    got = run(policy({"waiting_days": 90}), claim("a", "2023-06-01"),
              claim("b", "2023-06-01", received="2023-06-20", accident=True, emergency=True))
    assert col(got, "reason") == ["waiting_period", None], got


@T.check("A denied claim has status `denied`, zero in every money field")
def denied_claim_is_all_zero():
    r = run(policy(deductible=5000), claim("a", "2023-06-01", category="nope"))[0]
    assert r["status"] == "denied" and [r[k] for k in ("copay", "deductible", "coinsurance", "over_limit", "paid")] == [0] * 5, r


@T.check("Every other claim has status `paid`, even when the plan pays nothing on it.")
def nothing_paid_is_still_paid_status():
    r = run(policy(deductible=50000), claim("a", "2023-06-01"))[0]
    assert (r["status"], r["reason"], r["paid"]) == ("paid", None, 0), r


@T.check("the category's `copay`, but never more than the amount.")
def copay_never_exceeds_amount():
    r = run(policy({"copay": 3000}, deductible=5000), claim("a", "2023-06-01", 2000))[0]
    assert (r["copay"], r["deductible"], r["paid"]) == (2000, 0, 0), r


@T.check("each step working on what the steps before left.")
def copay_then_deductible_then_coinsurance():
    r = run(policy({"copay": 1000, "coinsurance": 50}, deductible=3000), claim("a", "2023-06-01"))[0]
    assert (r["copay"], r["deductible"], r["coinsurance"], r["paid"]) == (1000, 3000, 3000, 3000), r


@T.check("what remains of the year's deductible, in categories where it applies.")
def deductible_only_where_it_applies():
    p = policy(more={"w": {"deductible": False}}, deductible=5000)
    got = run(p, claim("a", "2023-06-01", category="w"), claim("b", "2023-07-01", 3000), claim("c", "2023-08-01"))
    assert col(got, "deductible") == [0, 3000, 2000], got


@T.check("rounded to the nearest cent, halves up.")
def half_cent_rounds_up():
    got = run(policy({"coinsurance": 50}), claim("a", "2023-06-01", 1001), claim("b", "2023-07-01", 1005))
    assert col(got, "coinsurance") == [501, 503], got


@T.check("it is then cut to what remains of the category limit")
def category_limit_is_per_year_total():
    got = run(policy({"limit": 15000}), claim("a", "2023-06-01"), claim("b", "2023-07-01"), claim("c", "2023-08-01"),
              claim("d", "2024-06-01"))
    assert col(got, "paid") == [10000, 5000, 0, 10000], got


@T.check("Limits and maximums count only what the plan actually paid.")
def limits_count_plan_payments_only():
    got = run(policy({"limit": 12000, "coinsurance": 50}), claim("a", "2023-06-01"), claim("b", "2023-07-01"),
              claim("c", "2023-08-01"))
    assert col(got, "paid") == [5000, 5000, 2000], got


@T.check("Every claim satisfies `amount = copay + deductible + coinsurance + over_limit + paid`.")
def over_limit_completes_the_amount():
    r = run(policy({"coinsurance": 20}, annual_max=5000), claim("a", "2023-06-01"))[0]
    assert (r["coinsurance"], r["over_limit"], r["paid"]) == (2000, 3000, 5000), r


@T.check("Providers not in `network` are charged `coinsurance_out` instead of `coinsurance`.")
def out_of_network_percentage():
    p = policy({"coinsurance": 10, "coinsurance_out": 40})
    got = run(p, claim("a", "2023-06-01"), claim("b", "2023-07-01", provider="far"))
    assert col(got, "coinsurance") == [1000, 4000], got


@T.check("Emergency treatment is charged as in network, whoever the provider is.")
def emergency_charged_in_network():
    p = policy({"coinsurance": 10, "coinsurance_out": 40})
    got = run(p, claim("a", "2023-06-01", provider="far", emergency=True))
    assert col(got, "coinsurance") == [1000], got


@T.check("Once they reach it in a policy year the member pays no more of these, and the plan pays that part instead.")
def out_of_pocket_maximum_stops_charges():
    p = policy({"coinsurance": 50}, oop_max=7000)
    got = run(p, claim("a", "2023-06-01"), claim("b", "2023-07-01"), claim("c", "2023-08-01"), claim("d", "2024-06-01"))
    assert col(got, "coinsurance") == [5000, 2000, 0, 5000] and col(got, "paid") == [5000, 8000, 10000, 5000], got


@T.check("Copays, deductible and coinsurance count toward `oop_max`")
def copay_counts_toward_out_of_pocket():
    p = policy({"copay": 3000}, oop_max=5000)
    got = run(p, claim("a", "2023-06-01"), claim("b", "2023-07-01"), claim("c", "2023-08-01"))
    assert col(got, "copay") == [3000, 2000, 0], got


@T.check("`over_limit` does not.")
def over_limit_not_counted_toward_out_of_pocket():
    p = policy({"copay": 1000, "limit": 1000}, oop_max=5000)
    got = run(p, claim("a", "2023-06-01"), claim("b", "2023-07-01"))
    assert col(got, "copay") == [1000, 1000] and col(got, "over_limit") == [8000, 9000], got


@T.check("the member's room is filled by copay first, then deductible, then coinsurance.")
def out_of_pocket_room_filled_in_order():
    p = policy({"copay": 2000, "coinsurance": 50}, deductible=4000, oop_max=5000)
    r = run(p, claim("a", "2023-06-01"))[0]
    assert (r["copay"], r["deductible"], r["coinsurance"], r["paid"]) == (2000, 3000, 0, 5000), r


@T.check("Only deductible actually charged to the member counts as deductible used.")
def waived_deductible_not_used_up():
    p = policy({"copay": 2000}, more={"w": {}}, deductible=8000, oop_max=6000, start="2023-05-10")
    got = run(p, claim("a", "2024-04-01"), claim("b", "2024-06-01", category="w"))
    assert col(got, "deductible") == [4000, 4000], got


@T.check("Deductible charged for treatment in the last 90 days of a policy year also counts toward the next year's")
def late_year_deductible_carries_over():
    p = policy(deductible=8000)
    got = run(p, claim("a", "2024-02-20", 3000), claim("b", "2024-06-01"))
    assert col(got, "deductible") == [3000, 5000], got


@T.check("in the last 90 days of a policy year also counts")
def earlier_deductible_does_not_carry_over():
    got = run(policy(deductible=8000), claim("a", "2024-01-15", 3000), claim("b", "2024-06-01"))
    assert col(got, "deductible") == [3000, 8000], got


def summary(p, *claims):
    from claims.statement import summary as f
    return f(p, list(claims))


@T.check("every policy year that has at least one claim with status `paid`; the first year is 0.")
def statement_years_and_start_dates():
    got = summary(policy(), claim("b", "2025-06-01"), claim("a", "2024-02-01"))
    assert [(r["year"], r["start"]) for r in got] == [(0, "2023-05-10"), (2, "2025-05-10")], got


@T.check("`member` is the sum of copay, deductible, coinsurance and `over_limit`.")
def statement_totals():
    p = policy({"copay": 1000, "limit": 12000})
    got = summary(p, claim("a", "2023-06-01"), claim("b", "2023-07-01"))
    assert [(r["paid"], r["member"]) for r in got] == [(12000, 8000)], got


@T.check("Denied claims are left out of the statement.")
def denied_claims_left_out_of_statement():
    got = summary(policy(), claim("a", "2023-06-01"), claim("b", "2023-07-01", category="nope"))
    assert [(r["paid"], r["member"]) for r in got] == [(10000, 0)], got


T.kind, T.ref2 = "maintenance", ref2
T.silent = ["accident_has_no_waiting_period", "copay_counts_toward_out_of_pocket", "half_cent_rounds_up"]
