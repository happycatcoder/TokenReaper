<!-- hero -->
<p align="center">
  <picture>
    <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="assets/hero-narrow-dark.svg">
    <source media="(max-width: 600px)" srcset="assets/hero-narrow-light.svg">
    <source media="(prefers-color-scheme: dark)" srcset="assets/hero-dark.svg">
    <img src="assets/hero-light.svg" alt="TokenReaper: get more work out of your Codex plan. Up to 376× cheaper than gpt-6.3-astra on small code fixes. Against gpt-6.2-sol: 5.0× cheaper on the median of our 10 measured jobs, up to 110×" width="100%">
  </picture>
</p>
<!-- /hero -->

<p align="center">
  <b>A free add-on for Codex. You type as always. Clear coding jobs go to a cheaper model, everything else stays with yours.</b>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-a8182d" alt="License: Apache-2.0"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-a8182d" alt="Python 3.11 or newer">
  <img src="https://img.shields.io/badge/dependencies-none-a8182d" alt="No dependencies">
</p>

<p align="center">
  <a href="#install">Install</a> · <a href="#the-numbers">Numbers</a> · <a href="#commands">Commands</a> · <a href="docs/HOW-IT-WORKS.md">How it works</a> · <a href="#questions-and-limits">Questions</a>
</p>

## What it does

Codex gives every request to your main model, a one-line fix too, and adds about 17,000 tokens of its own each time.
TokenReaper lets the smallest model read your message first and decide:

1. **A clear job** (a fix, a feature, tests, a refactoring) goes to a small model, with your files and little else around it.
2. **The small model does it and runs a check.** If it does not finish, a larger one takes over, and in the end your main model.
3. **Everything else** (a question, a plan, git, "as we said before") goes to your main model, as before.

It looks like this:

```
› the date test fails, fix it

  TokenReaper did this with gpt-6-luna. Your main model was not used.

  Fixed the inclusive day count.

  changed files (1): dates.py
  check `python3 test_dates.py`: exit 0
```

Start a message with `you:` and it always goes to your main model.

## Install

