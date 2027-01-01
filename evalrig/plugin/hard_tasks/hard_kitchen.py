from . import Task

README = '''# kitchen

Recipe scaling and costing for a catering company.

```python
from kitchen.book import Book
from kitchen.scaling import scale
from kitchen.costing import cost

book = Book(recipes, catalogue, suppliers)
scale(book, "tomato soup", 40)   # -> [(item, quantity, unit), ...] for the cook
cost(book, "tomato soup", 40)    # -> cents
```

## The book

```python
recipes = {"tomato soup": {"course": "starter", "portions": 10,
                           "items": [("tomato", 2, "kg"), ("stock", 1.5, "l"), ("salt", 2, "tsp")]},
           "stock": {"course": "base", "makes": (5, "l"), "whole_batches": True, "items": [("onion", 500, "g")]}}
catalogue = {"tomato": {"base": "g", "yield": 0.9, "allergens": [],
                        "offers": [{"supplier": "Greenfield", "pack": (5, "kg"), "price": 1400}]},
             "salt": {"base": "g", "g_per_ml": 1.2, "seasoning": True,
                      "offers": [{"supplier": "Harbour", "pack": (1, "kg"), "price": 90}]},
             "water": {"base": "ml", "tap": True}}
suppliers = {"Greenfield": {"lead_days": 2, "minimum": 5000, "delivery": 900}}
```

A catalogue entry may also have `"par": (quantity, unit)` and `"substitute": (name, ratio)`. Missing keys mean: yield
1, no allergens, not a seasoning, not tap, no par, no substitute.

See `docs/kitchen.md` for how quantities work and `docs/purchasing.md` for buying and storage.
'''

KITCHEN = '''# Quantities

## Units
- Weight is `g` or `kg`; volume is `ml`, `l`, `tsp` (5 ml) or `tbsp` (15 ml); `each` counts items.
- Weight and volume of one ingredient are converted into each other with its `g_per_ml`.
- `base` is the unit an ingredient is measured in (`g`, `ml` or `each`).

## Scaling
- A recipe is written for its `portions`; its scaling factor is the portions wanted divided by those.
- Ingredients marked `seasoning` grow more slowly in big quantities: up to a factor of 4 they scale like everything
  else, and every unit of factor beyond 4 adds only 75% of the recipe quantity.

## Sub-recipes
- An item that names another recipe is a sub-recipe. That recipe `makes` a stated quantity, and its factor is the
  quantity needed divided by that.
- In production, a sub-recipe marked `whole_batches` is made only in whole batches, rounded up, and its factor is
  that number of batches.

## Production
- For an event, production of every dish is 5% more portions than ordered, rounded up to a whole portion. Desserts
  (course `dessert`) are the exception: they are made to the number ordered.
- Spare is added to the portions of dishes, never again to the sub-recipes inside them.

## Requests
- Portions are a whole number of at least 1, otherwise the request is refused with code `bad_portions`; a recipe
  that is not in the book is refused with code `unknown_recipe`.
- A refused request raises `KitchenError(code, item)`, where `item` is the recipe or ingredient concerned.
- Calculations never change the book or anything else passed to them.
'''

PURCHASING = '''# Purchasing and storage

## Trim
- `yield` is the share of a bought quantity that survives peeling and trimming, so the quantity to buy is the
  quantity in the recipe divided by the yield.
- Ingredients marked `tap` come out of the tap: they cost nothing and are never ordered.

## Costing
- The cost of a recipe is the value of what it uses, at the cheapest price per unit of any supplier, in whole cents.
  Sub-recipes are costed by the amount used.

## Ordering
- Only whole packs can be bought.
- One ingredient is bought as one offer (one supplier, one pack size): the one that covers the need for the least
  money. At equal money the one that buys the smaller quantity is taken, then the supplier first by name. Delivery charges play
  no part in this choice.
- A supplier can be used only if the days from ordering to the event are at least its `lead_days`. An ingredient
  that has to be bought and has no such offer refuses the request with code `no_supplier`.
- A supplier whose goods come to less than its `minimum` adds its `delivery` charge once.

## Storage
- A stock lot past its `use_by` date on the day of the event counts for nothing; one dated that day is still good.
- The `par` quantity of an ingredient is the reserve that never leaves the store; only good stock above it can be
  used for an event. An order buys for the event only and does not fill up the reserve.
- Stock is counted as bought, before any trimming.

## Allergies
- When a client asks to avoid an allergen, every ingredient carrying it, at any depth, is replaced by its
  substitute: the amount is the replaced amount times the ratio, in the same unit, and the substitute's own catalogue
  entry then applies to it.
  Scaling comes before the replacement, so the replaced ingredient's `seasoning` flag decides it, not the substitute's.
- Only one replacement is made: if there is no substitute, or the substitute also carries an avoided allergen, the
  request is refused with code `allergen` for the original ingredient.

## Reports
- Purchase reports list their lines by supplier name and then by ingredient name.
'''

