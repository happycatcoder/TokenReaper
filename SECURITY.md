# Security

## Report a problem

Use GitHub's private vulnerability reporting: the **Security** tab of this repository, then **Report a vulnerability**. Please do not
open a public issue for a security problem.

Fixes go into the next release. Older releases get none.

## Check a download

Each release has a `SHA256SUMS` file, and GitHub records which commit and workflow built the archives:

```bash
gh attestation verify tokenreaper-*.zip --owner OWNER
```

`OWNER` is the account in this repository's address.

## What tokenReaper can touch

It runs as your user, as hooks of the agent CLIs and a background service on 127.0.0.1.

- **CLI settings it changes:** Claude Code (a plugin installed with `claude plugin`, and `settings.json`), Codex (`hooks.json`,
  `config.toml`), Gemini CLI (`settings.json`), opencode (`plugins/tokenreaper.ts`). It is written never to open the CLIs' sign-in or
  credential files.
- **Its own files:** `~/.local/share/tokenreaper`, `~/.local/bin/reaper`, `~/.harness` (or `$HARNESS_HOME`).
- **What it sees:** your prompts, the agent's commands and their output, and file edits. `reaper bill` and `reaper slim` read the
  session files the CLI keeps on your disk.
- **Commands:** hooks can shorten or refuse the agent's commands. Before "done", the service can run again a check the agent already
  ran. On macOS that runs in a sandbox; on Linux only with Landlock ABI 6 and unprivileged user namespaces, otherwise as you,
  without a sandbox (in Codex, not at all).
- **Network:** the hooks and the service talk to 127.0.0.1 only, and hold no keys. Two things are not covered by that: the message hook of
  `reaper auto`, which runs Codex, and a command run again as a check, which is your project's own.
- **`reaper auto`, off until you turn it on**, starts Codex from a hook when you send a message. A small model sees the message, the names of
  files or folders and the last jobs auto mode did. For a job it takes, your message and project text go to OpenAI on your Codex login, from
  Claude Code too. It edits without asking, inside Codex's sandbox, and does not look at Claude Code's deny rules.
- **Another provider in Codex:** the small models run without your Codex settings and reach OpenAI itself. When Codex's `config.toml` (the active
  profile too) names a `model_provider` other than `openai`, or another base URL for OpenAI, `reaper auto`, `reaper do` and the small readers send
  nothing. A system-wide config of Codex (`/etc/codex`) is not looked at.
- **Secrets in `reaper auto` and `reaper do`:** not sent are files named like password, secret, token, key or credential files, all in a folder `secrets`, and any file that
  holds something shaped like a real key (GitHub, GitLab, npm, Hugging Face, Stripe, AWS, Google, Slack, OpenAI and Anthropic keys, JWTs,
  private key blocks). This works by name and pattern: a plain password in an ordinary file is not recognised and is sent. When the job moves
  up to Codex's own agent, that agent reads files by itself, as Codex always does.
- **`reaper do` and `reaper codex`** run Codex on its own login, only when you type them. `reaper do` lets Codex write in the project,
  inside Codex's sandbox.
- **`reaper team`, off until you turn it on**, lets your agent start models. Claude Code can then start Codex in your project, on its own
  login; Codex is read-only unless the call asks for write access, and never runs without its sandbox. If you also stored an API key
  (`reaper keys set`), Claude can send a task and named project files to that provider: one https request to a fixed address, made by a
  short-lived process that reads the key itself. The key is in the macOS keychain or `secret-tool`, never in a file of ours, a command
  line or a log.
- **Limits of `reaper team`:** files that hold keys are recognised by name and folder, and key shapes by pattern. A hard link to such a
  file under another name, or a key in an ordinary file, is not recognised and can be sent. When Claude Code ends, a guard process
  ends the jobs; a program that a job started and that left its session, cleared its environment and closed every open file is not found.

## What it stores

Session logs, short per-project records and backups of the settings files, in `~/.harness`, readable by your user only. Known secret
shapes are replaced by `[redacted]` before logs and records are written. For `reaper auto` it also keeps the last 10 requests it took in each
session and their reports, for 7 days (`conductor/auto`); a message with a password or token written out is not taken. `reaper off` deletes the
session logs and these. This works by pattern, so treat those folders as private.
Details, retention and deletion: [docs/TOKENREAPER.md](/docs/TOKENREAPER.md).
