from . import Task

README = '''# stock

Warehouse stock for perishable goods. Dates are ISO strings. A SKU's stock is held in lots.

## Behaviour of `stock.warehouse.Warehouse`

- `receive(sku, qty, unit_cost, today, expires=None, po=None)` adds a lot.
- A lot is usable up to and including its expiry date.
- `available(sku, today)` is the number of units in usable lots, less the units reserved and not yet shipped.
- `reserve(order_id, sku, qty, today)` reserves all `qty` and returns True, or reserves nothing and returns False
  when fewer are available. An order id is used once.
- `ship(order_id, qty, today)` ships part or all of the reservation and returns `[(expires, units), ...]`, one entry
  per lot picked. Shipping more than is still reserved raises `ValueError`. Picking takes the lot that expires first;
  lots without an expiry date go last; among equal dates the lot received first. Expired lots are never picked.
- `cancel(order_id)` releases what is still reserved for the order. Cancelling twice, or cancelling a fully shipped
  order, changes nothing.
- `return_goods(order_id, qty)` puts units back into the lots they were shipped from, the most recently shipped
  first. Returning more than the order has shipped and not yet returned raises `ValueError`.
- `value(sku)` is the sum of units on hand times the unit cost of their lot. Expired goods are still owned and count.
- `order_from_supplier(po, sku, qty)` records a purchase order. It may be received in several parts. What is
  outstanding is the ordered quantity less what was received against it, never below zero.
- `reorder(sku, point, target, today)` returns how many units to order: when available plus outstanding is `point` or
  less, `target` less available less outstanding, and otherwise 0.
'''

MODELS = '''from dataclasses import dataclass, field


@dataclass
class Lot:
    seq: int
    qty: int
    unit_cost: int
    received: str
    expires: str = None


@dataclass
class Order:
    sku: str
    reserved: int
    open: int
    shipped: list = field(default_factory=list)  # [lot, units]
'''

PICKING = '''"""Which lots to take from."""


def usable(lot, today):
    return lot.expires is None or lot.expires > today


def pick_order(lots):
    """FIFO: the oldest receipt leaves first. This is what the auditors expect, do not reorder."""
    return sorted(lots, key=lambda l: l.seq)
'''

PURCHASING = '''"""Open purchase orders."""


class Purchases:
    def __init__(self):
        self.orders = {}  # po -> [sku, outstanding]

    def add(self, po, sku, qty):
        self.orders[po] = [sku, qty]

    def received(self, po, qty):
        if po in self.orders:
            self.orders[po][1] -= qty

    def outstanding(self, sku):
        return sum(n for s, n in self.orders.values() if s == sku)
'''

REORDER = '''"""Reorder suggestions."""


def suggest(on_shelf, point, target):
    return target - on_shelf if on_shelf <= point else 0
'''

WAREHOUSE = '''"""The warehouse."""
from .models import Lot, Order
from .picking import pick_order, usable
from .purchasing import Purchases
from .reorder import suggest


class Warehouse:
    def __init__(self):
        self.lots, self.orders, self.reserved, self.seq = {}, {}, {}, 0
        self.purchases = Purchases()

    def receive(self, sku, qty, unit_cost, today, expires=None, po=None):
        self.seq += 1
        self.lots.setdefault(sku, []).append(Lot(self.seq, qty, unit_cost, today, expires))

    def available(self, sku, today):
        return sum(l.qty for l in self.lots.get(sku, [])) - self.reserved.get(sku, 0)

    def reserve(self, order_id, sku, qty, today):
        if qty > self.available(sku, today):
            return False
        self.orders[order_id] = Order(sku, qty, qty)
        self.reserved[sku] = self.reserved.get(sku, 0) + qty
        return True

    def ship(self, order_id, qty, today):
        o = self.orders[order_id]
        if qty > o.open:
            raise ValueError("more than reserved")
        out, left = [], qty
        for lot in pick_order(l for l in self.lots[o.sku] if usable(l, today)):
            n = min(left, lot.qty)
            if n:
                lot.qty -= n
                left -= n
                o.shipped.append([lot, n])
                out.append((lot.expires, n))
        o.open -= qty
        self.reserved[o.sku] -= qty
        return out

    def cancel(self, order_id):
        o = self.orders[order_id]
        self.reserved[o.sku] -= o.reserved

    def return_goods(self, order_id, qty):
        o = self.orders[order_id]
        cost = self.lots[o.sku][-1].unit_cost
        self.receive(o.sku, qty, cost, "return")

    def value(self, sku):
        return sum(l.qty * l.unit_cost for l in self.lots.get(sku, []))

    def order_from_supplier(self, po, sku, qty):
        self.purchases.add(po, sku, qty)

    def reorder(self, sku, point, target, today):
        return suggest(self.available(sku, today), point, target)
'''

