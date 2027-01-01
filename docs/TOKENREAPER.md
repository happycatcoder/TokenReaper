# The TokenReaper guide

Every feature, how to turn it off, and its limits. New here? Start with the [README](../README.md).

TokenReaper is a local plugin for Codex, Claude Code, Gemini CLI and opencode. It cuts what an agent resends and rereads, and checks finished work. The plugin itself sends nothing off your
machine: it talks to 127.0.0.1 only, holds no keys and never calls a model. Models are called only by `reaper do` and `reaper codex`, which you start yourself
and which use your own Codex login, and by `reaper auto` and `reaper team`, which are off until you turn them on.

## Install

Needs macOS or Linux (Windows: see below) and Python 3.11 or newer. It was tried on macOS; on Linux with Python 3.11 its
tests and an install, use and uninstall cycle pass, except the opencode plugin's tests, which need Node and were not run there.

```bash
./install.sh
```

This copies the files the plugin needs (1.6 MB) to `~/.local/share/tokenreaper`, puts a `reaper` command into `~/.local/bin`
and turns the plugin on for each of the four CLIs it finds. The folder you installed from can go.

- **Codex runs the hooks only once you trust them**: at its next start choose **Trust all and continue**, or say yes later in `/hooks`. Until then nothing runs. It asks again when an update changes a hook. `reaper status`
  says so while one is missing.
- `./install.sh codex` installs into one CLI.
- To update, run the new `install.sh`. It keeps `lite`, `off` and the CLIs you left out; `reaper on <name>` adds one.
- See what it does: `reaper status`.
- See where the cost of your Claude Code chats goes: `reaper bill` (the last 7 days; `reaper bill 30` for more). It reads the token counts
  in Claude Code's own session files on this machine and splits them by cause, with what helps against each.
  `reaper bill codex` does the same for Codex (thinking, writing, new input, reading again, expired cache, effort levels); plain `reaper bill`
  shows both. Dollars only for models with a known list price (gpt-6.3-astra, 6.2-sol, 6.1-terra, 6-luna); others are weighed like it.
- See what every Claude Code chat loads before your first prompt, and what of it you never used: `reaper slim`. It changes nothing.
- Off, and every setting as before: `reaper off`.

### Windows

The Codex side is written for native Windows too: `reaper do`, `reaper codex`, `reaper saved`, `reaper bill`. The hooks (`reaper on`), `reaper team` and the rest
do not run there yet and say so. It has not been tried on a Windows machine; a prepared GitHub workflow, `windows.yml`, runs its tests on one. Needs Python 3.11, Git and Codex.

```powershell
powershell -ExecutionPolicy Bypass -File install.ps1
```

This puts `reaper.cmd` into `~\.local\bin` and prints the line that adds that folder to your PATH.

- Edits and checks run in Codex's Windows sandbox: the kind your `config.toml` names under `[windows]`, else `unelevated`, which needs no administrator and keeps the
  network out less strictly than `elevated`. Before the first request `reaper do` tries to write a file outside the project in that sandbox. If that works, or the sandbox does
  not start, nothing is run and the report says so.
