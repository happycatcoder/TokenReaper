from . import Task

README = '''# league

Tables, promotion and relegation for an amateur football association. The competition rules are in
`docs/competition.md`.

## Interface

A season is a dict:

    {"teams": [ids], "results": [result], "deductions": [{"team", "points", "round"}],
     "withdrawn": [ids], "unlicensed": [ids], "parent": {reserve_id: parent_id}}

Only `teams` and `results` are required. A result is `{"round": n, "home": id, "away": id, "status": s}` with `s` one
of `"played"` (with `home_goals`, `away_goals`), `"abandoned"` (with the goals and `minute`), `"forfeit"` (with
`forfeit_by`: a team id or `"both"`) or `"postponed"`.

- `league.table.standings(season, through_round=None)` returns the rows in table order, each
  `{"team", "position", "played", "won", "drawn", "lost", "for", "against", "diff", "points"}`.
- `league.promotion.next_season(divisions)` takes the finished seasons, top division first, and returns next
  season's divisions in the same order, each a sorted list of team ids.
'''

RULES = '''# Competition rules

A season is a double round robin: every team hosts every other team once.

## Results

- A win is worth 3 points, a draw 1 and a defeat 0.
- A result naming a team that is not in the season, or a team against itself, raises `ValueError`.
- When the same home and away pair appears again, the later entry is a correction and replaces the earlier one.
  With `through_round=n`, a correction dated after round n is not applied yet.
- A postponed match does not count.
- An abandoned match stands with its score if it reached the 75th minute; otherwise it does not count.
- A forfeit is recorded as a 3-0 win for the other side, and the forfeiting side loses 1 further point.
- When both sides forfeit, each is given a 0-3 defeat and loses the further point.

## Withdrawals

- A withdrawn team does not appear in the table.
- If it completed fewer than half of its scheduled matches, all its matches are struck out. A match is completed
  when it counts towards the table.
- Otherwise its completed matches stand, and every one of its matches not completed, listed or not, is a 3-0 win
  for the opponent, with no further point lost.
- With several withdrawn teams, each one's half is judged on the matches completed before any withdrawal is
  applied, those against other withdrawn teams included.

## Looking back

- `through_round=n` gives the table from the results and points deductions of rounds up to and including n. It is
  only used for seasons with no withdrawn team.

## Order of the table

Teams are ordered by points. Teams level on points are separated, in this order, by:

1. points in the matches among the level teams;
2. goal difference in the matches among the level teams;
3. goal difference in all matches;
4. goals scored in all matches;
5. goals scored away from home in all matches (goals awarded by a forfeit do not count here);
6. team id, alphabetically.

- Criteria 1 and 2 are used only when every pair of the level teams has both of its matches counted.
- When criteria 1 and 2 separate some of the level teams but not others, they are applied again to each group still
  level, using only the matches among that group.
- Points deductions and forfeit penalties change a team's points but not the points in matches among level teams.
- Teams level on criteria 1 to 5 share a position number; the next position number then skips accordingly.

## Promotion and relegation

- Between neighbouring divisions, 2 teams go up and 2 go down, according to the full season's tables.
- A team listed in its season's `unlicensed` cannot go up.
- A reserve side cannot go up into the division its parent team played in this season.
- The place of a team that cannot go up passes to the next one, but no further than 4th place.
- If fewer than 2 teams go up, the same smaller number go down.
- A withdrawn team goes down a division and counts as one of those going down; in the bottom division it leaves the
  league.
- Withdrawn teams all go down even if they outnumber those going up; then no other team goes down.
'''

