"""Records from many pages: does `read_records` fill in as many facts right as plain Claude Code or Codex, for less, and as fast?

    python3 -m evalrig.plugin.live_pages write DIR [N]       writes N course pages (gpt-6.2-sol) from facts drawn first, and DIR/key.json
    python3 -m evalrig.plugin.live_pages grade DIR WORK [N]  the facts in WORK/courses.json that differ from the key

`prompt(n)` is what both arms are asked."""
import datetime
import json
import random
import re
import subprocess
import sys
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ASK = """pages/ holds %d saved web pages, each about one course. Collect the facts into courses.json: a list with one object per page, with these fields:
- page: the file name, such as "001.txt"
- topic: the craft or subject taught, in a few words
- city: null if the course takes place online only
- start, end: first and last day, "YYYY-MM-DD"; the same day for a one-day course
- price_eur: what a normal participant pays in all, obligatory extras included
- seats: how many participants it takes in all
- language: the language it is taught in, in English
- online: true if it takes place online only
- meals_included: true if food such as lunch is included in the price
- refund_until: the last day on which somebody who withdraws still gets the money back, "YYYY-MM-DD"; null if there is never a refund
The pages are worded very differently and some mention other courses, last year's prices and the like. I will rely on this table, so it must be right."""
UNGRADED = {"level"}  # the pages do not settle it (seen before any comparison)
TOPICS = ("bookbinding|dry stone walling|sourdough baking|letterpress printing|bicycle wheel building|natural dyeing|bee keeping|spoon carving|analogue synthesisers|"
          "stained glass|sea kayaking|mushroom identification|watch repair|blacksmithing|basket weaving|film photography|cheese making|timber framing|bird song|"
          "lino cutting").split("|")
CITIES = "Ghent|Porto|Leeds|Turku|Graz|Bologna|Cork|Lyon|Aarhus|Gdansk|Tartu|Utrecht|Freiburg|Girona|Malmo".split("|")
LANGUAGES = "English|German|French|Dutch|Spanish|Italian".split("|")
STYLES = [
    "a page of the organiser's website with menu text, a story about the teacher and a frequently-asked-questions part",
    "a forwarded e-mail newsletter with several items, only one of which is about this course",
    "a forum post by the organiser followed by five replies with questions, two of which the organiser answers and thereby gives details",
    "a long blog article in a chatty voice that gives the practical facts in passing, scattered over many paragraphs",
    "a formal notice of an adult education centre with numbered paragraphs and conditions",
    "an event portal entry with short blocks, a cancellation policy and comments of earlier participants",
    "a transcript of a local radio interview with the teacher, with the host reading out details at the end",
    "a web page saved with cookie text, navigation, a list of other courses with their own dates and prices, and the course itself in the middle"]
WRITE = """Write %s. It is about a course. These facts must all follow from the text, exactly and without contradiction, for a careful reader:
%s

How to give them:
- %s

The price in the facts is what a normal participant pays in all. price in euros. city null means it takes place online only. Never print the facts as a list or with these \
field names. Add other details (weather, tools, history, travel, other people's courses with other dates, clearly marked as other courses) so that the text has about %d \
words. Reply with the text only."""


def prompt(n):
    return ASK % n


