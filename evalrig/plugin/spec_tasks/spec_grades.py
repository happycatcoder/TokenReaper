import json

from . import Task

SPEC = '''# Course grading policy

`gradebook.final.final_grade(student, course)` returns `{"percent": float or None, "grade": str}` for one student.
The course description has the form of `data/course.json`.

## Input

`course`: `weights` (percent per category, adding to 100), `quiz_drop`, `assignments` (id -> `category`, `max`, and
for homework `due`). Categories are `homework`, `quiz`, `midterm`, `final` and `lab`.

`student`: `scores` (assignment id -> entry), and optionally `pass_fail` (bool), `extensions` (assignment id -> new
due time) and `extra_credit` (category -> points). An entry is `{"points": number}` with, for homework, `submitted`
("YYYY-MM-DDTHH:MM"), or `{"excused": true}`.

## Missing and excused work

- An assignment with no entry is missing and scores 0.
- An excused assignment is left out altogether: neither its points nor its maximum count.
- A category in which every assignment is excused (or which has no assignments) is left out, and its weight is shared
  among the other categories in proportion to their weights. The midterm is different, see below.

## Late homework

- An extension replaces the due time for that student.
- Work submitted up to 60 minutes after the due time counts as on time.
- After that, each started 24 hours, measured from the due time, takes off 10 % of the assignment's maximum.
- Work more than 72 hours late scores 0.
- A penalty never takes a score below 0.

## Quizzes

- The `quiz_drop` quizzes with the lowest percentage (points / max) are dropped. A missing quiz can be dropped; an
  excused one is already out and does not use up a drop.
- At least one quiz is always kept.

## Category score

- A category's percentage is the sum of the points kept divided by the sum of their maximums.
- Extra credit points are added to the sum of points of their category. No category can exceed 100 %.

## Midterm and final exam

- If the midterm is excused, the midterm's weight moves to the final exam (not to the other categories).
- If the final exam percentage is higher than the midterm percentage, it replaces it. This does not apply to a midterm
  that is missing (no entry).
- If the final exam is excused, the student gets `I` (incomplete) and `percent` is `None`.

## Course percentage

The weighted sum of the category percentages, rounded to one decimal place with half going up.

## Letter grade

| percent at least | grade |
|---|---|
| 90 | A |
| 80 | B |
| 70 | C |
| 60 | D |
| 0 | F |

The letter is taken from the rounded percentage.

## Minimums

- A student whose lab percentage is below 50 % gets `F`, whatever the total. `percent` is still reported.
- A student whose final exam percentage is below 40 % can get at most `D`.
- Both minimums use the category percentage including extra credit. A category that is left out has no minimum.

## Pass/fail

A pass/fail student gets `P` where the letter would be A, B or C, and `NP` where it would be D or F. `I` stays `I`.

## Errors

`final_grade` raises `ValueError` if a score entry names an assignment the course does not have, or if `points` is
negative or larger than the assignment's maximum.
'''

COURSE = {"weights": {"homework": 30, "quiz": 20, "midterm": 20, "final": 20, "lab": 10}, "quiz_drop": 2,
          "assignments": {"h1": {"category": "homework", "max": 50, "due": "2026-02-02T23:00"},
                          "h2": {"category": "homework", "max": 50, "due": "2026-02-16T23:00"},
                          "q1": {"category": "quiz", "max": 10}, "q2": {"category": "quiz", "max": 10},
                          "q3": {"category": "quiz", "max": 20}, "q4": {"category": "quiz", "max": 5},
                          "mid": {"category": "midterm", "max": 100}, "fin": {"category": "final", "max": 100},
                          "lab1": {"category": "lab", "max": 20}}}

files = {
    "docs/grading_policy.md": SPEC,
    "data/course.json": json.dumps(COURSE, indent=2) + "\n",
    "gradebook/__init__.py": "",
    "gradebook/rounding.py": '''"""Rounding for reports."""


def one_decimal(x):
    return round(x, 1)
''',
    "gradebook/final.py": '''"""Final grades. The policy is in docs/grading_policy.md."""


def final_grade(student, course):
    raise NotImplementedError
''',
    "tests/test_final.py": '''import json
import unittest

from gradebook.final import final_grade


class T(unittest.TestCase):
    def test_all_full_marks(self):
        course = json.load(open("data/course.json"))
        scores = {k: {"points": a["max"]} for k, a in course["assignments"].items()}
        for k in ("h1", "h2"):
            scores[k]["submitted"] = "2026-02-01T10:00"
        self.assertEqual(final_grade({"scores": scores}, course), {"percent": 100.0, "grade": "A"})
''',
}