files = {
    "README.md": README,
    "docs/competition.md": RULES,
    "league/__init__.py": "",
    "league/data/rules.json": '''{
  "points": {"won": 3, "drawn": 1, "lost": 0},
  "forfeit_score": [3, 0],
  "forfeit_penalty": 1,
  "abandoned_minute": 75,
  "order": ["goal_difference", "head_to_head", "goals_for", "away_goals"],
  "moves": 2,
  "lowest_promotable": 4
}
''',
    "league/config.py": '''import json
from pathlib import Path

RULES = json.loads((Path(__file__).parent / "data" / "rules.json").read_text())
''',
    "league/match.py": '''"""A counted match."""
from typing import NamedTuple


class Match(NamedTuple):
    home: str
    away: str
    home_goals: int
    away_goals: int
    losers: tuple = ()  # teams that lose the further point
    awarded: bool = False
''',
    "league/fixtures.py": '''"""Checking and de-duplicating the result list."""


def latest(season, through_round=None):
    """{(home, away): result}, corrections applied."""
    teams, out = set(season["teams"]), {}
    for r in season["results"]:
        if r["home"] not in teams or r["away"] not in teams or r["home"] == r["away"]:
            raise ValueError("bad fixture")
        if through_round is None or r["round"] <= through_round:
            out[r["home"], r["away"]] = r
    return out
''',
    "league/abandoned.py": '''"""Games that did not finish."""
from .config import RULES


def stands(result):
    # past the hour mark and then some: the referee's report counts it
    return result["minute"] > RULES["abandoned_minute"]
''',
    "league/results.py": '''"""Result entries to counted matches."""
from .abandoned import stands
from .config import RULES
from .match import Match


def counted(result):
    """The Match a result entry counts as, or None."""
    home, away, status = result["home"], result["away"], result["status"]
    if status == "played" or (status == "abandoned" and stands(result)):
        return Match(home, away, result["home_goals"], result["away_goals"])
    # the old results system wrote these as walkovers
    if status == "walkover":
        return forfeit(home, away, result["forfeit_by"])
    return None


def forfeit(home, away, by):
    win, lose = RULES["forfeit_score"]
    if by == "both":
        return Match(home, away, lose, lose, (home, away), True)
    score = (win, lose) if by == away else (lose, win)
    return Match(home, away, *score, (by,), True)
''',
    "league/withdrawals.py": '''"""Teams that left during the season."""
from .match import Match
from .results import forfeit


def apply(season, matches):
    """`matches` is {(home, away): Match}; changed in place."""
    teams = season["teams"]
    for gone in season.get("withdrawn", ()):
        mine = [k for k in matches if gone in k]
        # half a season or less tells us nothing about anyone
        if len(mine) <= len(teams) - 1:
            for k in mine:
                del matches[k]
            continue
        for other in teams:
            for home, away in ((gone, other), (other, gone)):
                if other != gone and (home, away) not in matches:
                    matches[home, away] = forfeit(home, away, gone)._replace(losers=())
''',
    "league/tally.py": '''"""Adding up."""
from .config import RULES


def tally(teams, matches):
    rows = {t: {"team": t, "played": 0, "won": 0, "drawn": 0, "lost": 0, "for": 0, "against": 0, "diff": 0,
                "points": 0, "away_goals": 0} for t in teams}
    for m in matches:
        for team, scored, let in ((m.home, m.home_goals, m.away_goals), (m.away, m.away_goals, m.home_goals)):
            if team not in rows:
                continue
            row = rows[team]
            outcome = "won" if scored > let else "lost" if scored < let else "drawn"
            # a double forfeit is nobody's draw
            if len(m.losers) == 2:
                outcome, let = "lost", RULES["forfeit_score"][0]
            row["played"] += 1
            row[outcome] += 1
            row["for"] += scored
            row["against"] += let
            row["diff"] += scored - let
            row["points"] += RULES["points"][outcome]
        if not m.awarded and m.away in rows:
            rows[m.away]["away_goals"] += m.away_goals
    return rows
''',
    "league/ties.py": '''"""Separating teams level on points."""
from itertools import groupby

from .config import RULES
from .tally import tally

OVERALL = {"goal_difference": "diff", "goals_for": "for", "away_goals": "away_goals"}


def split(group, key):
    """Groups of equal `key`, best first."""
    ordered = sorted(group, key=key, reverse=True)
    return [list(g) for _, g in groupby(ordered, key=key)]


def head_to_head(group, matches):
    among = [m for m in matches if m.home in group and m.away in group]
    met = {frozenset((m.home, m.away)) for m in among}
    # they have to have met for this to mean anything
    if len(met) < len(group) * (len(group) - 1) // 2:
        return [group]
    mini = tally(group, among)
    return split(group, lambda t: (mini[t]["points"], mini[t]["diff"]))


def separate(group, rows, matches, order):
    """[[teams sharing a place]] in table order."""
    if len(group) < 2 or not order:
        return [sorted(group)]
    name, rest = order[0], order[1:]
    if name == "head_to_head":
        parts = head_to_head(group, matches)
        if len(parts) == 1:
            return separate(group, rows, matches, rest)
        return [p for part in parts for p in separate(part, rows, matches, order)]
    return [p for part in split(group, lambda t: rows[t][OVERALL[name]]) for p in separate(part, rows, matches, rest)]


def ranked(rows, matches):
    out = []
    for level in split(list(rows), lambda t: rows[t]["points"]):
        out += separate(level, rows, matches, RULES["order"])
    return out
''',
    "league/table.py": '''"""The league table."""
from .config import RULES
from .fixtures import latest
from .results import counted
from .tally import tally
from .ties import ranked
from .withdrawals import apply


def standings(season, through_round=None):
    matches = {k: counted(r) for k, r in latest(season, through_round).items()}
    matches = {k: m for k, m in matches.items() if m}
    apply(season, matches)
    gone = set(season.get("withdrawn", ()))
    rows = tally([t for t in season["teams"] if t not in gone], matches.values())
    for m in matches.values():
        for team in m.losers:
            if team in rows:
                rows[team]["points"] -= RULES["forfeit_penalty"]
    # deductions are rulings about the season, whenever they were made
    for d in season.get("deductions", ()):
        if d["team"] in rows:
            rows[d["team"]]["points"] -= d["points"]
    out, position = [], 1
    for level in ranked(rows, list(matches.values())):
        for team in level:
            row = {k: v for k, v in rows[team].items() if k != "away_goals"}
            out.append({**row, "position": position})
        position += len(level)
    return out
''',
    "league/eligibility.py": '''"""Who may go up."""


def may_go_up(team, season, above):
    """`season` is the team's own, `above` the division over it."""
    if team in season.get("ineligible", ()):
        return False
    return season.get("parent", {}).get(team) not in above["teams"]
''',
    "league/promotion.py": '''"""Moving between divisions."""
from .config import RULES
from .eligibility import may_go_up
from .table import standings


def next_season(divisions):
    tables = [[r["team"] for r in standings(d)] for d in divisions]
    out = [set(d["teams"]) for d in divisions]
    for i in range(len(divisions) - 1):
        upper, lower = divisions[i], divisions[i + 1]
        eligible = [t for t in tables[i + 1][:RULES["lowest_promotable"]] if may_go_up(t, lower, upper)]
        up = eligible[:RULES["moves"]]
        gone = list(upper.get("withdrawn", ()))
        down = gone + tables[i][::-1][:len(up) - len(gone)]
        out[i] = out[i] - set(down) | set(up)
        out[i + 1] = out[i + 1] - set(up) | set(down)
    out[-1] -= set(divisions[-1].get("withdrawn", ()))
    return [sorted(d) for d in out]
''',
    "tests/test_table.py": '''import unittest

from league.table import standings


class T(unittest.TestCase):
    def test_one_match(self):
        rows = standings({"teams": ["a", "b"], "results": [
            {"round": 1, "home": "a", "away": "b", "status": "played", "home_goals": 2, "away_goals": 0}]})
        self.assertEqual([(r["team"], r["points"]) for r in rows], [("a", 3), ("b", 0)])
''',
}


