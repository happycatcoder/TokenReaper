# conductor/: work done by other models

The only part of the plugin that runs a model. It hands a task to Codex, or to a model on your own key, checks the result and
reports. The compression side (`harness/`) loads it only for the commands `auto`, `do`, `codex`, `team` and `keys`.

| Start with | What |
|---|---|
| `auto.py` | `reaper auto`: the hook that takes small changes before your main model sees them |
| `lean.py` | `reaper codex` and `reaper do`: the ladder from the cheapest model up, with a check at each step |
| `large.py` | the same for a project too large to send whole |
| `run.py` | runs one job in another CLI and reports the answer, the changed files and the checks |
| `mcp.py`, `team.py` | the tools a chat gets with `reaper team` |
| `reader.py`, `records.py`, `pool.py` | cheap readers for long files and many texts |

Try it: `reaper do "task"` in a git project, or `reaper help`. The plugin files for `reaper team` are in `conductor-plugin/`: that path is in
`install.files`, so it stays at the root. Tests: `python3 tests/run_all.py auto lean large conductor`.
