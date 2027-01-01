# All results

[← Back to TokenReaper](../README.md)

<!-- bugs -->
**All 164 bugs of HumanEvalFix: $4.33 with plain Codex, 4 cents with TokenReaper.** Nothing missed on either side. Each file holds the tests the model runs, so this is the easiest kind of task and the largest gain.
<!-- /bugs -->
Of 492 repairs in three rounds, 449 were right with the first request, and 491 never needed a larger model than the smallest.

## Cost of every coding task

Ordered by saving. Plain Codex: average of 2 rounds (the table further down counts a third). TokenReaper: average of 6. Every one of these runs passed its hidden checks.

<!-- tasks -->
<p align="center">
  <picture>
    <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="../assets/tasks-narrow-dark.svg">
    <source media="(max-width: 600px)" srcset="../assets/tasks-narrow-light.svg">
    <source media="(prefers-color-scheme: dark)" srcset="../assets/tasks-dark.svg">
    <img src="../assets/tasks-light.svg" alt="Cost of each of the 22 coding tasks with plain Codex and with TokenReaper" width="100%">
  </picture>
</p>
<!-- /tasks -->

## Time

<!-- clock -->
<p align="center">
  <picture>
    <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="../assets/clock-narrow-dark.svg">
    <source media="(max-width: 600px)" srcset="../assets/clock-narrow-light.svg">
    <source media="(prefers-color-scheme: dark)" srcset="../assets/clock-dark.svg">
    <img src="../assets/clock-light.svg" alt="Seconds for each job with plain Codex and with TokenReaper" width="100%">
  </picture>
</p>
<!-- /clock -->

## Every job in numbers

Each cell reads: plain Codex → with TokenReaper. Plain is Codex with gpt-6.2-sol, which OpenAI advises to start with, at low effort.
Costs are list prices and count every model used, small ones included.

**Run it yourself:** the maintenance, spec and larger-project tasks with their hidden checks, and the script that writes and grades the web pages, are
in [evalrig/](../evalrig/README.md); it also says where HumanEvalFix comes from. Not published: the review and call-note texts, our
Terminal-Bench scripts, which are tied to our machine, and the raw records of the runs, which hold local paths.

<!-- table -->
| Work | Cost per task | Cheaper | Quality | Time |
|---|---|---|---|---|
| Small code fixes<br><sub>HumanEvalFix, all 164</sub> | 2.6¢ → **0.02¢** | **110×** | 164/164 tasks → 492/492 tasks | 23 s → 14 s |
| Hard maintenance tasks<br><sub>10 tasks, 3 and 6 runs</sub> | 6.6¢ → **1.1¢** | **6.1×** | 30/30 solved → 60/60 solved | 71 s → 33 s |
| Spec and repair tasks<br><sub>12 tasks, 3 and 6 runs</sub> | 4.9¢ → **1.0¢** | **5.0×** | 36/36 solved → 72/72 solved | 61 s → 33 s |
| Larger projects<br><sub>12 tasks, 2 and 3 runs</sub> | 7.7¢ → **3.9¢** | **2.0×** | 24/24 solved → 36/36 solved | 62 s → 57 s |
| Terminal-Bench 4.1<br><sub>7 of 66 tasks, 1 run</sub> | 54¢ → **35¢** | **1.6×** | 6/7 solved → 5/7 solved | 540 s → 429 s |
| Web pages into a table<br><sub>60 pages</sub> | 14¢ → **2.7¢** | **5.2×** | 0 of 1,800 wrong → 0 of 1,800 wrong | 84 s → 65 s |
| Web pages into a table<br><sub>240 pages</sub> | 36¢ → **7.2¢** | **5.1×** | 0 of 4,800 wrong → 0 of 4,800 wrong | 232 s → 90 s |
| Reviews searched by meaning<br><sub>400 reviews, 3 and 5 runs</sub> | 12¢ → **1.7¢** | **6.7×** | 1 of 33 missed → 0 of 55 missed | 59 s → 60 s |
| Reviews searched by meaning<br><sub>1,000 reviews, 3 runs</sub> | 19¢ → **3.8¢** | **5.0×** | 5 of 120 missed → 1 of 120 missed | 107 s → 88 s |
| Call notes searched by meaning<br><sub>2,500 notes</sub> | 26¢ → **17¢** | **1.6×** | 2 of 60 missed → 9 of 180 missed | 124 s → 100 s |
<!-- /table -->

## Against other models

Would it do to choose a cheaper model by hand? Partly. The smallest one alone fails most of these tasks. The middle one alone got all of them
right, at more than twice the cost of `reaper do`. Each cell: tasks right, cost per task. The first and the last line ran several rounds, the others one.