PROMPT = '''Add a consolidated shopping order to the kitchen software in this folder: given the menu of an event, work out what to
buy, from whom and in how many packs.

New module `kitchen/order.py`:

`shopping_order(book, menu, order_date, event_date, stock=(), avoid=())`

- `menu` is a list of `(recipe name, portions)`; lines naming the same recipe are added together before anything else
  is worked out. The portions of each line are still checked on their own, before that.
- `order_date` and `event_date` are `datetime.date`.
- `stock` is a list of `(ingredient, quantity, unit, use_by)` with `use_by` a date; `avoid` is a list of allergen names.

It returns

```python
{"portions": {recipe: production portions},          # one entry per dish on the menu
 "lines": [{"ingredient": str, "supplier": str, "pack": (quantity, unit),   # the offer's pack as in the catalogue
            "packs": int, "cost": int,
            "need": number}],                        # what had to be bought, in the ingredient's base unit,
                                                     # after trim and stock, before rounding to packs
 "suppliers": {name: {"goods": int, "delivery": int}},   # only suppliers that appear in the lines
 "total": int}                                       # all goods and delivery charges, in cents
```

A recipe on the menu that is also used as a sub-recipe is made once: its factor is the dish's factor plus its sub-recipe
factor (whole batches round up the sub-recipe part alone), and seasonings scale on that sum.

Every ingredient appears on at most one line, and one that needs nothing bought has no line. The quantities of all
dishes are put together: a sub-recipe wanted by several dishes (or by other sub-recipes) is made once, for the total.

The files in `docs/` apply to the order.
'''

UNITS = '''"""Units. BASE maps a unit to (its base unit, how many of them it is)."""
from .errors import KitchenError

BASE = {"g": ("g", 1), "kg": ("g", 1000), "ml": ("ml", 1), "l": ("ml", 1000), "tsp": ("ml", 5), "tbsp": ("ml", 15),
        "each": ("each", 1)}


def to_base(quantity, unit, base, g_per_ml=None):
    """The quantity in the base unit asked for, going between weight and volume through the density."""
    own, size = BASE[unit]
    amount = quantity * size
    if own == base:
        return amount
    if g_per_ml and (own, base) == ("ml", "g"):
        return amount * g_per_ml
    if g_per_ml and (own, base) == ("g", "ml"):
        return amount / g_per_ml
    raise KitchenError("bad_unit", unit)
'''

SCALING = '''"""Scaling a recipe for the cook."""
from .errors import KitchenError


def seasoned(factor):
    """The factor for seasonings."""
    return factor if factor <= 4 else 4 + 0.75 * (factor - 4)


def scaled_items(book, name, factor):
    """(item, exact quantity, unit) of one recipe at this factor."""
    for item, quantity, unit in book.recipe(name)["items"]:
        seasoning = book.catalogue.get(item, {}).get("seasoning")
        yield item, quantity * (seasoned(factor) if seasoning else factor), unit


def check_portions(name, portions):
    if not isinstance(portions, int) or portions < 1:
        raise KitchenError("bad_portions", name)


def scale(book, name, portions):
    """For display: quantities rounded to one decimal."""
    check_portions(name, portions)
    factor = portions / book.recipe(name)["portions"]
    return [(i, round(q, 1), u) for i, q, u in scaled_items(book, name, factor)]
'''

files = {
    "README.md": README, "docs/kitchen.md": KITCHEN, "docs/purchasing.md": PURCHASING,
    "kitchen/__init__.py": "",
    "kitchen/errors.py": '''class KitchenError(Exception):
    def __init__(self, code, item):
        super().__init__(code, item)
        self.code, self.item = code, item
''',
    "kitchen/book.py": '''"""The recipes, the ingredient catalogue and the suppliers."""
from .errors import KitchenError


class Book:
    def __init__(self, recipes, catalogue, suppliers=None):
        self.recipes, self.catalogue, self.suppliers = recipes, catalogue, suppliers or {}

    def recipe(self, name):
        if name not in self.recipes:
            raise KitchenError("unknown_recipe", name)
        return self.recipes[name]
''',
    "kitchen/units.py": UNITS,
    "kitchen/scaling.py": SCALING,
    "kitchen/costing.py": '''"""What a recipe costs."""
from .scaling import check_portions, scaled_items
from .units import to_base


def unit_price(entry):
    """Cheapest price per base unit of any supplier."""
    return min(o["price"] / to_base(*o["pack"], entry["base"], entry.get("g_per_ml")) for o in entry["offers"])


def _value(book, name, factor):
    total = 0.0
    for item, quantity, unit in scaled_items(book, name, factor):
        if item in book.recipes:
            sub = book.recipes[item]
            made, made_unit = sub["makes"]
            base = "g" if made_unit in ("g", "kg") else "each" if made_unit == "each" else "ml"
            total += _value(book, item, to_base(quantity, unit, base) / to_base(made, made_unit, base))
            continue
        entry = book.catalogue[item]
        if not entry.get("tap"):
            amount = to_base(quantity, unit, entry["base"], entry.get("g_per_ml"))
            total += amount / entry.get("yield", 1) * unit_price(entry)
    return total


def cost(book, name, portions):
    check_portions(name, portions)
    return round(_value(book, name, portions / book.recipe(name)["portions"]))
''',
    "tests/test_kitchen.py": '''import unittest

from kitchen.book import Book
from kitchen.costing import cost
from kitchen.scaling import scale

BOOK = Book({"porridge": {"course": "breakfast", "portions": 4, "items": [("oats", 200, "g")]}},
            {"oats": {"base": "g", "offers": [{"supplier": "S", "pack": (1, "kg"), "price": 200}]}})


class T(unittest.TestCase):
    def test_scale(self):
        self.assertEqual(scale(BOOK, "porridge", 8), [("oats", 400, "g")])

    def test_cost(self):
        self.assertEqual(cost(BOOK, "porridge", 8), 80)
''',
}

