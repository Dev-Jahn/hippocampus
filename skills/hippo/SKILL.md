---
name: hippo
description: This is your hippocampus. Always use it.
---

# hippo — the project's hippocampus

hippo does not control you; it holds the memory — what you delegated, what was accepted or
refuted, which of the user's instructions are still alive. The judgment is always yours.

## Grammar

```
hippo init
hippo status [--inject]
hippo task add <type>/<slug> --title T [--notes N] [--deps a,b]
    [--status pending|active|done|dropped]
hippo task set <id> title|status|notes|deps <value>      # positional: no --flags
hippo task note <id> <text>      # appends one timestamped note; set … notes replaces
hippo task done <id> [--note N]
hippo task list [--status s1,s2] [--all] [--json]
hippo task show <id> [--json]
hippo task drop <id>
hippo log dispatch --id D --kind K --exec executor/model/effort --scope S
    [--task T] [--depth N] [--parent D]
hippo log outcome --ref <dispatch-id>|task:<task-id> --result accepted|revised|refuted|no-go|lost|dropped
    [--attr work|brief|harness] [--rework N] [--by executor/model] [--note N]
hippo log outcome --from-batch <journal> [--dry-run] < verdicts.jsonl
hippo log review --id R --base <sha> --source S --findings N
hippo log review-status --ref R --addressed full|partial|none [--at <sha>]
hippo log raw '<json>'
hippo log tail [-n N] [--ev TYPE]
hippo directive add --text T [--id kebab-id] [--audience main|executor|all]
    [--state active|withdrawn|expired]
hippo directive list [--active] [--json]
hippo directive withdraw <id>
hippo prior show
hippo prior distill [--days N]
hippo dispatch --kind K --scope S [--task T] [--depth N] [--fast] [--] <codex exec args…>
hippo dispatch --executor agy --kind K --scope S [--task T] [--depth N] -- [-C <dir>] <agy args…> -p "<prompt>"
# … -- <codex args> resume <session> "…" may omit --kind/--scope/--task/--depth: its lane record's
hippo dispatch --batch <manifest.yaml> [--dry-run | --entry <id>]  # --entry: the Workflow face's call, never typed
hippo dispatch --watch <dispatch-id|batch-id> [--for SECONDS]
# a bare noun reads: task → list, log → tail, directive → list, prior → show
```

## When

- Work will outlive this turn → `task add`; `task note` as it moves; `task done` when it ships.
- A delegation gets a verdict → `log outcome` (`--ref task:<id>` finds its open dispatch).
- The user rules → `directive add`; re-add the same `--id` to change it, `withdraw` when done,
  `--audience main` when a lane never needs it. A rule for the next answer only is not one.
  Its own text is all a reader gets: name the words, paths or limits it governs in it — a
  pointer to a guide does not carry the guide.
- An external review arrives → `log review`; its findings dealt with → `log review-status`.
- Before routing a delegation → `prior`.
- Codex lanes → `dispatch` (`--batch` for many, `--watch <id>` to wait); see `/hippo:dispatch`.
- A subagent or Workflow run (Codex: a `spawn_agent` child): no call; the scribe records it
  and your verdict, in Claude Code as `ag-<agentId>` or, once a Workflow ends, `ag-wf_…` (Run
  ID, not Task ID): name it in its verdict. One task id in its brief links it.
- Lost your place → `status`.

## What runs by itself

- The scribe, at every Stop: turns the transcript into ledger events and a worklog line, records
  each Claude Code subagent and Workflow run with its cost, and regenerates PRIORS when it is a
  week old and five new verdicts have landed.
- The capsule, at start and after each compaction: tasks, live directives, in flight, lanes ended
  awaiting your verdict (after a compaction also your runs still out, the latest worklog lines
  with their times — newer than the summary where they disagree — and the summary's
  `## hippo deltas` to check and run). Claude Code
  subagents get executor directives and are told hippo writes are yours; `worker wrote:` lists
  theirs until you confirm or undo.
- The judge, only when `TYPESAFE_API_KEY` is set: gate hints for the scribe, notes on directives,
  routing and triage on dispatch and on a subagent's report, and a capsule `check:` line for an
  open task a turn seems to have finished. Without the key nothing changes.
- The dispatch wrapper records the launch, the lane's usage and its triage.
- Recording through the CLI only raises certainty; nothing breaks if you skip a record.

In Claude Code and Antigravity, and in any lane `hippo dispatch` launched, `hippo` is on PATH.
**In a Codex main session it is not** — resolve `../../bin/hippo` relative to this SKILL.md
into an absolute path.