You need macOS or Linux, [Codex](https://github.com/openai/codex) signed in, Python 3.11 or newer, and git.

```bash
git clone https://github.com/happycatcoder/TokenReaper.git
cd TokenReaper
./install.sh --command-only
~/.local/bin/reaper auto
```

Then open Codex in your project and type as always. Two things to know:

- **Codex asks once about the new hooks.** Choose **Trust all and continue**, or say yes later in `/hooks`. Until then nothing happens.
- **Your project must be a git project.** Commit your own work first, and look at the diff after.

If the installer prints a line that starts with `export PATH=`, add it to `~/.zshrc` (macOS) or `~/.bashrc` (Linux). Then plain `reaper` works in
every new terminal. Rather not use git? Unpack the `.zip` of the [latest release](../../releases/latest) and start at the third line.

On Windows only `reaper do` and its helpers are written, and not yet tried on a real machine: [how to help test it](docs/TOKENREAPER.md#windows).

## The numbers

<!-- result -->
**5.0× cheaper on the median of our 10 measured jobs, up to 110×**, with the same or better results in 8 of the 10. That is against `gpt-6.2-sol`.

**Against `gpt-6.3-astra`, the model Codex now starts with on a paid plan: 6.2× to 376× cheaper.**
<!-- /result -->

<!-- cost -->
<p align="center">
  <picture>
    <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="assets/cost-narrow-dark.svg">
    <source media="(max-width: 600px)" srcset="assets/cost-narrow-light.svg">
    <source media="(prefers-color-scheme: dark)" srcset="assets/cost-dark.svg">
    <img src="assets/cost-light.svg" alt="Cost of one task with plain Codex and with TokenReaper; every number is also in RESULTS.md" width="100%">
  </picture>
</p>
<!-- /cost -->

**How to read it.** Grey is Codex alone with `gpt-6.2-sol` at low effort, red is the same job with TokenReaper. Beside each bar: the cost of one task at
list price, and how much came out right.

- **Against a cheaper model chosen by hand the gap is narrower:** a little over 2 times, against `gpt-6.1-terra` at medium effort. [The table](docs/RESULTS.md#against-other-models)
- **The 110× and the 376× are the easiest kind of task:** one file that holds its own tests. Expect less on your own code.

### Against Codex's newest model

`gpt-6.3-astra` costs four times as much as `gpt-6.2-sol`. The same jobs against it:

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

In the 1,000 reviews TokenReaper also named 5 that did not belong, over three runs; plain Codex named none.

<!-- least -->
**Not for everything.** Terminal-Bench 4.1: 1.6× cheaper, but 5/7 solved against 6/7 solved. Call notes searched by meaning: 1.6× cheaper, but 9 of 180 missed against 2 of 60 missed.
<!-- /least -->

**[All results: every task, every model, the times and the method →](docs/RESULTS.md)**

### A day of work

<!-- plan -->
An example day: 20 small fixes, 5 hard tasks and 3 spec tasks, with small fixes as easy as those of HumanEvalFix, whose files hold their own tests.

**$1.01 with plain Codex → $0.09 with TokenReaper. The same money covers about 11 such days instead of one.**
<!-- /plan -->

These are list prices. How a Codex plan counts its included use is not public, so your plan may stretch more or less. Talking to your main model
costs what it did before. `reaper saved` shows your own numbers.

## Commands

You need only the first one.

| Command | What it does |
|---|---|
| `reaper auto` | turn it on, then type as always |
| `reaper auto ask` | the same, but it asks before it takes a job: you answer `go` or `no` |
| `reaper saved` | what your jobs cost, and what your main model would have cost |
| `reaper do "fix the date test"` | give it one job by hand, in a terminal |
| `reaper bill codex` | where the cost of your Codex chats goes |
| `reaper auto off` | stop taking jobs |
| `reaper off` | turn everything off and put your settings back |

`reaper help` lists these, `reaper help all` every setting. The [full guide](docs/TOKENREAPER.md) is installed with it.

## With Claude Code

<!-- link -->
<p align="center">
  <picture>
    <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="assets/link-narrow-dark.svg">
    <source media="(max-width: 600px)" srcset="assets/link-narrow-light.svg">
    <source media="(prefers-color-scheme: dark)" srcset="assets/link-dark.svg">
    <img src="assets/link-light.svg" alt="In Claude Code you type as always. TokenReaper gives the small jobs to a small Codex model on your Codex login, and what was done comes back into the chat" width="100%">
  </picture>
</p>
<!-- /link -->

Do you use Claude Code as well? `reaper auto` turns it on there too:

- **You type in Claude Code, and Codex's small models do the clear jobs,** on your Codex login. Claude is told what was done.
- **Claude can also hand over a clear, checkable change by itself.**
- **Long texts go to two small readers,** in both CLIs. A third settles what they do not agree on, and a larger model gets what is still open.

## Questions and limits

<details>
<summary><b>Does it hurt quality?</b></summary>

Not in the jobs of the chart: there it was as right as plain Codex or better. It can still happen elsewhere. "Finished" means the check passed and
the model says so, and a cheap model can be wrong. Three things guard against it:

- The smallest model gets only projects of one or two files without a document. Where documents state rules it was wrong over a third of the
  time and did not notice.
- It cannot change what a test expects, nor skip a test. We caught it changing one, so a program now refuses such an edit.
- Mostly new code is gone over again until nothing changes, and the check runs again each time.

Look at the diff before you keep it.

</details>

<details>
<summary><b>What leaves my machine?</b></summary>

- `reaper auto`, `reaper do` and the reading tools run Codex on your own login, so your code goes where Codex already sends it.
  In Claude Code too: with `reaper auto` on, your messages go to OpenAI, and for the jobs it takes also your code: a small project
  whole, of a larger one the parts the model asks for. What a check prints is sent too, without what looks like a key.
- **Another provider in Codex:** when Codex's `config.toml` names a `model_provider` other than `openai`, or another address for OpenAI, nothing is
  sent. `reaper auto` and `reaper do` say so, and your messages go on as typed.
- **Secrets:** not sent are files named like password, secret, token, key or credential files, all in a folder `secrets`, and any file that holds something shaped like a
  real key (GitHub, GitLab, npm, Hugging Face, Stripe, AWS, Google, Slack, OpenAI and Anthropic keys, JWTs, private key blocks). This works by
  name and pattern: a plain password in an ordinary file is not recognised and is sent. When a job moves up to Codex's own agent, that
  agent reads files by itself, as Codex always does.
- All other hooks and the background service talk to 127.0.0.1 only and hold no keys. They keep a log of your sessions in `~/.harness`.
- A free API model receives text only if you stored a key for it.
- Before "done", the plugin may run again a check your agent already ran. That is your project's own command.

</details>

<details>
<summary><b>How do I update, or go back?</b></summary>

In the folder you cloned: `git pull`, `./install.sh --command-only`, then `reaper auto` again. For an older version download its release and do the
same there. `reaper version` shows what you have, and [CHANGELOG.md](CHANGELOG.md) what changed. TokenReaper never updates itself and never looks for a new version.

</details>

<details>
<summary><b>How do I uninstall all of it?</b></summary>

1. `reaper keys delete <provider>` for each key you stored.
2. `reaper off`. This restores the CLI settings.
3. Delete `~/.local/bin/reaper`, `~/.local/share/tokenreaper` and `~/.harness`.

Edits that `reaper do` made in your projects stay. Review and undo those with git.

</details>

<details>
<summary><b>How long can a job take?</b></summary>

A check may take 120 seconds and a job in auto mode 15 minutes. Then your main model gets it. A small project goes out whole, in one request; in
a large one the model asks for the parts it needs.

</details>

<details>
<summary><b>When does it not help?</b></summary>

- Folders that are not a git project, and projects whose rule files (`AGENTS.md`, `CLAUDE.md`) are very long or ignored by git: `reaper auto`
  leaves them to your main model.
- Long tasks that a strong model must explore by itself, like Terminal-Bench: see [all results](docs/RESULTS.md).
- Matching by judgement over many notes.
- Data so uniform that one script handles it: your strong model writes the script, and small readers add nothing.

</details>

<details>
<summary><b>Can I use free API models?</b></summary>

Yes, from Claude Code with `reaper team on`: questions and reviews go to Gemini, NVIDIA, Groq or OpenRouter. Store your key with
`reaper keys set gemini` (hidden prompt). Only the task and the files Claude names are sent. Some free tiers train on what you send;
`reaper keys set` tells you for each.

</details>

## For developers

Plain Python, no dependencies. `python3 -m harness.reaper help` runs it from the clone, `python3 tests/run_all.py` runs the tests (they need `pytest`).

| Folder | What is in it |
|---|---|
| [`harness/`](harness/README.md) | the `reaper` command, the hooks and the background service |
| [`conductor/`](conductor/README.md) | handing jobs to cheaper models: `reaper auto` and `reaper do` |
| [`hosts/`](hosts/README.md) | the plugin files for each CLI |
| [`evalrig/`](evalrig/README.md) | the tasks and hidden checks behind the numbers, to run yourself |
| [`tests/`](tests/README.md) | the tests |
| [`docs/`](docs/README.md) | the guide, how it works, all results, and [our experiments](docs/EXPERIMENTS.md), failures included |

Start with [CONTRIBUTING.md](CONTRIBUTING.md). Found a security problem? [SECURITY.md](SECURITY.md) says where to report it. What changed: [CHANGELOG.md](CHANGELOG.md).

TokenReaper is an independent project, not affiliated with or endorsed by OpenAI, Anthropic, Google or opencode; their names belong to them.

[Apache-2.0](LICENSE)
