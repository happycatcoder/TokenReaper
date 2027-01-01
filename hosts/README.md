# hosts/: the plugin for each agent CLI

One CLI at a time: `reaper on codex`, `reaper lite claude`, `reaper off codex`; without a name, every CLI found.

Templates rendered by `reaper on` into `$HARNESS_HOME` (placeholders `{{URL}}`, `{{TOKEN}}`, `{{PROOF}}`, `{{HHOME}}`, `{{FWD}}`, `{{HOOK}}`, `{{HOOK_STOP}}`, `{{PY}}`,
`{{REPO}}`, `{{ROOT}}` are filled there; the repository copies stay placeholders). `reaper off` removes them and
restores every CLI's settings byte-identical.

- `claude-code/`: a Claude Code plugin. Command hooks through `harness/hookfwd.sh` (http hooks fail with a 403 when
  Claude Code's sandbox is on) for UserPromptSubmit, PreToolUse, PostToolUse, Stop,
  SubagentStop and SessionEnd (timeout 2 s; Stop and SubagentStop 120 s: the completion gate runs the session's check); a SessionStart command hook (`python3 -m harness.hookfwd claude-code --start`) starts the daemon lazily.
  Condensing uses PostToolUse `updatedToolOutput`. Also the `reaper` skill (also
  `/reaper`; a separate command of the same name made two `reaper` entries, so there is none). Installed with Claude
  Code's own CLI from a local directory marketplace: `claude plugin marketplace add <dir>` + `claude plugin install
  reaper@tokenreaper` (Claude Code 2.1.336 installs nothing from `extraKnownMarketplaces` + `enabledPlugins` alone);
  `reaper off` runs `claude plugin uninstall` + `marketplace remove`, then puts settings.json and plugins/ back as
  they were (Claude Code reorders settings.json keys and leaves its bookkeeping files and cache behind).
- `codex/`: `hooks.json` (same format; SessionStart through the Python forwarder, every other event through
  `harness/hookfwd.sh`, or curl without /dev/tcp, with a total deadline and the token from a 0600 header file, so no Python start-up per hook; Codex 0.174 ignores
  `updatedToolOutput`, so condensing uses `decision: "block"` + `reason`) and one setting in `config.toml` (`reaper cut` below).
- `opencode/`: `tokenreaper.ts`, one plugin file written to `<opencode config>/plugins/` (0600; opencode.json is not
  edited). It forwards `tool.hook` (block, condense, notes), `session.hook("context")` (masking) and succeeded
  executions (gate: a `session.synthetic` resume) to the daemon; rules live in `harness/adapters/opencode.py`, which
  turns everything off outside the observed versions.
- `gemini/`: the `hooks` entries put into the user's `~/.gemini/settings.json` (or `$GEMINI_CLI_HOME`),
  every other byte and comment kept. Not an extension: installing one asks for folder trust on a terminal, and a folder
  placed by hand is refused. Condensing answers AfterTool with `deny` + `reason`, the CLI's only way to replace an output;
  the model then sees an error, so the first line says why and gives the real exit code. Gate: AfterAgent `deny`; retry
  loops: BeforeTool `deny`; notes: `additionalContext`. No masking: BeforeModel's messages leave out tool results. On
  only for the versions in `harness/adapters/gemini.py` (0.74.1). `/hooks disable tokenreaper` turns it off inside the CLI.

`install.files` lists what a user's install contains; a file the plugin starts to import must be added there (tests/test_install_sh.py).
No tool server: the code search cost Codex answers (19 of 25 faults fixed against 87 of 93) and the file helper was called once in
209 sessions, so both were taken out. Every saving but the short replies is on by default; `reaper terse|cut|window off` turns one off.

`reaper terse lite|full|max|off` (default `off`: Codex fixed fewer faults with it) adds one instruction of under 120 tokens to the SessionStart context of
Claude Code, Codex and Gemini CLI; opencode has no session-start text, so it gets none.

`reaper cut on|off` (default `on`): a file view past 6,000 characters (`cat`, `sed -n`, `grep`) keeps its first 4,000 and last
2,000 characters, its error lines and, for a whole file, a list of its headings and definitions with line numbers.
Not in Codex: current Codex models run commands inside scripts, where a hook cannot shorten an output without stopping the script.
Codex's own `tool_output_token_limit` stays at its default: at 5000 Codex read files in more, smaller pieces.

`reaper recap|recall|peers on|off` (default `on`; nothing in `lite` or `off`; harness/recall.py): facts from the session logs.
`recap`: after a compaction or resume (SessionStart source `compact` or `resume`), at most 900 characters. Claude Code and Codex
send both; Gemini CLI only `resume`; opencode only compaction (its `compaction` hook; the note rides on the next tool result).
`recall`: at a session's first prompt, at most 2 records of earlier sessions of the project that share a file or code names
with it; kept under `$HARNESS_HOME/memory` (20 per project, 90 days, redacted). `peers`: another live session changed a file here.

`reaper window 200k` (the default) writes Claude Code's own `autoCompactWindow` into the user's settings.json, so a long
chat is compacted near that size and not at the model's limit. The least Claude Code takes is 100k. A window the user set is
never changed; `reaper window off` and `reaper off` take ours out. A window saved with `/autocompact` for a model wins.

`harness/adapters` names what each host has: `HOST.capabilities()` gives True or the reason a feature is off. No hook
payload carries the host's version, so the SessionStart forwarder reads it from the installed package; Claude Code is on
from 2.1.336 within 2.x, Codex from 0.174 within 0.x, opencode and Gemini CLI on their checked versions only.

The configs hold the daemon's hook token, which posts hook events and nothing else, and the forwarders drop an answer that
lacks the daemon's proof header (the curl fallback cannot check it).

Compression only: loopback, no keys, no `delegate`, no cross-provider tools.