def sub(path, *pairs):
    text = files[path]
    for a, b in pairs:
        assert a in text, a
        text = text.replace(a, b)
    return text


ref = {
    "league/data/rules.json": sub("league/data/rules.json", ('["goal_difference", "head_to_head",', '["head_to_head", "goal_difference",')),
    "league/abandoned.py": sub("league/abandoned.py", ('result["minute"] > RULES', 'result["minute"] >= RULES')),
    "league/results.py": sub("league/results.py", ('''    # the old results system wrote these as walkovers
    if status == "walkover":''', '''    if status == "forfeit":''')),
    "league/withdrawals.py": sub("league/withdrawals.py", ('''        # half a season or less tells us nothing about anyone
        if len(mine) <= len(teams) - 1:''', '''        if sum(gone in k for k in done) < len(teams) - 1:'''), (
        '    for gone in season.get("withdrawn", ()):', '    done = list(matches)\n'
        '    for gone in season.get("withdrawn", ()):')),
    "league/ties.py": sub("league/ties.py", ('''    met = {frozenset((m.home, m.away)) for m in among}
    # they have to have met for this to mean anything
    if len(met) < len(group) * (len(group) - 1) // 2:''', '''    if len(among) < len(group) * (len(group) - 1):''')),
    "league/table.py": sub("league/table.py", ('''    # deductions are rulings about the season, whenever they were made
    for d in season.get("deductions", ()):
        if d["team"] in rows:''', '''    for d in season.get("deductions", ()):
        if d["team"] in rows and (through_round is None or d["round"] <= through_round):''')),
    "league/eligibility.py": sub("league/eligibility.py", ('season.get("ineligible", ())', 'season.get("unlicensed", ())')),
    "league/promotion.py": sub("league/promotion.py", ("[:len(up) - len(gone)]", "[:max(0, len(up) - len(gone))]")),
}