# ---- reference ----

ORDER = '''"""The consolidated shopping order of an event."""
import math
from collections import defaultdict

from .errors import KitchenError
from .scaling import check_portions, scaled_items
from .units import BASE, to_base


def _portions(book, menu):
    wanted = {}
    for name, portions in menu:
        book.recipe(name)
        check_portions(name, portions)
        wanted[name] = wanted.get(name, 0) + portions
    return {n: p if book.recipe(n)["course"] == "dessert" else -(-p * 105 // 100) for n, p in wanted.items()}


def _bases_first(book, roots):
    """Every recipe reachable from the roots, each before the sub-recipes it uses."""
    seen, order = set(), []

    def visit(name):
        if name in seen:
            return
        seen.add(name)
        for item, _, _ in book.recipe(name)["items"]:
            if item in book.recipes:
                visit(item)
        order.append(name)

    for name in roots:
        visit(name)
    return order[::-1]


def _substitute(book, item, quantity, avoid):
    entry = book.catalogue[item]
    if not avoid & set(entry.get("allergens", ())):
        return item, quantity
    name, ratio = entry.get("substitute") or (None, 0)
    if name is None or avoid & set(book.catalogue[name].get("allergens", ())):
        raise KitchenError("allergen", item)
    return name, quantity * ratio


def _ingredients(book, portions, avoid):
    """Ingredient -> quantity used, in its base unit, for all dishes together."""
    wanted = defaultdict(float)  # sub-recipe -> quantity needed, in the base unit of what it makes
    used = defaultdict(float)
    for name in _bases_first(book, portions):
        recipe = book.recipe(name)
        factor = portions[name] / recipe["portions"] if name in portions else 0
        if name in wanted:
            made, unit = recipe["makes"]
            batches = wanted[name] / to_base(made, unit, BASE[unit][0])
            factor += math.ceil(batches - 1e-9) if recipe.get("whole_batches") else batches
        for item, quantity, unit in scaled_items(book, name, factor):
            if item in book.recipes:
                base = BASE[book.recipes[item]["makes"][1]][0]
                wanted[item] += to_base(quantity, unit, base)
            else:
                item, quantity = _substitute(book, item, quantity, avoid)
                entry = book.catalogue[item]
                used[item] += to_base(quantity, unit, entry["base"], entry.get("g_per_ml"))
    return used


def _usable(entry, item, stock, event_date):
    def base(quantity, unit):
        return to_base(quantity, unit, entry["base"], entry.get("g_per_ml"))

    good = sum(base(q, u) for name, q, u, use_by in stock if name == item and use_by >= event_date)
    return max(0, good - (base(*entry["par"]) if "par" in entry else 0))


def _best(book, item, need, days):
    entry = book.catalogue[item]
    choices = []
    for offer in entry["offers"]:
        if days >= book.suppliers[offer["supplier"]]["lead_days"]:
            size = to_base(*offer["pack"], entry["base"], entry.get("g_per_ml"))
            packs = math.ceil(need / size - 1e-9)
            choices.append((packs * offer["price"], packs * size, offer["supplier"], packs, offer["pack"]))
    if not choices:
        raise KitchenError("no_supplier", item)
    cost, _, supplier, packs, pack = min(choices, key=lambda c: c[:3])
    return {"ingredient": item, "supplier": supplier, "pack": pack, "packs": packs, "cost": cost, "need": need}


def shopping_order(book, menu, order_date, event_date, stock=(), avoid=()):
    portions = _portions(book, menu)
    lines = []
    for item, quantity in _ingredients(book, portions, set(avoid)).items():
        entry = book.catalogue[item]
        if entry.get("tap"):
            continue
        need = quantity / entry.get("yield", 1) - _usable(entry, item, stock, event_date)
        if need > 1e-9:
            lines.append(_best(book, item, need, (event_date - order_date).days))
    lines.sort(key=lambda l: (l["supplier"], l["ingredient"]))
    suppliers = {}
    for line in lines:
        suppliers.setdefault(line["supplier"], {"goods": 0, "delivery": 0})["goods"] += line["cost"]
    for name, sums in suppliers.items():
        if sums["goods"] < book.suppliers[name]["minimum"]:
            sums["delivery"] = book.suppliers[name]["delivery"]
    return {"portions": portions, "lines": lines, "suppliers": suppliers,
            "total": sum(s["goods"] + s["delivery"] for s in suppliers.values())}
'''