files = {"README.md": README, "stock/__init__.py": "", "stock/models.py": MODELS, "stock/picking.py": PICKING,
         "stock/purchasing.py": PURCHASING, "stock/reorder.py": REORDER, "stock/warehouse.py": WAREHOUSE,
         "tests/test_stock.py": '''import unittest

from stock.warehouse import Warehouse


class T(unittest.TestCase):
    def test_reserve_and_ship(self):
        w = Warehouse()
        w.receive("a", 10, 100, "2026-01-01", expires="2026-06-01")
        self.assertTrue(w.reserve("o1", "a", 4, "2026-01-02"))
        self.assertEqual(w.ship("o1", 4, "2026-01-02"), [("2026-06-01", 4)])
        self.assertEqual((w.available("a", "2026-01-02"), w.value("a")), (6, 600))
'''}

ref = {
    "stock/picking.py": '''"""Which lots to take from."""


def usable(lot, today):
    return lot.expires is None or lot.expires >= today


def pick_order(lots):
    """First expired, first out; undated lots last, then by receipt."""
    return sorted(lots, key=lambda l: (l.expires is None, l.expires or "", l.seq))
''',
    "stock/purchasing.py": PURCHASING.replace("self.orders[po][1] -= qty", "self.orders[po][1] = max(0, self.orders[po][1] - qty)"),
    "stock/warehouse.py": WAREHOUSE.replace('''        self.lots.setdefault(sku, []).append(Lot(self.seq, qty, unit_cost, today, expires))''',
                                            '''        self.lots.setdefault(sku, []).append(Lot(self.seq, qty, unit_cost, today, expires))
        if po is not None:
            self.purchases.received(po, qty)''').replace(
        '''sum(l.qty for l in self.lots.get(sku, []))''', '''sum(l.qty for l in self.lots.get(sku, []) if usable(l, today))''').replace(
        '''        self.reserved[o.sku] -= o.reserved''', '''        self.reserved[o.sku] -= o.open
        o.open = 0''').replace('''        cost = self.lots[o.sku][-1].unit_cost
        self.receive(o.sku, qty, cost, "return")''', '''        if qty > sum(n for _, n in o.shipped):
            raise ValueError("more than shipped")
        while qty:
            entry = o.shipped[-1]
            n = min(qty, entry[1])
            entry[0].qty += n
            entry[1] -= n
            qty -= n
            if not entry[1]:
                o.shipped.pop()''').replace(
        '''        return suggest(self.available(sku, today), point, target)''',
        '''        return suggest(self.available(sku, today) + self.purchases.outstanding(sku), point, target)'''),
}

T = Task("repair_stock", "inventory", '''The warehouse team reports about the code in this folder:
- Available stock goes wrong after orders are cancelled; sometimes it is higher than what is on the shelf.
- Newer goods are sent out while older ones expire on the shelf, and expired or nearly expired stock is counted wrongly.
- The reorder report keeps proposing items that are already on order.
- The stock value drifts after customers return goods.
Find and fix the causes. README.md says how it should behave.''', files, ref,
         [("cancel_twice", "stock/warehouse.py", "\n        o.open = 0", ""),
          ("usable_on_expiry_day", "stock/picking.py", "lot.expires >= today", "lot.expires > today"),
          ("undated_last", "stock/picking.py", '(l.expires is None, l.expires or "", l.seq)', '(l.expires or "", l.seq)'),
          ("over_receipt_not_negative", "stock/purchasing.py", "max(0, self.orders[po][1] - qty)", "self.orders[po][1] - qty"),
          ("return_too_much", "stock/warehouse.py", 'if qty > sum(n for _, n in o.shipped):\n            raise',
           'if not o.shipped:\n            raise')])

D = "2026-03-10"


def wh(*lots):
    """A warehouse with lots (qty, cost, expires) of SKU "a"."""
    from stock.warehouse import Warehouse
    w = Warehouse()
    for q, c, e in lots:
        w.receive("a", q, c, "2026-01-01", expires=e)
    return w