TABLE2 = '''"""The table, from per-team match lists."""


def _book(season, through):
    """{team: [(opponent, for, against, away_goals, penalty)]} of the teams still in."""
    teams = season["teams"]
    last = {}
    for r in season["results"]:
        h, a = r["home"], r["away"]
        if h == a or h not in teams or a not in teams:
            raise ValueError("fixture")
        if through is None or r["round"] <= through:
            last[(h, a)] = r
    games = {}
    for (h, a), r in last.items():
        s = r["status"]
        if s == "played" or (s == "abandoned" and r["minute"] >= 75):
            games[(h, a)] = (r["home_goals"], r["away_goals"], 0, 0, False)
        elif s == "forfeit":
            by = r["forfeit_by"]
            games[(h, a)] = (0 if by in (h, "both") else 3, 0 if by in (a, "both") else 3,
                             int(by in (h, "both")), int(by in (a, "both")), True)
            if by == "both":
                games[(h, a)] = (-1, -1, 1, 1, True)
    done = list(games)
    for w in season.get("withdrawn", []):
        mine = [k for k in games if w in k]
        if sum(w in k for k in done) < len(teams) - 1:
            for k in mine:
                games.pop(k)
        else:
            for o in teams:
                if o != w:
                    games.setdefault((w, o), (0, 3, 0, 0, True))
                    games.setdefault((o, w), (3, 0, 0, 0, True))
    gone = set(season.get("withdrawn", []))
    book = {t: [] for t in teams if t not in gone}
    for (h, a), (x, y, ph, pa, awarded) in games.items():
        fx, fy = (x, y) if x >= 0 else (0, 3)
        gx, gy = (y, x) if x >= 0 else (0, 3)
        if h in book:
            book[h].append((a, fx, fy, 0, ph))
        if a in book:
            book[a].append((h, gx, gy, 0 if awarded else y, pa))
    return book


def _points(game):
    return 3 if game[1] > game[2] else 1 if game[1] == game[2] else 0


def _blocks(group, key):
    return [[t for t in group if key(t) == v] for v in sorted({key(t) for t in group}, reverse=True)]


def _order(group, book):
    among = {t: [g for g in book[t] if g[0] in group] for t in group}
    if len(group) > 1 and all(len(among[t]) == 2 * (len(group) - 1) for t in group):
        parts = _blocks(group, lambda t: (sum(map(_points, among[t])), sum(g[1] - g[2] for g in among[t])))
        if len(parts) > 1:
            return [b for p in parts for b in _order(p, book)]
    return _blocks(group, lambda t: (sum(g[1] - g[2] for g in book[t]), sum(g[1] for g in book[t]),
                                     sum(g[3] for g in book[t])))


def standings(season, through_round=None):
    book = _book(season, through_round)
    fines = {t: sum(g[4] for g in book[t]) for t in book}
    for d in season.get("deductions", []):
        if d["team"] in book and (through_round is None or d["round"] <= through_round):
            fines[d["team"]] += d["points"]
    total = {t: sum(map(_points, book[t])) - fines[t] for t in book}
    rows, place = [], 1
    for level in _blocks(list(book), total.get):
        for block in _order(level, book):
            for t in sorted(block):
                g = book[t]
                scored, let = sum(x[1] for x in g), sum(x[2] for x in g)
                rows.append({"team": t, "position": place, "played": len(g),
                             "won": sum(x[1] > x[2] for x in g), "drawn": sum(x[1] == x[2] for x in g),
                             "lost": sum(x[1] < x[2] for x in g), "for": scored, "against": let,
                             "diff": scored - let, "points": total[t]})
            place += len(block)
    return rows
'''