ref = {"kitchen/order.py": ORDER}

# ---- second reference: Fractions, repeated relaxation instead of a topological order ----

ref2 = {"kitchen/order.py": '''"""The consolidated shopping order of an event."""
from fractions import Fraction
from math import ceil

from .errors import KitchenError

SIZE = {"g": 1, "kg": 1000, "ml": 1, "l": 1000, "tsp": 5, "tbsp": 15, "each": 1}
KIND = {"g": "g", "kg": "g", "ml": "ml", "l": "ml", "tsp": "ml", "tbsp": "ml", "each": "each"}


def F(x):
    return Fraction(str(x))


def convert(quantity, unit, base, density):
    amount = F(quantity) * SIZE[unit]
    if KIND[unit] != base:
        amount = amount * F(density) if base == "g" else amount / F(density)
    return amount


class Order:
    def __init__(self, book, avoid):
        self.book, self.avoid = book, set(avoid)

    def clashes(self, name):
        return self.avoid.intersection(self.book.catalogue[name].get("allergens", []))

    def items(self, name, factor):
        eased = factor if factor <= 4 else 4 + Fraction(3, 4) * (factor - 4)
        for item, quantity, unit in self.book.recipes[name]["items"]:
            meta = self.book.catalogue.get(item, {})
            yield item, F(quantity) * (eased if meta.get("seasoning") else factor), unit

    def factor(self, name, portions, demand):
        recipe = self.book.recipes[name]
        total = Fraction(portions[name], recipe["portions"]) if name in portions else Fraction(0)
        amount = sum(d.get(name, 0) for d in demand.values())
        if amount:
            quantity, unit = recipe["makes"]
            batches = amount / (F(quantity) * SIZE[unit])
            total += ceil(batches) if recipe.get("whole_batches") else batches
        return total

    def quantities(self, portions):
        demand = {}  # parent recipe -> {sub-recipe: quantity}; recomputed until nothing moves
        while True:
            fresh = {}
            for name in set(portions) | {s for d in demand.values() for s in d}:
                row = fresh[name] = {}
                for item, quantity, unit in self.items(name, self.factor(name, portions, demand)):
                    if item in self.book.recipes:
                        row[item] = row.get(item, 0) + quantity * SIZE[unit]
            if fresh == demand:
                break
            demand = fresh
        used = {}
        for name in demand:
            for item, quantity, unit in self.items(name, self.factor(name, portions, demand)):
                if item in self.book.recipes:
                    continue
                if self.clashes(item):
                    swap = self.book.catalogue[item].get("substitute")
                    if not swap or self.clashes(swap[0]):
                        raise KitchenError("allergen", item)
                    item, quantity = swap[0], quantity * F(swap[1])
                meta = self.book.catalogue[item]
                used[item] = used.get(item, 0) + convert(quantity, unit, meta["base"], meta.get("g_per_ml"))
        return used


def shopping_order(book, menu, order_date, event_date, stock=(), avoid=()):
    totals = {}
    for name, count in menu:
        if name not in book.recipes:
            raise KitchenError("unknown_recipe", name)
        if type(count) is not int or count <= 0:
            raise KitchenError("bad_portions", name)
        totals[name] = totals.get(name, 0) + count
    portions = {n: c if book.recipes[n]["course"] == "dessert" else ceil(Fraction(21 * c, 20))
                for n, c in totals.items()}
    lines, days = [], (event_date - order_date).days
    for item, used in sorted(Order(book, avoid).quantities(portions).items()):
        meta = book.catalogue[item]
        if meta.get("tap"):
            continue
        base, density = meta["base"], meta.get("g_per_ml")
        held = sum(convert(q, u, base, density) for i, q, u, d in stock if i == item and not d < event_date)
        reserve = convert(*meta["par"], base, density) if meta.get("par") else 0
        need = used / F(meta.get("yield", 1)) - max(held - reserve, 0)
        if need <= 0:
            continue
        best = None
        for offer in sorted(meta["offers"], key=lambda o: o["supplier"]):
            if book.suppliers[offer["supplier"]]["lead_days"] > days:
                continue
            size = convert(*offer["pack"], base, density)
            packs = ceil(need / size)
            score = (packs * offer["price"], packs * size)
            if best is None or score < best[0]:
                best = score, offer, packs
        if best is None:
            raise KitchenError("no_supplier", item)
        (cost, _), offer, packs = best
        lines.append(dict(ingredient=item, supplier=offer["supplier"], pack=offer["pack"], packs=packs, cost=cost,
                          need=float(need)))
    lines.sort(key=lambda l: (l["supplier"], l["ingredient"]))
    suppliers = {}
    for name in {l["supplier"] for l in lines}:
        goods = sum(l["cost"] for l in lines if l["supplier"] == name)
        terms = book.suppliers[name]
        suppliers[name] = {"goods": goods, "delivery": terms["delivery"] if goods < terms["minimum"] else 0}
    return {"portions": portions, "lines": lines, "suppliers": suppliers,
            "total": sum(sum(s.values()) for s in suppliers.values())}
'''}