def raises(f):
    try:
        f()
    except ValueError:
        return True
    return False


@T.check("`cancel(order_id)` releases what is still reserved for the order.")
def cancel_after_part_shipment():
    w = wh((10, 100, None))
    w.reserve("o", "a", 6, D)
    w.ship("o", 4, D)
    w.cancel("o")
    assert w.available("a", D) == 6


@T.check("Cancelling twice, or cancelling a fully shipped")
def cancel_twice():
    w = wh((10, 100, None))
    w.reserve("o", "a", 6, D)
    w.reserve("p", "a", 2, D)
    w.cancel("o")
    w.cancel("o")
    assert w.available("a", D) == 8


@T.check("`available(sku, today)` is the number of units in usable lots")
def expired_not_available():
    w = wh((10, 100, "2026-03-09"), (3, 100, "2026-04-01"))
    assert w.available("a", D) == 3 and not w.reserve("o", "a", 4, D)


@T.check("A lot is usable up to and including its expiry date.")
def usable_on_expiry_day():
    w = wh((5, 100, D))
    assert w.available("a", D) == 5 and w.reserve("o", "a", 5, D) and w.ship("o", 5, D) == [(D, 5)]


@T.check("Picking takes the lot that expires first;")
def first_expiry_first():
    w = wh((5, 100, "2026-09-01"), (5, 100, "2026-05-01"))
    w.reserve("o", "a", 7, D)
    assert w.ship("o", 7, D) == [("2026-05-01", 5), ("2026-09-01", 2)]


@T.check("lots without an expiry date go last")
def undated_last():
    w = wh((5, 100, None), (5, 100, "2026-05-01"))
    w.reserve("o", "a", 6, D)
    assert w.ship("o", 6, D) == [("2026-05-01", 5), (None, 1)]


@T.check("Expired lots are never picked.")
def expired_not_picked():
    w = wh((5, 100, "2026-03-09"), (5, 100, "2026-05-01"))
    w.reserve("o", "a", 5, D)
    assert w.ship("o", 5, D) == [("2026-05-01", 5)]


@T.check("Expired goods are still owned and count.")
def value_counts_expired():
    assert wh((5, 100, "2026-03-09"), (2, 50, None)).value("a") == 600


@T.check("`return_goods(order_id, qty)` puts units back into the lots they were shipped from, the most recently shipped")
def returns_to_their_lots():
    w = wh((5, 100, "2026-05-01"), (5, 300, "2026-09-01"))
    w.reserve("o", "a", 7, D)
    w.ship("o", 7, D)  # 5 at 100, then 2 at 300
    w.return_goods("o", 3)
    assert w.value("a") == 5 * 300 + 1 * 100 and w.available("a", D) == 6
    w.reserve("p", "a", 6, D)
    assert w.ship("p", 6, D) == [("2026-05-01", 1), ("2026-09-01", 5)]


@T.check("Returning more than the order has shipped and not yet returned raises `ValueError`.")
def return_too_much():
    w = wh((10, 100, None))
    w.reserve("o", "a", 4, D)
    w.ship("o", 4, D)
    w.return_goods("o", 3)
    assert raises(lambda: w.return_goods("o", 2))


@T.check("when available plus outstanding is `point` or")
def on_order_counts():
    w = wh((2, 100, None))
    assert w.reorder("a", 5, 20, D) == 18
    w.order_from_supplier("po1", "a", 10)
    assert w.reorder("a", 5, 20, D) == 0
    assert w.reorder("a", 12, 20, D) == 8


@T.check("It may be received in several parts.")
def part_receipt():
    w = wh()
    w.order_from_supplier("po1", "a", 10)
    w.receive("a", 4, 100, D, po="po1")
    assert w.reorder("a", 10, 20, D) == 10


@T.check("outstanding is the ordered quantity less what was received against it, never below zero.")
def over_receipt_not_negative():
    w = wh()
    w.order_from_supplier("po1", "a", 3)
    w.receive("a", 5, 100, D, po="po1")
    assert w.reorder("a", 5, 20, D) == 15


@T.check("Shipping more than is still reserved raises `ValueError`.")
def ship_too_much():
    w = wh((10, 100, None))
    w.reserve("o", "a", 4, D)
    w.ship("o", 1, D)
    assert raises(lambda: w.ship("o", 4, D))