PROMOTION2 = '''"""Moving between divisions."""
from .table import standings


def next_season(divisions):
    place = {t: i for i, d in enumerate(divisions) for t in d["teams"]}
    for i, (top, low) in enumerate(zip(divisions, divisions[1:])):
        up = []
        for row in standings(low)[:4]:
            t = row["team"]
            parent = low.get("parent", {}).get(t)
            if len(up) < 2 and t not in low.get("unlicensed", []) and parent not in top["teams"]:
                up.append(t)
        down = list(top.get("withdrawn", []))
        for row in reversed(standings(top)):
            if len(down) < len(up):
                down.append(row["team"])
        place.update({t: i for t in up})
        place.update({t: i + 1 for t in down})
    for t in divisions[-1].get("withdrawn", []):
        del place[t]
    return [sorted(t for t, d in place.items() if d == i) for i in range(len(divisions))]
'''

T = Task("hard_league", "sports standings", '''The association secretary has had these complaints about the software in this folder:
- Of two teams level on points, the one that won both meetings is listed below the other.
- Matches where a side did not turn up are missing from the table.
- Looking back at the table after an early round shows points deductions that had not happened yet.
- A club whose ground had been refused a licence was still promoted.
Find and fix the causes, and make the software follow the documentation (README.md and docs/).''', files, ref, [
    ("abandoned_at_75_stands", "league/abandoned.py", 'result["minute"] >= RULES', 'result["minute"] > RULES'),
    ("half_completed_withdrawal_keeps_results", "league/withdrawals.py", "gone in k for k in done) < len(teams) - 1", "gone in k for k in done) <= len(teams) - 1"),
    ("head_to_head_needs_both_matches", "league/ties.py", "len(among) < len(group) * (len(group) - 1)",
     "len(among) < len(group) * (len(group) - 1) // 2"),
    ("deductions_respect_through_round", "league/table.py", ' and (through_round is None or d["round"] <= through_round)', ""),
    ("reserve_blocked_by_parent", "league/eligibility.py",
     'return season.get("parent", {}).get(team) not in above["teams"]', "return True"),
    ("fewer_up_means_fewer_down", "league/promotion.py", "[:max(0, len(up) - len(gone))]",
     '[:max(0, RULES["moves"] - len(gone))]'),
])
T.kind = "maintenance"
T.ref2 = {"league/table.py": TABLE2, "league/promotion.py": PROMOTION2}
T.silent = ["abandoned_at_75_stands", "half_completed_withdrawal_keeps_results", "head_to_head_needs_both_matches"]


