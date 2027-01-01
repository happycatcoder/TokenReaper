# evalrig/: run our measurements yourself

The tasks behind three rows of [RESULTS.md](../docs/RESULTS.md), with their hidden checks and reference solutions, and the script for the web pages.
Nothing here is installed. You need TokenReaper installed, Codex signed in and Python 3.13.

| Row | Names of the tasks |
|---|---|
| Hard maintenance tasks | the files in `plugin/hard_tasks/`, such as `hard_payroll` |
| Spec and repair tasks | the files in `plugin/spec_tasks/`, such as `spec_billing` |
| Larger projects | `big_...` in `plugin/big_tasks/bugs.py` and `changes.py` |

## One task

Run this in the root of this repository, in bash or zsh. **It uses your Codex plan.**

```bash
T=hard_payroll; W=$(mktemp -d)
task() { python3 -c "import sys, pathlib
from evalrig.plugin import live_big, live_hard, live_onoff, live_spec
make, grade = live_onoff.TASKS['$T']; d = pathlib.Path('$W/work')
if sys.argv[1] == 'make': d.mkdir(); (d.parent / 'prompt').write_text(make(d))
else: r = grade(d, ''); print(len(r.failed), 'of', r.total, 'checks failed', r.failed)" "$1"; }
task make
(cd "$W/work" && git init -q && git add -A && git -c user.name=t -c user.email=t@t commit -qm start)
(cd "$W/work" && reaper do "$(cat "$W/prompt")")
task grade
```

`reaper do` prints its tokens and cost. For plain Codex, start again from the first line and put this in place of the `reaper do` line:

```bash
(cd "$W/work" && codex exec --json --ignore-user-config --skip-git-repo-check -s workspace-write -m gpt-6.2-sol -c 'model_reasoning_effort="low"' "$(cat "$W/prompt")")
```

Its last line has the tokens. List prices in dollars per million (new input, cached input, output): gpt-6.3-astra 8, 0.40, 40; gpt-6.2-sol 2, 0.10, 10;
gpt-6.1-terra 1, 0.05, 5; gpt-6-luna 0.10, 0.01, 0.50.

A row is the average over all its tasks. **One round at list price:** hard tasks about 66 cents plain and 11 cents with `reaper do`; spec and repair 59 and
12 cents; larger projects 92 and 47 cents. Single runs differ a lot, so run several.

## The other rows

- **HumanEvalFix** is not copied here. We used the 164 Python tasks as Harbor packs them, `humanevalfix@1.0`
  ([adapter](https://github.com/laude-institute/harbor/tree/main/adapters/humanevalfix)), made from
  [bigcode/humanevalpack](https://huggingface.co/datasets/bigcode/humanevalpack); see its license there. Each task is an instruction and one file; it is
  solved when the file runs without an error.
- **Web pages:** `python3 -m evalrig.plugin.live_pages write DIR 60` has gpt-6.2-sol write 60 pages from facts drawn first, on your plan. `prompt(n)` in that file
  is the task; `python3 -m evalrig.plugin.live_pages grade DIR WORK 60` lists wrong facts. Your pages will be worded differently from ours.
- **Reviews and call notes, Terminal-Bench, raw records:** not published, see RESULTS.

## Check the tasks without a model

`python3 tests/run_all.py live`. `plugin/live_onoff.py` also has an older comparison in Claude Code; it uses your Claude plan.

The larger projects are built from the standard library of your own Python. Ours was 3.13.2; another version gives somewhat different projects. `plugin/big_tasks/` quotes some lines of it: copyright Python Software
Foundation, under the [PSF License](https://docs.python.org/3/license.html).