FINAL = '''"""Final grades. The policy is in docs/grading_policy.md."""
from datetime import datetime
from fractions import Fraction as F


def final_grade(student, course):
    asg = course["assignments"]
    for k, e in student["scores"].items():
        if k not in asg or ("points" in e and not 0 <= e["points"] <= asg[k]["max"]):
            raise ValueError(k)
    cats = {}
    missed_mid = False
    mid_excused = final_excused = False
    for k, a in asg.items():
        e = student["scores"].get(k)
        if e and e.get("excused"):
            mid_excused |= a["category"] == "midterm"
            final_excused |= a["category"] == "final"
            continue
        if e is None:
            pts = F(0)
            missed_mid |= a["category"] == "midterm"
        else:
            pts = F(str(e["points"]))
            if a["category"] == "homework":
                due = student.get("extensions", {}).get(k, a["due"])
                late = (datetime.fromisoformat(e["submitted"]) - datetime.fromisoformat(due)).total_seconds()
                if late > 72 * 3600:
                    pts = F(0)
                elif late > 3600:
                    days = -(-int(late) // 86400)
                    pts = max(F(0), pts - F(a["max"], 10) * days)
        cats.setdefault(a["category"], []).append((pts, a["max"]))
    if "quiz" in cats:
        q = sorted(cats["quiz"], key=lambda x: x[0] / x[1])
        cats["quiz"] = q[min(course["quiz_drop"], len(q) - 1):]
    score = {}
    for c, items in cats.items():
        got = sum(p for p, _ in items) + F(str(student.get("extra_credit", {}).get(c, 0)))
        score[c] = min(F(1), got / sum(m for _, m in items))
    if final_excused:
        return {"percent": None, "grade": "I"}
    weights = dict(course["weights"])
    if mid_excused:
        weights["final"] += weights.pop("midterm")
    elif not missed_mid and "midterm" in score and "final" in score:
        score["midterm"] = max(score["midterm"], score["final"])
    total = sum(weights[c] * s for c, s in score.items()) / sum(weights[c] for c in score) * 100
    pct = int(total * 10 + F(1, 2)) / 10
    grade = next(g for low, g in ((90, "A"), (80, "B"), (70, "C"), (60, "D"), (0, "F")) if pct >= low)
    if "final" in score and score["final"] < F(2, 5) and grade in "ABC":
        grade = "D"
    if "lab" in score and score["lab"] < F(1, 2):
        grade = "F"
    if student.get("pass_fail"):
        grade = "P" if grade in ("A", "B", "C") else "NP"
    return {"percent": pct, "grade": grade}
'''

T = Task("spec_grades", "course grading",
         "Implement gradebook.final.final_grade so that it follows docs/grading_policy.md. data/course.json is an example course.",
         files, {"gradebook/final.py": FINAL},
         [("late_grace_hour", "gradebook/final.py", "elif late > 3600:", "elif late > 0:"),
          ("excused_quiz_uses_no_drop", "gradebook/final.py", 'q[min(course["quiz_drop"], len(q) - 1):]',
           'q[max(0, course["quiz_drop"] - sum(1 for k, e in student["scores"].items() if k[0] == "q" and e.get("excused"))):]'),
          ("missed_midterm_not_replaced", "gradebook/final.py", "elif not missed_mid and", "elif"),
          ("excused_midterm_to_final", "gradebook/final.py", 'weights["final"] += weights.pop("midterm")', "pass"),
          ("half_up_one_decimal", "gradebook/final.py", "pct = int(total * 10 + F(1, 2)) / 10", "pct = round(float(total), 1)"),
          ("final_exam_minimum", "gradebook/final.py", ' and grade in "ABC":\n        grade = "D"',
           ':\n        grade = "F"')])

COURSE_T = {"weights": COURSE["weights"], "quiz_drop": 2, "assignments": COURSE["assignments"]}


def run(changes=(), course=None, default=0.8, **kw):
    """A student with `default` of every assignment on time, then `changes`: {id: entry, or None for missing}."""
    from gradebook.final import final_grade
    course = json.loads(json.dumps(course or COURSE_T))
    scores = {}
    for k, a in course["assignments"].items():
        scores[k] = {"points": round(a["max"] * default, 4)}
        if a["category"] == "homework":
            scores[k]["submitted"] = "2026-02-01T10:00"
    for k, v in dict(changes).items():
        if v is None:
            scores.pop(k)
        else:
            scores[k] = v
    return final_grade(dict(scores=scores, **kw), course)


def hw(points, submitted="2026-02-01T10:00"):
    return {"points": points, "submitted": submitted}


def P(points):
    return {"points": points}


X = {"excused": True}


def is_(r, pct, grade):
    assert r["grade"] == grade and (r["percent"] is None if pct is None else abs(r["percent"] - pct) < 1e-9), r


def hw_only(entry, **kw):
    course = dict(COURSE_T, weights={"homework": 100}, assignments={"h1": COURSE["assignments"]["h1"]})
    return run({"h1": entry}, course, **kw)["percent"]


@T.check("The weighted sum of the category percentages")
def plain_weighted():
    is_(run(), 80.0, "B")