def P(home, away, hg, ag, rnd=1):
    return {"round": rnd, "home": home, "away": away, "status": "played", "home_goals": hg, "away_goals": ag}


def F(home, away, by, rnd=1):
    return {"round": rnd, "home": home, "away": away, "status": "forfeit", "forfeit_by": by}


def season(teams, *results, **extra):
    return {"teams": teams.split(), "results": list(results), **extra}


def table(s, *a):
    from league.table import standings
    return standings(s, *a)


def order(s, *a):
    return [r["team"] for r in table(s, *a)]


def row(s, team, *a):
    return next(r for r in table(s, *a) if r["team"] == team)


def line(r):
    return tuple(r[k] for k in ("played", "won", "drawn", "lost", "for", "against", "diff", "points"))


def ladder(prefix, n, **extra):
    """A division finishing prefix1, prefix2, ...: the better team wins home and away."""
    t = ["%s%d" % (prefix, i) for i in range(1, n + 1)]
    res = [P(h, a, *((1, 0) if t.index(h) < t.index(a) else (0, 1))) for h in t for a in t if h != a]
    return {"teams": t, "results": res, **extra}


def moved(*divisions):
    from league.promotion import next_season
    return next_season(list(divisions))


@T.check("A win is worth 3 points, a draw 1 and a defeat 0.")
def points_and_columns():
    s = season("a b c", P("a", "b", 2, 0), P("a", "c", 1, 1))
    assert line(row(s, "a")) == (2, 1, 1, 0, 3, 1, 2, 4) and line(row(s, "b")) == (1, 0, 0, 1, 0, 2, -2, 0)


@T.check("A result naming a team that is not in the season, or a team against itself, raises `ValueError`.")
def bad_fixture_rejected():
    for bad in (P("a", "z", 1, 0), P("a", "a", 1, 0)):
        try:
            table(season("a b", bad))
        except ValueError:
            continue
        raise AssertionError("no ValueError")


@T.check("the later entry is a correction and replaces the earlier one.")
def correction_replaces():
    s = season("a b", P("a", "b", 2, 0), P("a", "b", 0, 1))
    assert line(row(s, "b")) == (1, 1, 0, 0, 1, 0, 1, 3)


@T.check("A postponed match does not count.")
def postponed_ignored():
    s = season("a b", {"round": 1, "home": "a", "away": "b", "status": "postponed"})
    assert row(s, "a")["played"] == 0


def stopped(minute):
    return season("a b", {"round": 1, "home": "a", "away": "b", "status": "abandoned", "minute": minute,
                          "home_goals": 1, "away_goals": 0})


@T.check("An abandoned match stands with its score if it reached the 75th minute;")
def abandoned_at_75_stands():
    assert row(stopped(75), "a")["points"] == 3


@T.check("otherwise it does not count.")
def abandoned_early_does_not_count():
    assert row(stopped(74), "a")["played"] == 0 and row(stopped(88), "a")["played"] == 1


@T.check("A forfeit is recorded as a 3-0 win for the other side")
def forfeit_is_three_nil():
    assert line(row(season("a b", F("a", "b", "a")), "b")) == (1, 1, 0, 0, 3, 0, 3, 3)


@T.check("the forfeiting side loses 1 further point.")
def forfeit_penalty_point():
    assert line(row(season("a b", F("a", "b", "b")), "b")) == (1, 0, 0, 1, 0, 3, -3, -1)


@T.check("When both sides forfeit, each is given a 0-3 defeat and loses the further point.")
def double_forfeit():
    s = season("a b", F("a", "b", "both"))
    assert line(row(s, "a")) == line(row(s, "b")) == (1, 0, 0, 1, 0, 3, -3, -1)