O = "kitchen/order.py"
T = Task("hard_kitchen", "catering recipes", PROMPT, files, ref, [
    ("lines_of_a_recipe_are_added_first", O, '''        wanted[name] = wanted.get(name, 0) + portions
    return {n: p if book.recipe(n)["course"] == "dessert" else -(-p * 105 // 100) for n, p in wanted.items()}''',
     '''        spare = portions if book.recipe(name)["course"] == "dessert" else -(-portions * 105 // 100)
        wanted[name] = wanted.get(name, 0) + spare
    return wanted'''),
    ("stock_is_counted_before_trimming", O,
     'quantity / entry.get("yield", 1) - _usable(entry, item, stock, event_date)',
     '(quantity - _usable(entry, item, stock, event_date)) / entry.get("yield", 1)'),
    ("stock_dated_the_event_day_is_good", O, "use_by >= event_date", "use_by > event_date"),
    ("reserve_is_not_refilled", O, 'return max(0, good - (base(*entry["par"]) if "par" in entry else 0))',
     'return good - (base(*entry["par"]) if "par" in entry else 0)'),
    ("equal_money_takes_the_smaller_quantity", O, "key=lambda c: c[:3]", "key=lambda c: (c[0], c[2])"),
    ("lead_time_may_be_exactly_met", O, 'if days >= book.suppliers', 'if days > book.suppliers'),
    ("reaching_the_minimum_avoids_delivery", O, 'sums["goods"] < book.suppliers', 'sums["goods"] <= book.suppliers'),
    ("substitute_with_the_allergen_is_refused", O,
     'if name is None or avoid & set(book.catalogue[name].get("allergens", ())):', "if name is None:"),
])


def day(n):
    from datetime import date
    return date(2027, 6, n)


def ing(*offers, base="g", **more):
    """A catalogue entry; an offer is (supplier, pack quantity, pack unit, price)."""
    return dict(base=base, offers=[{"supplier": s, "pack": (q, u), "price": p} for s, q, u, p in offers], **more)


def dish(*items, portions=10, course="dessert"):
    return {"course": course, "portions": portions, "items": list(items)}


def base(*items, makes=(1, "l"), whole=False):
    return {"course": "base", "makes": makes, "whole_batches": whole, "items": list(items)}


GRAM = ("S", 1, "g", 1)  # one pack per gram: the packs are the need rounded up


def book(recipes, catalogue, **suppliers):
    from kitchen.book import Book
    terms = {n: {"lead_days": 1, "minimum": 0, "delivery": 0} for n in "S A B C".split()}
    terms.update(suppliers)
    return Book(recipes, catalogue, terms)


def order(b, menu, **kw):
    from kitchen.order import shopping_order
    return shopping_order(b, menu, kw.pop("on", day(1)), kw.pop("event", day(10)), **kw)


def needs(o):
    return {l["ingredient"]: round(l["need"], 3) for l in o["lines"]}


def refused(code, item, fn, *a, **kw):
    from kitchen.errors import KitchenError
    try:
        fn(*a, **kw)
    except KitchenError as e:
        assert (e.code, e.item) == (code, item), (e.code, e.item)
    else:
        raise AssertionError("not refused: " + code)


def flour(*items, **kw):
    return book({"cake": dish(("flour", 100, "g"), **kw)}, {"flour": ing(GRAM)})


@T.check("A recipe is written for its `portions`; its scaling factor is the portions wanted divided by those.")
def scale_is_proportional():
    from kitchen.scaling import scale
    assert scale(flour(), "cake", 25) == [("flour", 250, "g")]


@T.check("every unit of factor beyond 4 adds only 75% of the recipe quantity.")
def scale_eases_seasoning():
    from kitchen.scaling import scale
    b = book({"cake": dish(("salt", 4, "g"))}, {"salt": ing(GRAM, seasoning=True)})
    assert scale(b, "cake", 80) == [("salt", 28, "g")]


@T.check("quantity in the recipe divided by the yield.")
def cost_counts_trim():
    from kitchen.costing import cost
    b = book({"cake": dish(("apple", 400, "g"))}, {"apple": ing(("S", 1, "kg", 300), **{"yield": 0.8})})
    assert cost(b, "cake", 10) == 150


@T.check("For an event, production of every dish is 5% more portions than ordered, rounded up to a whole portion.")
def spare_portions_rounded_up():
    b = flour(course="main")
    assert order(b, [("cake", 30)])["portions"] == {"cake": 32}
    o = order(b, [("cake", 20)])
    assert o["portions"] == {"cake": 21} and needs(o) == {"flour": 210}


