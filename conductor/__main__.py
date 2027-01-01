"""python3 -m conductor on|off|reads on|reads off|status|mcp|auto HOST"""
import json
import shutil
import sys
from pathlib import Path

from . import auto, mcp, run, state

REPO = Path(__file__).resolve().parent.parent
TEMPLATE = REPO / "conductor-plugin"
MARKET = "conductor-local"


def render_plugin():
    """The plugin with this machine's Python and repository filled in, as a local marketplace. Returns its folder."""
    market = state.home() / "conductor" / "marketplace"
    plugin = market / "conductor"
    shutil.rmtree(market, ignore_errors=True)
    shutil.copytree(TEMPLATE, plugin)
    for cfg in filter(Path.exists, (plugin / ".mcp.json", plugin / "hooks" / "hooks.json")):  # the public copy has no hooks
        cfg.write_text(cfg.read_text().replace("{{PY}}", json.dumps(sys.executable)[1:-1])
                       .replace("{{REPO}}", json.dumps(str(REPO))[1:-1])
                       .replace('"team":', '"conductor":'))
    (market / ".claude-plugin").mkdir()
    (market / ".claude-plugin" / "marketplace.json").write_text(json.dumps(
        {"name": MARKET, "owner": {"name": "tokenReaper"}, "plugins": [{"name": "conductor", "source": "./conductor"}]}))
    return market


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    verb = argv[:1]
    if verb == ["mcp"]:
        return mcp.main()
    if verb == ["auto"]:
        return auto.main(argv[1:])
    if verb == ["on"]:
        market = render_plugin()
        state.set_enabled(True)
        print("conductor on. Install its plugin once:\n  claude plugin marketplace add '%s'\n"
              "  claude plugin install conductor@%s" % (market, MARKET))
    elif verb == ["off"]:
        state.set_enabled(False)
        print("conductor off. To remove the plugin:\n  claude plugin uninstall conductor@%s\n"
              "  claude plugin marketplace remove %s" % (MARKET, MARKET))
    elif argv in (["reads", "on"], ["reads", "off"]):
        state.set_reads(argv[1] == "on")
        print("offer a worker before a long text is read: " + argv[1])
    elif verb in ([], ["status"]):
        print("conductor: " + ("on" if state.enabled() else "off"))
        print("offer a worker before a long text is read: " + ("on" if state.reads() else "off"))
        for cli in run.RUNNERS:
            print("%s: %s" % (cli, "unavailable" if not shutil.which(cli) else
                              "resting (rate limit)" if state.resting(cli) else "installed"))
    else:
        print("usage: python3 -m conductor on|off|reads on|reads off|status|mcp", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