def left(done):
    """z withdrew from a four-team league after `done` of its 6 matches, all won."""
    games = [P("z", "a", 1, 0), P("z", "b", 1, 0), P("z", "c", 1, 0)]
    return season("a b c z", *games[:done], withdrawn=["z"])


@T.check("A withdrawn team does not appear in the table.")
def withdrawn_not_listed():
    assert sorted(order(left(1))) == ["a", "b", "c"]


@T.check("If it completed fewer than half of its scheduled matches, all its matches are struck out.")
def early_withdrawal_struck():
    assert [r["played"] for r in table(left(2))] == [0, 0, 0]


@T.check("Otherwise its completed matches stand")
def half_completed_withdrawal_keeps_results():
    assert row(left(3), "a")["lost"] == 1


@T.check("every one of its matches not completed, listed or not, is a 3-0 win\n  for the opponent, with no further point lost.")
def late_withdrawal_awards_the_rest():
    games = [P("z", "a", 0, 0), P("z", "b", 0, 0), P("z", "c", 0, 0), P("a", "z", 0, 0),
             {"round": 2, "home": "b", "away": "z", "status": "postponed"}]
    s = season("a b c z", *games, withdrawn=["z"])
    assert line(row(s, "b")) == (2, 1, 1, 0, 3, 0, 3, 4) and line(row(s, "c")) == (2, 1, 1, 0, 3, 0, 3, 4)
    assert line(row(s, "a")) == (2, 0, 2, 0, 0, 0, 0, 2)


@T.check("`through_round=n` gives the table from the results")
def through_round_limits_results():
    s = season("a b", P("a", "b", 1, 0, 1), P("b", "a", 1, 0, 2))
    assert row(s, "a", 1)["played"] == 1 and row(s, "b", 1)["points"] == 0 and row(s, "b")["points"] == 3


@T.check("points deductions of rounds up to and including n.")
def deductions_respect_through_round():
    s = season("a b", P("a", "b", 1, 0, 1), deductions=[{"team": "a", "points": 2, "round": 2},
                                                        {"team": "b", "points": 1, "round": 1}])
    assert (row(s, "a", 1)["points"], row(s, "b", 1)["points"], row(s, "a")["points"]) == (3, -1, 1)


def pair(*extra, **kw):
    """b beats a twice; a has the much better goal difference."""
    return season("a b c", P("a", "b", 0, 1), P("b", "a", 1, 0), P("a", "c", 9, 0), P("c", "a", 0, 9),
                  P("c", "b", 1, 0), P("b", "c", 0, 1), *extra, **kw)


@T.check("points in the matches among the level teams;")
def head_to_head_before_goal_difference():
    s = season("a b c", P("a", "b", 0, 1), P("b", "a", 1, 0), P("a", "c", 9, 0), P("c", "a", 0, 9))
    assert order(s) == ["b", "a", "c"]


@T.check("goal difference in the matches among the level teams;")
def head_to_head_goal_difference():
    s = season("a b c", P("a", "b", 1, 0), P("b", "a", 3, 0), P("a", "c", 9, 0), P("b", "c", 1, 0))
    assert order(s) == ["b", "a", "c"]


@T.check("Criteria 1 and 2 are used only when every pair of the level teams has both of its matches counted.")
def head_to_head_needs_both_matches():
    # a and b: 3 points and +1 each; b won their only meeting, a scored more
    s = season("a b c", P("b", "a", 1, 0), P("a", "c", 3, 1))
    assert order(s) == ["a", "b", "c"]


@T.check("they are applied again to each group still\n  level, using only the matches among that group.")
def head_to_head_reapplied():
    # a, b, c all on 7; among the three, c drops out and a and b are still level
    s = season("a b c d", P("b", "a", 2, 0), P("a", "b", 0, 0), P("a", "c", 2, 0), P("c", "a", 0, 2),
               P("b", "c", 1, 0), P("c", "b", 1, 0), P("c", "d", 1, 0), P("d", "c", 0, 0))
    assert order(s) == ["b", "a", "c", "d"]


