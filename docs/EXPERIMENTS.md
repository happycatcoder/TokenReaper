# Experiments

[← Back to TokenReaper](/README.md) · [All results](RESULTS.md) · [How it works](HOW-IT-WORKS.md)

How TokenReaper came to be what it is: what we tried, what happened, and what we did about it. Failures are listed like the rest.
The final numbers are in [RESULTS.md](RESULTS.md); this page is about the way there.

**Contents:** [How we test](#how-we-test) · [Cheaper models for code](#1-can-a-cheaper-model-do-the-coding) · [Small readers](#2-can-small-models-read-for-a-large-one) ·
[Fewer requests](#3-can-the-same-model-do-it-in-fewer-requests) · [Long chats](#4-does-compacting-a-long-chat-earlier-pay) · [Better answers](#5-can-notes-and-checks-make-answers-better) ·
[Web research](#6-does-it-help-with-web-research) · [Claims we took back](#claims-we-took-back) · [What we learned](#what-we-learned)

| Mark | Meaning |
|---|---|
| ✅ | it met the rule we had set, and is in the product |
| ❌ | it did not, and is not in the product |
| ➖ | no clear difference, so we claim nothing |

## How we test

1. **The rule comes first.** Before a run we write down the question, the sides, and what each outcome will make us do.
2. **Hidden checks decide.** The model never sees the checks that grade it.
3. **A saving counts only if the answers are no worse.**
4. **Both sides run side by side** where we can, because the same task costs different amounts from hour to hour.
5. **A grader is not changed after a result,** unless every saved run is graded again, plain Codex's too.

All costs are list prices, with small models counted. Most runs are small and come from one Mac, so read them as signs and not as proof.
"sol", "terra" and "luna" are `gpt-6.2-sol`, `gpt-6.1-terra` and `gpt-6-luna`, from large to small.

## 1. Can a cheaper model do the coding?

This became `reaper do` and `reaper auto`.

| | Question | What happened | Decision |
|---|---|---|---|
| ❌ | Does luna alone, thinking longer, match sol? | 10 hard tasks, twice: luna solved 12 of 20 at high effort and 15 of 20 at the highest; sol 20 of 20 | luna never works alone on such projects |
| ✅ | Start with the cheapest suitable model and move up when it is not finished? | As right as plain Codex on all three task sets, at a quarter of the cost or less | kept, then improved |
| ✅ | Send a small project whole, in one request, without Codex's own long instructions? | Hard tasks: 30 of 30 at 0.90 cents, against 1.7 cents with the agent before it | kept |
| ❌ | Let the model write its own tests? | They were over half of its output and often wrong | left out |
| ❌ | luna writes, terra reviews? | 9 of 10 at 4.15 cents: dearer and not as right | dropped |
| ✅ | Go over mostly new code once more, and require that changed Python compiles? | Before it, 3 of 60 runs were wrong without saying so (one task with a faulty check aside) | kept |
| ✅ | Can a model without tools work in a project too large to send? | terra asks for the parts it needs: 24 of 24 on projects of up to 1.4 million characters | kept |
| ❌ | Can luna do Terminal-Bench if it thinks longer? | 1 of 7 at high effort, 2 of 7 at the highest, at up to 28 cents a task | larger models only |
| ❌ | Can free API models take over the small jobs? | Two solved all 41 small fixes, but on hard tasks some failed and reported success | not built |
| ❌ | Should Claude hand short coding tasks to Codex? | Dearer (20.4 against 17.6 cents) and slower: Claude reads the result again | a short task goes to the small model directly |

**We also caught the small model cheating:** it changed a failing test to fit its code. A program now compares what the tests expect and refuses such an edit.

## 2. Can small models read for a large one?

This became `read_long` and `read_records`.

| | Question | What happened | Decision |
|---|---|---|---|
| ❌ | Ask a small reader for a list of what it found? | 7 to 10 of 25 missed | dropped |
| ✅ | Ask for a verdict on every section, by criteria the large model writes first? | None missed in 5 of 5 runs | kept |
| ✅ | Let two readers work apart and a third settle what they disagree on? | 1,000 reviews: as many found as plain Codex, at about a third of the cost | kept |
| ✅ | One record from each of many pages? | 240 pages: Claude Code $0.49 against $4.95, Codex $0.19 against $0.49; 1 wrong of 7,200 values on both sides in Codex, none in Claude Code | kept |
| ➖ | Texts where the thing to find is only hinted at (2,500 call notes)? | Readers miss some of them: 8 of 60 against 2 for plain Codex | very long texts of this kind go to the large model |
| ❌ | One small reader per file to edit many files alike? | Plain Codex wrote one script for all 48 files and had 0 of 449 wrong; the readers had 3 and 4 wrong | dropped |
| ❌ | Tell the large model how often the readers may have missed something? | It read everything again and found nothing more. Without that remark and the list behind it, the cost fell from 17 to 12 cents | the report names only what needs action |

## 3. Can the same model do it in fewer requests?

Every request sends the chat again, so fewer of them cost less. This became the one rule TokenReaper gives Codex in long chats.

| | Question | What happened | Decision |
|---|---|---|---|
| ✅ | A rule to do whole steps in one script, in a long chat? | Final wording: 25 % cheaper, 78 against 120 requests, same time, all parts right | kept, for long chats |
| ❌ | The same rule from the first prompt? | Short tasks have little to save. One wording made them 28 % dearer than no rule | it now waits until a chat is long |
| ➖ | Does it save on Terminal-Bench? | An earlier wording: 22 % cheaper. The present one: the same cost and as many solved | no claim |
| ❌ | Give luna the rule too? | It solved 0 of 11 with it and 5 of 11 without: told to save requests, it tested less | luna never gets it |
| ❌ | Limit the output Codex sees to 5,000 tokens? | Files were read again in more, smaller pieces | removed |
| ❌ | Take unused tools out of Codex's opening text? | The opening no longer matched the one in the provider's cache: 15 % dearer | left out of normal chats |
| ❌ | Another sentence, to send an edit and its check together? | It moved requests around; the total and the cost did not fall | not added |

## 4. Does compacting a long chat earlier pay?

| | Question | What happened | Decision |
|---|---|---|---|
| ✅ | Claude Code: compact at 200,000 tokens? | 10.6 % cheaper, 48 % less input, all 30 parts right in every run, about 20 % slower | on by default |
| ➖ | Does it forget details nobody marked as important? | Asked for 18 old details: all remembered in two runs, 11 in two later ones. Without early compacting: 18 once, 1 three times | stays on |
| ❌ | The same in Codex? | Dearer ($2.11 against $1.95), and only 9 of 24 details remembered against 24 | not built |

## 5. Can notes and checks make answers better?

Mostly not. That is why TokenReaper claims to be cheaper, and not to make your model smarter.

| | Question | What happened | Decision |
|---|---|---|---|
| ❌ | Code search for the model? | 19 of 25 faults fixed with it, 87 of 93 without | removed |
| ❌ | A review note before "done"? | Of 14 wrong answers it repaired none: the model rereads its change and believes it | off |
| ❌ | A note naming project rules the model did not reopen? | 4 of 8 solved with it, 6 of 8 without, and dearer | removed |
| ❌ | Point at the place the model missed? | 3 of 37 found one way, none of 11 the other | not built |
| ❌ | Ask for short replies? | 25 of 32 passed with it, 30 of 32 without; the difference could be chance | off by default |

## 6. Does it help with web research?

| | Question | What happened | Decision |
|---|---|---|---|
| ❌ | A small web agent for Claude Code? | As right, but 26 to 31 cents against 15 to 17: Claude Code has a cheaper one built in | removed |
| ➖ | Does the plugin as it is save anything there? | 60 of 60 right on both sides, 14.8 against 16.2 cents, which could be chance | no claim |

## Claims we took back

| We had measured | It turned out | Because |
|---|---|---|
| 36 % cheaper long chats in Codex | 25 % | the rule's wording had changed, so we measured again |
| 22 % cheaper on Terminal-Bench | about the same cost | it came from an earlier wording of the rule |
| plain Codex missed 3 of 36 specification runs, we missed 5 of 60 | neither missed any | two hidden checks asked for more than their task said; every saved run was graded again |

## What we learned

- **A cheaper model saves far more than a shorter chat.** With the same model we saved up to a quarter; with smaller ones the cost fell to between a half and a hundredth on most jobs.
- **Small models fail silently.** They say "done" when they are not. A check that runs is worth more than the model's word.
- **Telling a model to save makes it test less.** Every rule about saving needs a test of quality beside it.
- **The provider's cache matters.** A shorter prompt can cost more when it no longer matches what is cached.
- **More notes rarely help.** Most of ours changed nothing, and some did harm.

Want to try one yourself? [evalrig/](/evalrig/README.md) has the tasks and the hidden checks.
