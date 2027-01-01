# tests/

    python3 tests/run_all.py              # everything, one process per file, several at a time
    python3 tests/run_all.py -j 5 gate    # only the files with "gate" in their name

Logs are in `tests/__pycache__/run_all/`. No test calls a real model. Python 3.11 or newer;
`pytest` and Node must be installed. `REAPER_SLOW_MACHINE=1` loosens the limits in milliseconds.

| Files | What they cover |
|---|---|
| `test_reaper_*.py` | the plugin: hooks, daemon, each feature, each CLI, auto mode and the ladder |
| `test_install_sh.py` | install and uninstall in a home folder of their own |
| `test_answer_kept.py` | a finish check never costs you the answer |
| `fixtures/` | recorded hook events and stand-ins for the CLIs |
| `test_live_*.py` | the measuring tasks in `evalrig/`: a right solution passes each hidden check, a careless one fails (the larger projects need Python 3.13.2) |