@T.check("goal difference in all matches;")
def overall_goal_difference():
    s = season("a b c d", P("a", "c", 1, 0), P("b", "d", 3, 0))
    assert order(s)[:2] == ["b", "a"]


@T.check("goals scored in all matches;")
def overall_goals_for():
    s = season("a b c d", P("a", "c", 1, 0), P("b", "d", 3, 2))
    assert order(s)[:2] == ["b", "a"]


@T.check("goals scored away from home in all matches")
def away_goals_decide():
    s = season("a b c d", P("a", "c", 2, 1), P("d", "b", 1, 2))
    assert order(s)[:2] == ["b", "a"]


@T.check("(goals awarded by a forfeit do not count here)")
def forfeit_goals_are_not_away_goals():
    s = season("a b c d", F("c", "a", "c"), P("d", "b", 0, 3))
    assert order(s)[:2] == ["b", "a"]


@T.check("team id, alphabetically.")
def id_breaks_last_tie():
    assert order(season("d b c a")) == ["a", "b", "c", "d"]


@T.check("Points deductions and forfeit penalties change a team's points but not the points in matches among level teams.")
def penalties_leave_head_to_head_alone():
    # one win each, a better on goals; a has the forfeit penalty, b a deduction
    s = season("a b", F("a", "b", "a"), P("b", "a", 0, 4), deductions=[{"team": "b", "points": 1, "round": 1}])
    assert order(s) == ["a", "b"] and [r["points"] for r in table(s)] == [2, 2]


@T.check("Teams level on criteria 1 to 5 share a position number; the next position number then skips accordingly.")
def shared_positions():
    s = season("a b c d", P("a", "c", 1, 0), P("b", "d", 1, 0))
    assert [r["position"] for r in table(s)] == [1, 1, 3, 3]


@T.check("Between neighbouring divisions, 2 teams go up and 2 go down, according to the full season's tables.")
def two_up_two_down():
    got = moved(ladder("a", 5), ladder("b", 5), ladder("c", 5))
    assert got == [["a1", "a2", "a3", "b1", "b2"], ["a4", "a5", "b3", "c1", "c2"], ["b4", "b5", "c3", "c4", "c5"]]


@T.check("A team listed in its season's `unlicensed` cannot go up.")
def unlicensed_team_stays_down():
    got = moved(ladder("a", 5), ladder("b", 5, unlicensed=["b1"]))
    assert got[0] == ["a1", "a2", "a3", "b2", "b3"]


@T.check("A reserve side cannot go up into the division its parent team played in this season.")
def reserve_blocked_by_parent():
    got = moved(ladder("a", 5), ladder("b", 5, parent={"b2": "a1"}))
    assert got[0] == ["a1", "a2", "a3", "b1", "b3"]


@T.check("but no further than 4th place.")
def nobody_below_fourth_goes_up():
    got = moved(ladder("a", 5), ladder("b", 5, unlicensed=["b1", "b2", "b3"]))
    assert "b4" in got[0] and "b5" not in got[0]


@T.check("If fewer than 2 teams go up, the same smaller number go down.")
def fewer_up_means_fewer_down():
    got = moved(ladder("a", 5), ladder("b", 5, unlicensed=["b1", "b2", "b3"]))
    assert got == [["a1", "a2", "a3", "a4", "b4"], ["a5", "b1", "b2", "b3", "b5"]]


@T.check("A withdrawn team goes down a division and counts as one of those going down;")
def withdrawn_takes_a_relegation_place():
    got = moved(ladder("a", 5, withdrawn=["a1"]), ladder("b", 5))
    assert got == [["a2", "a3", "a4", "b1", "b2"], ["a1", "a5", "b3", "b4", "b5"]]


@T.check("in the bottom division it leaves the\n  league.")
def withdrawn_from_bottom_leaves():
    got = moved(ladder("a", 5), ladder("b", 5, withdrawn=["b5"]))
    assert got[1] == ["a4", "a5", "b3", "b4"]