@T.check("Desserts (course `dessert`) are the exception: they are made to the number ordered.")
def desserts_get_no_spare():
    o = order(flour(), [("cake", 30)])
    assert o["portions"] == {"cake": 30} and needs(o) == {"flour": 300}


@T.check("lines naming the same recipe are added together before anything else")
def lines_of_a_recipe_are_added_first():
    o = order(flour(course="main"), [("cake", 10), ("cake", 10)])
    assert o["portions"] == {"cake": 21} and needs(o) == {"flour": 210}


@T.check("Only whole packs can be bought.")
def line_has_whole_packs():
    b = book({"cake": dish(("flour", 500, "g"))}, {"flour": ing(("S", 2, "kg", 250))})
    o = order(b, [("cake", 50)])
    assert o["lines"] == [{"ingredient": "flour", "supplier": "S", "pack": (2, "kg"), "packs": 2, "cost": 500,
                           "need": o["lines"][0]["need"]}]
    assert abs(o["lines"][0]["need"] - 2500) < 1e-6


@T.check("Every ingredient appears on at most one line")
def one_line_per_ingredient():
    b = book({"cake": dish(("flour", 600, "g")), "tart": dish(("flour", 0.6, "kg"))},
             {"flour": ing(("S", 1, "kg", 100))})
    o = order(b, [("cake", 10), ("tart", 10)])
    assert [(l["ingredient"], l["packs"]) for l in o["lines"]] == [("flour", 2)]


@T.check("volume is `ml`, `l`, `tsp` (5 ml) or `tbsp` (15 ml)")
def spoons_are_converted():
    b = book({"cake": dish(("vanilla", 2, "tbsp"), ("vanilla", 3, "tsp"))},
             {"vanilla": ing(("S", 1, "ml", 1), base="ml")})
    assert needs(order(b, [("cake", 10)])) == {"vanilla": 45}


@T.check("Weight and volume of one ingredient are converted into each other with its `g_per_ml`.")
def density_converts_volume_and_weight():
    b = book({"cake": dish(("oil", 200, "ml"), ("honey", 280, "g"))},
             {"oil": ing(GRAM, g_per_ml=0.9), "honey": ing(("S", 1, "ml", 1), base="ml", g_per_ml=1.4)})
    assert needs(order(b, [("cake", 10)])) == {"oil": 180, "honey": 200}


@T.check("quantity in the recipe divided by the yield.")
def trim_is_bought_extra():
    b = book({"cake": dish(("apple", 400, "g"))}, {"apple": ing(("S", 450, "g", 90), **{"yield": 0.8})})
    o = order(b, [("cake", 10)])
    assert needs(o) == {"apple": 500} and o["lines"][0]["packs"] == 2


def saucy(whole=True, **sauce):
    return book({"pie": dish(("sauce", 400, "ml")), "roll": dish(("sauce", 0.4, "l")),
                 "sauce": base(("cream", 300, "g"), whole=whole)}, {"cream": ing(GRAM)})


@T.check("An item that names another recipe is a sub-recipe.")
def sub_recipe_is_expanded():
    assert needs(order(saucy(False), [("pie", 25)])) == {"cream": 300}


@T.check("a sub-recipe marked `whole_batches` is made only in whole batches, rounded up")
def whole_batches_are_rounded_up():
    assert needs(order(saucy(), [("pie", 30)])) == {"cream": 600}


@T.check("a sub-recipe wanted by several dishes (or by other sub-recipes) is made once, for the total.")
def dishes_share_the_batches():
    assert needs(order(saucy(), [("pie", 10), ("roll", 10)])) == {"cream": 300}


@T.check("(or by other sub-recipes) is made once, for the total.")
def nested_sub_recipes_share_the_batches():
    b = book({"pie": dish(("jus", 300, "ml")), "roll": dish(("glaze", 1, "l")),
              "glaze": base(("jus", 300, "ml"), makes=(1, "l")),
              "jus": base(("bone", 800, "g"), whole=True)}, {"bone": ing(GRAM)})
    for menu in ([("pie", 10), ("roll", 10)], [("roll", 10), ("pie", 10)]):
        assert needs(order(b, menu)) == {"bone": 800}


@T.check("up to a factor of 4 they scale like everything else")
def seasoning_eases_in_the_order():
    b = book({"cake": dish(("salt", 4, "g"), ("flour", 100, "g"))},
             {"salt": ing(GRAM, seasoning=True), "flour": ing(GRAM)})
    assert needs(order(b, [("cake", 40)])) == {"salt": 16, "flour": 400}
    assert needs(order(b, [("cake", 80)])) == {"salt": 28, "flour": 800}


@T.check("lines naming the same recipe are added together before anything else")
def seasoning_uses_the_combined_portions():
    b = book({"cake": dish(("salt", 4, "g"))}, {"salt": ing(GRAM, seasoning=True)})
    assert needs(order(b, [("cake", 40), ("cake", 40)])) == {"salt": 28}


