# How it works

[← Back to TokenReaper](../README.md)

TokenReaper gives a task to a small Codex model first, with far less text around it, and moves to a larger one only when needed.
In auto mode you type as usual, and it picks out the jobs those models can take.

<!-- how -->
<p align="center">
  <picture>
    <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="../assets/how-narrow-dark.svg">
    <source media="(max-width: 600px)" srcset="../assets/how-narrow-light.svg">
    <source media="(prefers-color-scheme: dark)" srcset="../assets/how-dark.svg">
    <img src="../assets/how-light.svg" alt="For code, the cheapest model that suits the size starts and the next one takes over when it does not finish. For long texts, two small readers work apart, a third settles, the strong model gets what is still open" width="100%">
  </picture>
</p>
<!-- /how -->

## Where the money goes

You pay for tokens, the small pieces of text a model reads and writes.

- Plain Codex sends about 17,000 tokens of its own before your first word, and sends them again with every request.
- Every step resends the whole chat so far.
- All of it goes to one strong model, also for a one-line fix.

A one-line fix used 80,108 input tokens in plain Codex. With TokenReaper it used 971 tokens of the smallest model.

## Auto mode, step by step

`reaper auto` turns it on for Claude Code and Codex. It works through a hook: a step the CLI runs on your message before the model sees it.
Codex asks about new hooks at its next start: choose **Trust all and continue**.

```mermaid
flowchart TD
    A[You type a message] --> B{Can TokenReaper take it?}
    B -- no --> M[Your model, as before]
    B -- yes --> C{Sorter: a clear job?}
    C -- no --> M
    C -- yes --> D[Cheap model edits]
    D --> E{Check in Codex sandbox}
    E -- finished --> R[Report in your chat]
    E -- not finished --> M
```

The sorter is the smallest model. It sees your message, the names of the files (in a project of more than 80, of up to 120 folders and files at the top)
and the last tasks auto mode did, not your chat.
It answers one word. When it is not sure, the message stays with your model.

| Goes to the small models | Stays with your model, unchanged |
|---|---|
| a fix, a feature, tests, a refactoring | a question, explanation, review or plan |
| a text change in a document | a message that leans on the earlier talk |
| going through long texts you name, to report what they say | git, installing, deploying, running something, the web |
| | commands (`/`, `!`, `#`), images, attachments, text that looks like a secret (`password=...` and `token: ...` too) |
| | very short (under 8 characters) or very long (over 20,000) messages |

- **Report.** When the task finishes, your model is not asked at all. You see which models did it, what changed, the check and the cost.
- **`you:`** at the start of a message sends it to your model.
- **`reaper auto ask`** asks first. Reply `go` to hand it over, or `no` to keep it. The offer holds for your next message only.
  To know what to offer, the sorter still sees each message.
- **Afterwards.** With your next message that reaches your model, it is told what was done without it.
- **Not finished.** Your model is told that the smaller models tried, that their changes are in the files, and to check and finish the work.
- **Time limits.** A check may run for 120 seconds. One that needs longer ends the job: your model hears what was changed and that the check needs
  more time. A whole job may take 15 minutes.
- **Codex limit reached.** During a task, you are told and your model takes over. If Codex is already resting, the message goes straight through.
- **Stopped or broken.** If you press Esc, your model hears with your next message that a task was begun. If something breaks, your message goes on
  as typed. `git diff` shows whether files were changed.
- `reaper auto off` ends it. `reaper saved` shows what tasks cost.

## The ladder

Auto mode and `reaper do "task"` use the same ladder of models.

| Model | When it starts |
|---|---|
| `gpt-6-luna` (smallest) | a small project of one or two files and no document; stuck, it starts afresh once |
| `gpt-6.1-terra` | all other projects, or when `gpt-6-luna` does not finish |
| `gpt-6.2-sol` | when the others do not finish |

A "small project" is up to 40,000 characters. Files whose names start with a dot do not count toward "one or two files".

For a small project, the first two models get **one request with the whole project** in it. They have no tools and nothing to reread.
They answer in text: the lines to replace, and a short script that checks the result. A program applies the edits and runs the script.
If the check fails, the model is asked again, and **only the changed parts** of the files are sent back.

