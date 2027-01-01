# Changelog

## 0.1.0

First public version. A local plugin for Claude Code, Codex, Gemini CLI and opencode.

- `./install.sh` to install, `reaper off` to put settings back.
- `reaper auto`: type as always; clear changes go to cheaper models by themselves, in Codex and in Claude Code. `reaper auto ask` asks first.
- `reaper do "task"`: Codex does the task with the cheapest suitable model and moves up when it is not finished. `reaper codex`: Codex
  without what coding has no use for.
- `reaper saved`: what `reaper auto` and `reaper do` cost, beside the same tokens on the model your Codex runs on.
- `reaper bill`: where the cost of Claude Code and Codex chats goes. `reaper slim`: what Claude Code loads at start and never uses.
- Codex: a rule at the start of each chat to do a whole step in one script, and to wait for a slow command in one request.
- Shortens long file views and noisy command output; in Claude Code, compacts long chats earlier.
- Before "done", runs again a check the agent ran and looks for named files that are missing.
- Refuses commands that rerun a check until it passes; notes on repeated errors, earlier sessions and other live sessions.
- `reaper team` (off by default): Claude Code hands work to Codex and checks it. `reaper keys`: a free API key of yours for questions and reviews.

What differs per CLI, limits and measurements: `docs/TOKENREAPER.md`.
