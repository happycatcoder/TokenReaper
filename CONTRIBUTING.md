# Contributing

## Run the tests

```bash
python3 tests/run_all.py
```

Python 3.11 or newer, macOS or Linux. The finish-check tests call `pytest`, so install it. The opencode tests need Node. On a
slow or busy machine set `REAPER_SLOW_MACHINE=1`: it loosens the limits in milliseconds.

## Where things are

| Path | What |
|---|---|
| `install.sh`, `install.ps1`, `install.files` | the installers, and the list of files they install |
| `harness/` | the hooks, the background service and the `reaper` command; its README says which files are installed |
| `conductor/`, `conductor-plugin/` | handing work to other models (`reaper auto`, `do`, `codex`, `team`), and the Claude Code plugin files for `team` |
| `hosts/` | the plugin files for Claude Code, Codex, Gemini CLI and opencode |
| `tests/` | the tests |
| `docs/` | the [guide](docs/TOKENREAPER.md), [how it works](docs/HOW-IT-WORKS.md) and [all results](docs/RESULTS.md) |
| `evalrig/` | tasks and checks behind the published numbers, and how to run one |

Recorded runs and release tools stay in our development repository. A folder's own README names the files to start with.

## Rules

- Standard library only. No runtime dependencies.
- The hooks and background service use no network beyond 127.0.0.1, hold no keys and call no model. Only commands the user types
  (`reaper do`, `reaper codex`), `reaper team` and the prompt hook of `reaper auto` run a model.
- A change comes with a test.
- Every claim about savings or quality needs a recorded run: the command, the models, the number of runs on each side, the results,
  failures included. Put it into the pull request. [evalrig/](/evalrig/README.md) says how to run our tasks.
- A saving counts only if the answers are no worse.
- Remove prompts, paths, names and secrets from anything you attach.

## Versions

`main` is always the last release. Fixes raise the last number, new features and changed defaults the middle one. Candidates are
marked `-rc` and as a pre-release. A published release is never changed; a mistake is fixed in the next one.

Be decent to each other: [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md). Contributions are under the Apache-2.0 license.