### Larger projects

A larger project does not fit into one request, so `gpt-6.1-terra` gets to see it in parts:

1. It starts with your message, the project's rules, the names of the files and the places where the words of your message stand.
2. It answers with what else it wants to see: files, lines, searches, all in one go. A program shows it.
3. Then it sends its edits and a check, as above. **It cannot change a line it has not seen**, and when you change a file meanwhile, it is
   shown the file again first.
4. After the check passes, it goes over the work once: is everything there, is the same fault anywhere else?

Most tasks take three to seven requests. Each adds to one conversation, so the earlier part is read from the cache at a twentieth of the price.

### The last step

`gpt-6.2-sol` works as an ordinary agent that reads and edits by itself, with about 1,200 tokens of start-up text instead of 17,000.

## What keeps it right

- **The check must pass.** The model writes it, and is asked to run your project's tests in it. It runs in Codex's sandbox without network.
- **The smallest model cannot weaken your tests.** A program refuses an edit that changes or removes what a test or a
  doctest expects, skips a test or ends it early.
  The larger models are told not to bend a test to fit the code, but no program stops them.
- **The work is gone over again** in larger projects, and in small ones when `gpt-6.1-terra` adds 50 lines or more.
- **Python must compile.** A changed Python file with a new syntax error fails the check.

A passed check is **not proof**. A weak test lets a wrong answer through. Look at the diff, and commit your own work first.

## Long texts

`reaper team on` (auto mode turns it on too) lets small models read long texts for your model.

- Two readers go over the text without knowing of each other. What needs settling is read a third time.
- When searching, every quote that comes back is checked against the file, word for word.
- When filling in records, the third reader must quote the words that prove its value. What is still open goes to the model that asked: your own, or in auto mode
  `gpt-6.1-terra`, so that your main model is not used.

## Limits

- Auto mode works in git projects only, and not where the project's rule files (`AGENTS.md`, `CLAUDE.md`) are ignored by git, very long, or links to elsewhere.
- A whole new program, or work for days, stays with your model.
- In a project of 5,000 files auto mode adds about a tenth of a second to each message before the sorter; in one of 100,000 files about a second.
- The small models edit without asking, also where your CLI would ask you before each edit. Rules in the project are sent along. Your own rules for all
  projects are sent in Codex (`~/.codex/AGENTS.md`; left out without notice when over 8,000 characters or when it seems to hold a secret), not in
  Claude Code, and Claude Code's deny rules are not looked at.
- No Windows for auto mode.
- Auto mode stays out of plan mode, read-only sandboxes, scripts (`codex exec`, `claude -p`) and messages typed while your model is working.

## What leaves your machine

- The work runs in Codex on your own login. **With Claude Code too, your message and code then go to OpenAI.**
- A small project is sent whole, of a larger one the parts the model asks for.
- Files named like password, secret, token, key or credential files, or in a folder `secrets`, are named but not sent, and so is any file that holds something shaped
  like a real key. A plain password in an ordinary file is not recognised and is sent. What a check prints is sent without what looks like a key.
- When a job moves up to `gpt-6.2-sol`, Codex's own agent reads files by itself, as Codex always does.
- The plugin's other hooks talk to your own machine only. Logs stay in `~/.harness`.
- A free API model receives text only if you stored a key for it.

## The plugin underneath

`reaper auto` also turns on the plugin, in Codex and Claude Code. (`reaper on` turns it on alone, in Gemini CLI and opencode too.) The plugin

- shortens noisy build, test and install output and keeps the full text on disk (rarely in Codex, whose newer models run commands inside a script),
- compacts long Claude Code chats at 200,000 tokens, so each request rereads less,
- refuses a command that reruns a check until it happens to pass.

`reaper team on` adds `read_records` (one record from each of many texts), `read_long` (questions no word search answers, each quote checked
against the file) and, in Claude Code, `dispatch` (hand a task to Codex, read-only unless write access is asked for).

Every feature, its switch and what is stored: [docs/TOKENREAPER.md](TOKENREAPER.md). It runs beside many other token savers;
`reaper status` lists what it finds and says where you have to choose.