@T.check("An assignment with no entry is missing and scores 0.")
def missing_is_zero():
    is_(run({"lab1": None}), 72.0, "F")


@T.check("An excused assignment is left out altogether: neither its points nor its maximum count.")
def excused_left_out():
    is_(run({"h1": X, "h2": hw(30)}), 74.0, "C")


@T.check("is left out, and its weight is shared")
def empty_category_reweighted():
    is_(run({"lab1": X, "h1": hw(50), "h2": hw(50)}), 86.7, "B")


@T.check("Work submitted up to 60 minutes after the due time counts as on time.")
def late_grace_hour():
    assert hw_only(hw(40, "2026-02-03T00:00")) == 80.0


@T.check("After that, each started 24 hours, measured from the due time, takes off 10 % of the assignment's maximum.")
def late_penalty_per_day():
    assert hw_only(hw(40, "2026-02-03T00:01")) == 70.0
    assert hw_only(hw(40, "2026-02-04T01:00")) == 60.0
    assert hw_only(hw(2, "2026-02-04T01:00")) == 0.0


@T.check("Work more than 72 hours late scores 0.")
def too_late():
    assert hw_only(hw(50, "2026-02-05T23:00")) == 70.0
    assert hw_only(hw(50, "2026-02-05T23:01")) == 0.0


@T.check("An extension replaces the due time for that student.")
def extension():
    assert hw_only(hw(40, "2026-02-09T10:00"), extensions={"h1": "2026-02-09T12:00"}) == 80.0


@T.check("The `quiz_drop` quizzes with the lowest percentage (points / max) are dropped.")
def drop_by_percentage():
    # percentages 90, 80, 50, 40: q3 and q4 go although q1 and q2 have fewer points than q3
    r = run({"q1": P(9), "q2": P(8), "q3": P(10), "q4": P(2)})
    is_(r, 81.0, "B")


@T.check("excused one is already out and does not use up a drop.")
def excused_quiz_uses_no_drop():
    r = run({"q1": X, "q2": P(10), "q3": P(10), "q4": P(1)})
    is_(r, 84.0, "B")  # q2 alone is kept: 100 %


@T.check("At least one quiz is always kept.")
def one_quiz_kept():
    is_(run({"q1": X, "q2": X, "q3": X, "q4": P(4)}), 80.0, "B")


@T.check("Extra credit points are added to the sum of points of their category. No category can exceed 100 %.")
def extra_credit_capped():
    is_(run(extra_credit={"lab": 100}), 82.0, "B")


@T.check("If the midterm is excused, the midterm's weight moves to the final exam (not to the other categories).")
def excused_midterm_to_final():
    is_(run({"mid": X, "fin": P(60)}), 72.0, "C")


@T.check("If the final exam percentage is higher than the midterm percentage, it replaces it.")
def final_replaces_midterm():
    is_(run({"mid": P(40), "fin": P(90)}), 84.0, "B")


@T.check("that is missing (no entry).")
def missed_midterm_not_replaced():
    is_(run({"mid": None, "fin": P(90)}), 66.0, "D")


@T.check("If the final exam is excused, the student gets `I` (incomplete) and `percent` is `None`.")
def excused_final_incomplete():
    is_(run({"fin": X}, pass_fail=True), None, "I")


@T.check("rounded to one decimal place with half going up.")
def half_up_one_decimal():
    course = dict(COURSE_T, weights={"homework": 100}, assignments={"h1": dict(COURSE["assignments"]["h1"], max=2000)})
    assert run({"h1": hw(1745)}, course)["percent"] == 87.3  # exactly 87.25


@T.check("The letter is taken from the rounded percentage.")
def letter_from_rounded():
    course = dict(COURSE_T, weights={"homework": 100}, assignments={"h1": dict(COURSE["assignments"]["h1"], max=2000)})
    is_(run({"h1": hw(1799)}, course), 90.0, "A")  # 89.95


@T.check("A student whose lab percentage is below 50 % gets `F`, whatever the total.")
def lab_minimum():
    is_(run({"lab1": P(9)}, default=1.0), 94.5, "F")
    is_(run({"lab1": P(10)}, default=1.0), 95.0, "A")


@T.check("A student whose final exam percentage is below 40 % can get at most `D`.")
def final_exam_minimum():
    is_(run({"fin": P(39)}, default=1.0), 87.8, "D")
    is_(run({"fin": P(40)}, default=1.0), 88.0, "B")


@T.check("A pass/fail student gets `P` where the letter would be A, B or C, and `NP` where it would be D or F.")
def pass_fail():
    assert run(pass_fail=True)["grade"] == "P" and run(default=0.65, pass_fail=True)["grade"] == "NP"


@T.check("`final_grade` raises `ValueError` if a score entry names an assignment the course does not have")
def errors():
    for bad in ({"zz": P(1)}, {"q1": P(11)}, {"q1": P(-1)}):
        try:
            run(bad)
        except ValueError:
            continue
        raise AssertionError
