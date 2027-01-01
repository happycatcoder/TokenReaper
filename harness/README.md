# harness/: the plugin

`install.files` at the root lists what is installed.

Needs Python 3.11. No network beyond 127.0.0.1, and it calls no model:

| Start with | What |
|---|---|
| `reaper.py` | the `reaper` command and its help text |
| `install.py` | puts the hooks into each CLI's settings and takes them out again |
| `hookfwd.sh`, `hookfwd.py` | what a CLI's hook runs: passes the event to the daemon |
| `daemon.py` | the background service that answers every hook |
| `adapters/` | what each CLI sends and accepts |
| `condense.py`, `context.py` | shorten long output, hide old output |
| `hostgate.py`, `gate.py` | the check when the model says it is done |

Run it from a checkout: `python3 -m harness.reaper help`. A file the plugin starts to import must be added to `install.files`.