- The check is a list of commands for `cmd.exe`, run one by one up to the first that fails, not a bash script: Git's bash does not start in that sandbox
  ([openai/codex#15016](https://github.com/openai/codex/issues/15016)). A `|` or a single `&` is refused, because it would hide a failure.
- `reaper.cmd` takes a task of one line; `cmd.exe` cuts it at a line end.

## What it does

| Feature | Codex | Claude Code | Gemini CLI | opencode | Off with |
|---|---|---|---|---|---|
| Do a whole step in one request: a rule once a chat is long (second prompt or fifth command) | yes, but not with gpt-6-luna | no | no | no | `reaper off codex` |
| Wait for a command in one request, not many | yes | not needed | not needed | not needed | `reaper off codex` |
| Cut long file views (past 6,000 characters), keep start, end and outline | older models only | yes | yes | yes | `reaper cut off` (then only past 12,000) |
| Shorten noisy command output | rarely (see below) | yes, of commands that succeed | yes | yes | `reaper shell off` |
| Comment note: when a file is first read and a comment in it defends what you called broken, a one-line reminder that the comment proves nothing | on | on | on | on | `reaper comments off` |
| Short replies (never code, files, warnings). **Off** unless `reaper terse full` | off | off | off | no | `reaper terse off` |
| Compact a long chat earlier, at 200,000 tokens (a Claude Code setting; one you set yourself stays) | no | yes | no | no | `reaper window off` |
| Hide old tool results | no | no | no | yes | `reaper mask off` |
| Refuse a command that reruns a check until it passes | yes | yes | yes | yes | `reaper lite` |
| Say when an error has been seen before, and offer a method that fits | yes | yes | yes | yes | `reaper lite` |
| Say what the session had done after a compaction | yes | yes | after a resume | yes | `reaper recap off` |
| Say what earlier sessions of the project did, when it fits the prompt | yes | yes | yes | yes | `reaper recall off` |
| Say when another live session changes the same folder | yes | yes | yes | yes | `reaper peers off` |
| Before "done", run again a check the agent itself ran in this session | yes | yes | yes | yes | `reaper off` |

`reaper lite` keeps the cutting and the checks, and drops the notes and the refusals.

The check run at "done" is made by the background service, not by the CLI, so the CLI does not ask you about it. It only repeats a
command the agent already ran, and none once a prompt says not to run something. On macOS it runs in a sandbox. On Linux it does so only
with Landlock ABI 6 (kernel 6.12 or newer) and unprivileged user namespaces; otherwise it runs as you, without a sandbox, and in Codex not at all
(Codex may have run the command in its own sandbox, and does not say so).

In Codex the newer models run their commands from inside a script, and there Codex lets no hook change an output. So this feature did
nothing in ten recorded Terminal-Bench runs.

Text that a command prints to be read (`cat`, `grep`, `sed`) stays whole up to 30,000 characters: agents asked for half of such cuts again.
A shortened output says where its full text is saved, so the agent can read the omitted lines without running the command
again. The file is named in Codex and opencode, and in Claude Code only in the `auto` and `bypassPermissions` modes (in the
others a read outside the project asks you first). Gemini CLI's file tools stay inside the project, so it is not named there. Codex cuts
an output past its own limit before tokenReaper sees it; such an output has no saved original, and the agent has to run a narrower command.

## Type as always, clear jobs go to cheaper models: `reaper auto`

```bash
reaper auto        # ask: offer it first; off: end it; status
```

- A prompt hook in Codex and Claude Code. gpt-6-luna at low effort sorts each message with one word: a change that stands alone, long texts to be read, or anything else. It sees the message, the
  file names (more than 80: up to 120 names of folders) and what auto mode did before, not your chat. Sorting takes about 3 seconds. Only a clear "change" is taken; of 40 messages that had to stay, all did.
- A change goes to the small models of `reaper do`. The report stands in your chat, and your main model is not asked. With your next message to it, it hears what was done.
- `you: ...` goes to your main model. So do commands, images, text that looks like a secret (`password=...` and `token: ...` too), and messages under 8 or over 20,000 characters.
- It works in git projects of any size whose rule files can all be shown: not where one is ignored by git, longer than about 20,000 characters or a link to elsewhere.
- A reading job counts as done only when the readers read something and there is an answer, any other job only when files were changed.
- It stays out of plan mode, read-only sandboxes, `codex exec`, `claude -p` and messages typed while the main model works, and rests while your Codex limit is reached.
- A job ends after 15 minutes at the latest, whoever is at work then.
- When the small models do not finish, the main model gets the message, with a note that their changes are in the files. When anything breaks, it goes on as typed.
- It edits without asking, also where the CLI would ask before each edit. The project's rules (AGENTS.md, CLAUDE.md) go along; your own for all projects do in Codex
  (`~/.codex/AGENTS.md`; left out without notice when over 8,000 characters or when it seems to hold a secret), not in Claude Code. Claude Code's deny rules are not looked at. One session at a time works in a project this way.
- It stands aside when Codex's `config.toml` names a `model_provider` other than `openai` or another address for OpenAI; `reaper do` and the small readers do too.
- It turns on the plugin and `reaper team` too. Not on native Windows.

## A task for the cheapest model that finishes it: `reaper do`

```bash
cd ~/your-project
reaper do "the date test fails; fix it"
```

- A project of up to 40,000 characters goes out whole, with the task, in one request without tools: to gpt-6-luna at medium effort when it is one or two files without a
  document, else to gpt-6.1-terra at low. Edits and a check come back as text. The program applies the edits and runs the check, both in Codex's sandbox without network.
  A failed check, a changed Python file that does not compile or an open part goes back into the same conversation, with only the changed parts of the files. Fifty or more
  new lines are gone over again until nothing changes. gpt-6-luna cannot change what a test or a doctest expects, skip a test or end it early, and starts afresh once when it is stuck.
- Named but not sent: binary files, files named like password, secret, token, key or credential files, all in a folder `secrets`, and any file that holds something shaped like a real key (GitHub, GitLab, npm,
  Hugging Face, Stripe, AWS, Google, Slack, OpenAI and Anthropic keys, JWTs, private key blocks). This works by name and pattern: a plain password in an ordinary file is not
  recognised and is sent. When the job moves up to Codex's own agent, that agent reads files by itself, as Codex always does.
- A larger project, a folder inside a repository, or one with a document that is not plain text goes to gpt-6.1-terra at low effort in parts: first the rules, the file
  names and where the task's words stand; then what the model asks for (files, lines, searches), up to 200,000 characters. It cannot change lines it was not shown, nor a
  file that changed since. After a passed check it goes over the work once. At most 12 answers.
- What is not finished then, or has rules that cannot be shown, goes to gpt-6.2-sol at low effort as an ordinary agent, with a short
  text of our own instead of Codex's (about 1,200 tokens before the task, not 17,000), without your Codex settings, plugins and MCP servers.
- `reaper saved` adds up what these tasks cost and what the same tokens cost on the model in your `~/.codex/config.toml` (none there: gpt-6.3-astra); `reaper saved 30` for the last 30 days.
- A check may run for 120 seconds. One that needs longer ends the job, with the edits in the files: no model is asked again, since each would start the same check. The whole job
  may take 30 minutes (`reaper auto`: 15).
- When a model does not finish, the next one gets the changes so far and what was said: luna, terra, sol.
- The sandbox lets commands write in the project and in the system's temporary folders only.
- "Finished" is a passed check and the model's own word, not proof. Look at the diff. Commit your own work before.
- A task that names 15 or more texts of 100,000 characters together, or 150,000 to 1,000,000 characters of text, gets the reading tools of `reaper team`, when that is on. Beyond that length
  gpt-6.2-sol at low effort reads by itself: the small readers missed 8 to 15 of 60 things that were only hinted at.
- In Claude Code, `! reaper do "..."` runs it without a Claude request; Claude sees the report with your next message.
- The report ends with the tokens of each model and of the readers. Exit code 0 only when a model finished.

`reaper codex ...` starts Codex itself with the short text and without features that coding has no use for. Your settings, plugins and MCP servers stay.
On a Codex version that does not know these options, both start it as it ships.

## Claude Code hands work to Codex: `reaper team`

Off until you turn it on. It adds four tools (`dispatch`, `read_long`, `read_records`, `status`) and a skill to tokenReaper's plugin in Claude Code, and
`read_long` and `read_records` to Codex, from the next session on.
What it saves: [What was measured](#what-was-measured).

| Command | What it does |
|---|---|
| `reaper team on` | turn it on; tokenReaper must be installed in Claude Code (`reaper on claude`) or Codex; Codex must be installed |
| `reaper team` | says which CLIs are installed and which keys are set (names only) |
| `reaper team off` | take it out again; `reaper off` and `reaper off claude` do this too |
| `reaper keys set gemini` | store a key: typed at a hidden prompt, or piped in; never as an argument |
| `reaper keys delete gemini`, `reaper keys list` | delete it; list the names |

- **Codex** runs in your project, on its own login and limits. Codex can only read unless Claude asks for write access; then it
  may change files in the project, inside Codex's own sandbox. Claude Code asks you before a hand-off. If you answer "always allow", it
  no longer asks, for write access either.
- **`read_long`** answers a question about long texts that no word search answers. The files are cut into sections;
  up to 60 `codex exec` processes (fewer on a small machine) with the small model gpt-6-luna, without tools, judge every section twice and look closely at what one of them marked. The
  lead gets the place and a quote of each match. Each quote is checked to stand in the file; sections nobody judged are named, and so are
  files a pattern found but that were not read. Marked sections a close look turned down are only counted; `~/.harness/conductor/<job>-no.txt` lists them. On test texts 4 of 690 of them fitted. Names of files and
  secrets follow the same rules as below; at most 4,000,000 characters a call. In Codex, when a prompt or a command names texts of
  300,000 to 1,000,000 characters, a note tells it about the tool, once. `"reader": "MODEL"` in `~/.harness/conductor.json` picks another model; what it used is in `~/.harness/conductor/reads.jsonl`.
- **`read_records`** fills in one record from each of many texts whose wording differs (saved web pages, reports, letters), so that no script could.
  The lead names the fields with a rule for each. Two readers with the same small model fill in every record without knowing of each other. A value stands
  when both give the same; a third reader settles the others and must quote the words that prove it; what is still open goes to the lead.
  A field of type `text` stands when both give one, in whatever words. The readers
  do no arithmetic: they write "2027-08-28 - 7 days" or "3*4 + 5" and the plugin works it out. Claude Code gets the records as a new file in the project, never
  over one that is there; Codex gets them in `~/.harness/conductor` and copies them itself. At most 40 fields and 300,000 characters a text. From 15 texts and
  100,000 characters on, a note tells the lead about it, once.
- Claude can choose Codex's effort (low, medium or high) and model for one job; otherwise your Codex settings count.
- Codex does not get the variables `GEMINI_API_KEY`, `NVIDIA_API_KEY`, `GROQ_API_KEY` and `OPENROUTER_API_KEY`. If your own Codex setup reads its
  key from one of them, a handed-over job cannot sign in.
- The list of changed files comes from git and leaves out ignored files and submodules.
- A job that was handed over does not hand work on. At most four run at once per Claude session, and they end with it.
- **An API model** has no tools. It gets the task and the text of the files Claude names, and nothing else. Files outside the project and files that
  usually hold keys (`.env`, `*.pem`, `secrets.yaml`, anything in `.git`, `.aws` or `.ssh`, and the like) are refused, and known key shapes are replaced by `[redacted]`.
- That text leaves your machine. On a free tier the provider may train on it: Gemini does; for NVIDIA and OpenRouter treat it as if they do; Groq
  says it keeps no prompts by default. Do not use it for private code if that matters to you.
- One request to the provider's own address over https, no redirects, no proxy, no retry. After a rate limit the provider is left alone for the
  time it names. Whether your use stays free is up to the provider and your account there.
- Another model: `{"models": {"gemini": "MODEL-NAME"}}` in `~/.harness/conductor.json`, beside what is there already.
- Keys are in the macOS keychain, or in the Linux one through `secret-tool`. Without either, put the key into the provider's environment variable
  (for example `GEMINI_API_KEY`) and run `reaper keys set gemini` once: a variable alone is never used.

## Beside other tools

tokenReaper does not replace other token savers or agent mods. `reaper status` lists the ones it finds in the CLIs' settings
(`beside`), and `reaper on` says where you have a choice. It reads names only, never a key or an environment value.

| Tool | What to do |
|---|---|
| rtk, claude-mem, Serena, code-review-graph, codebase-memory, claude-code-router | nothing |
| squeez, token-saver, slimctx, tokenjuice | `reaper shell off`, or remove them |
| Token Optimizer | keep its Bash compression off, or `reaper shell off` |
| Token Savior | keep its Bash rewrite off |
| caveman, ponytail | keep `reaper terse off` |
| DCP (opencode) | `reaper mask off` |
| context-mode, lean-ctx, Tokenade, token-optimizer-mcp | use one of the two |
| Headroom, Tamp | not together |
| another hook that replaces shell output | `reaper shell off`, or remove that hook |

Commands that rtk, squeez, token-saver, slimctx, tokenjuice, lean-ctx or Tokenade run through their own program are left
alone. A proxy set up only through an environment variable is not seen.

`reaper shell off` stops shortening shell output, file views shown by shell commands included; checks and notes go on.

## What is stored, and how to delete it

Everything is in `~/.harness` (or `$HARNESS_HOME`), readable by your user only.

| Where | What | Kept |
|---|---|---|
| `sessions/` | a log of each session: your prompts, the commands and their output, file edits; the full text of shortened outputs (50 a session, each up to 400,000 characters) | 14 days, 200 MB in all (oldest go first) |
| `memory/` | per project, a short record of what a session did | 90 days, 20 per project |
| `conductor.json`, `conductor-rest.json` | whether the team is on, which providers you set (no keys), which rest after a rate limit | until you delete them |
| `conductor/auto/` | what `reaper auto` did in each session: your last 10 requests it took and their reports, and an offer that waits for your answer | 7 days after the session's last job, and until `reaper off` |
| `conductor/` | long answers of handed-over jobs, in full | until you delete them |
| `backup/` | copies of the CLI settings files as they were before an install | until you delete them |

Before anything is written to `sessions/` or `memory/`, known key shapes, `password=`, `secret=` and `token=` style values,
`Authorization:` and Bearer values, `NAME_PASS=` values, curl's `-u name:password` and passwords inside URLs are replaced by `[redacted]`. This works by pattern: a secret written
another way is stored as it is. `reaper auto` leaves a message with such text to your main model and does not keep it. Old logs are removed while the background service runs (at its start and once a day).

- `reaper off` (all CLIs) deletes the session logs (`sessions/`) and what auto mode kept (`conductor/auto/`). `memory/` and `backup/` stay.
- Delete the records: `rm -rf ~/.harness/sessions ~/.harness/memory`.
- Remove everything: `reaper keys delete <provider>` for each key you set, `reaper off`, then delete `~/.local/bin/reaper`, `~/.local/share/tokenreaper` and `~/.harness`. If you also use
  the Harness engine from the source repository, `~/.harness` holds its files too: delete only the folders above.

## What was measured

This section is about the plugin by itself and the reading tools, with your own model in the lead. `reaper do` and `reaper auto`, which give the whole job
to cheaper models, were measured apart from it, with larger savings: [RESULTS.md](RESULTS.md).

In short, as of December 2026: **the same facts from many texts cost 1.8 to 10 times less and came faster; a long Codex chat cost 25 % less in the same time; short
tasks cost the same.** It is not shown that tokenReaper makes an agent solve more. All costs are list prices, small models included.

- Facts from many pages (`read_records`), gpt-6.2-sol and Claude Sonnet 5.6 at medium effort, three runs a side: 240 pages, Claude Code 0.49 against 4.95
  dollars, 134 against 146 s; Codex 0.19 against 0.49, 111 against 300 s. 60 pages, Claude Code 0.28 against 0.67, 59 against 68 s; Codex 0.10 against 0.18, 74
  against 110 s. Wrong values: one of 7,200 for Codex with and one without, none otherwise. The pages were written by a model from facts drawn before.
- A question about long texts (`read_long`). Codex, 480,000 characters, four pairs: 0.12 against 0.31 dollars, 98 against 157 s, 3 against 5 of 160 missed. Codex, 197,000: 0.06
  against 0.17, 60 against 51 s, all found. Codex, 1.3 million, a question of judgement: 0.23 against 0.45, 135 against 213 s, but 93 of 100 found against 98. Claude
  Code: a quarter to half of the cost at every size, as many found, but 1.4 to 1.9 times as long. So a note names the tool only to Codex and only for texts of
  300,000 to 1,000,000 characters; elsewhere ask for it.
- Long chat, Codex with gpt-6.2-sol at medium effort: 24 files read, one fault fixed and checked in each, three runs a side at the same time.
  1.99 against 2.67 dollars, 78 against 120 requests, 489 against 493 s, all parts right in every run. It is one kind of work: many small steps over long
  files, where whole steps in one script save most.
- Short tasks, Codex, ten hard ones twice at low effort: 20 of 20 solved on both sides, 6.5 cents and about 70 s with and without.
- Terminal-Bench, seven tasks, Codex at medium effort: the same cost and as many solved, 12 pairs. An earlier wording of the rule saved 22 % there, but made
  short tasks dearer.
- Long chats, Claude Code: one chat over 30 files, three runs a side. Compacting at 200,000 tokens cost 10.6 % less (3.90 against 4.36
  dollars at list price), with 48 % less input and all 30 parts right in every run. It took about 20 % longer: without a
  person at the keyboard Claude Code waits 12 s for each summary.
  A shorter chat of 18 files, two runs a side: 15 % less (2.30 against 2.71 dollars), about 10 % longer, all parts right.
- Web research, Claude Code: 60 of 60 answers right on both sides; 14.8 against 16.2 cents a run, which could be chance.
- Codex, one run of 16 tasks a side: 15 passed both ways, cost about 7 % lower, runs about 20 % slower.
- Codex, a later run: with the plugin 12 of 16 passed, without it 16 of 16. A still later run found 30 of 32
  passed without the short-replies note, against 25 of 32 with it (the difference could be chance). The note is now off by default.
  Cost without the note was about 4 % below the plugin-off run, which was made at another time.
- Claude Code, small coding tasks: all passed with and without. One set of three tasks showed no saving. In another, the three tasks that run commands
  cost 8 to 15 % less (two runs each) while all five tasks together cost 5 % more.
- Terminal-Bench, ten hard tasks, Codex with gpt-6.2-sol at the highest effort, two rounds, before the present Codex rule: with the plugin 15 of 20 solved, without it
  12 of 18. Counting only pairs run in the same round: 13 and 12 of 18. Cost over those 18 pairs was 11 % lower in sum, but per task it
  is about the same (-2 %, 95 % interval -20 to +19 %), because one task swings fivefold from run to run.

These are small samples on one machine. Your tasks may differ.

## Limits

- Tested on Codex 0.174, Claude Code 2.1.336, Gemini CLI 0.74.1 and opencode 2.4.5. In Codex and Claude Code, newer releases of the
  same major version run with everything on; older ones are left alone. In Gemini CLI and opencode only the tested version is served.
- A hung background service costs a session a few seconds, not minutes: when it leaves a hook and then an empty check unanswered,
  the plugin stands aside for 5 minutes, and `reaper status` says "not answering".
- A plugin cannot shorten what the model itself thinks and writes.