def facts(n):
    """[(facts, how to say them, style, words)], always the same for a number."""
    r, out = random.Random(712), []
    for _ in range(n):
        start = datetime.date(2027, 1, 10) + datetime.timedelta(days=r.randrange(330))
        days = r.choice([1, 2, 2, 3, 5, 5, 6, 12])
        refund = r.choice([None, 7, 14, 21, 30, "date"])
        until = None if refund is None else start - datetime.timedelta(days=refund if isinstance(refund, int) else r.randrange(10, 50))
        price = r.choice([85, 140, 195, 240, 310, 365, 420, 480, 560, 690])
        online = r.random() < .25
        topic = r.choice(TOPICS)
        f = {"topic": topic, "city": None if online else r.choice(CITIES), "start": start.isoformat(),
             "end": (start + datetime.timedelta(days=days - 1)).isoformat(), "price_eur": price, "seats": r.randrange(6, 25), "language": r.choice(LANGUAGES),
             "level": r.choice(["beginner", "intermediate", "advanced"]), "online": online, "meals_included": r.random() < .4,
             "refund_until": until and until.isoformat()}
        how = ["The start date is written as a full date; the end is only given by the number of days or as a weekday." if days > 1 else "It is a single day.",
               "The refund deadline is given as a number of days or weeks before the start, not as a date." if isinstance(refund, int) else
               "There is no refund after booking at all, and the text says so in its own words." if refund is None else
               "The last day for a refund is written out as a date.",
               r.choice(["The price is given as it is.",
                         "The price is given net with 20 euros of material cost named separately, both of which everybody pays: so name the price %d plus 20." % (price - 20),
                         "Last year's price (%d euros) is mentioned too, clearly as last year's." % (price - 35),
                         "A reduced price for students (%d euros) is mentioned beside the normal one." % (price - 40)]),
               r.choice(["The number of places is written as a word.", "The number of places is given as groups, for example so many groups of so many.",
                         "The number of places is given as a numeral."]),
               "The level is not named with the words beginner, intermediate or advanced; it follows from what participants must know already.",
               "Whether food is included follows from the text (for example lunch is on us / bring your own lunch)."]
        out.append((f, how, r.choice(STYLES), r.choice([700, 900, 1200])))
    return out


def write(d, n):
    d = Path(d)
    (d / "pages").mkdir(parents=True, exist_ok=True)
    todo = facts(n)

    def one(i):
        at = d / "pages" / ("%03d.txt" % (i + 1))
        if at.exists():
            return
        f, how, style, words = todo[i]
        argv = ["codex", "exec", "--json", "--ephemeral", "--ignore-user-config", "--disable", "hooks", "--disable", "shell_tool", "--skip-git-repo-check",
                "-s", "read-only", "-m", "gpt-6.2-sol", "-c", 'model_reasoning_effort="low"', "-c", 'web_search="disabled"', "-"]
        said = subprocess.run(argv, input=WRITE % (style, json.dumps(f, indent=0), "\n- ".join(how), words), capture_output=True, text=True, cwd="/tmp").stdout
        text = "".join(e["item"]["text"] for e in map(json.loads, said.splitlines())
                       if e.get("type") == "item.completed" and e["item"].get("type") == "agent_message")
        if len(text) > 1500:
            at.write_text(text)
    with ThreadPoolExecutor(20) as pool:
        list(pool.map(one, range(n)))
    (d / "key.json").write_text(json.dumps({"%03d" % (i + 1): t[0] for i, t in enumerate(todo)}, indent=1))
    return len(list((d / "pages").iterdir()))


def plain(v):
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFD", v.lower())) if isinstance(v, str) else v


def grade(d, work, n):
    """[page, field, right value, given value] of what differs. A `topic` that is listed is read by a person: its wording is free."""
    key = {k: v for k, v in json.loads((Path(d) / "key.json").read_text()).items() if int(k) <= n}
    try:
        got = {re.search(r"\d{3}", str(r["page"]))[0]: r for r in json.loads((Path(work) / "courses.json").read_text())}
    except (OSError, ValueError, KeyError, TypeError) as e:
        return [["all", "courses.json", "", repr(e)]]
    return [[k, x, v, got.get(k, {}).get(x, "missing")] for k, f in key.items() for x, v in f.items()
            if x not in UNGRADED and plain(v) != plain(got.get(k, {}).get(x, "missing"))]


if __name__ == "__main__":
    what, where, *rest = sys.argv[1:] if len(sys.argv) > 2 else ("", "")
    if what not in ("write", "grade") or what == "grade" and not rest:
        sys.exit(__doc__)
    if what == "write":
        print(write(where, int(rest[0]) if rest else 240), "pages")
    else:
        for b in grade(where, rest[0], int(rest[1]) if len(rest) > 1 else 240):
            print(*b, sep=" | ")
