---
name: reaper
description: What the tokenReaper compression plugin does in this session, and how to read its [tokenReaper] labels. Use when a tool output starts with [tokenReaper], when a stop was blocked with tokenReaper facts, or when the user asks about reaper or token savings.
---

# tokenReaper (compression plugin)

tokenReaper runs beside this session through hooks and a local service on 127.0.0.1. It never contacts the network,
holds no keys and never routes work to another model. (`reaper team`, off unless the user turned it on, is separate: its own tools and skill.)

What it changes, always labelled `[tokenReaper] ...`:
- **Condensed tool output.** Long shell output (tests, builds, installs, large file views, long logs) is cut to the
  lines that matter. Each omitted range is marked with its line numbers and a command to re-read it. Re-read a range
  when you need it; nothing was hidden silently.
- **Facts at stop.** When the work is about to end with a measured problem (for example a check that exited non-zero),
  the stop is held once with the facts. They are facts, not instructions: decide what to do. At most 3 per session.
- **Short replies** (off; `/reaper terse full` turns it on). New sessions are asked for shorter chat replies; code,
  files, commits, warnings, risky-action questions and requests for detail stay in normal prose.
- **Notes.** Short notes from its advisors (the same error again, a rerun of a check that already passed), and facts from its own
  logs: what the session did before a compaction or restart, what earlier sessions of the project did, another session in the folder.

The user controls it with `/reaper` (status), `/reaper on|lite|off`, `/reaper terse lite|full|max|off`,
`/reaper cut|shell|mask on|off`, `/reaper recap|recall|peers on|off` (session notes), `/reaper comments on|off`, `/reaper window 200k|off` (compacts long chats near that size), `/reaper slim`, `/reaper bill` (where the cost of recent chats goes). `/reaper auto on|ask|off` (small changes go to small Codex models by themselves), `/reaper team on|off|status` (hands work to Codex)
and `/reaper keys list`; a key is set by the user in a terminal, never in this chat. When this skill is invoked with
one of those arguments (or none), run `{{ROOT}}/bin/reaper <argument>` once, show its output to the user as it is, and
do nothing else.