@T.check("its factor is that number of batches.")
def seasoning_follows_the_batch_count():
    b = book({"pie": dish(("sauce", 7500, "ml")), "sauce": base(("salt", 4, "g"), whole=True)},
             {"salt": ing(GRAM, seasoning=True)})
    assert needs(order(b, [("pie", 10)])) == {"salt": 28}


@T.check("Spare is added to the portions of dishes, never again to the sub-recipes inside them.")
def no_second_spare_in_sub_recipes():
    b = book({"pie": dish(("sauce", 1000, "ml"), course="main"), "sauce": base(("cream", 300, "g"))},
             {"cream": ing(GRAM)})
    assert needs(order(b, [("pie", 20)])) == {"cream": 630}


def apples(**more):
    return book({"cake": dish(("apple", 800, "g"))}, {"apple": ing(GRAM, **more)})


@T.check("`stock` is a list of `(ingredient, quantity, unit, use_by)`")
def stock_reduces_the_need():
    o = order(apples(), [("cake", 10)], stock=[("apple", 0.2, "kg", day(20)), ("apple", 100, "g", day(20))])
    assert needs(o) == {"apple": 500}


@T.check("Stock is counted as bought, before any trimming.")
def stock_is_counted_before_trimming():
    o = order(apples(**{"yield": 0.8}), [("cake", 10)], stock=[("apple", 400, "g", day(20))])
    assert needs(o) == {"apple": 600}


@T.check("A stock lot past its `use_by` date on the day of the event counts for nothing")
def stale_stock_is_ignored():
    o = order(apples(), [("cake", 10)], stock=[("apple", 300, "g", day(9))])
    assert needs(o) == {"apple": 800}


@T.check("one dated that day is still good.")
def stock_dated_the_event_day_is_good():
    o = order(apples(), [("cake", 10)], stock=[("apple", 300, "g", day(10))])
    assert needs(o) == {"apple": 500}


@T.check("only good stock above it can be used for an event.")
def par_stays_in_the_store():
    o = order(apples(par=(0.2, "kg")), [("cake", 10)], stock=[("apple", 500, "g", day(20))])
    assert needs(o) == {"apple": 500}


@T.check("An order buys for the event only and does not fill up the reserve.")
def reserve_is_not_refilled():
    o = order(apples(par=(1, "kg")), [("cake", 10)], stock=[("apple", 300, "g", day(20))])
    assert needs(o) == {"apple": 800}


@T.check("one that needs nothing bought has no line.")
def covered_by_stock_means_no_line():
    o = order(apples(), [("cake", 10)], stock=[("apple", 2, "kg", day(20))])
    assert (o["lines"], o["suppliers"], o["total"]) == ([], {}, 0)


@T.check("Ingredients marked `tap` come out of the tap: they cost nothing and are never ordered.")
def tap_water_is_not_ordered():
    b = book({"cake": dish(("water", 1, "l"), ("flour", 100, "g"))},
             {"water": {"base": "ml", "tap": True}, "flour": ing(GRAM)})
    assert needs(order(b, [("cake", 10)])) == {"flour": 100}


@T.check("the one that covers the need for the least money.")
def cheapest_for_the_amount_needed():
    # per gram B's sack is far cheaper, but 800 g cost less from A
    b = book({"cake": dish(("flour", 800, "g"))}, {"flour": ing(("A", 1, "kg", 300), ("B", 10, "kg", 1000))})
    line = order(b, [("cake", 10)])["lines"][0]
    assert (line["supplier"], line["packs"], line["cost"]) == ("A", 1, 300)


@T.check("At equal money the one that buys the smaller quantity is taken")
def equal_money_takes_the_smaller_quantity():
    b = book({"cake": dish(("flour", 800, "g"))}, {"flour": ing(("A", 2, "kg", 300), ("B", 1, "kg", 300))})
    assert order(b, [("cake", 10)])["lines"][0]["supplier"] == "B"


@T.check("then the supplier first by name.")
def full_tie_goes_by_name():
    b = book({"cake": dish(("flour", 800, "g"))}, {"flour": ing(("C", 1, "kg", 300), ("B", 1, "kg", 300))})
    assert order(b, [("cake", 10)])["lines"][0]["supplier"] == "B"


def two_leads():
    return book({"cake": dish(("flour", 800, "g"))}, {"flour": ing(("A", 1, "kg", 100), ("B", 1, "kg", 500))},
                A={"lead_days": 5, "minimum": 0, "delivery": 0}, B={"lead_days": 2, "minimum": 0, "delivery": 0})


@T.check("A supplier can be used only if the days from ordering to the event are at least its `lead_days`.")
def late_supplier_is_passed_over():
    assert order(two_leads(), [("cake", 10)], on=day(7))["lines"][0]["supplier"] == "B"


@T.check("the days from ordering to the event are at least its `lead_days`.")
def lead_time_may_be_exactly_met():
    assert order(two_leads(), [("cake", 10)], on=day(5))["lines"][0]["supplier"] == "A"