<!-- models -->
| | Spec and repair, 12 tasks | Hard maintenance, 10 tasks |
|---|---|---|
| plain, gpt-6.2-sol low (OpenAI's advice to start with) | 36/36, 4.9¢ | 30/30, 6.6¢ |
| plain, gpt-6.2-sol medium | 12/12, 7.1¢ | 10/10, 9.2¢ |
| plain, gpt-6.1-terra medium | 12/12, 2.2¢ | 10/10, 2.7¢ |
| plain, gpt-6-luna medium | 4/12, 0.3¢ | 1/10, 0.3¢ |
| **`reaper do`** | 72/72, 1.0¢ | 60/60, 1.1¢ |
<!-- /models -->

**One comparison is missing:** plain Codex with `gpt-6.1-terra` at low effort, the model and effort `reaper do` uses for most of these tasks. We ran
it at medium only. At low it may cost less than the line above says, so part of the gap may come from the effort setting.

## Against Codex's newest model

On a paid plan Codex now starts with `gpt-6.3-astra` at medium effort, which costs four times as much as `gpt-6.2-sol`:

<!-- newest -->
| Work | Plain Codex | TokenReaper | Cheaper |
|---|---|---|---|
| Small code fixes<br><sub>HumanEvalFix</sub> | 164/164 tasks, 9.1¢ | 492/492 tasks, **0.02¢** | **376×** |
| Hard maintenance tasks<br><sub>10 tasks</sub> | 30/30 solved, 29¢ | 60/60 solved, **1.1¢** | **27×** |
| Spec and repair tasks<br><sub>12 tasks</sub> | 36/36 solved, 21¢ | 72/72 solved, **1.0¢** | **21×** |
| Larger projects<br><sub>12 tasks</sub> | 24/24 solved, 24¢ | 36/36 solved, **3.9¢** | **6.2×** |
| Web pages into a table<br><sub>60 pages</sub> | 0 of 600 wrong, 49¢ | 0 of 1,800 wrong, **2.4¢** | **21×** |
| Web pages into a table<br><sub>240 pages</sub> | 0 of 2,400 wrong, $1.13 | 0 of 4,800 wrong, **7.0¢** | **16×** |
| Reviews searched by meaning<br><sub>400 reviews</sub> | 0 of 11 missed, 48¢ | 0 of 33 missed, **1.6¢** | **30×** |
| Reviews searched by meaning<br><sub>1,000 reviews</sub> | 2 of 40 missed, 69¢ | 1 of 120 missed, **3.8¢** | **18×** |
<!-- /newest -->

In the 1,000 reviews TokenReaper also named 5 that do not belong, over its three runs; plain Codex named none. Plain ran each reading job once.

Here TokenReaper takes the whole job, as `reaper auto` and `reaper do` do; the newest model is not asked. When you let that model lead and only
the reading goes to small readers, the saving is smaller: 60 web pages 2.1× (49¢ → 23¢), 240 pages 3.5× ($1.13 → 33¢), 1,000 reviews 3.4×
(69¢ → 20¢), all as right as without. Of 400 reviews and of the call notes it read by itself, and nothing was saved.

## Where it does not pay

<!-- least -->
**Not for everything.** Terminal-Bench 4.1: 1.6× cheaper, but 5/7 solved against 6/7 solved. Call notes searched by meaning: 1.6× cheaper, but 9 of 180 missed against 2 of 60 missed.
<!-- /least -->

- **Terminal-Bench** needs a strong model that explores for a long time. We tried the smallest model there with its highest effort: 2 of 7
  solved, at up to 28 cents a task.
- **Call notes.** The things to find are only hinted at, and reading 2,500 notes once costs 5 cents on the smallest model. Small readers
  brought 41 to 50 false hits, so the strong model reads them by itself.

## How it was measured, and the limits

December 2026, one Mac. The plain agent against the same agent with TokenReaper, every model priced at list.

- **Limits.** Few runs per row. Mostly our own task sets. Costs swing from run to run, some tasks fivefold. Your work will differ.
  List price is not the same thing as plan use.
- **Code rows.** `reaper do` against Codex with gpt-6.2-sol at low effort. HumanEvalFix: all 164 one-file repairs of the
  public set, three rounds, the easiest kind of task and the largest gain; the file holds its own test cases. Maintenance, spec and
  repair tasks: our own sets of 10 and 12, graded by hidden checks. We built `reaper do` while looking at their results, and earlier
  versions of the same week missed up to 2 of 36. Two hidden checks asked for something their task did not say; we corrected them and
  graded all saved runs again, plain Codex's too.
- **Larger projects.** Twelve tasks in projects of 175,000 to 1.4 million characters, made from parts of Python's standard library: repairs, new
  features and changes that reach through several files, with hidden checks and the library's own tests. Models know this library, on both sides.
  Two of its tests asked for something the task did not say or even ruled out; every arm failed them alike, so we took them out and graded all
  runs again.
- **Costs** are those of the runs as they were, with the part that came from the provider's cache at its lower price, on both sides. If the
  first request of every task is priced as uncached, both sides cost more and the gap grows (about 7× on the spec and maintenance tasks).
- **Terminal-Bench 4.1.** Seven of its 66 tasks, chosen earlier for running on this machine, one round a side. The official set asks
  for more tasks and rounds, so this is no leaderboard result. The task that differs failed on both sides when run again.
  Measured before larger projects started with `gpt-6.1-terra`, and not repeated since.
- **Reading rows.** `reaper do` with `reaper team` on, against plain Codex. The table against the newest model shows later runs of ours than the
  first table, so the costs differ a little. The texts hold facts or items fixed beforehand, so misses can be counted. Free wording was
  judged by reading it, not by a program.
- **The chart on the first page** shows the jobs that got no worse. The others are named under it.
- **What did not work,** and the claims we took back: [docs/EXPERIMENTS.md](EXPERIMENTS.md).