@T.check("has to be bought and has no such offer refuses the request with code `no_supplier`.")
def nobody_in_time_is_refused():
    refused("no_supplier", "flour", order, two_leads(), [("cake", 10)], on=day(9))
    assert order(two_leads(), [("cake", 10)], on=day(9), stock=[("flour", 1, "kg", day(20))])["lines"] == []


def shop(minimum):
    return book({"cake": dish(("flour", 800, "g"), ("sugar", 800, "g"))},
                {"flour": ing(("A", 1, "kg", 300)), "sugar": ing(("A", 1, "kg", 200))},
                A={"lead_days": 1, "minimum": minimum, "delivery": 70})


@T.check("A supplier whose goods come to less than its `minimum` adds its `delivery` charge once.")
def small_order_pays_delivery_once():
    assert order(shop(600), [("cake", 10)])["suppliers"] == {"A": {"goods": 500, "delivery": 70}}


@T.check("goods come to less than its `minimum`")
def reaching_the_minimum_avoids_delivery():
    assert order(shop(500), [("cake", 10)])["suppliers"] == {"A": {"goods": 500, "delivery": 0}}


@T.check("all goods and delivery charges, in cents")
def total_adds_goods_and_delivery():
    b = book({"cake": dish(("flour", 800, "g"), ("sugar", 800, "g"))},
             {"flour": ing(("A", 1, "kg", 300)), "sugar": ing(("B", 1, "kg", 200))},
             A={"lead_days": 1, "minimum": 1000, "delivery": 70},
             B={"lead_days": 1, "minimum": 1000, "delivery": 40})
    assert order(b, [("cake", 10)])["total"] == 610


@T.check("Purchase reports list their lines by supplier name and then by ingredient name.")
def lines_are_sorted():
    b = book({"cake": dish(("yeast", 1, "g"), ("apple", 1, "g"), ("milk", 1, "g"))},
             {"yeast": ing(("A", 1, "g", 1)), "apple": ing(("B", 1, "g", 1)), "milk": ing(("A", 1, "g", 1))})
    got = [(l["supplier"], l["ingredient"]) for l in order(b, [("cake", 10)])["lines"]]
    assert got == [("A", "milk"), ("A", "yeast"), ("B", "apple")]


def nutty(**oat):
    cat = {"almond": ing(GRAM, allergens=["nut"], substitute=("oat", 0.5)),
           "oat": ing(("S", 1, "g", 2), **oat), "praline": ing(GRAM, allergens=["nut"])}
    return book({"cake": dish(("almond", 200, "g")), "tart": dish(("crumb", 1, "l")), "bar": dish(("praline", 5, "g")),
                 "crumb": base(("almond", 200, "g"))}, cat)


@T.check("replaced by its substitute: the amount is the replaced amount times the ratio")
def allergen_is_substituted():
    assert needs(order(nutty(), [("cake", 10)], avoid=["nut"])) == {"oat": 100}
    assert needs(order(nutty(), [("cake", 10)], avoid=["egg"])) == {"almond": 200}


@T.check("every ingredient carrying it, at any depth")
def substitution_reaches_sub_recipes():
    assert needs(order(nutty(), [("tart", 10)], avoid=["nut"])) == {"oat": 100}


@T.check("and the substitute's own catalogue entry then applies to it.")
def substitute_uses_its_own_trim():
    assert needs(order(nutty(**{"yield": 0.8}), [("cake", 10)], avoid=["nut"])) == {"oat": 125}


@T.check("if there is no substitute, or the substitute also carries an avoided allergen")
def allergen_without_substitute_is_refused():
    refused("allergen", "praline", order, nutty(), [("cake", 10), ("bar", 1)], avoid=["nut"])


@T.check("the request is refused with code `allergen` for the original ingredient.")
def substitute_with_the_allergen_is_refused():
    refused("allergen", "almond", order, nutty(allergens=["gluten"]), [("cake", 10)], avoid=["nut", "gluten"])


@T.check("a recipe that is not in the book is refused with code `unknown_recipe`.")
def unknown_dish_is_refused():
    refused("unknown_recipe", "soup", order, flour(), [("cake", 10), ("soup", 10)])


@T.check("Portions are a whole number of at least 1, otherwise the request is refused with code `bad_portions`")
def bad_portions_are_refused():
    for bad in (0, -5, 2.5):
        refused("bad_portions", "cake", order, flour(), [("cake", bad)])


@T.check("Calculations never change the book or anything else passed to them.")
def nothing_passed_in_is_changed():
    import copy
    b = saucy()
    menu, stock = [("pie", 10), ("pie", 10)], [("cream", 50, "g", day(20))]
    before = copy.deepcopy((b.recipes, b.catalogue, b.suppliers, menu, stock))
    order(b, menu, stock=stock)
    assert (b.recipes, b.catalogue, b.suppliers, menu, stock) == before


T.kind, T.ref2, T.silent = "extension", ref2, []
