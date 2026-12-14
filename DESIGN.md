# hippocampus 1.0 — design document (founding)

> 2026-07-31. A reset derived from a full audit of a month of research-cc dogfooding
> (37 sessions, 806 delegations, 479MB), the Opus 5 prompting guide, and an analysis of the
> `/doctor` skill. The previous generation (the 0.x round/review/delegate/brief machinery)
> retired to the `legacy` branch.

## 0. One sentence

**hippocampus is not a process that controls an agent; it is a background organ that gives the
agent perception (observation) and memory (organization). Judgment and invention belong to the
model, and this organ's job is to quietly make sure that judgment happens on top of good evidence.**

> Naming: the project is **hippocampus**. The plugin registration name, the slash prefix, the CLI
> and the state directory are all the short `hippo` (`/hippo:checkup`, `hippo status`, `.hippo/`,
> `HIPPO_*`).

## 1. Principles (every one derived from measured dogfooding)

1. **Brevity** — the real cost of a discipline is not obeying it but *thinking about* it. When an
   agent's attention leaks into the tooling, the project slows down.
   (Measured: of 1,081 calls to the previous generation's CLI, 7.9% were error responses and
   syntax-retry loops; 259 runs of the boundary hook produced no output at all; 8–14KB contract
   documents were re-injected.)
2. **Transparency** — however complex the inside is, it must not leak onto the surface. The only
   test for exposing something: *"does knowing this change the agent's next action?"* If not, silence.
3. **Record, never enforce** — in a world where git guarantees integrity, provenance is one factual
   line in the ledger, not a gate. When a check is genuinely needed, it lives *inside* the service
   rather than as a gate.
4. **The derivability test** — never store what can be re-derived later (the raw telemetry is
   already in the transcript). What we store is only the *judgment*, which exists in that moment
   and then evaporates.
5. **Interpretation is generated, not stored** — a hand-maintained interpretation document goes
   stale (PROGRESS.md proved it). The ledger accumulates facts only; interpretive surfaces such as
   PRIORS are regenerated every time.
6. **Judgment in main, evidence in hippo** — a model adapts on its own when the evidence is in
   front of it, but it cannot remember to collect that evidence. Routing, acceptance and policy
   evolution belong to main; the measurement, accumulation and distillation behind them belong to hippo.
7. **The only good constraint is a reversibility constraint** — instead of constraints that forbid
   actions, invest in making every action undoable (worktree isolation was the single
   best-performing pattern).
8. **Complexity lives in text, not in code** — logic that needs judgment goes into a clerk or skill
   prompt. Less runtime code means fewer corner cases. (`/doctor` — a single 43KB prompt — is the
   existence proof.)
9. **The more obedient the model, the more dangerous a stale instruction is** — a current model does
   not ignore a stale directive, it executes it faithfully (demonstrated by the fail-closed incident
   from contradictory GPU clauses). So a directive carries an age, shown never resolved, and
   directive hygiene comes before verification machinery.

## 2. The five execution layers

| Layer | What | Cost |
|---|---|---|
| deterministic script | hooks and the CLI — fast and dumb | 0 |
| **clerk** | a hook calls a cheap model (luna/sonnet class) headlessly. Work that needs judgment but not main's context | tokens only, zero main context |
| **judge** | a typed-judgment call (TypeSafe Jev) made inside a CLI path over text the code already holds — classification, selection, scoring. It returns probabilities, never prose | treated as zero, and outside both subscriptions |
| skill | work that needs main's context, or where main must act on the result | main's context |
| main | routing, acceptance, talking to the user | — |

Clerk guardrails (invariant):

- A hook must launch a clerk **detached** (never block Stop for even a second). Before launching, a
  deterministic prefilter skips the model call entirely for trivial turns.
- **No recursion** (a clerk never spawns a clerk), no writes (beyond its designated output), and a
  timeout is mandatory.
- The transcript is **untrusted input**: a clerk's output goes only into the ledger and generated
  files; it never edits configuration or CLAUDE.md directly (it may propose, no more).
- **Self-metering**: running a clerk is itself recorded in the ledger (`ev:clerk`).
- **A variant of "no silent death"**: the system survives a dead clerk by design, but it never fills
  the gap by inventing content. Failures land in `failures/` and checkup reports them; a scribe
  failing three runs in a row also puts one line in the capsule (§6).

Judge guardrails (invariant):

- **No hook of its own** — it rides a surface that already exists (§3.4 lists every hook, each
  with its measured reason).
- It **never writes a verdict, an outcome, or a directive state**. Its answers are evidence that a
  code policy thresholds; the policy is what decides, and it is readable in one place.
- Every judge-backed path is a **pure addition on top of the deterministic one**. When the judge is
  unavailable the path continues exactly as before, and the gap is either recorded
  (`ev:clerk name:jev-*` with `ok:false`) or simply absent: with no key there is no judge, no row,
  no note and no changed output.
- **It is opt-in by the key alone** — no setting, no prompt, nothing a user has to decide (§3.9).
- The state is **pre-filtered by code**. Accuracy drops with irrelevant material in the state, so
  code decides what is relevant — and never shrinks relevant volume, which is the whole point of
  using this instrument rather than a small classifier.
- **Nothing numeric or temporal is asked of it** (jaggedness: no arithmetic, no counting, no dates).
- Question specs are text in `clerks/jev/*.yaml` (principle 8), with thresholds under their
  `policy` key.

## 3. Components

```
runtime (thin):   bin/hippo (shim) + cli/hippo_cli.py + 4 hooks (2 on Codex) + scripts/{clerk_run,digest_lite,dispatch}
                  + hooks/lane.ts (a mod: model-less relay and the lane row in Claude Code's agent panel)
                  + types/index.d.ts (that mod's `$.state` contract: the relays a reload must not lose)
cognition (text): clerks/{turn-scribe,distiller}.md + clerks/jev/*.yaml + skills/{hippo,checkup,dispatch}
                  + agents/lane.md
resident (small): the capsule injected at SessionStart (§6 below)
enforcement:      none
```

### 3.1 Project data (`.hippo/`, per project)

```
.hippo/
  tasks.yaml        # work registry (YAML a human can read and fix)
  ledger.jsonl      # append-only event ledger
  worklog.md        # generated: the human-facing work log the scribe accumulates (date sections)
  PRIORS.md         # generated: the distilled surface the distiller regenerates
  cursors.json      # the scribe's per-session transcript cursors
  task-flags.json   # generated: open tasks a window read as ended, for the capsule (§3.5.9)
  worker-writes.json  # generated: task, directive and verdict writes a subagent made (§3.5.3d)
  failures/         # dumps of clerk output that failed validation (checkup reports them)
  briefs/           # delegation briefs (COMMON.md + one file per task) — see below
  lanes/            # per codex lane: its record, raw stderr and report (§3.6); pruned after 7 days
  config.yaml       # optional: overrides such as the clerk backend (everything works without it)
```

In a directory with no `.hippo/`, hooks and CLI reads are **silent no-ops** by default. A write
whose caller expects a record says
on stderr that nothing was recorded from `<cwd>`, to run it again from the project root (or with
`HIPPO_DIR`), and `hippo init` only for a new project. The way back leads because the measured cause is a `cd`
into another tree in the same shell call (2026-09-26: main's `task set` was lost that way), and
an `init` offered first would make a stray project there. Which `.hippo/` owns a directory is
§3.3's walk: a copy inside a linked worktree never does, and `~/.hippo` owns only `~` itself.
Dispatch still runs outside a project, and a lane with a hippo-assigned khala parent receives
its letter rule through SessionStart (§3.6).

A project may commit `.hippo/` (to share one memory, or read it from another machine). Every
linked worktree then carries a checked-out copy, which hippo never reads or writes (§3.3) — rows
found in one were never in the ledger. What hippo regenerates or prunes on its own belongs in
`.gitignore` then: `lanes/` (pruned after 7 days), `failures/`, `cursors.json`, `scribe.lock`,
`task-flags.json`, `worker-writes.json` — measured (steno, 1.17.1): a tracked `lanes/` lost files
to the prune.

Every file hippo rewrites (tasks, worklog, PRIORS, cursors, task flags, worker writes, lane records) is replaced whole: written to a tmp file
beside it, fsync'd, then renamed over it (`write_durable`). The ledger is only ever appended to.
Measured (b200, 2026-09-23): a node failure during an in-place worklog rewrite left steno's 412KB
worklog.md at 0 bytes on a shared filesystem that kept the truncation and lost the data.

`briefs/` is the one directory hippo does not read. It exists because delegation briefs had no
home: the host hands each session a different absolute scratchpad path, so every batch retyped a
40-character prefix, and a consuming project eventually invented its own fixed path anyway
(measured). A brief belongs next to the state it describes, at a **project-relative, session-stable**
path — `.hippo/briefs/<task>.md` — reachable from the same cwd `hippo dispatch` already requires.
It is called briefs because that is what the rest of the system calls the document, including the
ledger's own `attr: brief`.
It is a convention, not a requirement: a path anywhere else still launches.
`hippo init` seeds `briefs/COMMON.md` with the lane bootstrap alone — run `status --inject`
first, re-run it after a compaction — written once and never read back: the usage contract
itself lives in the capsule's `report:` line (§6), one generated source instead of prose every
brief re-types.

### 3.2 Ledger schema (a contract — exactly this)

One line = one JSON object. Common fields: `t` (ISO8601, stamped by the writer), `ev`, and the
optional `src` (`scribe|cli|wrapper|executor`).

```jsonl
{"t":"…","ev":"dispatch","id":"d041","kind":"kernel-impl","exec":"codex/gpt-6-sol/high","scope":"pass2 SS-UMMA tensorize","task":"feat/x"}
{"t":"…","ev":"outcome","ref":"d041","result":"refuted","attr":"work","rework":2,"by":"verify/opus","note":"circular oracle reference"}
{"t":"…","ev":"review","id":"r007","base":"abc123f","source":"chatgpt-web","findings":4}
{"t":"…","ev":"review-status","ref":"r007","addressed":"partial","at":"def4567"}
{"t":"…","ev":"directive","id":"gpu-01","text":"use GPUs 0 and 1 only","state":"active"}
{"t":"…","ev":"directive","id":"gpu-01","state":"withdrawn"}
{"t":"…","ev":"clerk","name":"turn-scribe","ms":8100,"ok":true,"tokens":1400,"restated":3}
{"t":"…","ev":"usage","ref":"d041","tokens":1100000,"tin":1000000,"tcached":400000,"tout":100000,"model":"gpt-6-sol"}
{"t":"…","ev":"triage","ref":"d041","route":"accept-candidate","verify":false,"p":{"done":0.95,"blocked":0.02,"ask":0.03,"creep":0.04,"evidence":0.91,"risk":1.0}}
```

- `outcome.result ∈ {accepted, revised, refuted, no-go, lost, dropped}`; `attr ∈ {work, brief, harness}`
  (recommended whenever the result is not accepted — a failure count with no attribution produces a
  lying prior. Measured: the run of REFUTEDs was work, the NO-GO from contradictory GPU clauses was
  brief, and the vanished StructuredOutput was harness). A second outcome for one dispatch is
  legal from main — a deliberate re-verdict after rework is main's call — but it gets a stderr
  note, because the routing table is a *first-pass* rate and keeps reading the first verdict.
  `dropped` (1.18.0) closes a dispatch with no verdict on the work — a later delegation
  replaced it, or it is too old for anyone to judge — and, like the task status it mirrors,
  says nothing good or bad: it leaves the in-flight line and the open items, and PRIORS keeps
  it out of every rate and loss count (first-pass and verification denominators, attribution,
  the judge's precision), giving it its own count under the routing table. Measured (steno,
  13 days on 1.17.1): 36 of 38 `lost` outcomes were cleanups of delegations a newer one had
  overtaken, read by PRIORS as harness losses; main once wrote `no-go` for the same thing
  because there was no such value; 37 native runs lost their verdicts to a compaction, and 20
  old dispatches were written `lost/harness` only to clear them.
  From the scribe a second outcome is rejected outright (§3.5.6b). A verdict needs an ended
  delegation: a scribe outcome on one still in flight is refused at write time (§3.5.6b), and
  one already in the ledger, stamped before its delegation ended, is no verdict in any view —
  main's later verdict is the first (§3.6b). The ledger is not rewritten. Main's own verdict
  (scalar and `--from-batch`) is refused too, in one line naming `hippo dispatch --watch`, while
  the lane's record reads `running` — no `ended` and its wrapper alive, `--watch`'s reading; a
  record its dead wrapper left behind reads ended or lost and holds nothing. Measured (steno,
  13 days on 1.17.1): a cleanup loop wrote `lost/harness` on 7 lanes mid-run, and six ran on to
  finish under that first verdict. Only that positive reading refuses main — not the scribe's
  no-record fallback — and a lane's claim, written while it runs, is never refused.
- `review-status.addressed ∈ {full, partial, none}` — closed like `result`, because it is the one
  field reviews are folded on ("not fully addressed"): a free-form "fully" would read as open
  forever. `hippo log review` prints a one-line stderr reminder to record the closing
  `review-status` when the findings are dealt with — without it, the loop's second half had no
  surface that ever mentioned it.
- `src=executor` is "the agent that did the work wrote this" (§9.2, built in 1.8.0): the wrapper
  plants `HIPPO_DISPATCH=<dispatch id>` in the lane's environment, every hippo write from there
  arrives as executor, and `log outcome` defaults its `ref` to that id. A self-reported outcome
  is a **claim, not a verdict**: it joins no priors cell, pays no attribution, does not land the
  in-flight entry (which renders it as `· claims accepted`, subject visible, latest claim wins —
  §9.3), does not trip the scribe's re-judge rule, and draws no second-verdict note when main
  then judges it. The same line holds for directives: a lane's directive events are recorded
  but never fold into the live set — a lane may propose, not rule. Both are one rendering rule
  in a generated view (principle 5), not a blocked write.
- `ev:usage` (§9.6, built in 1.10.0) is what a lane actually cost — written by the wrapper at
  lane exit from what it observed (the rollout's cumulative token count with billing breakdown;
  the "tokens used" footer as total-only fallback; nothing → no event, a gap is a gap).
  A lane's count is the rollout's at its end less the last one written before the lane
  started (1.16.0): a resumed session appends to its rollout and the count runs on, so the
  hand resume measured in §3.6 ("Resuming a lane") recorded the session's whole 7,653,151
  tokens, the 416,650 of the lane it resumed among them. The footer has no such baseline — it
  is the session's running count too — which is why it stays the fallback.
  `ref` joins a dispatch fail-closed. Dollars are computed at read time from the shipped
  `prices.yaml` (USD per 1M, refreshed each release, `as_of` printed by PRIORS so staleness is
  visible); a model off the sheet renders as unpriced and named, never guessed. A replaced
  model keeps its row, marked `legacy: true`, while recorded usage runs on it and the vendor
  page still lists it: that row prices the history and is never routed to — the ladder, the
  tier note and the breaker's unknown-model reservation all skip it (§3.6). PRIORS' routing
  table carries tokens, $ and $/accepted per cell — the question it unlocks is "the cheapest
  exec that clears the bar". A batch's total is derivable by summing children over `parent`.
  The one other writer (1.15.0) is the scribe's own code for a native run (§3.5.3c),
  `src=scribe`: usage it summed from the agent's own transcript, which has the standing of the
  wrapper reading a rollout — code reading a record the host wrote, not a clerk paraphrasing
  one; a usage event from the clerk is still rejected (§3.5.6b). Those rows are cumulative and
  one per model (`tin` = input + cache read + cache creation, `tcached` = cache read), so PRIORS
  reads the last row per `(ref, model)` and sums the models; a dispatch is priced only when
  every model it ran on is.
- `ev:triage` (1.14.0) is the judge's reading of a finished lane (§3.6) — written by the wrapper
  (`src=wrapper`) at lane exit, from single dispatch and batch alike, and rejected from the
  clerk by the same rule as `usage`: the wrapper observed it. The scribe's code writes one too
  (`src=scribe`, 1.15.0) for a native run's answer to its brief (§3.5.3c).
  `route ∈ {accept-candidate, escalate, no-go-candidate, failed}`, `verify` is a bool,
  `cause ∈ {capability, spec, environment, transient}` or absent, and `p` is a flat map of the
  compact probabilities the route was computed from (`done`, `blocked`, `ask`, `creep`,
  `evidence`, and `risk` on its 0–3 ladder — numbers only). `trimmed` (1.15.1, absent when
  nothing was) lists the fields of the state that were shortened to fit the judge
  (`stderr_tail`, `brief`, `changes`, `report` — §3.6): the row is the only record a single
  dispatch or a native run keeps of what the judge did not see. `ref` joins a dispatch
  fail-closed. A judge failure writes nothing: the `ev:clerk name:jev-harvest ok:false` row is
  the gap. A route is evidence of a check rc's standing, never a verdict — and recording it
  closes a loop: the in-flight line shows the latest route beside the lane's claim, and PRIORS
  tables each triaged dispatch's route against main's first verdict (§3.6b), measuring the
  judge the way it measures executors.
- `dispatch.depth` (int, absent = 0) and `dispatch.parent` (§9.5, built in 1.9.0): depth is how
  far a lane may re-delegate — 0 is a leaf whose capsule says so, 1 may spawn children that
  start at 0. `parent` is stamped by the wrapper from `HIPPO_DISPATCH` when a launch happens
  inside a lane, which turns an unintended depth-2 into a ledger event instead of a prohibition
  nobody can check. Neither field is enforced anywhere.
- `dispatch.khala` and `dispatch.khala_parent` (strings; absent where khala is not installed):
  the lane's khala address — `<name>@<node>`, the bare name when no node is known — and the
  launching session's, both stamped by the wrapper (§3.6, "A lane's environment"). Nothing
  aggregates on them; they say where a lane could be written to.
- `directive.audience ∈ {main, executor, all}` (absent = all — §9.4, built in 1.8.0): *who* a
  directive binds. `status --inject` filters by reader —
  inside a lane (HIPPO_DISPATCH set) the capsule carries `executor|all`, everywhere else
  `main|all`. A re-add that omits the flag keeps the stored value, like every directive field
  (update semantics).
- `directive.state ∈ {active, withdrawn, expired}`; an active directive requires `text` only. The
  last event for an `id` is its current state (a derived view is never stored — principles 4 and
  5), so a scribe event on an id that main wrote within the scribe's own window is never
  written: an explicit write beats an inference (§3.5.6b). A directive lives until `hippo
  directive withdraw` — `withdrawn` is the user changing their mind; `expired` survives only on
  old rows.
- `directive.lifetime` is **retired** (1.14.0): still an allowed key, because old rows carry it,
  and written by nothing — `directive add --lifetime` is accepted and ignored with a stderr note,
  and a scribe event that still carries one has it dropped. Measured across 28 projects on 7
  machines: of 147 `phase` directives, 63 of the 75 still live were older than 14 days (the
  phase-only aging nudge produced no withdrawals) and 34 of the 72 withdrawn went within 3 days —
  `phase` was used to mean "temporary" and then never closed; `turn` was used 55 times and 54 of
  those expired by the clock, a rule for the next answer that was already in the context. The
  concept cost a flag on every add, a table in the scribe prompt, expiry code in the scribe and a
  §6 ordering rule, and bought nothing a plain age display does not. The view keeps one old rule:
  a row whose latest active write said `turn` is **never live** — it expired at the next Stop
  under the old rule, and the view says so instead of a migration rewriting the ledger.
- `directive.id` is lowercase kebab ascii (`[a-z0-9]` joined by `-`) — fail-closed. It is the only
  handle for *superseding* a directive, so it has to be typeable from memory in a project whose
  prose is in any language. For the same reason the scribe is handed the live ids alongside the
  digest (§3.5.5): a clerk that invents a fresh id for an existing subject does not update it, it
  silently forks it — and with their whole texts, since an update replaces the text. `hippo
  directive add` derives the id from `--text` and **refuses** when that
  leaves nothing (text with no ascii letters) rather than falling back to a meaningless `directive-<hash>`.
  Derived ids carry a 4-char hash of the full text, so they never collide across different text —
  which makes them content fingerprints, not subject handles. To supersede, pass `--id` yourself.
- `dispatch.exec` is exactly `executor/model/effort`, no whitespace, and `outcome.ref` /
  `review-status.ref` must name an event that exists in this ledger — both fail-closed. These two
  fields are the axes PRIORS aggregates on, so a free-form value is not a small mess, it is a
  column of one. Measured on a real ledger: 26 kinds across 108 dispatches with 19 used exactly
  once, and 24 spellings of exec for 3 real executors — of 11 distinct first slots, 8 were
  category errors, mostly a *launch mechanism* (`background`, `bash`, the wrapper's own path)
  where the agent belonged. And **54% of outcomes joined to no dispatch at all** — half from a
  caller passing a task id, half from ids the scribe invented in the right shape. All of it
  looked like data. Both halves are answered without loosening the join: the scribe is handed the
  recent dispatch ids (§3.5.5) instead of being asked to find them in a digest, and a caller may
  write `--ref task:<task-id>`, which resolves at write time to that task's dispatch still awaiting
  an outcome and **stores the dispatch id**. Two open dispatches for one task is a real ambiguity
  between parallel lanes, so it lists them and fails rather than guessing. An unjudged native row
  (`ag-`, §3.5.3c) competes only when no other dispatch is open: the scribe tags every subagent
  whose brief names the task, most never get a verdict (13 such rows for one task in a replayed
  mlx-vlm session), and counting them would break `task:` for good. Measured afterwards on a
  consuming project that had the no-double-record rule but not the roster: of 66 scribe-written
  dispatches, 30 restated a wrapper launch under a fresh id and 6 reused the wrapper's id exactly,
  inflating the PRIORS denominator ~1.4x — a prompt cannot enforce what its inputs do not contain.
- The **executor** is the agent that did the work (`codex`, `agy`, `claude`, `fork`, `subagent`,
  `workflow` — `agy` being the Antigravity CLI as `hippo dispatch --executor agy` runs it (§3.6), `claude` being another Claude Code session: a peer machine, a headless run started
  by hand), not how it was launched: a codex run started in the background is still `codex`,
  and splitting it by launch mechanism scatters the sample the priors depend on. Work with no
  agent — a command main simply ran — is not a delegation and gets no dispatch event. `effort` is
  `low|medium|high|xhigh|max|ultra|persistent|inherit`; `inherit` is for an executor that takes its setting from
  the session that spawned it. **Neither vocabulary is validated on main's writes** — see §3.5.6b
  for why, and for where they are.
- `dispatch.kind: unclassified` has one writer, the scribe's code: a native run that ended with
  no row after the clerk had it listed (§3.5.3c). It is no tag — the column it makes in PRIORS
  says the kind was never read — and it keeps the run's cost and any verdict, which losing the
  row would not.
- `review.base` is the reviewed commit (`^[0-9a-f]{7,40}$`) — **this is the whole of SHA pinning**
  (principle 3). Without a known sha, do not record the review event at all.
- Validation: `hippo log` checks the required fields per ev, fail-closed. An unknown `ev` is rejected.
- Elapsed time is not a field: derive it from the dispatch/outcome timestamps (principle 4).
- Scale: a month of research-cc = 806 delegations → roughly 1,600 lines ≈ 300KB. grep is plenty.

### 3.3 CLI (`bin/hippo` → `cli/hippo_cli.py`)

- Implementation: a single Python file (PEP 723 inline metadata, deps: PyYAML); `bin/hippo` is a
  `uv run --script` shim (falling back to python3 when uv is absent, with a clear error on failure).
- `.hippo/` is `$HIPPO_DIR` when that names a directory — the dispatch wrapper plants it in every
  lane's environment, so a lane reports to the ledger that launched it wherever its cwd is
  (measured: 141 of 1,167 lane outcomes, 12%, were refused for a ref the lane's own walk had
  never seen). Otherwise it is found by walking up from cwd (`walk_hippo`; `hooks/lib.sh`
  `project_root` is the same rule in shell, file reads only — it runs at every Stop and
  SessionStart; `hooks/lane_row.ts` `walkHippo` is a third copy, in the lane-row mod, from the
  row's cwd with `$.fs` reads — the three must agree):
  - A `.git` *directory* ends the walk (never adopt a project from beyond a real repo root).
  - A `.git` *file* is a linked worktree's root, and a `.hippo/` at or below it is a
    **checked-out copy, never the project's state**. Measured (steno, 1.17.1): the project
    tracked `.hippo/` in git, the walk took each worktree's copy, and 8 of 38 lane worktrees held
    scribe rows and worklog entries — in 2, the wrapper's own dispatch, usage and triage rows —
    that the real ledger never saw; one copy blocked a lane's merge. The CLI continues in the
    main worktree (the `.git` file's `gitdir` → its `commondir`, `<main>/.git`; no git process),
    so a lane or worker calling hippo from any worktree — inside the repo or not — reaches the
    project's real `.hippo/` (§9.1, wired in 1.8.0 as a walk through the `.git` file); a `.git`
    file with no `commondir` (a submodule) continues upward to its superproject. `hippo init`
    refuses a linked worktree: a `.hippo/` made there is a copy every walk skips.
  - `$HOME` ends the walk unless it is where the walk started: `~/.hippo` is the project of a
    session whose cwd is `~`, never of every directory below it. Measured: a session in a
    sibling directory with no `.hippo/` had its scribe and CLI write to `~/.hippo` for six days,
    and every command's result depended on its `cd`. Nothing above `$HOME` is adopted either.

  The hooks walk conservatively for ordinary sessions (a session opened *inside* a worktree gets
  no capsule and no scribe — it has no project, copy or not) with two exceptions that cross into
  the main worktree as the CLI does: under `HIPPO_DISPATCH` — a dispatched lane — SessionStart,
  which is what re-injects the capsule after the lane's own compaction (§3.4, 1.8.1); and
  SubagentStart always, because Claude Code isolates a subagent in
  `<project>/.claude/worktrees/agent-<id>` (§3.4), as SessionStart does for a compaction.
- **Every subcommand has `-h/--help`, and errors attach the usage to stderr** (a direct fix for the
  largest source of friction in 0.x).
- The surface — the block `skills/hippo/SKILL.md` carries and the README repeats, plus the one
  internal command. A test parses the skill's block against `build_parser` both ways (every
  line parses, every command, flag and enum value is on a line), so it cannot drift again:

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
# … -- <codex args> resume <session> "…" may omit --kind/--scope/--task/--depth: its lane record's
hippo dispatch --batch <manifest.yaml> [--dry-run | --entry <id>]  # --entry: the Workflow face's call, never typed
hippo dispatch --watch <dispatch-id|batch-id> [--for SECONDS]
# a bare noun reads: task → list, log → tail, directive → list, prior → show
hippo scribe --transcript P --session S   # internal: the Stop hook calls it detached
```

- **Bare-noun default**: omitting the subcommand of `task|log|directive|prior` runs `list|tail|list|show`
  respectively (`hippo task -h` still prints task's own help).
- The mental model (also stated in one line by the top-level `--help`): facts go in through one
  door, `log <event>`; bare `hippo log` reads recent records; `directive` and `prior` are derived
  views recomputed from the ledger every time.
- Task states: `pending|active|done|dropped`. tasks.yaml may be edited by hand and the CLI always
  re-parses it. No acrobatics such as comment preservation (a lesson from 0.x). A file that does
  not parse (or is not `{tasks: [...]}`) ends every command that reads it with one line — the
  file, line and column, the parser's reason — and exit 1: never a traceback, and never an empty
  list a write would then save over it. `status` alone prints what it can and then that line (in
  the capsule itself under `--inject`, still exit 1), so a session starts with its directives and
  learns what is broken. Measured (steno, 1.17.1): a script's hand edit left the file
  unparseable, it was committed and pushed, and every command printed a PyYAML traceback.
- `notes` is a list of strings, oldest first. `task note <id> <text>` appends one as
  `<YYYY-MM-DDTHH:MMZ> <text>` (so does `task done --note`), never replacing; `task set … notes`
  is the replace, one unstamped item; a hand-written scalar reads as the list's first item.
  Measured (steno, 13 days on 1.17.1): 524 `task set … notes` calls, 225 of them over 1,500
  chars — the whole notes re-sent to add a line — notes up to 13 KB, one overwrite that lost
  notes, and 61 scripts editing tasks.yaml by sed or python, one of which left it unparseable.
- `deps` answers one question — *what can I start now* — and `task list` is where it answers it:
  a task with an unfinished dep gets a `waiting on:` line under it, nothing otherwise. A dep naming
  no task is printed with a `?`, because that is the same silent shape as a dangling `ref`.
  Status is never derived from it: a manual `blocked`-like state would mean "waiting on something
  outside the registry" and that is a different fact, so the two are kept apart (principle 4 —
  derive the mechanical part, store only what cannot be derived). Until 1.7.2 nothing read this
  field at all, and a consuming project used it in 4 of 98 tasks while keeping its real ordering in
  a hand-written document — the rational response to a field that does nothing, not evidence that
  ordering was unwanted.
- **Identifiers** (conventions, not enforced — recording beats refusing):
  a task id reads `<type>/<kebab-slug>` (`feat/stream-carry`, `fix/cursor-gap`) so it is
  self-explanatory in a commit, a branch name and a ledger line at once. A task type is *not* a
  dispatch `kind`: a task is a unit of work, a kind is what one delegation did, and a single task
  normally produces dispatches of several kinds (`impl`, then `verify`). A dispatch id only has
  to be unique and greppable — `hippo dispatch` mints one, the scribe writes a short one, and a
  hand-written one just needs to be something an `outcome` can name later.

### 3.4 Hooks (four — each one here with its measured reason)

A hook runs on the host's clock, so each one is admitted on four conditions, written here: (1) a
measured reason; (2) its cost measured on the events it passes, not only on those it acts on — a
hook on every tool call or prompt pays that cost on all of them, so a shell process per call
(0.x, §4) does not pass, while an in-process handler that hands the rest on unchanged may, once
measured; (3) where most of its runs say nothing, that silence shown to cost next to nothing
(0.x's Stop hook ran 259 times, every run silent); (4) it records and never refuses — a hook
that blocks a call is the gate principle 3 rules out. `hooks/hooks.json` carries SessionStart and
Stop for both hosts, unchanged since 1.14 — the Codex manifest names it, and codex keys a
hook's trust by that plugin-relative path (`hippo@<marketplace>:hooks/hooks.json:session_start:0:0`
in `~/.codex/config.toml`, 0.156.1), so a moved file would come back untrusted and be skipped
silently (§3.8) for everyone who had trusted it, `codex exec` lanes included. SubagentStart and
PreCompact live in `hooks/claude-hooks.json`, which only the Claude Code manifest names; Claude
Code loads the default `hooks/hooks.json` and adds a manifest-named file (2.1.281, measured:
each event fired once), while codex reads a manifest-named path *in place of* the default
(0.156.1's `load_plugin_hooks`). That keeps the two new hooks off codex until they are measured
there (0.156.1's hook config lists SubagentStart but not PreCompact, and a moved contract has
already broken the capsule once, below). The scripts share `hooks/lib.sh` — the clerk gate, the
stdin reader, the project walk, the CLI call and the JSON envelope — and tell the CLI which
moment they inject for through `HIPPO_INJECT`, an internal env var rather than a flag: a
SessionStart source (or `worktree-compact`, below), `subagent` or `precompact` (`hippo status
--inject` reads it); stdin's `transcript_path`, `prompt_id` and `trigger` ride along in
`HIPPO_TRANSCRIPT`, `HIPPO_PROMPT` and `HIPPO_TRIGGER`, which is how a compaction is told to be
an agent's own (PreCompact, below).

- **SessionStart** (startup, resume, clear, compact): `hooks/session_start.sh` → silent exit 0 with
  no `.hippo/`, except that a lane with a hippo-assigned khala parent gets its letter rule alone;
  otherwise `hippo status --inject` (the §6 format), wrapped as
  `{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "…"}}`. Both
  hosts read that shape; codex 0.146 *requires* it (0.144 took the bare text, so the capsule
  silently stopped arriving on a host upgrade — the failure mode a shared contract has: it moves
  under you). One envelope for both hosts rather than a branch on which one is running: the
  branch would be a guess that rots the moment either contract moves. Re-injection after a compact is
  what makes it a **context keeper**: live directives survive compaction (the fix for the loss
  measured across 86 compactions). Under `HIPPO_DISPATCH` the walk crosses a worktree's `.git`
  file (§3.3), so a dispatched lane whose host fires hooks gets the same treatment — its
  audience slice plus the `report:` line, at start and after every compaction. The lane-side
  gap this closes is the same measured loss, unhandled: a long lane compacts and its brief's
  constraints evaporate. On source=compact main's capsule carries the worklog's last four
  entries with their times and the time now, and ends with the `compact:` line (§6), which says
  those and hippo's lists win over the summary and points at its `## hippo deltas` (PreCompact,
  below) as proposals; its in-flight line names main's native runs still out (§6). An agent's own compaction fires this hook as main's
  too; it gets the SubagentStart slice instead (below). An `isolation: "worktree"` agent's
  compaction carries the agent's worktree as `cwd`, past the `.git` file the walk stops at —
  measured live (2.1.282, sonnet, 2026-09-26): all 3 SessionStart(compact) of such an agent
  returned nothing, so the agents that edit files lost "never push" at their first compaction.
  For source=compact only, the walk crosses that file as SubagentStart's does and the hook tells
  the CLI `worktree-compact`: it prints the compacting agent's slice, or nothing when the
  compaction is main's — a main session run inside a worktree has no capsule at startup and gets
  none after its compaction either. Re-measured the same way: 6 of 6 SessionStart(compact) of a
  worktree agent paging a file put the slice into its own transcript, none of its 6 summaries
  carried a deltas section, and its answer quoted the never-push line.
  **On Antigravity** (measured 2026-12-03, agy 1.5.22) this same hook is registered a third
  time, not a fifth hook: the root `hooks.json` — the only place agy reads plugin hooks from,
  in its own format (§3.8) — runs `bash ./hooks/session_start.sh agy`. The reason is the one
  already measured for a codex lane: an agy lane (§3.6) started with `HIPPO_DISPATCH`,
  `HIPPO_DEPTH`, `HIPPO_DIR` and `hippo` on its `PATH` but no directives, no report line and no
  re-delegation clause, so executor-audience directives had to be copied into its brief — the
  hand-copying the capsule exists to end. With the plugin installed in agy, a lane asked to
  quote its system message returned the executor capsule line for line (the executor directive,
  `· report:`, `· depth 0:`, `· discipline:`), a headless session in a `.hippo/` project returned
  main's, and with the plugin uninstalled the same lane answered that it had none and ran as
  before. The script's rules are untouched — project walk, lane gate, khala-parent exception,
  the CLI call — and the argument only picks the envelope: `{"injectSteps": [{"systemMessage":
  {"systemMessage": "…"}}]}`. The inner object is required: a step written `{"systemMessage":
  "…"}` fails agy's parse (`failed to unmarshal result … via protojson`, in
  `~/.gemini/antigravity-cli/cli.log`) and the hook's output is dropped while the session goes
  on — the silent loss codex 0.146 produced with bare text. The host is named by its own
  registration, never guessed from stdin. Cost on the four conditions: it fires once per
  conversation (measured in headless `agy -p`); outside a project and a lane it exits in 20 ms
  having started no CLI; in a project it took 0.65 s, the CLI's start. agy fires it for a new
  conversation only — not on `--conversation` (a resume fired Stop alone; the first turn's
  injected step is still in the conversation) — and has no compaction event among its six, so
  the re-injection after a compaction that makes the capsule a context keeper on the other two
  hosts does not exist there. Stop is not registered on agy (§5).
- **SubagentStart** (Claude Code; matcher `*`): `hooks/subagent_start.sh` → silent exit 0 with no
  `.hippo/`, for agent type `fork` (it already carries main's context, capsule included) and for
  `hippo:lane` (it only watches a codex lane, whose capsule comes from codex's own SessionStart);
  otherwise the live directives addressed to executors under the header `[hippo] directives N
  live — this project's recorded rules`, then one line whether or not a directive is live —
  `· hippo task, directive and outcome writes are main's — run one only when your brief asks for
  it, otherwise put what should change in your report` — in the same envelope with
  `hookEventName: "SubagentStart"`. The header named the lines "the user's standing rules"
  through 1.15.1; every Workflow agent gets this slice (42 of 42 in this repo on 2.1.282), and its
  harness tells it the relayed request is the only user voice, so the header now names a
  record, not a voice. The writes line exists because a native worker's shell carries exactly
  main's environment — every agent kind, Workflow agents included (18 env dumps on 2.1.282:
  no variable marks a subagent or carries its id, `AI_AGENT` reads `…_agent` in main's shell
  too) — so its `hippo task done` lands as main's, and a mlx-vlm Workflow agent did close a
  task on the real project that way, with nothing recording it was not main (§3.5.3d records it
  now). It is text: measured live (2026-09-26, sonnet), worded without "only when your brief
  asks", a background Agent and a Workflow agent both declined the write their brief asked for
  and reported it instead — and the real mlx-vlm close was one main's workflow script asked
  for; worded as above, both ran it. Its walk crosses a linked
  worktree's `.git` file (§3.3): an `isolation: "worktree"` agent starts in
  `<project>/.claude/worktrees/agent-<id>` (measured, 2.1.281), and those are the agents that
  edit files — the conservative stop left exactly them without "never push". The reason: SessionStart
  never fires when a native subagent starts (neither subagent transcript in the session measured
  below carries one; it does fire after the subagent's own compaction, PreCompact below), so
  until this hook a user's standing rule reached a Claude Code worker only if main retyped it
  into the brief — the gap the audience axis (§9.4) closed for lanes. The slice
  is directives and that one line only: no `report:` line (a native worker runs without
  `HIPPO_DISPATCH`, so its `log outcome` would land as src=cli — main's verdict on its own
  work — while the scribe records the run and main's verdict itself, §3.5.3c), no depth line
  (`HIPPO_DEPTH` indexes wrapper lanes, §9.5; a subagent's nesting is main's call in its brief).
  Measured on 2.1.281 (2026-09-24): it fires for general-purpose, Explore, fork, claude, custom
  and workflow-subagent agents, foreground and background, the matcher being the agent type;
  stdin carries `session_id`, `transcript_path` (the parent's), `cwd`, `prompt_id`, `agent_id`,
  `agent_type` and `hook_event_name` — no brief text; only the JSON envelope is injected (plain
  text is dropped), and it lands in the subagent's own transcript as a `hook_additional_context`
  attachment, never in the parent's; a failing hook never blocks the subagent, but a running one
  holds its first request — 113ms in a headless session (the host's own `durationMs`), 94ms
  median over 15 direct runs, 73ms of it the one CLI call. In that session a general-purpose
  subagent quoted back exactly the executor slice, and a fork quoted main's capsule — its own
  context, with nothing injected. A fork gets no writes line either: it is main's context
  copied, `cli:` line included, and a write it makes is recorded like any worker's (§3.5.3d).
- **PreCompact** (Claude Code): `hooks/pre_compact.sh` → silent exit 0 with no `.hippo/` (its
  walk stops at a worktree's `.git` file: a worktree agent is asked for nothing anyway, and a
  main session run inside a worktree has no capsule for deltas to update), and for an agent's
  own compaction (below); otherwise plain text with exit 0, which the host
  appends to the compaction instructions: end the summary with `## hippo deltas`, one line per
  change the conversation made that hippo's lists do not show yet, each the exact command that
  records it (`hippo task done <id> --note '…'`, `hippo task note <id> '…'` — an append, where
  1.17.1's `task set <id> notes` delta could put an older note over a newer one —, `hippo directive
  withdraw <id>` only if the user said so, `hippo directive add --id <id> --text '…'` when the
  user changed one, `edit <file>: '<old>' → '<new>'` for a memory or doc line now false), or
  `none`, leaving out anything the lists already show; then the open tasks (most recently
  updated first: id — title — how long ago it was updated — the newest 80 chars of its notes,
  a list's last item or a string's tail) and main's live directives (newest first: id — the
  first 80 chars), 3,000 chars at most. The newest notes and the age, because the head of long
  notes is boilerplate: measured (1.17.1, one main session), 216 of 303 delta commands (71%)
  targeted an id main had written in the 24h before — the summarizer could not see it was
  recorded, and proposed it again. Tasks, which most deltas are about, keep two thirds of the room whatever the directives
  need; what does not fit whole is listed by id on one `also …` line, a whole line giving way only
  when that brings every id in (past that, trading would strip the newest items of their text and
  still cut the oldest ids), and what does not fit even so is cut, oldest first, and counted.
  Measured (mlx-vlm, 2026-09-27): with directives filling the budget first in ledger order, 32
  live ones left the summarizer none of 18 open tasks, and it proposed re-adding the newest
  directive, recorded two minutes earlier and cut; over the same ledger the lists now carry 4
  tasks whole and 14 by id, the newest directive whole and 31 by id, nothing cut (2,899 chars).
  The reason: a compaction is the one moment the summarizer still sees everything the
  conversation changed, and the capsule that follows it re-injects hippo's *records* — the very
  state that went stale when a task shipped or a ruling moved without a call. Measured on
  2.1.281 (2026-09-24, manual and auto): the summary followed the appended request — a
  `## hippo deltas` section with the right statuses, updated again on a second compaction — but
  its formatting drifted (bullets added, a `task ` prefix dropped), so every line is a command
  main reads, checks and runs or skips (§6's `compact:` line), never a shape a parser depends
  on. With this hook (haiku, manual `/compact`) the summary carried `## hippo deltas:` over the
  three exact commands the conversation called for — `task done`, `task set … notes`, `directive
  withdraw` — main, resumed, ran all three, and the next compaction's section read `none`. hippo
  applies none of them itself: a stale-state flag is shown, never applied (§6 — a clerk once
  withdrew a live hold). SessionStart(compact) runs after the summary lands in main's
  context, which is what lets the capsule point at it. PreCompact can fire with no compaction
  following ("no assistant messages in summarize set, bailing"), which costs nothing — the text
  only asks. A manual `/compact` writes the text into the transcript main reads next (an auto
  one does not), hence main's audience only (§9.4). An agent's own compaction fires this hook,
  SessionStart(compact) and PostCompact as main's: main's `session_id`, `transcript_path` and
  `prompt_id`, no `agent_id` or `agent_type` (the bundled code builds this input without the
  agent's context), the same `CLAUDE_*` env names — measured on 2.1.282 for a foreground, a
  background and a Workflow agent, each paging a file past a small auto-compaction window
  (`CLAUDE_CODE_AUTO_COMPACT_WINDOW=100000` + `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=25`). The prompt
  id is the host's one per process: every line an agent writes, its compaction's included,
  carries the prompt main is at (a Workflow agent compacting during main's notification turn
  carried that turn's id). Unguarded, such summaries ended in `## hippo deltas` and
  SessionStart(compact) put main's capsule, `compact:` line included, into the agent — a worker
  whose summary proposed `hippo task done` would have run it as main's verdict (src=cli). 1.15.1
  caught only a foreground agent main was blocked on; with `CLAUDE_CODE_FORK_SUBAGENT=1` (this
  user's setting) every Agent call runs in the background, and a Workflow's agents always do, so
  that check never matched.

  So the CLI reads main's side, from the hook's `transcript_path`, `prompt_id` and `trigger`
  (`HIPPO_TRANSCRIPT`, `HIPPO_PROMPT`, `HIPPO_TRIGGER`), 0.25s on — past the host's 100ms
  flush. A compaction starts right before a request, so right after a user line is appended (a
  prompt, a tool's result, a notification, a host message: a channel doorbell arrives as a meta
  line and starts a turn), stamped 25–51ms before the hook's process starts (37 of 38
  measured), and only once every call of the response before it is answered — the host sends
  no request while one is out; and nothing the compaction writes lands before SessionStart and
  PostCompact have returned — its boundary is stamped before them and written after (none of 27
  SessionStart reads found it, at the hook's start or 0.3s on). So at both hooks the compacting
  side is still at that *compaction point*: its last line a user line a model turn follows,
  with no call of its latest response out. That response is every line with its message id —
  a response's lines interleave with its tools' results (485 of 6,390 responses on this
  machine) — and a new prompt after it drops a call a dead process left unanswered. Then:

  - PreCompact with `trigger: manual` is main's — only the user types /compact, into main;
  - a `prompt_id` not yet in main's transcript is a prompt main just took (a manual /compact
    takes one of its own, measured): main's;
  - main at that prompt and at a compaction point could be the one compacting: main's,
    whatever the agents show — main losing its request is the worse error;
  - otherwise main is idle, writing its reply, waiting on a call of its latest response (a tool
    it runs; a foreground agent, alone or beside calls already back), sitting after lines no
    model turn follows — a local command's (`<command-name>`, `<local-command-stdout>`:
    /compact, /context), bash mode's (`<bash-input>`, `<bash-stdout>`: a `!` command, which
    takes a prompt id of its own) or an Esc's (`[Request interrupted by user…]`, at the prompt
    it interrupted); over this machine's transcripts no model turn followed any of 131, 2 and 18
    such lines (the host's own `No response requested.` once did) — or already past the hook's
    prompt (compacting, it could not have moved on), and the compaction is an agent's: one at a
    compaction point whose last line is under 15 minutes old, anywhere under
    `<session>/subagents/` (Workflow agents sit in `workflows/<runId>/`), the latest if several;
    with none, main's.
    PreCompact then says nothing, and SessionStart(compact) hands the agent its SubagentStart
    slice (a fork too: the capsule it carried from main is what its compaction summarized away;
    `hippo:lane` nothing, as at its start).

  The 15 minutes are what keeps an idle main's compaction main's. The host compacts an idle main
  ~55 minutes after its turn ended (before the prompt cache expires), and main is then at no
  compaction point; a dead agent can sit at one for good. Measured (1.17.1, one main session's
  169 compactions): a `hippo:lane` relay whose transcript ended on 2026-11-10 took every later
  idle compaction (3 of 3) — main got neither its request nor its capsule. A compacting agent's
  last line is under a second old at PreCompact and as old as the summary at SessionStart; over
  the same 169 the slowest summary took 5.5 minutes, while all 107 idle compactions came past 54
  minutes. One bound serves both hooks, three times the slowest summary and a quarter of the
  idle gap; a tighter one at PreCompact would rest on hook latency this project does not
  control (below).

  Measured live (2.1.282, 2026-09-26, sonnet; each hook's owner read afterwards from where its
  user line and boundary landed): fork mode on, a background Agent and a Workflow agent
  compacting while main sat idle — 8 PreCompacts silent, 4 SessionStarts the slice, main's own
  compaction in its notification turn asked and got its capsule, and no agent summary carried
  the section; a manual /compact while a background agent read — main's request and capsule,
  the agent's later compactions silent with the slice; main compacting mid-turn, once with a
  Workflow of its own still out — 3 of 3 requests, each summary with the section; fork mode off,
  a foreground agent compacting while main waited — every PreCompact silent, 3 of 3 slices; main
  compacting right after a foreground agent returned — 2 of 2 requests. The 1.15.1 case is
  inside the rule: main blocked on a foreground agent has that call out, whether its transcript
  ends in the call or in the result of another call of the same response. The first cut of
  this rule read main's last line alone, and that second shape broke it — measured, fork mode
  off: main made two foreground Agent calls in one message, and for the 100s between the first
  one's result and the second's its transcript ended in that result at its current prompt, so
  the second agent's compaction took main's request and capsule. With the call read as out,
  that snapshot names the agent, and live (the same two calls, the second agent paging a file)
  its 4 PreCompacts were silent and its 3 SessionStarts the slice while main's transcript ended
  in the first one's result.

  Still main's, so wrong: an agent compacting while main, at the same prompt, waits on its own
  reply — main is at a compaction point either way (measured: 3 requests and one capsule into
  an agent while main wrote a long reply; each summary's section read `none`) — and one
  compacting while main's own manual compaction runs, whose prompt is not on disk until it ends
  (2 measured).
  Timing could split the first at PreCompact (main's own line is under a second old there), but
  a threshold would rest on hook latency this project does not control, and SessionStart could
  not follow: there both sides' lines are as old as the compaction. The other way round, a
  user line of main's that misses the 0.25s read makes main's compaction an agent's if one is
  at a compaction point then: 1.15.1's measurement bounds that write (main's result was on disk
  by +50ms in 4 probes) except for a result written on a resume (a killed call's "interrupted"
  result was not on disk 247ms after its stamp). A finished agent stays where it ended for
  good, so the ends that are no compaction point matter: a Workflow agent ends in its
  StructuredOutput call's result (178 of 178 on this machine, no line after any), one stopped
  by Esc in the interrupt line. Read as a bare user line, 197 of 457 agent transcripts on this
  machine were candidates for good (17 of the 87 sessions with agents had one, and there main's
  side alone decided); read as compaction points, 9 are (8 sessions), 7 of them agents killed
  mid-call, their last line that call's result (`Exit code 137`). Scoping the two texts
  instead — the request telling a conversation that began with another agent's brief to write
  `none`, the `compact:` line saying it is main's — was weighed and left out: the summarizer
  would be judging whether its own conversation began with a brief, and a user's first prompt
  can read as one, which costs main its request, the worse error; what an agent does with
  either line was not measured.
- **Stop**: `hooks/stop.sh` — parse `transcript_path`, `session_id` and `cwd` from the stdin JSON;
  silent exit 0 with no `.hippo/`; otherwise `setsid hippo scribe … >/dev/null 2>&1 &` and then
  **exit 0 immediately** (<100ms). Under `HIPPO_DISPATCH` it exits at once instead: the executor
  gets no scribe (§9.7) — a per-lane Stop would multiply clerk cost by the batch width, and a
  scribe over a lane's transcript would mint src=scribe rows (verdicts) out of a worker's
  self-narrative.

Beside the four command hooks, `hooks/claude-hooks.json` names one **hooks module**
(`"modules": ["./lane.ts"]`, a Claude Code mod), which registers the model-less relay (§3.6;
its `turn.step` hook sees every subagent's requests and passes all but a relay's on, at one
`$.state.get` for an agent's first request — §3.6 "A reload") and the panel row from
`hooks/lane_row.ts`. The panel row uses a `ui.render` hook on the agent panel's
`AgentRow`, matched to `hippo:lane` rows, plus a 5s redraw timer — the lane row (§3.6 "The
row"). It is held to the same four conditions. (1) Its reason: the row it replaces,
`subagentStatusLine`, is deprecated "in favor of mods" on 2.1.327 and listed as removed in the
2.1.323 changelog. (2) Its cost on what it passes: the matcher is the engine's, so every other
agent's row never enters the module; on a lane row it settles in 6.3ms median, 17.1ms p90,
27.9ms max (149 calls, 2.1.327, the engine's own `settled in` figure — the worker hop and
`next()` included; one `kill -0` per running lane, 1–5ms of it), against 25ms median for each
tick of the Python status line it replaces. (3) Silence: in a session with no lane row nothing
of it runs — the timer starts at the first lane row and stops at the first tick that finds
none (measured: stopped 34s after the last lane agent finished, as its row was dropped). (4)
It only draws a row; it refuses nothing. It is in `claude-hooks.json`, never `hooks.json`:
codex rejects the unknown `modules` key and would drop that whole file.

The same module names a relay for its lane (§3.6 "What a relay is shown as"): its `agent.spawn`
hook, matched to `hippo:lane`, sets the agent's model to the lane's label, and a `ui.render`
hook on `Welcome` — the header of a transcript on screen — draws that label in a relay's
agent view. (1) The reason, an incident (2026-12-04, hippo 1.21.0): a batch's relays
were listed as "Haiku 5.5" while running and as the session's own model while queued, a
session read that as Claude subagents spending its usage, stopped 8 healthy lanes and gave up
the Workflow face — while the mod was answering every one of their steps and no Claude model
ran. (2) Cost on what it passes: the spawn hook is matched by the engine to `hippo:lane`
spawns and reads the prompt it already holds — no file, no process; the header hook is
matched by the engine to a model text beginning `hippo[`, so main's header and every other
agent's never enter the module, and a relay's header settles in 0.8ms median, 8.4ms max (13
calls, 2.1.337, the engine's `settled in` figure); nothing here runs per tool call or per
prompt. The one
addition on a path every subagent's request takes is a prefix test on the request's model
name before it is passed on. (3) Silence: with no relay on screen neither hook runs. (4) Both
only name what is shown; neither refuses a spawn or a step.

### 3.5 The scribe pipeline (inside `hippo scribe`)

1. Non-blocking flock on `.hippo/scribe.lock` — if it is held, just exit (the cursor covers the gap
   on the next run automatically).
2. Load this session's cursor from `cursors.json` → compress only the lines after it with
   `digest_lite.py`, one line per entry (`[N] USER|ASSIST|TOOL|RES|RES-ERR|COMPACTION: …`, N the
   transcript line), the same vocabulary from both hosts. **What is kept is decided by role, not
   by a per-line cap.** The caps it started with (user 2,500 chars, assistant 1,500, a result 350)
   came with the audit tool (§8), not from the scribe's job, and they cut exactly what the scribe
   records from. Measured on one iislab-slurm session (147 user turns), chars per turn: user
   messages, task notifications included, median 198 / p90 9,760 / max 39,554; assistant text
   1,015 / 2,820 / 6,783; hippo calls with their output p90 ~6k, max ~42k; Agent/Task/Workflow
   launches with their reports p90 ~23k, max ~97k — and every other tool call with its result
   median ~5.7k, p90 ~55k, max ~520k. The last is tool I/O main has already put in its own
   words. So **whole, never cut**: user messages (a `queued_command` prompt — the user typing,
   or a notification arriving, mid-turn — included; Claude's `isMeta` text, a loaded skill's
   body, is the host's and left out), assistant text, compaction summaries, every hippo call
   wherever it sits in a shell command and its output, Agent/Task/Workflow/SendMessage calls
   and their results (codex: the `collaboration` tools), AskUserQuestion (its result is the
   user's answer), and the git commands that are outcome signals — commit, merge, tag, push,
   cherry-pick, revert, `gh pr merge` — with their output. **Every other call is one line**:
   the tool and its target (a path, a pattern, a command's first line), its result `ok` or the
   error's line (behind an exit code the last line — a test summary, a traceback's exception —
   else the first), each bounded to 300 chars for display. A call answered inside the window
   but made before it is classified from a scan of the earlier calls, so a foreground agent's
   report stays whole. Codex batches several commands into one `exec` call; one hippo call in
   the batch keeps the whole batch.

   **One budget, explicit when it bites**: `DIGEST_BUDGET_CHARS = 300_000`. The smaller clerk
   backend has a 200k-token context (codex luna's rollout reports 258k); less ~50k for the
   prompt, the rosters and the reply leaves ~150k, and at 2 chars a token — under the 2.6–2.8
   measured on two real scribe payloads, because a digest without tool output is denser in CJK
   text — that is 300k chars. Over it, entries are left out oldest-first, one-line ones before
   whole ones, and the digest opens with `OMITTED: … the oldest N one-line entries (C chars)
   and M whole entries (D chars) are left out` — never silently. The judge (3b, 9) reads the
   same window under a bound of its own: its state limit is 110k chars (§3.9), so a digest past
   `JEV_DIGEST_CHARS = 100_000` is made again with `--budget 100000` — the same rule, the same
   marker — and the clerk still reads the whole one. Measured on the same session's 106 Stop
   windows (2026-10-01): old digest median 6.4k / p90 15.5k / max 128k chars, new 5.9k / 44.7k
   / 232k; the budget bit in none; the judge got the bounded view in 3, where the old digest
   had failed the judge's limit outright in 1. On a codex rollout (mlx-vlm, 72 turns) old
   0.4k / 22.7k / 80k, new 0.5k / 47.7k / 249k — and the old digest had no USER line at all
   there: that codex version writes user and assistant text as `response_item` messages, which
   it did not read (an older version's `event_msg` twin of the same message is not repeated).
3. **Deterministic prefilter**: if the digest has no TOOL or USER line, update the cursor and exit
   (zero model calls).
3b. **The judge gate** (§3.9). The prefilter answers *did anything happen*; this answers *is any of
   it the scribe's business*, which is a judgment and therefore not a regex. `clerks/jev/scribe-gate.yaml`
   asks five yes/no questions over the digest alone — a standing user instruction, a verdict on
   delegated work, a pasted external review with a sha, a worker launched, substantive work
   finished or failed. The call is self-metered like any clerk
   (`ev:clerk name:jev-gate ok ms tokens`, `src:scribe`), whether it succeeded or not.
   The gate **never decides whether the clerk runs**. The first draft skipped the clerk when
   every answer was low; measured before shipping (2026-09-23) on 90 windows of a consuming
   project's transcripts, cut just before each scribe-written event, a 0.2 floor cleared for
   18/19 directives, 16/19 outcomes, 9/9 dispatches and 8/12 reviews — so a skip rule would have
   dropped about one real event in seven — while of 31 windows where the clerk recorded nothing,
   exactly one had every answer under 0.2: one clerk call in thirty saved. Almost every window
   that passes the prefilter holds substantive work, and the worklog line is wanted for it. So the
   probabilities ride into the clerk's payload as a `# gate hints` section between the dispatch
   roster and the digest, marked advisory, with the digest still the only evidence (the clerk
   prompt says so in its own words), and the token saving of this layer is nil by design — its
   value is the hints and the metered signal checkup can read. A failed judge inserts no section, so the clerk sees exactly
   what it sees today, and the reason lands on stderr. With the backend off the gate does not
   exist: no row, no section, no change in behavior. Measured live on the suite's fake transcript
   (2026-09-23): 570–640ms and 873 tokens for all five questions in one request.
3c. **Native runs** (1.15.0, in every mode; the key only adds the triage). Most delegation now
   goes through the host's own subagents, which the wrapper cannot wrap — 30 days on this Mac,
   49 `hippo log dispatch` calls, nearly all beside an Agent call — so main spent turns logging
   what the clerk then recorded under an id of its own, and no such run's cost reached PRIORS. A
   Claude Code session keeps every end of one on disk, and the scribe reads them itself.
   **Index** (code, before the prefilter, so a completion in a skipped window is not lost): one
   streaming pass over main's transcript up to the window's end — a completion may belong to a
   launch long before the cursor — finds each Agent/Task call the host confirmed
   (`toolUseResult.status: async_launched` and its `agentId`; a foreground call's `completed`
   carries its report inline), each Workflow launch (`runId`, `taskId`, `workflowName`, the
   script) and every `<task-notification>`, on a user line or a `queued_command` attachment
   (the `queue-operation` lines around it are bookkeeping, Bash background tasks notify in the
   same shape under ids no launch has, and the task-id always names the agent: the
   `<tool-use-id>` names the call it answers — the launch or a SendMessage, on 2.1.237 and
   2.1.280 alike — and is missing when the agent resumed on its own background work, or (once,
   on 2.1.237) on the end of an agent a SendMessage reached while it still ran). An agent's
   own Agent calls live in its transcript, and its `subagents/agent-<id>.meta.json` names the
   `parentAgentId`: nested runs are indexed through their parent and carry
   `parent: ag-<parentAgentId>`. A Workflow's own agents are not runs — the run is one — and
   a `hippo:lane` agent, which only babysits a codex lane the wrapper records, is skipped:
   beside main as a run, and inside a Workflow as one of its agents — the run's usage, exec and
   changes leave it out (measured live: a relay's 17,304 of a run's 41,740 tokens, and its `low`
   effort tied the run's `high` for exec), and a Workflow that ended with nothing else gets no
   row. **Ends**: a run ends at a notification — or, where none comes, at main's TaskStop
   naming its task id, and a Workflow at its run file saying `killed` or `failed`: the host
   writes `<session>/workflows/<runId>.json` at a launch's end with its `taskId`, `status` and
   end time, and a stopped or failed Workflow never notifies (measured, mlx-vlm: 4 runs stopped
   by TaskStop, all `killed`, none notified, one after 2.59M tokens no usage row carried). A run
   file naming another task is an earlier launch's — a resume keeps the runId.
   **Rows**: a run's id is `ag-<agentId>` (`ag-<runId>` for a Workflow), which main sees at
   launch. The kind is the one slot a reading of the brief has to fill, and the clerk reads
   the turn anyway: the payload lists each run with no row yet, launched within 24h, as
   `ag-<id> · <executor> · <description> · brief: <first 300 chars>`,
   the clerk answers `{"ev":"dispatch","id":"ag-…","kind":…}` for every line, in every window,
   whether or not the digest is about that run (its prompt says so in those words), and code
   keeps only the kind — one of the dispatch skill's tags, else the event is dumped and the run
   stays listed — and fills the rest from what the run left behind: `exec` = `fork` (meta
   `isFork`), `workflow` or `subagent` / the agent's own `message.model` with the context tag
   and snapshot date stripped, which is the prices.yaml key (a Workflow run's most-used across
   its agents; while no line exists, what the host resolved — an Agent launch's
   `resolvedModel`, a Workflow run file's `defaultModel`) / the `effort` its assistant lines
   record (`inherit` when none does — haiku's don't); `scope` = the call's description or the
   workflow's name; `task` = the one tasks.yaml id the brief — or a Workflow's `args`, the
   value its script reads — names as a whole token; `parent` as above. A Workflow's row waits
   for the run's end, quietly, and the run stays listed until then: its exec is its agents'
   majority, and a row written at the first Stop read whatever lines existed a second after
   the launch — measured live, `workflow/claude-sonnet-5/low` where the whole run read `…/high`,
   and, before any agent's first reply, no model at all, which dumped a failure for a run that
   was only starting. A listed run that has **ended** with no row after the clerk — it skipped
   the line, its kind was refused, or no clerk answered the window — gets its row from code,
   under the kind `unclassified`, so every run that ends within its listing has exactly one
   row. Measured (2026-09-25): the cheap clerk recorded a listed run only when the window's
   digest was about it; hippo's first 1.15 windows listed 4 finished Workflow runs, the clerk
   answered `events: []`, and they aged out of the list with 284M tokens recorded nowhere —
   open-webui lost 6 Workflow and 5 Agent runs the same way. Code has no honest reading of a
   brief, and a guessed tag would sit in a real PRIORS column: `unclassified` is a column that
   says the kind was never read, while the cost and any verdict are kept. An outcome naming
   such a run in the same output gets the row first and lands on it. Main's own `log dispatch`
   for a run is its record — a `src=cli` dispatch whose id is the run's bare runId or agentId,
   the one the launch printed (measured, mlx-vlm: 15 of 17 Workflow runs had one beside the
   scribe's `ag-wf_…` twin, main's verdicts on one row and the cost on the other, so no
   Workflow's cost reached PRIORS), or within the same 24h whose scope equals the description
   (case and spacing aside) — and the scope match is exact on purpose, which is its limit: a
   scope main paraphrased is not recognized and the run gets a second row, where a similarity
   guess would cost runs their rows (6b measured those). Main does paraphrase: all 4 of its
   `log dispatch` rows for Agent runs in this repo's ledger did ("Jev judge layer + scribe
   gate (wave 1)" for "Jev wave 1: client + scribe gate"), which is why the skills now say no
   call is needed. When main's row is a run's record, a clerk outcome naming the run's own
   `ag-` id lands on that row: the skills teach main that id, so main judges the run by it, and
   an outcome checked against the ledger alone would be dumped in exactly the twin case this
   closes (replayed: main's bare `wf_…` row, "ag-wf_… is accepted" in the turn, and the
   verdict reached only failures/). `hippo log outcome --ref ag-…` for a run with no row yet
   says so, and that the verdict is read off the turn — only for a ref that can be a run id
   (`ag-a…`, `ag-wf_…`): a Workflow launch prints its Task ID first, and a ref built from that
   is told it names no run rather than "no call needed", which would drop the verdict; a ref
   whose bare id main logged itself is pointed at that row. **Usage** (code): at every end — a
   notification, or a stop with none — and for a run whose row landed after its end, the
   run's own transcript(s) are summed per model — one API message once, though it spans
   several lines as it streams (49 of 59 messages in one agent); nothing before the first user
   line, because a fork's transcript opens with main's own launching message copied in, main's
   message id and usage; no `<synthetic>` line. The notification's `subagent_tokens` is the
   final context size, not spend, and is never read. A row equal to the last one for
   `(ref, model)` is not written again, so re-reading a window writes nothing twice, and a
   resumed agent gets a fresh cumulative row at its next completion.
   **Triage** (judge on only): a run's answer to its brief is read exactly as a wrapper lane at
   exit (§3.6), `src=scribe`, once per dispatch, at most 8 calls a window, and only in the
   window where that answer became complete — a resumed agent's later report is never triage
   material, even when the first reading failed, and a run stopped with no notification has no
   answer to read. The answer is the run's notifications up to the first after its first that
   names a call other than its launch — that one answers a SendMessage. It is complete at its
   first final notification, and every one up to it is
   read, in order: an interim report before it can be the whole report, the final one after it
   only a line saying its watcher expired. An interim one — the agent stopped with background
   work of its own still running, and says so — completes it only where the host's final one
   cannot be waited for: once the agent has answered a SendMessage (main moved on from the
   interim report), or once the agent's own transcript shows it idle since its last report
   with all the work it had started ended — each piece by its own notification or a TaskStop,
   and a Monitor with neither at its deadline, the `timeoutMs` its launch result states whatever
   the call asked for — 0, none, for a `persistent` one, which hosts 2.1.246–258 ran and which
   ended with a notification each time. A Monitor's events carry no status, its expiry included,
   and one after the report only moves that end later, to its own time: an expiry that wakes the
   idle agent just after the deadline leaves the run unsettled before it (an agent gets its
   expiry from 0.40s before the deadline to 0.27s after). Never earlier: the host can hold a
   notice for an idle agent and write it into the agent's transcript, under its own earlier
   time, only once the agent is resumed (mlx-vlm has an expiry written almost 9 hours after its
   time), and an event read as the end then would settle the run back in a window that had found
   it still watching — a run never triaged. That moment is fixed in the agent's transcript, so
   the window that finds it is the only one; the interim reports, in order, are the report.
   Measured (mlx-vlm, 2026-09-23): 3 of 14 agent runs sent only interim notifications. In each
   the work left was a `tail -f` Monitor that expired 5–11 minutes after the agent's last
   report; the host queued the expiry in main's transcript and never delivered it to the idle
   agent, so it never resumed and no final notification came in the two days the session ran on
   — and each interim report was the agent's whole report. A fourth's only final notification
   answered its second SendMessage; its answer to the brief is its first, interim report. What
   stays open is a background command whose end never reaches the agent's transcript — that run
   is read when it ends, or never — or reaches it only once the agent is resumed, whose earlier
   time settles the run back in a window that found it running (the host writes a task's end
   late too: 10 recorded, all to an agent mid-turn, none yet to an idle one), and a Stop in the
   fraction of a second between a Monitor's deadline and an expiry that reaches the agent after
   it, which reads the run as settled.
   brief = the call's prompt (a Workflow's script); report = the answer's `<result>`s (a
   Workflow's whole result from `workflows/<runId>.json` — the notification's copy is cut at
   ~8k — handed to the judge as the JSON structure it is, not as a string of it whose every
   quote is escaped, and fitted by its structure like any over-budget report, §3.6: measured,
   2 of 23 results were over the budget, 226,811 and 129,195 characters of research and
   design output; with every finding and field kept, 305 of 657 strings cut to 215
   characters and 4 of 174 to 3,833, both fit); rc 0 only on `completed`; changes are read
   agent by agent (an Agent run's one agent, each of a Workflow's but its hippo:lane agents):
   git facts from the agent's worktree when it ran isolated and a base is honest (a HEAD that
   never moved: the working tree; one that moved and has not reached main's branch: its
   merge-base with main's HEAD), a Workflow agent's `worktreePath` being in its own meta.json
   under `subagents/workflows/<runId>/`; else the files it edited with its edit tools plus its
   `edited_text_file` attachments, those in the project only, headed as what they are (a
   shell edit of a file never read is not visible) — never main's tree, which also holds
   main's work. Measured on wf_cf850115-50b: 5 of the 12 paths its agents edited were scratch
   files under the session's scratchpad, its fix agent's commit in its worktree — three files,
   no edit-tool call — was in no list, and the heading called the lot "files this agent
   edited"; read against the real root, its list is the 7 project files and wf_a1d55d12-410's
   44 paths are 9 (both worktrees since removed, so the lists stand in for git). The route
   never reaches the clerk.
   Nothing here raises out of the scribe: a bug is dumped to `failures/*-native-*` and the clerk
   runs as always. Replayed Stop by Stop over four real sessions on this Mac (2026-09-24, mock
   clerk and judge, scratch ledgers): 55 runs — 26 subagents, 3 forks, 3 nested forks, 23
   Workflow runs — got 55 rows; the 51 that had notified got usage (53 per-model totals over
   seven models), and 46 were triaged — the other five being 2 Workflow results over the judge's
   budget and the 3 interim-only runs, all five triaged since 1.15.1. Replayed again over the
   same windows (2026-09-25), the mlx-vlm session went from 26 to 30 of 32 runs triaged and
   the hippo one from 9 to 10 of 12, the rest not yet notified; over both sessions as they
   stood a day later, 60 of 65 and 12 of 13 — every run that notified (the 5 left had been
   killed, and hippo's last was still running) — and none twice. The clerk had recorded two
   of the same Workflow runs as `workflow/subagent/inherit` and `workflow/unknown/inherit`;
   code read `workflow/claude-opus-5-5/xhigh` for both. The index costs 0.05s over a 24MB
   transcript, and 0.10s over 39MB, 0.03s of it reading the agents whose answer is interim.
   Replayed from the Stop where 1.15 went live in each of three projects (2026-09-26, main's
   own rows injected at their times, runs launched from 24h before it; the mock clerk answering
   only the runs a window launched or notified, which is what the cheap clerk was seen doing),
   the release against this fix: hippo 9 → 12 of 13 runs with a row (the 13th still running),
   the 4 that had aged out now `unclassified`, recorded tokens 251M → 536M; open-webui 0 → 13
   of 13 (production had 2), 309M tokens; mlx-vlm 15 twins → 0, ended runs with usage 16 → 17
   of 17 (the killed one's 2.59M), main's 15 verdicts on the row that carries the cost 0 → 15,
   Workflow cells in PRIORS with tokens 0 → 9 of 14. With a clerk that answers nothing, every
   ended run still gets its row. And the real sonnet clerk, on hippo's window where main
   merged two Workflow runs' work to `dev` and closed their task, recorded both verdicts in 1
   of 5 runs with the release's prompt and roster, and in 5 of 5 with this one's.
   **Codex is unchanged**: a `spawn_agent`'s brief is encrypted in the rollout
   (`gAAAAB…`), so the clerk keeps recording those children from the digest.
3d. **Worker writes** (every mode, no judge; after 3c's usage and triage, on every path). A
   native worker's shell carries exactly main's environment (§3.4), so a `hippo task done` it
   runs lands as main's, and nothing at write time can tell — a per-call hook is the only other
   place that could, and none has been admitted (§3.4). The scribe reads it afterwards, from the runs 3c
   indexed: for each run the window touched or ended (a TaskStop, or a run file saying `killed`
   or `failed`, ends one with no notification, 3c; past 24h that window is the last to read it)
   and each still running (launched within 24h), the run's own transcript(s) — an agent's, a
   nested agent's, every agent of a Workflow (`subagents/workflows/<runId>/agent-*.jsonl`) but a
   `hippo:lane` relay, which is not read beside main either (3c skips it both ways; it runs
   `hippo dispatch` and `--watch`, neither a write counted here) — and never main's, so main's
   own calls never count; nothing before the first user line (a fork's opens with main's
   launching message).
   Each Bash command is walked the way step 9's replay walked main's own calls: quotes, operators,
   redirections and heredoc bodies (a brief that quotes a command is text), `H=hippo` and
   `${v%%pat}` expanded, a `for … in …; do … done` run per item, `h() { hippo … "$@"; }` taken as
   an alias; each hippo command in it is read by hippo's own parser. The set is the writes that
   are main's (§9.2: a worker may not say a task is done or its work accepted, and may not
   rule): `task add|set|done|drop`, `directive add|withdraw` and `log outcome`, `log raw` of
   either kind included; a dispatch, a review or a read is an observation a worker may make.
   A call counts only where **this project's state shows it landed** — a task whose `updated`
   stamp falls between the call (to the second, as the CLI stamps) and its result, or the
   notification that a call sent to the background ended, and whose fields hold every value the
   call set (a `done`'s or `drop`'s status, the field a `set` wrote as tasks.yaml stores it, an
   added task's title, status, notes and deps), or a `src=cli` ledger row stamped there whose
   kind, id and values do (a directive's state and text, a verdict's ref and result). The state
   proves the call's success and its project at once. Resolving the project from the cwd and
   the command's `cd`s cannot follow a `cd` into a variable set elsewhere, `HIPPO_DIR` or a
   script, and reading success from the output misses output a command discarded (`2>&1 | tail
   -2` after a `directive add` can keep its notes and drop its record); a call against a scratch
   copy, a worktree outside the repo or another project, or one that failed, leaves nothing here
   to match, and one from a worktree of this repo does. The values are part of the match
   because the thing alone is not: a `task set <id> notes` matched on its task claimed main's
   close of that task in the same window, and a background call's window runs as long as the
   command does. `log outcome --from-batch` is not counted: its verdicts are named in a journal
   whose path is relative to a shell the scribe never sees, so nothing on the line says which
   rows it wrote, and matched on its kind alone it claimed any verdict main wrote in the window
   (both shapes probed in review, 2026-09-26). None of the worker writes measured below was one.
   The record is `worker-writes.json` — `{"task:<id>" | "directive:<id>" | "outcome:<dispatch
   id>": {t, run, op}}`, `t` the state's own stamp, the latest write per key winning — which
   §6's `worker:` line reads. A write shows until main writes to the same thing after `t`: a
   task until its `updated` passes `t` (every task write moves it) or it leaves tasks.yaml, a
   directive or a verdict until a later event on it from the CLI or the scribe. The file is
   written under the scribe's lock, merged and pruned of what no longer shows, like
   task-flags.json (step 9), and it is no ledger event (§3.2 stays exactly as it is): the fact
   is re-derivable from the transcripts while they exist, and the file holds only what still
   asks for main. A worker's verdict remains the first one PRIORS reads (§3.2); main's own
   verdict after it clears the line and stays in the ledger as the correction, and a wrong
   first-pass entry is a `tools/ledger_edit.py` fix — no worker verdict has been measured.
   Measured (2026-09-26): replayed Stop by Stop over mlx-vlm session 01994ca9 (475 windows, 54
   Workflow runs) against a scratch copy of its ledger and tasks (tasks.yaml plus the archive
   the done ones moved to), the one real write — `wf_a868d1a2-52f`'s agent ran `hippo task done
   ops/artifact-pruning-20260924` at 20:20:16Z, as main's workflow script asked it to — was
   recorded at the first Stop after it, 20:27:54Z, and nothing else was. Over this repo's own
   session (7dd428b0, 52 windows) it parsed 46 worker writes — 33 directive, 12 task, 1
   outcome — every one against a scratch project, and recorded none; open-webui's (847fa716, 67
   windows) had none. The step took 0.023s a window at the median and 0.085s at most across the
   three, reading up to 38 transcripts (24MB) in one window. Re-run once the match took every
   value a call set, the three replays found the same.
   Live (2.1.282, sonnet, mock clerk): a background Agent's `task done` and a Workflow agent's
   `directive add`, each asked by main's brief, were recorded under their runs; main, resumed,
   read the line, confirmed both with writes of its own, and the next scribe emptied the file.
   Not seen: a write made from a script, through `xargs` or `bash -c`, or through an alias from
   the user's shell profile. A write main makes inside a worker call's own window to the same
   thing with the same values — the same status on the task, the same verdict on the dispatch —
   reads as the worker's; it costs a line.
4. Resolve the backend: `config.yaml > $HIPPO_CLERK_BACKEND > automatic (codex/gpt-6-luna/medium
   when codex exists, otherwise claude -p sonnet at low effort) > mock` (for tests). luna ran at
   low until 1.15.3, and low's quality gap to medium cost more than its saving: on iislab-slurm
   (2026-09-29/30) a luna-low clerk asked to record 7 listed runs emitted 33 events, the list ~5
   times over, and rewrote directives main had just written into shorter ones (step 6b). The
   claude fallback stays sonnet-low, never measured short of the clerk's job (the A/B note in
   clerk_run.sh). 120s timeout. The claude backend
   saves no session
   (`--no-session-persistence`): measured (2026-09-27), without it every clerk run was a
   transcript in the host project's folder — 534 of 537 in mlx-vlm, 506 (85MB) in a Windows
   project — and filled `claude --resume`. `$HIPPO_CLERK_MODEL`
   overrides the model on whichever backend is resolved; it is one variable for both, so pin the
   backend when you set it — a model id for one backend is invalid on the other.
5. Prompt = `clerks/turn-scribe.md` + the live directive roster + the recent dispatch roster + the
   native runs to record, when any (3c) + the digest. Both rosters exist for one reason: an id
   the clerk coins for a subject that already has one forks it instead of updating it, and the
   digest cannot be relied on to contain the existing id. The directive roster carries each live
   text whole, folded onto one line: an update under a reused id replaces the text, so the clerk
   can write the whole revised directive (the prompt's rule 3) only from the whole live one.
   Handed a 100-char preview, it wrote deltas — measured, step 6b. The dispatch roster is also
   the set an
   outcome may legally `ref`, with the listed native ids the same output records. It is the last
   12 dispatches plus every row of this session's native runs launched within 24h that has no
   verdict yet, each of those with its task and a run's worktrees (`· task …`, `· worktrees
   wf_<run>-N`): main judges a native run by what the digest shows of it — its branch, its
   task, its description — rarely by its id. Measured (2026-09-25): 0 of 21 `ag-wf_` rows ever
   got a verdict, so no Workflow's cost reached PRIORS, though main had merged the work of every
   finished one in hippo; and 17 rows landing in one mlx-vlm window left 5 of them off the last
   12. The prompt says the same in rule 2 (the A/B in 3c). A line still open is marked
   `[no outcome yet]`, `[claims … — verdict pending]` after a lane's own report, or
   `[running — no verdict yet]` while the delegation is in flight (6b). Expected output =
   strict JSON: `{"worklog": "…", "events": [ …ledger events without t… ]}`.
6. Validation, **per event**: check each event by the same rules as `hippo log` (per-ev key
   whitelist — unknown keys rejected; `t` and `src` are always stamped by the writer; exec shape
   and ref existence as in §3.2). A rejected event is dumped to `failures/` and skipped; the
   turn's other events and its worklog line are still recorded. One hallucinated ref must not
   erase a good worklog — that is what "the dump is the record" means. A failure *of the clerk
   call itself* (no JSON, wrong envelope, nonzero rc) is still all-or-nothing and records
   `ev:clerk ok:false`. Either way the ledger is never contaminated and **the cursor advances**
   (never re-bill the same input forever). **Never fill a gap by inventing content.**
   Identical events in one output (the same JSON, key order aside) are processed once, and the
   events one run rejects share one dump, each with its reason under a count. Measured
   (iislab-slurm, 2026-09-29): the 7-run list emitted ~5 times (step 4) wrote 17 dumps, one per
   malformed copy of an event that had also landed well; a later checkup read the pile as lost
   records and deleted 16. The per-run file is also what the checkup skill now reads against
   the ledger before calling a rejection a loss.
   An event that only restates the ledger is no failure and gets no dump (1.18.0): an
   `outcome` whose ref's latest verdict has the same result, a `dispatch` under an id the ledger
   already has, and a `dispatch` naming a run 3c skips as a relay (a `hippo:lane` agent, bare
   or `ag-`). It is set aside before every other rule and counted on the run's own meter row,
   `ev:clerk name:turn-scribe restated:<n>` (absent at 0). Measured (steno, 13 days on 1.17.1):
   371 of 385 dumps were "N events rejected", and 324 of the 471 rejected events were the
   scribe re-emitting a verdict main had already written — agreeing with it in 318. A re-emitted
   verdict that *disagrees* is still dumped, with both results named (6b).
6b. **Seven extra rules, on the clerk's output only.** A scribe `usage` is rejected — the
   wrapper observed the cost and was there when the lane ran. A scribe `dispatch` is rejected when its
   executor is `codex` or `agy` (the wrapper's own launches), or when either closed slot of `exec` is outside its vocabulary
   (`agy|codex|claude|fork|subagent|workflow` / `low|medium|high|xhigh|max|ultra|persistent|inherit`), or
   when it pairs `claude` with a `gpt-*` model — a pair that cannot exist (1.18.0). Measured
   (steno, 1.17.1): 17 `claude/gpt-6.1-sol/high` rows under coined ids, each the clerk's reading
   of a `hippo:lane` relay. 3c skips a relay (NATIVE_SKIP) and the restatement rule below covers
   only `fork|subagent|workflow`, so `claude` — the one executor left for an unlisted launch —
   let them through; the cause was the digest, which showed the relay as a plain Agent call
   whose prompt named a gpt model. It now labels a `hippo:lane` call as the codex lane its
   wrapper records, and rule 1 of the prompt says so. A scribe
   `outcome` is rejected when its `ref` already has a different verdict (an agreeing one is a
   restatement, step 6): "at most one outcome per
   dispatch" was in the prompt and the roster marked the judged ids, and the clerk re-judged
   anyway — measured on this repo's own ledger, one dispatch judged `revised` was re-judged
   `accepted` by two later scribe runs, and a verdict main had recorded through the CLI was
   restated by the scribe 26 seconds later. A prompt cannot hold a rule its writer does not
   check. Main's writes are not checked either way and should not be (a deliberate re-verdict
   is main's call; it gets a stderr note, §3.2). And in a window where 3c indexed native runs,
   a `fork`, `subagent` or `workflow` dispatch under an id 3c did not list is a restatement and
   is rejected — on Claude Code the Agent and Workflow tools are the only way one starts, and 3c
   read them. The costly way to get this wrong is to coin an id and put main's verdict on it, so
   the rejection does not cost the verdict: when the restatement says which run it meant — its
   scope is one run's description (this window's runs first, then every indexed one), or it
   names none and the window touched one run that this output did not record under its own id
   — that run is recorded with the restatement's kind if it had no row, and an outcome naming
   the restated id lands on the run's. The exception in that last clause is the restatement of
   an *older* run in a window that touched one new run: moving its verdict onto the new run
   would put a wrong verdict in a cell and block the right one, so it stays in the dump. For the
   same reason an outcome naming a listed run whose dispatch this output refused or skipped is
   dumped, saying so: the next clerk never sees that verdict.

   **An explicit write beats an inference.** A scribe `directive` (active or withdrawn) on an
   id is dumped, not written, when the ledger holds an explicit directive event on that id —
   any `src` but `scribe` and `executor`, which never folds (§3.2) — stamped at or after the
   window's start: the first stamped transcript line after the cursor (a Claude Code line or a
   codex rollout line, both stamp `timestamp`), cut to the whole second the ledger stamps, so
   the same second is inside. The ledger is read as each event is written, so a write main
   makes while the detached clerk is still running wins too. A window with no readable stamp
   is not guessed at: any explicit write on the id wins, and the reason says so. The dump
   names the id and the winning write's time; main's text stays what every reader is given,
   and checkup can still read what the clerk proposed. An id main has not written since the
   window began updates as before — the clerk recording what main did not. Measured
   (iislab-slurm, 2026-09-30): of 28 active scribe directive writes, 20 reused an id whose
   latest text main had written with `directive add`, most within the minute of main's write,
   and most shrank it (`storage-iisdata` 368→90 chars, `a-quota-unit` 178→43, `no-lockout`
   147→48, `nvidia-unify-at-end` 208→95). Only 3 were useful: 2 new ids, and one change main
   had not recorded — which, written as a 101-char delta over a 224-char rule main wrote the
   day before, erased the whole allocation rule from every session. That one is now an
   update with the whole text: the roster carries it (step 5) and the prompt asks for the
   live text with the change merged in. Not appended rather than appended-but-unfolded, like
   the five rules above: the window start is not in the ledger, so a fold could not
   re-derive the decision, and the dump is the record (step 6).

   **A verdict needs an ended delegation.** A scribe `outcome` is dumped, not written, when its
   delegation was in flight as the roster was built (step 5), or still is as the event is
   written, the dump naming the ref and why. The roster's reading is the one the clerk's window
   matches: a lane that ends while the clerk reads (steno: a median 7s, up to 88s) is still a
   launch in that window, and its exit row lands before the verdict, where no view would set
   the verdict aside. A wrapper lane is in flight while its record (§3.6) reads `running` the
   way `--watch` reads it — no `ended`, and the wrapper alive; a wrapper that is gone ended or
   was lost, and a lost lane is not in flight, so no lane holds a verdict off forever. With no
   record (it could not be written, or was removed), a wrapper launch with no exit row in the
   ledger (`usage`, `triage`) is in flight for the day the capsule's in-flight line uses:
   measured over 454 wrapper launches in 13 ledgers on this Mac (2026-10-02), the longest ran
   3.6h to its exit row, and 11 never wrote one. A native run is in flight while 3c's index has
   no end for it (a notification, a TaskStop, a run file's end). Any other dispatch — a row
   main logged, one the clerk coined — has no end to wait for and is not checked. Main's
   `hippo log outcome` is checked only against a running lane record (§3.2), and a lane's own
   claim stays a claim. The
   roster marks such a line `[running — no verdict yet]` (step 5), and rule 2 says it takes no
   outcome in this window, whatever the digest says. Measured (steno, 2026-10-01): the clerk —
   gpt-6-luna at medium, 1.15.4's default (step 4) — read a window whose last assistant line
   was "No verdict yet. I just launched two branch-triage lanes …" and recorded both lanes
   `accepted`, each note saying the lane was started. They ended 16 and 30 minutes later, and
   main judged them `revised` and `lost` an hour after that. The prompt already said "never
   attach an outcome to a delegation still in flight", and the roster showed both lines open:
   the rule did not hold even at medium effort, so it is checked in code, like the second
   verdict above. Refused *and* folded: the check reads what the ledger does not hold — a live
   pid, a transcript's notifications — while the rows written before it, or past it (no record
   and older than a day, a run in another session's transcript), are read as no verdict by the
   views (§3.6b).

   The line is *who observed the value*, not who is trusted. The launcher builds `exec` from its
   own argv and a handed vocabulary holds — measured, 0 malformed in 110, and `kind` has held the
   same way with no validation at all. The scribe infers `exec` from a transcript, and that is
   where a vocabulary stops working: 12 malformed in 45, every one scribe-written
   (`background/CPU/sol-high`, `unknown/GPT-5.6/unknown`, `bash/unknown/unknown`).

   A codex launch belongs to the wrapper, which was present when it happened. The scribe writing
   one yields either a duplicate — every confirmed pair measured was scribe-vs-launcher, 27–167s
   apart — or a record of a launch that bypassed the wrapper, which is a gap better seen as a gap
   than filled with an inferred row that then dilutes the priors. What only the scribe can see, and
   must keep recording, is what the wrapper cannot cover: `fork`, `subagent`, `workflow`, and
   `claude` for another Claude Code session (measured: one `fork` arm of a design duo existed in
   no other record).

   This is not the enforcement principle 3 refuses. The clerk is a component hippo spawns with its
   tools disabled and whose every event it already parses and may reject; it is not a party whose
   work is being constrained, and §9.2's argument against access lists is about writers hippo does
   *not* control. Two earlier attempts to fix this in the prompt alone both failed, because both
   asked the clerk to **compare** — to spot the launcher's trace in a digest, then to match a
   paraphrased scope against a verbose one (similarity of confirmed pairs ran as low as 0.46 while
   unrelated pairs reached 0.35, so no threshold exists). This rule asks it only to classify the
   single event in front of it.
7. On success → append the events (`src:scribe`), append one line to today's date section of
   worklog.md, update the cursor, and append the `ev:clerk` self-metering event.
8. **Auto-distill** (1.14.0), after step 7 or after a failed clerk call alike: the distiller runs
   exactly as `hippo prior distill` does when PRIORS is **due** — `PRIORS.md` is missing or older
   than `DISTILL_STALE_DAYS = 7`, **and** at least `DISTILL_MIN_NEW = 5` verdicts (outcomes that
   are not executor claims — the set PRIORS reads) landed after the last `ev:clerk
   name:distiller` row, or ever when there is none. Both halves are read from the ledger, never
   a counter file, and the distiller row is the self-metering. The count restarts after a
   *failed* distiller row too, for the reason the cursor advances in step 6: a dead clerk must
   not be re-billed at every Stop. The scribe already holds the lock and runs detached, so the
   distiller's 300s blocks nothing. Measured across 28 projects (2026-09-23): `prior distill`
   had run 18 times ever, in 10 projects, 5 of them typed by hand, and PRIORS — the routing
   evidence the dispatch skill tells main to read — was stale in every one. A schedule was ruled
   out (§4); the Stop that already drives the scribe is the clock.
9. **Open tasks that look ended** (judge on only). A task main finished and never closed stays
   open in tasks.yaml, and every capsule after it re-injects the task as open work — the stale
   record PreCompact's request catches only at a compaction (§3.4). So after step 8, on the
   clerk's success and failure paths alike, the scribe asks `clerks/jev/task-end.yaml` over the
   window's digest — the one the gate read — beside every open task (`pending|active`; id,
   title and notes as tasks.yaml holds them), one `done_{i}` each: does the digest show that
   task's work finished or abandoned? It is a request of its own, never merged into the gate's,
   whose recall was measured on a digest-only state (3b). An answer at or over `recheck_at` 0.5
   is asked again with that one task alone beside the digest; at or over `flag_at` 0.7 on the
   recheck, the task is flagged. Every request is metered (`ev:clerk name:jev-task-end`,
   `src:scribe`); a failed one writes that row `ok:false`, puts its reason on stderr
   (`jev-task-end: …`) and flags nothing. A flag is `{t, p}` under the task's id in
   `task-flags.json`, `t` being when the scribe read the tasks, and it is shown, never applied:
   the capsule's `check:` line asks main (§6), and no status changes. It is not a ledger event —
   §3.2 stays exactly as it is — because what shows is derived from the file and tasks.yaml at
   every read: a flag goes quiet by itself once main writes to the task after it (its `updated`
   stamp passes `t`) or the task is no longer open. The file is written here only, under the lock
   the scribe holds for its whole run (step 1): read, merged with this window's flags, pruned of
   every flag that no longer shows, and replaced whole — two sessions' scribes keep each
   other's flags.

   It runs last because it reads nothing the scribe wrote (the clerk never writes tasks.yaml)
   and nothing waits on it: a slow or failed judge holds up no clerk and no distiller, and a
   flag lands at most one Stop later than it could. Its windows are the ones the replay below
   asked — every one past the prefilter, whatever the gate answered (the gate decides nothing,
   3b), and none with no task open. **Codex runs it the same**: the question reads only the
   digest, and digest_lite reduces a rollout to the line vocabulary the gate already reads
   there. The replay's windows were all Claude Code's; one Codex turn, smoked live (btop's first
   hippo turn, which squash-merged three tasks), flagged all three (0.96, 0.91, 0.97).

   Measured (2026-09-25): a replay of every Stop in 6 sessions over 5 projects on this Mac —
   592 windows, 96.3% of the task judgments from one mlx-vlm session, each window's rosters
   rebuilt as they stood then — asked 5,635 task judgments in 715 requests, median 672 ms each.
   Of the 22 flags that fell outside the window where main closed the item, independent
   adjudication labelled 15 right and 7 wrong; 6 of the wrong ones were task flags, all one
   shape — one stage merged, the task goes on. That is 6 in 5,635, 0.106% false task flags per
   judgment: at some 2,000 judgments a day (20 open tasks, ~100 Stops) about 2 wrong flags
   against 5–15 real closures. Wrong flags would outnumber right ones only from 0.25–0.75%.
   65 of 69 task closures were flagged at or before main closed them and 16 at least one window
   early, but only 5 of those 16 had a session start in between, where the line shows (4 right,
   1 wrong): the line earns its place on the task main does not close in the turn that finished
   it, and a wrong one costs a line and a note. The bars jitter — an identical state re-asked
   moved a stage-1 answer by up to 0.09 and a recheck by up to 0.03, and 4 task rechecks sat in
   [0.68, 0.72] — so a flag at the bar may come and go between runs, and they are not retuned on
   this data. The shipped step, run live over the replay's 20-window pilot (the 18 windows with a
   task open, 28 requests, one window through the whole `hippo scribe`, gate included), raised the
   same 7 task flags plus one in that band: a recheck the replay read at 0.68 read 0.70, and 0.66
   when asked once more — main closed that task in that very window. Its 109 stage-1 answers moved
   from the replay's by 0.01 on average and 0.10 at most, none across `recheck_at` — the replay's
   state also carried the live directives, the one input that differs. Asking about those was the
   replay's other half — per live directive, did a user line drop, reverse or complete it — and it
   caught 3 of 15 withdrawals, so it was not built.

### 3.6 The dispatch wrapper (`hippo dispatch`)

A codex exec wrapper: the point that already knows the model and effort from its own argv is
exactly the point to collect them automatically (principle 6). It takes the `--kind`, `--scope` and
`--task` labels, records `ev:dispatch`, prints the dispatch id on stdout's first line, and then runs
`codex exec … < /dev/null`, passing its stdout through unmodified. A `--fast` flag prepends
`-c service_tier="fast"` to the codex arguments — a per-launch latency choice carried in argv like
the rest of codex's grammar, invisible to the exec axis. It also plants
`HIPPO_DISPATCH=<id>`, `HIPPO_DEPTH` and `HIPPO_DIR`
in the child's environment, and puts its own `bin/` first on the child's `PATH` — the whole of the
executor data plane's wiring (§9.1, §9.2, §9.5). The `PATH` entry exists because codex adds no
plugin `bin/` (§8), and the dispatch skill had told main to pin the absolute `bin/hippo` in
COMMON.md: a versioned cache path that the next plugin update deleted (1.14.2, found in steno). A
launch made from inside a lane records that lane as `parent`. Since 1.10.0 the wrapper is a
pass-through rather than an exec: it stays alive to *read* (never rewrite) the stream — the
banner's session id and model, the "tokens used" footer — and at lane exit records `ev:usage`
from the rollout or the footer (§9.6). Those markers ride codex's *stderr* (measured, 0.144.6;
stdout carries only the agent's own output) — so stderr is the stream it reads, and stdout
passes through untouched. 1.10.0–1.11.0 read stdout instead, saw no session id, and
silently recorded nothing — the stub test had encoded the wrong stream; fixed in 1.11.1. It does not record an
outcome — the acceptance judgment belongs to main (through the CLI directly) or to the scribe
(by inference); what the lane itself records under that id is a claim, never the verdict.
`--executor agy` runs the lane on the Antigravity CLI instead; this section describes the codex
lane, and "The agy executor" below lists every point where an agy lane differs.

**A lane's environment and its khala name.** Every lane — single, batch, a printed resume —
runs without the variables of the Claude Code session that launched it: every `CLAUDE_CODE_*`
(its id, messaging socket and token, bridge id, entrypoint, …), `CLAUDECODE`, `CLAUDE_PID` and
`CLAUDE_EFFORT` (the effort of that session's current turn; a lane's is codex's own `-c
model_reasoning_effort`). A codex lane is not that session, and one that bound khala (the
cross-machine session mail) through its Claude path with them would ring main's doorbell for
its own mail; nothing in hippo reads them in a lane. The rule is the prefix, not a list: a list
of five let seven more through to a real lane (D18's end-to-end run, 2026-10-21) — main's own
bridge session id among them. Other `CLAUDE_*` names (`CLAUDE_CONFIG_DIR`, `CLAUDE_PLUGIN_ROOT`,
…) are configuration, not the session, and pass. Where `khala` is on `PATH` the wrapper also
gives each lane an identity of its own. Measured on windows (khala-network D18, 2026-10-15..21):
of 675 October lane rollouts 14 used khala, with none given — 4 stopped for want of an identity,
the first 4 of the 10 that used one had named themselves after a worktree folder or a brief
title, and a resumed run lost its name. `KHALA_SESSION` is the slug of `--task <type>/<slug>`
under khala's name rule (lowercased, every other character a `-`, runs collapsed, ends trimmed,
no service name), `lane-<8 hex of the dispatch id>` without one, then `-2`, `-3`, … while main
or a lane this checkout's records show running holds it — chosen under an flock on
`.hippo/lanes/` and claimed by the lane's record before the lock goes, so lanes starting
together never share one. A resume of a lane's session takes the name that lane's record
carries. An inherited `KHALA_SESSION` is the caller's choice only when it is a usable name and
not main's own (and it too gets a suffix: a batch's lanes share one environment); equal to
main's, or not provably different because main's address is unknown, it is replaced — a lane
never answers as main. `KHALA_PARENT` is what `khala whoami` prints for the launching session
(`<identity>@<node>`); when that command is missing or fails the variable is left out, an
inherited one too, and the reason goes on record — no directory name stands in for it. A lane
in a worktree of its own (its working directory under `.claude/worktrees/`) gets
`.khala-codex-session` with its name, by which khala-codex binds a resumed session; one that
names another lane is reported and left alone, and the main checkout never gets one. So that a
lane's `git add -A` never commits it, the exact line `.khala-codex-session` is added once to
the repository's own `info/exclude` (`git rev-parse --git-common-dir`: shared by every
worktree, never tracked; created when missing) — the tracked `.gitignore` is the project's and
is never touched, and an exclude that cannot be written is a note, not an error. The address
rides the launch stream (`lane <scope> · 0s · khala: <name>@<node> · parent <main>@<node>`),
the lane record, `--watch`'s final lines and the `ev:dispatch` row (§3.2), so main knows where
to write to a lane. A lane with an address ends on its `resume:` line however it ended
("Resuming a lane" below): one that finished can still have letters waiting — khala then tells
main, its parent, that the lane has unread letters and no live session — and the resumed lane
reads them as it starts. Measured in D18's end-to-end run (2026-10-21): with no line, main
built the command by hand. Run as printed, the resume takes the name off the lane's record and
the parent from `khala whoami` again — the same pair when main runs it. With no khala on
`PATH` none of this exists — no call, no variable, no field — and the lane's environment is
what it was, less the Claude session's variables.

Over 5.6 days in a consuming project, khala letters woke main 763 times. About 90% came from
codex lanes reporting intermediate progress such as "registered" or "submitted". A lane
writes to its hippo-assigned parent only when it needs a decision or is blocked and cannot
continue. Progress and results go in the lane's report, and completion already reaches the
parent through the relay. Instructions to write to peers named in the brief still apply.
The wrapper marks the parent it assigned in `HIPPO_KHALA_PARENT`, so the existing SessionStart
capsule carries the rule on startup, resume and compaction. It is the only injected line
outside a `.hippo/` project. Lanes without a hippo-assigned parent receive no khala instruction.

**The lane's own record** (1.15.0). In Claude Code a background `hippo dispatch` showed as a
shell row labelled with its raw command, and nobody could see what the lane was doing: codex's
raw stderr runs to megabytes (one lane: 56k lines, 2.3MB), so 18 of 18 real background launches
redirected it (`> log 2>&1; tail`), and the shell's details view shows the last 10 lines of the
last 8KB. The wrapper now keeps what those redirects improvised. codex's raw stderr goes whole
to `.hippo/lanes/<id>.log` — still read on the way for the banner, the footer and triage's
400-line tail — and stdout, passed through byte for byte, is kept as `<id>.out`: the agent's
final message, which is the lane's report. The shell's stderr gets a compact stream instead:
one line per new codex command (`lane <scope> · <elapsed> · exec: <command, one line, ≤100
chars>`, recognized only in codex's own `<shell> -lc '…' in <cwd>` shape — 1,657 of 1,657 in
sixteen real logs) and per agent message (`… · said: <first sentence, ≤120 chars>`), at most
one line per 3s with the newest event winning, then the final line (`exited rc=0 · 14 cmds ·
187,135 tokens · raw log <path>`), the triage line and, for a lane that can be resumed, the
`resume:` line ("Resuming a lane" below). No compact line may read as a prompt:
Claude Code wakes main when a background shell has not grown for 45s and its last line matches
one of seven patterns in its binary — `(y/n)`, `[y/n]`, `(yes/no)`, a `Do you|Would you|Shall
I|Are you sure|Ready to …?` question, `Press any key|Enter` (no word boundary: `express any key`
matches), `Continue?`, `Overwrite?` — so the three characters those need — `?`, the space after
`press`, the slash of `y/n` — are swapped for look-alikes. `.hippo/lanes/<id>.json` holds only
what the rollout cannot give back cheaply — `id scope kind exec pid pgid started codex_session
cmds last last_at log report` (paths absolute: the record is read from any cwd), `task` and
`depth` when set, `khala`, `khala_parent` and `khala_note` where khala is installed (above),
`codex_args` (codex's arguments as a resume takes them — "Resuming a lane"
below — absent when no prompt could be told apart), `attempts` (one `{started, rc, reason}` per
run of codex, `reason ∈ {exit, capacity, signal, timeout}`; more than one only when the wrapper
resumed it, "A model at capacity" below) and `waiting` (`{resume, of, until}`, only while a
capacity wait runs), then `status` (`exited|killed`), `rc`, `signal`, `triage`, `cause` (the
judge's, when it named one) and, written last, `ended` — rewritten whole at the stream's
cadence, and a new lane start prunes lane files
older than 7 days (no schedule, §4). Batch lanes run through the same machinery: `<id>.err`
keeps its shape as the raw log, the compact lines join the batch's stderr, and each lane gets
its record under its dispatch id — with `check_rc` and `check` (the check output's path) where
the entry has a check, written before `ended`, and `face: "workflow"` when `--entry` launched
it (1.16.0, "Two faces" below). Without `.hippo/` there is no record, and the raw log goes to
a temp file the final line names.

**The kill trap.** codex runs in a session of its own, so a signal reaches it only through the
wrapper: SIGTERM, SIGHUP and SIGINT are forwarded to codex's process group (SIGKILL after 5s if
it lingers, and whatever of the group outlives codex is killed with it), the record says
`killed` and the signal within 0.5s — not once codex has exited: a stub codex taking 3s to exit
was SIGKILLed with its wrapper before either was on record — and gets its rc when codex exits,
`ev:usage` comes from the rollout as on any exit, triage runs when the judge is on, and the
wrapper exits 128+signal (a batch stops launching, signals every running lane and exits the
same way; rerunning it resumes). A signal during a capacity wait ends the lane at once, killed,
with the rc of the attempt before it — no resume starts after a stop, and nothing is signalled:
no codex runs then, and the record's `pgid` is cleared for the wait, since the last attempt's
group id may by then name another process's group. The handlers hold only
while codex can run, its waits included: a signal during
the launch notes, or during a batch's harvest, takes its default action and stops the wrapper. Before 1.15.0 a killed lane recorded
no rc, no usage and no triage — and Claude Code does kill background shells: under critical
memory pressure once main has been idle 30 minutes with no agent running, with a stopped
agent's shells, and at a background call's deadline (the lane agent below). Its kill is SIGTERM
to the whole process tree, then SIGKILL 1.5s later (2.1.281), so the order is status and rc first, then usage, then the judge — the part that may
not fit in 1.5s is the part that may go missing.

**Watching a lane.** `hippo dispatch --watch <id> [--for SECONDS]` blocks until the lane's
record says it ended or the window passes. The record chooses the window: 540s (under the Bash
tool's 600s ceiling), or 60s for a lane whose record says `face: "workflow"` (1.16.0, "Two
faces" below); `--for` overrides it. Still
running, it prints one line — `lane <id> running · <elapsed> · <cmds> cmds · last: <event>`,
or during a capacity wait `… · <cmds> cmds · model at capacity — resume 1 of 3 in 42s` —
and exits 3; ended, it prints the final lines — `lane <id> exited rc=0 after 5m12s · 14 cmds ·
<scope>`, `attempts: rc=1 model at capacity · rc=0` when the wrapper resumed it, a batch
entry's `check: pass|fail rc=N · <path>`, the triage line when there is one, `report: <path>`,
`raw log: <path>`, `khala: <name>@<node> · parent <main>@<node>` for a lane khala gave a name
("A lane's environment" above; no `· parent` part without one) and, for a lane that can be
resumed, `resume: <command>` — and exits 0; a
`batch:<bid>` id reads a batch record;
no record is 2, outside a project too (like the launch, this surface is never silent: a
watcher told nothing would read it as an end). It reads `.hippo/lanes/` and writes nothing.
A record without `ended` whose
wrapper pid is gone has ended if it holds a status (the wrapper died before codex exited, or
while the judge read) and is `lost` if not. Once the lane ended it waits up to 2s for the wrapper to exit, so the shell
that ran the lane finishes inside the call rather than after it; `--for 0` is a one-shot read.
It exists for the lane agent below, which must keep its turn open while the lane runs — and a
blocking foreground call, never a sleep, is what keeps it open.

**The lane agent** (`agents/lane.md`, Claude Code). A codex lane launched as `Agent(subagent_type:
"hippo:lane", description: "<scope>", prompt: "<the hippo dispatch command>")` gets a row in the
agent panel — Enter opens its transcript, x stops it, and the kill trap records the stop. With
the mod absent or when it hands over, the agent uses `model: haiku` at low effort. The prompt
must be the `hippo dispatch …` command alone. The working directory goes in `-C <dir>` inside
the command. With the mod absent, the agent checks the prompt before using Bash and gives
the same refusal as the mod. Its Bash instructions run the command verbatim in the background
with `timeout: 2147483647`, read the id off the first `dispatch:<id>` or `batch:<id>` in its
output (a whole batch is one row, "Two faces" below), loop `--watch` in the foreground, and
reply with the final lines, which reach main as
the one completion notification. The timeout is there because a background Bash call's
`timeout` is its deadline: measured (b200-cluster, 2026-10-01), lane d1034f0c, relayed with
none, was SIGTERMed at exactly 30m00s, and Claude Code told the relay "Background command … was
stopped after reaching its background time limit". Read from the 2.1.286 binary: the default is
the larger of 1,800,000 ms and `BASH_DEFAULT_TIMEOUT_MS`, the maximum is the larger of
7,200,000 ms and what `BASH_MAX_TIMEOUT_MS` (or a larger `BASH_DEFAULT_TIMEOUT_MS`) allows,
capped at 2³¹−1, and a request above the maximum is clamped to it, not refused (a probe with
2147483647 on a background call was accepted). So the relay asks for 2³¹−1 and gets whatever
the host allows — two hours, or more where the user raised `BASH_MAX_TIMEOUT_MS` in Claude
Code's environment (settings.json `env`); a lane that may run longer needs exactly that, and
the dispatch skill says so. Every background launch of `hippo dispatch` passes it, the plain
Bash form and a batch included. Measured before building (spike, 2026-09-24): an agent that ends its turn
while its background job runs shows `completed` on its row, and main then gets an interim
notification plus an extra wake-up turn when the job ends; an agent whose turn stays open on
blocking calls causes neither. Measured end to end (2.1.281, a stub codex behind a real hippo:lane,
2026-09-24): main got one notification per lane — the lane shell's own completion reached the agent
inside its last watch call, not after its turn — and x on the row was recorded `killed by SIGTERM`,
triage included, within a second. The relay's cost, re-measured at sonnet/low (headless 2.1.281, a
stub codex, 2026-09-24): 4 calls, 10.4k cache-read + 4.5k cache-write + 0.6k output tokens for a
24s lane, with exactly the three Bash calls its body names; each further watch window (nine minutes then, 150 seconds now — below) adds
one short call. The first build on 2026-09-24 used Haiku 4.5: 17.1k + 7.1k + 1.5k on a 1m27s
lane, with deviations from the body's calls. Since 2026-10 the `haiku` alias resolves to
`claude-haiku-5-5`. Measured by main (2026-10-14, Claude Code 2.1.296), Haiku 5.5 copied the
final lines unchanged in 18 of 18 runs with `.hippo/`. Three harmless call deviations added
an `echo` to the grep or used an id prefix the CLI strips. It cost $0.00085 per relay against
Sonnet's $0.0143. Main chooses the executor in the command it hands over. The relay runs the
command as given and passes on the result. The plain Bash form stays for the Codex host,
which has no agent panel, and for a lane launched from inside a lane.

**The model-less relay** (`hooks/lane.ts`). Over 5.6 days in a consuming project, 333
`hippo:lane` relays made 12,862 Sonnet calls, 780 for one day-long lane. The relays accounted
for 11% of the project's spend. The mod answers the lane agent's `turn.step` requests
locally, keeping the real Bash launch, id grep and final `--watch` so the panel finds the
record, the kill trap still works and main receives the final lines. A single lane's wrapper
writes `.hippo/lanes/<id>.events.jsonl` as it reads Codex's stderr. The mod draws its messages
as agent text, and its commands and patches as `Bash` and `Update` rows through the synthetic
`mcp__hippo__codex` tool. The tool displays recorded results. A whole batch uses one-minute
`--watch` windows for progress. The agent's model takes over only from `lane.md`'s own steps
1–2 (below, "A reload"): the launch did not go to the background, its output shows no id, or
the project has no lane record. The agent body also covers the entire relay when mods are
disabled.

**What a relay is shown as.** Claude Code names an agent by its model: a relay read "Haiku
5.5" while it ran and, queued in a Workflow, the session's default model — for an agent whose
every step the mod answers (the incident in §3.4). So the relay carries its lane's name where
a model's would be: `hippo[<model>:<effort>]`, e.g. `hippo[gpt-6-sol:high]`. Measured on
2.1.336/2.1.337: an `agent.spawn` hook that passes the spawn on with `model` set to any string
is taken as it is — the agent's transcript (`message.model`), its `meta.json`, the Workflow
record's running entries, the `/workflows` list and the agent view's header all show it;
rewriting only the returned model changes nothing, and neither does a `usage.model` returned
from a step. A queued Workflow agent shows the `model:` its `agent()` call names, which a hook
cannot reach, and once it runs the hook's value wins — so the generated Workflow script
(`--dry-run`, below) and the hook must produce one string. Screens keep letters, digits and
`. - _ : / [ ] @` of a model's name and drop `( ) { } < >`, spaces and `+ , =`: hence the
brackets, and a label is written with kept characters only. `/cost` is unchanged — a relay
that asks no model adds nothing to it; what a relay cost is the total tokens of its Workflow
record.

The label says what is known and no more (`laneLabel` in `hooks/lane.ts`, `relay_label` in
`cli/hippo_cli.py`; `tests/relay_labels.ts` holds the two to the same strings):

- *A single lane*: the mod reads the command as the wrapper will — `split_dispatch_argv`,
  then `exec_label` (codex: `-m`/`--model`, `-c model_reasoning_effort=…`) or `agy_label`
  (`--model`, `--effort`, an effort in the slug) — so the label agrees with the record's
  `exec`. Model and effort: `hippo[<model>:<effort>]`; no effort: `hippo[<model>]`; no model:
  `hippo[codex]` / `hippo[agy]`. A word the shell computes (`-m "$MODEL"`) is unknown, never
  guessed; so is what a resume takes from its lane's record, and a spelling `exec_label` does
  not read (`--model=…`). An inline here-document ends the reading: what stood before it
  counts. An `--executor` that is computed or unknown: `hippo[lane]`.
- *A batch entry* (`--batch … --entry <id>`): the command names no model, so the Workflow
  script names the label — the entry's model and effort as the manifest resolves them, else
  the plan's suggestion `--entry` will route it by, else the executor alone — and the hook
  keeps a `hippo[…]` it was handed. Without one (a hand-written `agent()` call): `hippo[entry]`;
  the manifest is not read from the mod. A script is as old as its dry run: a manifest edited
  since shows the earlier routing until the next dry run rewrites it.
- *A whole batch* (`--batch` alone, one row): `hippo[batch]`. A `--watch`: `hippo[watch]`.
- A prompt that will be refused is spawned as it came.

No model answers to such a name, so a step handed to the agent's model must name a real one:
with the label left in place the request fails with a model-not-found error and the relay
dies (measured). Every step the mod passes on for an agent whose model begins `hippo[` goes
out with `model: 'haiku'` — the `model:` of `agents/lane.md`, one constant — and that covers
every later step of an agent already handed over and an agent this copy of the module holds
nothing of (handed over before a reload): the label on the request is itself the sign that
the agent is a relay, so no state is needed to know it. The header of a relay's agent view is
drawn by the `Welcome` hook as `hippo(<model>:<effort>)` and the working folder — the engine's
own would add the fallback's effort ("with low effort"), which is no part of the lane; the
text the hook receives has already lost its parentheses, so they are rebuilt from the
brackets. Measured live on 2.1.337 with a sleep-only stand-in for codex: a 24-entry Workflow
face listed 14 running and 10 queued relays under one label each (`hippo[gpt-5.5:high]`,
`hippo[gpt-6-luna:low]`), its record ended at 0 total tokens, and a relay handed over in a
project with no `.hippo/` finished on `claude-haiku-5-5` through a reload of the module, with
no model-not-found error. One place still adds the fallback's effort: the background-task
detail reads `hippo[gpt-5.5:high] (low)` — `agents/lane.md`'s `effort: low`, which no hook
here reaches.

**A reload must not hand a running relay to the model.** Incident (2026-12-04, steno, Claude
Code 2.1.335): relays launched on 1.20.1 were reloaded onto 1.21.0 one minute in, and twice a
relay ended with the prompt refusal — "The hippo:lane prompt must be the command alone … The
first line received was "<task-notification>"…" — while its lane ran on, unreported. The cause,
diagnosed by reading and then measured in part: the relays lived in a module variable, and "a
reload runs `register` and `session.start` again. `$.state` … and `$.store` … stay; the
module's own variables start over" (the mods reference). The new copy knew no relay, so its
`turn.step` hook passed the agent's next request to the agent's model, which met a transcript
of steps it never took and, at a wake, applied `lane.md`'s prompt check to the wake. Measured
(2026-12-04, Claude Code 2.1.336, the 1.21.0 tree under `--plugin-dir`, a stub codex of 80s,
main on Haiku, a comment appended to `hooks/lane.ts` 30s in): the module reloaded in 9.7ms;
the old copy's open step still drew the next codex row; the new copy answered that row
"This tool only draws a codex lane inside a hippo:lane relay; nothing ran"; and the two
requests after it went to Haiku 5.5 (315 and 273 output tokens, 7.5k cache-read on the
second), which in that run carried on with a `--watch` and the final lines. The handover is
measured; the refusal it led to in the incident was not reproduced. Typing `/reload-plugins`
with no file changed reloaded no hooks module (no `reloaded` line, relay undisturbed).

So what a relay cannot read back from its lane's files is kept in `$.state` — the session's
named values, which a reload leaves — under `hippo.relays`, by agent id: the command, the
description, the cwd, the phase (`launch`, `id`, `grep`, `follow`, `watch`), the launch's
output file and the dispatch id. The contract is `types/index.d.ts`, which
`.claude-plugin/plugin.json` names as `"types"`; the value carries a shape tag (`relays-1`),
so a later version that changes the fields reads an older value as none. Session scope is
meant: a `claude --resume` kills the background lanes anyway. It is written at the spawn, at
each change of phase — the launch's before its call goes out, so a rebuilt relay never
launches twice — and when the launch's result names the output file; it is deleted when the
relay replies, refuses, reports itself lost or hands over. Entries of a relay that never
finished are pruned at `session.start` and at each lane spawn: those whose agent
`$.agent.list()` no longer names and whose lane's record says it ended or whose wrapper is
gone — a Workflow's agents are in no list, so a missing agent alone proves nothing.

A request for an agent this copy does not hold but `$.state` does rebuilds the relay and goes
on from its phase, whatever message started the step: a `<task-notification>`, or anything
else, is a wake of a relay that has not replied, never a new prompt. The prompt check runs for
a relay that has not launched, and only then. Nothing else is kept, because the rest can be
had again: the lane's items are read from `events.jsonl` up to the reload and drawn from there
on (rows the old copy had not drawn yet are skipped, never drawn twice); a Bash result that
went to the old copy is asked for again — the grep, or the `--watch`, which prints an ended
lane's final lines each time; a row's id is its turn, step and block, so a rebuilt relay
repeats none. The row reads the id from the same value.

What is left of the handover: the model takes over only while the transcript holds nothing
but `lane.md`'s steps 1–2 — one real launch, one real grep — in a relay that was never
rebuilt, which is the transcript `lane.md` would have written itself; the "no record" path
below is that case. Past the id it is never asked. An error while following the lane's items
falls back to `lane.md`'s plain `--watch` loop, in code — the earlier build ended a half-out
response on a watch call and then gave the agent to the model; the watch call stays, the model
does not, since the loop needs nothing the mod lacks. A relay that cannot go on at all — rebuilt
with no output file, no id or no lane record, or a `--watch` that fails — ends its turn with one
reply: "The hippo:lane relay lost track of its lane: <why>. The relay stopped nothing, so the
lane may still be running. Its id is dispatch:<id>: `hippo dispatch --watch <id> --for 0`
prints where it stands." (the failed watch's output after it, when there is one). A relay
stopped mid-step (x on the row, Esc) keeps its entry: a later wake finds the lane's recorded
end and replies with it.

Measured with the fix (the same day and setup, the working tree under `--plugin-dir`): a
comment appended to `hooks/lane.ts` 17s into the lane reloaded the module in 5.6ms; the next
step logged `lane relay … rebuilt after a reload, in phase follow`; all 15 assistant rows of
the agent's transcript carry 0 input and 0 output tokens; no codex row was lost or drawn
twice; main received the lane's final lines once. A second lane in that session met
`/reload-plugins` (no module reload) and then a save that also changed the manifest's version
(1.21.0 → 1.21.1, same folder): rebuilt again, 0 tokens throughout, final lines delivered.
Not measured: a reload that swaps the plugin's install folder (a marketplace update, cache
`…/hippo/1.20.1` → `…/hippo/1.21.0`), which is what the incident was — `$.state` is named by
plugin, not folder, and whether the host keeps it across that swap is open; a wake after the
agent's turn had already ended; a Workflow's relay. The hook's cost: `agent.spawn` for a lane
settled in 27.6ms and 17.8ms (12.2ms before, one sample; the engine's `settled in` figure),
`session.start` at a reload in 18.7ms and 17.8ms (23.2ms before); a subagent that is no relay
costs one `$.state.get` at its first request and nothing after (counted in the kit test; its
time in a session was not measured).

The first step checks that the trimmed prompt begins with `hippo dispatch` followed by
whitespace. If it fails, the mod ends the turn with one reply giving the rule, the first line
received, and `-C <dir>` for the lane's directory. It makes zero model requests and zero Bash
calls. In a consuming project on 2026-11-23 (Claude Code 2.1.330, hippo 1.20.0), main
prefaced the command with “Run exactly this command and nothing else; append no arguments:”
and wrapped it in `cd /Users/…/project && hippo dispatch …`. Five of five relays after the
update fell through to Haiku from the first turn, at about 23–26k cache-read tokens per turn
versus zero tokens per turn on the mod path. The silent handover hid the cause from main.
Accepting one prefix would invite more forms to recognize and repair. The refusal tells main
how to send the command directly. Measured live after the change (2026-11-23, Claude Code
2.1.330): that same three-line prompt ended the agent on one turn of 0 tokens carrying the
refusal, with no Bash call and no lane record, and the bare command with `-C <dir>` ran its
`gpt-6-luna` lane in that directory over seven turns of 0 tokens each. The refusal by
`lane.md` itself, with the mod off, was not measured.

**The fallback's wait is 150 seconds a call.** Claude Code moves a foreground Bash call to the
background once it has run 180 seconds ("Command was moved to the background (ID: …) after
running for 180s"), so the nine-minute window the agent was built on (2.1.281, above) no longer
blocks. Measured in a consuming project (2026-11-23, Claude Code 2.1.330, hippo 1.20.0, the
Haiku fallback): each `--watch` with `timeout: 600000` was moved at 180s, Haiku wrote a
sentence and ended its turn, main was told the agent "is waiting on its own background work",
and the watch's end at 540s woke the agent to start over — one wake-up of main per lane every
nine minutes (3m09s, 12m11s, 21m13s, 30m15s on one lane). Sonnet had kept its turn open
through the same move, at the price of its own extra calls. So `lane.md` steps 3 and 4 wait
150 seconds a call (`--watch <id> --for 150`, the `lsof` loop's `-lt 150`, `timeout: 170000`),
say that every reply before the last is a Bash call, and that a result reporting a move to
the background means run the same command again; the mod's own watch call takes the same
window. Re-measured (the same day, 2.1.330, the mod removed from a copy of the plugin, a real
`gpt-6-luna` lane of 7m07s): three watch calls, none moved to the background, the agent's turn
never ended, and main had two turns in all — the launch and the result. Haiku read about 6–7k
cached tokens per call, 24 calls an hour. On the mod's path the same lane length measured 0
tokens over six turns, one `mcp__hippo__codex` call blocking the seven minutes.

**With no record to watch** — `--watch` exits 2 because the project has no `.hippo/`, or the
output never shows a `dispatch:` id — the agent waits on the command itself, in one foreground
call: `f='<output file>'; SECONDS=0; while lsof -w -t "$f" >/dev/null; r=$?; [ $r = 0 ]; do [
$SECONDS -lt 150 ] || exit 3; sleep 5; done; [ $r = 1 ] || { echo "lane: cannot tell whether the
command still runs (lsof exited $r)" >&2; exit 4; }; tail -n 20 "$f"`. The background shell and
the wrapper hold that file open until they exit — codex writes into the wrapper's pipes, and
Claude Code itself does not hold it (measured with `lsof`, 2.1.282) — so the loop ends with the
command; still held after 540s it exits 3 like the watch, and the agent runs it again. `lsof`
exits 0 while a process holds the file and 1 once none does; any other code means it did not run
— 127 where it is not installed, as on a minimal Linux image — and the wait exits 4 with that
line, which the agent replies with, rather than print the file's last lines as if the command
had ended. The first form took every non-zero `lsof` exit for "nothing holds it": with `lsof`
off `PATH` and a writer holding the file for 8s, it printed the launch line and exited 0 at
once, and the agent would have replied and ended its turn on a running lane (measured under zsh,
2026-09-26). This form, live (2.1.282, sonnet, a stub codex, no `.hippo/`, `/usr/sbin` left off
the Bash tool's `PATH`, 2026-09-26), as a plain Agent and inside a Workflow: the wait exited 4
and each reply — main's result, the Workflow's — was that one line (the agent left out the
shell's `command not found` line above it); inside the Workflow the lane was SIGTERMed 7s in, as
the agent's turn ended. Main is told; the lane is not saved. The wait is measured on macOS
(`lsof` 4.91) only. It replaced "end your turn and reply when the completion notice arrives",
which a Workflow breaks: a Workflow agent whose turn ends is done, and its background command is
killed with it (measured, 2.1.282: the lane SIGTERMed 6s into an 8s run, the run returning only
the two launch lines). Re-measured (2.1.282, sonnet, a stub codex, 2026-09-26), as a plain Agent
and inside a Workflow, a 20s and a 570–600s lane each: with `.hippo/` the watch exited 0 for the
short lane and 3 at 540s then 0 for the long one; without it the watch exited 2, the wait held
until the lane's shell was gone — the long one's exiting 3 once at 541s — and every lane ended
`exited rc=0`. Each of the eight replies was byte-equal to its last call's output (the wait's is
the wrapper's lines and the host's `[exited with code 0]`), each Workflow's result held them as
given, and main got one notification per plain agent. A Workflow script launches the agent as
`agent("<command>", {agentType: 'hippo:lane'})`; with no schema it returns those lines as a
string. The scribe records the underlying lanes (§3.5.3c) and omits the relay's own usage
and Workflows composed only of relays. The two Sonnet relays above consumed 38,801 tokens.
Headless
`-p` waits for a background Workflow only ten minutes past main's last turn, then kills it
(`print wind-down … at the wait ceiling`; the lane is recorded `killed by SIGTERM`), which is
why the Workflow's long lane was 570s.

In the same 2026-10-14 Haiku 5.5 measurement, 4 of 6 runs without `.hippo/` rewrote the
`lsof` path's reply. Deviations included a dropped first line, a code fence and a sentence
of the agent's own. Steps 4–5 now explicitly require the last Bash command's full output,
from its first line through its last, including blank lines. Re-measured by main with the
revised wording (2026-11-23, Claude Code 2.1.330, six real `gpt-6-luna` lanes, no `.hippo/`,
the mod handing over to Haiku 5.5): no run dropped a first line, fenced the reply or added a
sentence. Three replies matched the last output exactly, two lost one blank line and one lost
the blank line and the trailing `[exited with code 0]`.

Measured the same day with `.hippo/` (one real `gpt-6-luna` lane, 33s): the relay's six
assistant turns — launch, grep, one `mcp__hippo__codex` row, the final `--watch` and the reply
— each carry 0 input and 0 output tokens in the agent's transcript. The mod answered all of
them and Haiku was never called.

**The row** (`hooks/lane_row.ts`, registered by `hooks/lane.ts`, §3.4).
Claude Code asks a mod's `ui.render` hook on `AgentRow` for each agent row as its props change;
the hook's matcher takes `hippo:lane` rows only, so no other row enters the module. A running
model-less relay supplies the id it read from the grep, since the Codex output it shows may
name other dispatches; after a reload the row reads that id from `$.state` (`hippo.relays`,
above). Otherwise the row reads the agent's transcript —
`subagents/agent-<id>.jsonl` beside the session's
transcript (`$.session.info()`) — for the lane's dispatch id (the last `dispatch:<id>`,
`batch:<id>` or `--watch <id>` in it — the prompt, which comes first, is main's text and may
quote other ids), finds `.hippo/` from the row's `cwd` by `findHippoFrom` — `$HIPPO_DIR`, else
`walkHippo`, a port of the CLI's `walk_hippo` (§3.3: a `.git` directory ends the walk, a
`.hippo/` in a linked worktree is a copy and the main worktree's is taken, `$HOME` ends the walk
unless the row's cwd is home itself), which matters here because a relay's cwd can be a
worktree — reads
`lanes/<id>.json` and hands the engine the row's `body`: `codex · <scope> · <elapsed> · <cmds>
cmds · <last event>`; an ended lane shows its status, rc and duration instead, and one whose
wrapper is gone with no status shows `lost` — never a timer still counting. A batch id draws
the batch ("Two faces" below): `codex batch · <stem> · <elapsed> · <r> running · <d>/<t> done
· <f> failed · last: <scope>: <event>`, from the batch record and the records it names as
running — never a scan of the directory. A `body` replaces the whole default row, type,
description and stats alike; line breaks are folded, and the engine cuts it at the row's edge
with an ellipsis, wide characters counted (measured, 2.1.327), so the module cuts nothing.
Until the lane can be drawn — no id in the transcript yet, no `.hippo/`, no record, a record
that does not parse, any error — the hook passes the row on untouched and the engine draws its
own (`◯ hippo:lane  <description> … 1m 22s · ↓ 6.5k tokens`, measured); it never blanks a row.
The engine asks again only as props change, and a relay waiting in one `--watch` call changes
none once its 16 token samples are equal: measured (2.1.327), the row froze 80s into such a
wait. So the first lane row starts a 5s `$.clock.every` that redraws this plugin's rows
(`$.ui.invalidate('ui.render')`) while `$.agent.list()` holds a `hippo:lane` agent with a row,
and stops at the first tick that finds none. Its cost is §3.4's. Measured live (2.1.327, a
scratch project, a `hippo:lane` agent watching a fake record): the row followed every record
change within a tick, through a `--watch` call minutes long, in auto and in manual permission
mode alike — the module's `$.fs` and `$.process` calls raise no permission prompt. Where the
build has no `AgentRow` — absent in 2.1.319, present in 2.1.327; the changelog names no version
for it, and 2.1.323 is the one release between — or mods are off (`--safe-mode`,
`disableAllHooks`), a lane row is the engine's default; nothing else depends on it, as
`hippo dispatch --watch` reports the same lane. The panel row on the desktop and VS Code
surfaces is the same `AgentRow` (one line on the desktop), unmeasured there. Through 1.18 the
row was a plugin `subagentStatusLine` running `scripts/lane_status.py` through a
`.hippo/lanes/.statusline` pointer each lane start rewrote (Claude Code substituted no
`${CLAUDE_PLUGIN_ROOT}` in a plugin's settings.json); both are gone, and an old pointer is pruned
with the week-old files. A user's own `subagentStatusLine`, where a build still runs one, arrives
as the row's `body` (documented) and is drawn over for `hippo:lane` rows.

Why it is a CLI subcommand: a plugin puts only `bin/` on PATH, and `${CLAUDE_PLUGIN_ROOT}` is empty
in an ordinary Bash call. Leaving it in `scripts/` means every consuming project grows its own shim
with a hard-coded cache path (measured). `scripts/dispatch.sh` remains only as a compatibility
forwarder for those shims.

**The fan-out circuit breaker** (1.11.0) is the one check that lives inside this service
(principle 3 allows exactly that), and it is denominated in **dollars, never in lanes** — a
thousand luna-class children are a legitimate batch, the fiftieth sol-class one is the measured
disaster shape (the 336k-token re-delegation spiral, and its §9.5 sequel: an expensive model
launching hundreds of expensive children). Lane-origin launches only (`parent` present): the
children's cost is summed per parent per 24h — **measured usage where a child has finished, a
nominal reservation where it has not** (1 Mtok in + 0.2 Mtok out at the child's model's sheet
price; a burst launches everything before anything finishes, so a measured-only breaker would
see $0 exactly when it matters). Past half the budget the wrapper warns on stderr with the
arithmetic; past the budget ($500 by default — `config.yaml` `dispatch.max_wave_usd`) it
refuses the launch and tells the lane to report no-go instead. An unknown model reserves at
the sheet's top tier — a typo must not dodge the breaker. The nominal figures are the guard's
arithmetic, not data: nothing of them reaches the ledger. **Main is never gated** — a batch of
any size launched from the session is main's judgment, and gating it would be the enforcement
this design rejects. A lane that bypasses the wrapper still succeeds: this stops accidents,
not adversaries, and every measured failure was an accident.

With no `.hippo/`, dispatch warns and
**launches anyway**. Its real job is running codex, and swallowing the launch because the record
failed would make it a trap rather than a wrapper. The remaining arguments — including everything
after `--` — are passed through without interpretation; that is codex's grammar, not this CLI's.

**The judge on a single launch** (1.14.0). Measured across 28 projects, 1,470 of 1,945 dispatch
rows came through the single form — and it got nothing from the judge, which only batch asked.
With the key it now gets what a batch lane gets, with no flag. Before the launch the wrapper
reads the prompt where codex's grammar puts it — the last argument, when that is not
flag-shaped and is longer than 40 characters; otherwise it asks nothing at launch — and prints
at most two kinds of stderr note: a routed model two tiers from what the brief's difficulty
demands (`dispatch: note — this brief reads top-tier (scope 1.0, novelty 2.8, spec 2.1) —
launched on gpt-6-luna/medium`), and a brief that may contradict a live directive the lane's
capsule will carry (`dispatch: note — brief may conflict with directive <id> (0.83): …`). Notes,
never gates: the launch goes ahead. At exit the lane is triaged over the same state a batch
lane gets — its final message as `report`, captured through codex's `--output-last-message`
into a temp file of the wrapper's own (prepended like `--fast`, so it lands ahead of any
subcommand; a caller's own `-o`/`--output-last-message` is read instead and left in place),
the stderr tail the wrapper already forwarded, `check_output: null`, and the changes in `-C
<dir>` or the cwd — and one stderr line reports it: `dispatch: triage escalate (done .41 ·
blocked .03 · ask .62 · creep .05 · verify yes)`, with ` · cause <cause>` after the route when
the judge named one (below). The same function triages a batch lane, and
the route lands as `ev:triage` (§3.2). stdout is untouched throughout. Without the key none of
this exists — no capture flag in codex's argv, no request, no row, no note.

**Resuming a lane** (1.16.0). Measured (b200-cluster, 2026-10-01): lane d2c305dd ended rc 1 on
codex's `Selected model is at capacity` line — twice, then the footer — and the judge's row
said `cause: transient`, but every line main saw said only `triage failed (done .03 · blocked
.23 · ask .14 · creep .15 · verify yes)`. Main read the raw log for the reason, then worked out
by itself that a lane resumes as `hippo dispatch … -- <the same codex args> resume <session>
"<prompt>"` (codex's `exec resume [SESSION_ID] [PROMPT]`, codex's own options before `resume`,
as `codex exec resume --help` takes them on 0.159.2). So the triage line names the cause
whenever the judge named one — `triage failed · cause transient (done .03 · blocked .23 · ask
.14 · creep .15 · verify yes)`, one shape on the stream, in the record's `triage` (with `cause`
beside it) and from `--watch`; the harvest's route column, which named a failure's cause
already, now names any lane's. And a lane that ended killed, on a model-capacity error the
wrapper did not resume away ("A model at capacity" below — known with the judge off too),
whose cause is one a resume can clear (`transient`, `environment`), or that has a khala name,
however it ended ("A lane's environment and its khala name" above), ends on one more line:
`resume: hippo dispatch --kind <kind> --scope '<scope> (resumed)' [--task <task>] [--depth N] -- <codex args> resume <session>
"Continue the same task from where you stopped; do not redo finished steps; end with the report
your original prompt asked for."`. It is built from the record alone — `kind`, `task`, `depth`
and `codex_args` go on record at the launch, so a wrapper killed before its last line still
leaves `--watch` what it needs — quoted with `shlex` (a scope carrying quotes, `$(…)` or a
newline is data to the shell), the fixed continuation in double quotes. `codex_args` is codex's
arguments with the prompt taken off where codex's grammar puts it (last, after any `--`), a
`resume …` the lane was itself launched with taken off too (the first `resume` that is no
option's value), and its working root made absolute — `-C <cwd>` added when they name none, a
relative `-C` resolved against the lane's cwd — so the line resumes where the lane worked from
any directory. No session id, or no prompt to take off: no line — a missing line costs main a
look at the record, a broken one costs a lane. A batch lane's line has the same form and
resumes it as a single dispatch: the journal never sees that lane, and a later rerun of the
batch still relaunches the entry fresh — main picks one. A resume is a new dispatch with its
own usage (§3.2, `ev:usage`) and no brief of its own: its last argument is the continuation,
and the task is in the session, so it gets no launch notes and its triage reads `brief: null`
— weaker evidence than a first lane's route, where the report has to carry the task.
A resume's exec label is the session's (1.18.0): a slot its argv leaves `unset` — no `-m`, no
`model_reasoning_effort` — comes from the newest lane record of the session it resumes that has
it (the model, failing that, from that lane's wrapper `ev:usage` row, which reads codex's
banner), with a stderr line naming the lane; argv still wins, since a `-m` on the resume is what
codex runs; and a session no record names keeps `unset`, said on stderr, never guessed.
Measured (steno, 13 days on 1.17.1): 78 of 641 dispatches (12%) were resumes typed as `-- -C
<dir> resume <session> "…"`, recorded `codex/unset/unset` — a PRIORS `research ×
codex/unset/unset` row of n=61 — and a lane record of every one of those sessions named
`gpt-6.1-sol/high`. Its labels follow the same rule (`resumed_labels`): a resume that
names no `--kind`, `--scope`, `--task` or `--depth` takes each from the newest lane record of
its session — the scope with ` (resumed)`, as on the `resume:` line — and the command line
wins. The record is the source because the `ev:dispatch` row holds the labels but not the
session id; depth comes along because it is the session's, and `HIPPO_DEPTH` sets the
re-delegation clause its capsule re-injects. One stderr line says what came from which lane,
the exec beside it: `dispatch: resume of session <sid>: kind …, scope '…', task …, taken from
lane <id>; exec …, taken from lane <id>`. Not a resume of a named session: the missing-flag
usage error, unchanged; a resume no record names: the same error, saying `no lane record of
session <sid> to take them from` — never a default scope. Measured (2026-11-18): a resume
typed as `-- -C <dir> resume <session> "…"` failed on a missing `--scope` that main's own
restart checklist had dropped, while the lane record of that session held it. The wrapper's own
resume (below) stays inside one lane and one label.

**A model at capacity** (1.16.0). The stop above was a harness loss: at 15:59Z, 5 minutes into
a gpt-6.1-sol high lane, codex printed `ERROR: Selected model is at capacity. Please try a
different model.` twice and exited 1; main's resume of the same session, a moment later, was
accepted at once and ran to rc 0. Of the 17 lane records surviving on that machine it is the
one capacity failure; across all ledgers 3 failures carry cause `transient`. So the wrapper
resumes such a lane itself, with no flag and no setting: when codex exits non-zero, unsignalled,
with a session id, and the attempt's stderr ends — nothing after but blank lines and the
footer — on a line that starts `ERROR: ` and one of `CAPACITY_SIGNATURES` — today exactly the
measured one; a new signature needs a measured log, because a guessed one would resume failures
a resume repeats. Codex prints a command's output raw, so a lane that reads another lane's log
can print the same line; anchored to the line's start and to the attempt's end, such a quote
followed by a failure of another kind is no capacity loss. Then the wrapper waits
`CAPACITY_WAITS` (60s, 120s, 240s) and runs `codex exec <codex_args> resume <session> "Your
previous turn stopped on a server capacity error before you finished. Continue the same task
from where you stopped; …"`, up to three times. It stays one lane: one dispatch id and record, whose `attempts` holds each
run with its rc and why it ended; one raw log, each resume after a separator line; one report,
the last attempt's; one `ev:usage` at the end, read once from the rollout, which a resumed
session appends to with its count running on (measured: no reset across the resume above) —
summed per attempt, the first attempt's tokens would count up to four times; and one triage,
at the very end. The stream says `lane <scope> · <elapsed> · model at capacity — resuming in
60s (resume 1 of 3)` — no `?`, no `y/n`: the shell is silent for the whole wait, and its last
line must match none of the seven wake patterns — then `resumed: session <id> (resume 1 of 3)`,
or `model at capacity — all 3 resumes used; the lane ends`; the record's `waiting` gives
`--watch` its running line. The kill trap holds through the waits: a signal ends the lane at
once, killed. A batch lane gets the same through the same machinery — one journal exit, at the
end — and its entry's `timeout` bounds the whole lane, waits included: a wait that would end
past it is not started (`not resumed: the entry's timeout ends first`), and the lane ends on
the attempt before. A lane still at capacity when it ends — its resumes used, or its timeout too
near — ends on its `resume:` line, judge or no judge. This is no judgment taken from main: the
wrapper reads no report and decides nothing about the work — it asks again a server that refused to answer, on the one
line that says so, and every attempt stays visible on the record and the stream; the triage
and the verdict come once, over the lane as it finally ended.

**The agy executor** (measured 2026-12-03, agy 1.5.22, macOS). `hippo dispatch --executor agy
… -- <agy args>` runs the lane on Google's Antigravity CLI (`agy`) instead of codex; the flag
mirrors the manifest's `executor` key, `codex` is the default, and any other value is a usage
error naming the two. Everything after `--` is then agy's grammar. The executor's name on the
exec axis is `agy` — the agent that did the work; it also serves non-Gemini models — so the
label is `agy/<model>/<effort>`: `--model` and `--effort` as given; agy lists its models with
the effort in the slug (`agy models`: `gemini-4-hydrogen-low`) and also takes the base slug
with `--effort low|medium|high|xhigh|max`, so a trailing `-<effort>` that is one of those five
is split into the effort slot and the ledger model is the base slug, the one `prices.yaml`
carries; with neither, the slot is `unset`, as for codex — agy reports no default. One seam
holds what the two executors answer differently (`LANE_EXECUTORS`: an adapter each — the label,
the session a resume names, the prompt, the working directory, the resume arguments, the child
process — and the `Lane` that reads its stream); the record, the compact stream, `--watch`, the
kill trap, the fan-out breaker, the khala name, the `HIPPO_*` variables, `PATH` and triage are
the same code for both. What was measured, and each difference from a codex lane:

- **The stream.** `agy -p '<prompt>' --output-format stream-json` prints one JSON event a line
  on stdout: `init` (`conversation_id`, `init.model` — the slug as given, absent on a resume —
  `init.cwd`), `step_update` (`step_index`, `state` ACTIVE|DONE, `step_type`
  user_input|agent_response|tool|system_message; a tool carries `tool_name` and `tool_info`
  with `parameters` and, at DONE, `output`; an agent message arrives as many small
  `text_delta` events; a finished model call carries `usage`) and a last `result` (`status`
  SUCCESS|ERROR, `response`, `error`, `usage`). stderr was empty on every successful run. So
  for agy the wrapper reads *stdout* (and stderr with it, line by line into the same raw log,
  `<id>.log`), and adds `--output-format stream-json` itself: a caller's `--output-format`,
  `--input-format`, `-i` or `--prompt-interactive` is refused before anything starts, never
  overridden. stdin is closed as for codex, though agy did not block on an open one (7.1s to
  rc 0 with a pipe held open).
- **The report is extracted, not passed through.** codex's stdout is the agent's own output
  and passes byte for byte; agy's stdout is the event stream, so the wrapper writes the
  `result` event's `response` to its own stdout and to `<id>.out` when the run ends. An ERROR
  result is no report: its `error` goes on the compact stream (`error: …`) and the lane has
  none (`report: none`). The judge reads that same `response`.
- **The prompt.** The caller writes it in `-p` / `--print` / `--prompt`, exactly one. A
  prompt opening with dashes, given as `-p`'s next argument, failed in agy as "bad flag
  syntax"; `--print=<prompt>` took a prompt opening with `---` frontmatter, so the wrapper re-emits every prompt in that form. A bare word among the
  arguments is refused: agy would read it as the end of its flags.
- **The working directory.** agy has no flag for it — it works in the process's cwd
  (`init.cwd`), and `--add-dir` only adds directories. A leading `-C <dir>` in the agy
  arguments is therefore the wrapper's: taken off, and made the child's cwd. The lane agent's
  rule (the directory goes in `-C <dir>` inside the command), the triage's `git status` and the
  resume line hold for both executors. Anywhere but first, `-C` is refused.
- **No confinement.** With `--sandbox` on, a `touch` outside the cwd and `curl
  https://example.com` both succeeded. There is no "writable only here" mode: the worktree is
  the only isolation, as for a codex lane under `--dangerously-bypass-approvals-and-sandbox`.
- **The capsule comes from the plugin installed in agy** (§3.8), as a codex lane's comes from
  the plugin installed in codex. The wrapper gives every agy lane `HIPPO_DISPATCH`,
  `HIPPO_DEPTH`, `HIPPO_DIR` and `hippo` first on `PATH` — its `hippo` writes arrive as
  `src=executor` claims — and agy hands that environment to its SessionStart hook unchanged
  (measured), so the hook injects the executor capsule: the directives addressed to executors,
  the report line, the re-delegation clause. Where the plugin is not installed nothing is
  injected and nothing else changes (measured with it uninstalled: the lane ran and reported
  as before), and the brief must then carry what the lane needs (dispatch skill §2a). The
  wrapper does not check which case it is in. A resumed conversation is not injected again —
  agy fires SessionStart for a new conversation only — but the first turn's capsule is still in
  it. agy also appends the installed plugin's `bin/` to the `PATH` of the commands its model
  runs, last; the wrapper's entry is first, so a lane's `hippo` is the one that launched it.
- **The compact stream and the rows** keep their shape: `started: <model> · session
  <conversation id>` from `init`, `exec: <CommandLine>` for a `run_command` tool (counted in
  `cmds`), `<tool_name>: <parameters>` for any other tool (`write_file: <path>`), `said:` once
  per agent message, from the deltas joined — never a line per delta — and `error:` for an
  ERROR result or, when agy died before any event, its first stderr line. `.events.jsonl` gets
  the rows `LaneItems` defined — `exec`/`done` per tool (`rc` from the output's `Command
  exited with code N`, measured for 0 and 3; `out` what follows `Command output:`; no `rc`
  for a tool that is not a command), `said`, `end` — so `hooks/lane.ts` draws an agy lane
  unchanged; a tool that is not a command is drawn as a command row whose text is `<tool_name>
  <parameters>`. The agent row's first word comes from the record's `exec` (`agy · <scope> ·
  …`, `hooks/lane_row.ts`).
- **The record** keeps the field names codex lanes wrote first, because every reader —
  `--watch`, the mod, the resume lookups — already reads them and week-old records must still
  read: `codex_session` holds the conversation id and `codex_args` the arguments a resume
  starts from; the record's `exec` (`agy/…`) says whose they are, and a record with any other
  first slot is codex's.
- **Usage.** agy's `input_tokens` leave cache reads out (`cache_read_tokens` beside them;
  `total_tokens` = input + output), and `output_tokens` already hold the thinking tokens
  (a reply of `ok`: output 24, thinking 22). The `result` event's usage counts the whole
  conversation — 19,454 input on a resume whose own call spent 9,591 after a first turn of
  9,863 — while each finished model call carries its own, and on a fresh run they add up to
  the result exactly (9,890 + 2,466 = 12,356). So `ev:usage` is the sum of this run's calls:
  `tin` = input + cache reads, `tcached` = cache reads, `tout` = output (thinking once),
  `tokens` = `tin` + `tout`, `model` = the base slug. A resume is billed its own turn only and
  a killed lane what its finished calls spent; a run with no finished call has no row. The
  gemini rows of `prices.yaml` price it; a model with no row (an orchestrator slug) shows
  unpriced. The fan-out breaker reserves an unlisted model at the sheet's most expensive tier,
  as for any other.
- **Resume.** `agy --conversation <id> -p '<prompt>'` (aliases `-r`, `--resume`) continues a
  conversation with its context; `-c`/`--continue` takes the most recent and names none. The
  `resume:` line is `hippo dispatch --executor agy --kind … --scope '… (resumed)' -- -C <dir>
  <the lane's own options> --conversation <id> -p "<continuation>"`, printed for the same
  lanes as a codex one, and a resume typed by hand takes kind, scope, task, depth, model and
  effort from the newest agy lane record of that conversation, as a codex resume does from
  its session's. A conversation id is only ever looked up among agy lanes.
- **One attempt.** The capacity auto-resume above is codex-only: no agy capacity or quota
  failure has been observed, and a guessed signature would resume failures a resume repeats.
  An agy lane's `attempts` has one entry.
- **The kill trap.** SIGTERM to agy's process group mid-command: agy printed an ERROR
  `result` (`error: interrupted`, with the usage so far), `error: interrupted` on stderr, and
  exited 1 in 0.45s; the lane is recorded killed, with that rc and usage. agy runs each
  command in a process group of its own, so the wrapper's signal reaches agy and not the
  command — agy ended the command itself in that measurement; a command outliving an agy that
  was SIGKILLed after the 5s grace is not reached by the wrapper's final group kill.
- **Errors.** A bad model, an unknown conversation or a `--model …-low` with a different
  `--effort` end rc 1 with an ERROR `result` on stdout and the same text as `error: …` on
  stderr; the last is also refused by the wrapper before the launch. Triage reads, in place of
  a stderr tail, agy's stderr lines, each finished tool with the end of its output and an
  ERROR result's text — never the JSON.
- **khala.** The lane gets its name and parent in its environment as any lane does;
  `.khala-codex-session` is khala-codex's and is not written for an agy lane.
- **Batch.** `executor: agy` in a manifest launches `agy --model <model> --effort <effort>
  <args> --print=<prompt>` in the entry's `cwd`; `<id>.out` is the extracted report and
  `<id>.err` the raw event stream. The plan's ladder is codex's (the gpt rows): an agy entry
  gets no suggestion, so its `model` is required even where the judge would route a codex
  entry, and what a single launch would refuse is a manifest problem. `--fast` is codex's
  service tier and is refused with `--executor agy`.

**Batch** (1.12.0). One launch per call was the right shape until the batches were not: a
measured 222-lane "fleet" cost $2 to run, while the orchestrator model driving its launch/harvest
loop cost ~$13 in turn-loop context re-feeds — the ceremony around the lanes cost six times the
lanes. `hippo dispatch --batch <manifest.yaml>` moves exactly that ceremony into the wrapper —
fan-out, concurrency, id capture, parent stamping, usage collection, breaker checks, journaling,
resume — and leaves the model what needs a model: selection (writing the manifest) and judgment
(verdicts). The manifest is **per-batch data, authored fresh like a brief, never standing
config** — the routing.yaml retired to §4 would have frozen a judgment; a manifest records one
batch's already-made routing and expires with the batch. Each entry launches through `codex
exec`, stamped with `HIPPO_DISPATCH`/`HIPPO_DEPTH` and recorded as `ev:dispatch` + `ev:usage`
exactly like a single dispatch — the §3.2 schema is unchanged, and usage rides the same stderr
banner and footer this section already reads. The manifest keeps its `executor` key with
`codex` and, since the agy executor above, `agy` as its valid values; the `claude -p` adapter beside it was retired in 1.15.0 (§4), and a
manifest that still names it fails with one line saying what replaced it.

A journal beside the manifest records every launch and exit, and since 1.14.0 the journal — not
a flag — decides what a run does. **No journal**: every entry launches. **Unfinished entries**:
the run resumes by itself, and says so first (`resuming <manifest>: N to relaunch, M skipped`).
Entries whose last exit (and check) passed stay done; the rest relaunch unless their latest
triage named a cause a relaunch cannot clear — `capability` or `spec` needs a different brief,
then a new entry — and those are skipped with a journal `skip` record and one stderr line naming
them and their cause. No triage, or a triage that named no cause, relaunches: a filter that
cannot read the cause must not be the reason a lane is dropped. **Every entry done**: nothing
launches. Every run then ends with the harvest (below); to start over, delete the journal. A
relaunch mints a **new** dispatch id, because two launches are two facts and the ledger never
rewrites one. `concurrency` is a manifest key. An entry's `cwd` (default: the batch's own, and
resolved and checked at validation) is the child's working directory and its check's; a lane
may carry `-C` in `args` instead — triage reads whichever directory the lane worked in. The
flags that used to choose all of this measured zero calls across 28 projects and were retired
(§4): a feature that needs a flag is a feature main does not use.
An entry's optional
`check` command runs after the child exits and its rc lands in the journal — **evidence, never a
verdict**: batch writes no `ev:outcome`, because a passing check is not acceptance and the
judgment belongs to main at any scale (principle 3 does not dilute with volume). The circuit
breaker gates batch launches through the same arithmetic as single ones — factored into one
verdict function both paths call, consulted before every launch — and, as ever, main is never
gated.

The verdicts return through one call once judged: `hippo log outcome --from-batch <journal>`
reads verdict rows as JSON-lines on stdin and resolves each `(entry, attempt)` through the
journal's latest exited attempt to its dispatch id — **serialization after verification, never
verification** (a 222-lane batch's verdicts cost 222 scalar calls before this). A row lands only on a
dispatch whose executor claim still awaits a verdict, carries its own `note`, and the whole
input validates before the first append; everything exceptional — an earlier attempt, a
deliberate re-verdict, a lane that never claimed — keeps the scalar command, where the
exception stays visible.

Measured against its predecessor on the same 200-algorithm "fleet": the orchestrator's cost fell
$13.07 → $9.23 (turn-loop input nearly halved, 19.6M → 10.9M tokens) and wall time 42 → 28
minutes. The run also measured the shape's one hazard: with judgment moved out of the launch
loop, 130 *identical* check failures (one missing `pytest.ini` — a defect the loop-driving
orchestrator of round one had diagnosed once and fixed globally) were paid as 130 per-entry
repair lanes. Batch replaces the loop's ceremony, not its judgment — mass-identical failures
still deserve a diagnosis before a repair manifest (the dispatch skill says so now).

**Harvest triage.** What remained expensive after batch was the *reading*: the $9.23 above is
almost entirely main opening 222 lane reports to reach 222 verdicts, and the 130 identical
failures were paid as 130 repair lanes because nothing clustered them first. The judge (§3.9)
moves the reading, and only the reading: at every lane's exit the wrapper hands it that lane
whole — the full brief, the full report, the stderr tail with codex's banner filtered out, the
check output, and `git status --short` + `diff --stat` of the directory the lane worked in —
and asks eight literal questions about it. Code, not the model, turns the answers into a
**route** (`failed` from the exit codes alone, then `no-go-candidate`, `accept-candidate`,
else `escalate`) and a `verify` hint, against thresholds that sit in `clerks/jev/harvest.yaml`
next to the questions they belong to. A route is evidence of exactly the standing a check rc
has — `accept-candidate` is not acceptance, and batch still writes no `ev:outcome`. The record
lands in the journal as a `triage` line with every probability and in the ledger as
`ev:triage` (§3.2), and the progress line gains `triage=<route>` (and `cause=<cause>`
when the judge named one, 1.16.0). Over budget, the state is
trimmed in one fixed order (stderr, brief, changes, then the report from its *head*, since a
lane's summary of itself is at the end) and the record names what was cut — the journal line
and the `ev:triage` row's `trimmed` — no silent shortening, and no answer invented for a judge
that failed: `route: null` and an `ev:clerk name:jev-harvest ok:false` row are the record. A
structured report (a Workflow's JSON result, §3.5.3c) is never cut through the middle: every
key and item stays, and every string in it is cut to the one longest length that fits,
keeping its head, where a finding or a field states its point. Below `TRIAGE_LEAF_MIN` (120
characters, about a sentence per item) it no longer says what the result said, so such a
report is left whole, the judge refuses it as over budget, and the caller prints that reason
on stderr (single dispatch and the scribe alike).

**The harvest.** Every run ends with it, on stdout above the summary line (which stays last).
Each exited entry is read — the triage its latest attempt already carries, or a fresh one where
it has none (the judge was off then, or failed on an earlier run; a lane is never read twice in
one run, and never re-read once it has a route) — the failures are clustered, and one table
prints: id, rc, check, the lane's own claim, route, verify, the numbers that produced the
route, and the path to the file that holds the diagnosis, sorted so what needs main's eyes
comes first. Clustering is greedy and one-pass: each failure is asked once against the
representatives found so far — "would one fix clear both?" — and joins the first above
`same_cause_at`, else opens its own cluster. It is a high threshold on purpose, since a wrong
merge hides a defect behind another's diagnosis while a wrong split costs a second read. The
footer names each cluster and then hands main the two next commands: the same `hippo dispatch
--batch <manifest>` when some failures carry a cause a relaunch could clear (`transient`,
`environment`) — rerunning it *is* the resume — and the `log outcome --from-batch` line for
`<manifest>.verdicts.jsonl`, which the harvest rewrites with one row per `accept-candidate` and
none for a failure — a failure needs a diagnosis, not a verdict. The note on each row says main
confirmed it, because main is expected to read the table and pipe the file only if that is
true. A lane whose `kind` is `verify` is read once more: its report is split into findings in
code (a finding is a bullet, a numbered item or a heading, plus the lines under it), each one is
scored for severity and for whether it is a defect at all rather than a preference or a
question, and the top five ride under that lane's row worst-first — the verifier is told to
report everything and let the collection side filter (dispatch skill §4), and that filtering
was a main turn per verifier. All of the judged part exists only where the judge does: with no
`TYPESAFE_API_KEY` there is no triage record, no ranking, no route column and no verdicts file,
and the table prints with its judged columns as `-` and one stderr line saying so.

**The plan.** `--batch <manifest> --dry-run` launches nothing and prints the plan; with the
judge on, the same pass runs ahead of every launch over the entries about to launch, printed to
stderr before the batch starts. §9.6 turned routing into "what is the cheapest exec that clears
the bar", and PRIORS answers half of that — what a `kind × exec` has cost and returned. The half
no ledger can know before a launch is how hard *this* brief is, which main has been guessing off
the priors page. So the judge is asked five literal questions about each entry's brief — scope,
novelty, how completely the goal is specified, whether a machine could confirm completion, and
which kind of work it is — and code does everything after that: the tier the difficulty demands,
the model that tier resolves to on the gpt rows of `prices.yaml` (the lowest *price level* is
`cheap`, the highest is `top`, the second highest is `mid` — levels, not rows, because two
generations of one model can share a price and would otherwise make `mid` a twin of `top`;
within a level the sheet's first row wins; read at call time so a price refresh moves the
ladder), the effort, and then at most one step of adjustment from the ledger's own cells — a
tier this kind keeps failing at goes up one, and the cheapest tier whose record clears the bar
takes the work. A probe on real
briefs (three algorithm briefs from a consuming project against one cross-cutting design brief,
20 questions, 0.7s) separated them cleanly: scope 0.9 vs 3.0, design judgment 0.0 vs 2.8, spec
gaps 0.1–0.3 vs 2.0, a named check 0.7–0.8 vs 0.1. The output is a table, the notes an entry
earned and `<manifest>.plan.jsonl`, one record per entry so a batch's routing decision can be
joined to its outcomes later. The notes: no `check` where the brief names nothing runnable; a
`kind` outside the vocabulary PRIORS aggregates on; a routed model two tiers from the demand
(`reads top-tier (…) — routed to gpt-6-luna/medium`); and a brief that may contradict a
directive its lane will carry — the same pass asks `clerks/jev/brief-check.yaml`, one question
per live directive with audience `executor|all`, and notes those at or over 0.7 (metered as
`jev-brief`; the measured incident is a fail-closed NO-GO from contradictory clauses).
**Auto-routing**: an entry that leaves `model` unset launches on the suggestion, model and
effort both; one the judge could not route stops the run before anything launches, and with the
judge off it fails validation exactly as before (`model is required`). An entry that names its
own model is still read, and only ever gets a note. **The manifest is not modified** — a
suggestion that rewrote the file would be the frozen config of §4 with an extra step; this one
is computed fresh per run and expires with it. With no key `--dry-run` still prints the ladder,
what each entry already routes to and the priors evidence for it, with the difficulty columns
as `-`. Since 1.16.0 it also writes the batch's Workflow face (below).

**Two faces in Claude Code** (1.16.0). Measured in a consuming project: a session launched
`hippo dispatch --batch m.yaml 2>&1 | tail -40` as one background Bash call — one shell row,
nothing visible until the batch ended; without the `tail`, every lane's compact lines
interleave in one stream. What Claude Code draws was measured with probes (2026-10-01). Only
agents get rows. A Workflow shows at three levels: one footer row per Workflow (name, an agents
done/total bar, elapsed, tokens); `/workflows`, its phases with done/total and each agent as
label · model · tokens; and one agent's detail — status, tool-call count, `idle Ns`, the head of
its prompt, an Activity list showing each tool call as its *command* text, truncated (not its
description), and the Outcome, its final reply. A blocking foreground Bash call shows only its
command and `running` while `idle` keeps counting; an agent that makes a short call every ~10s
shows each result as it lands. The plugin's subagentStatusLine ran about every 5s for plain
Agent rows (stdin task: `{id, type: "local_agent", status, description, label, model,
tokenCount, …, cwd}`) and not once during a 76s two-agent Workflow — so nothing hippo prints can
change the first two levels, and a Workflow lane's live progress can only be its relay's own
tool results, at the third (the `AgentRow` hook that replaced the status line, §3.6 "The
row", is unmeasured for a Workflow's agents). One short poll by a sonnet/low relay cost ~16.5k cache-read + ~200
cache-write + 155 output tokens ≈ $0.004 (Sonnet 5.5: $2 in, $0.10 cache read — $0.20 when
measured, cut by 2026-10-12 — $2.50 5-minute cache write, $10 out per Mtok). The dispatch
skill gives main two ways to run a batch.

- **Watched lanes — the Workflow face.** `--dry-run` writes `<manifest dir>/<stem>.workflow.js`
  and names it on stderr with the call that runs it — `Workflow({scriptPath: "<abs path>"})` —
  and the harvest command after it. The script launches each entry as `agent("hippo dispatch
  --batch <abs manifest, shell-quoted> --entry <id>", {agentType: 'hippo:lane', label: <scope,
  ≤48 chars>, phase: <kind>, model: <the lane's label, `hippo[<model>:<effort>]` — above, "What
  a relay is shown as">})` through a promise pool holding at most the manifest's
  `concurrency`, and returns `{entry id: the relay's reply}`. It keeps the rules a Workflow
  script must: `meta` first and a pure literal — it is JSON, so a test parses it back — with
  one phase per distinct kind in entry order; plain JavaScript; no clock, no randomness, no
  global but `agent`. Every string from the manifest is JSON-encoded with `ensure_ascii`, so no
  quote, backslash, newline or U+2028/2029 in a scope, kind or path can end a string early (a
  test runs `node --check` on it and runs it under a stub `agent()` with such strings). Each
  lane has its own transcript in the mod. When the model relays it, the lane's record
  says `face: "workflow"`, so `--watch` polls
  every minute instead of every nine: one Activity line a minute per lane — `lane <id> running ·
  3m12s · 14 cmds · last: exec: pytest -q`. With Sonnet this added ≈$0.004 a minute to the
  relay's ≈$0.02 start and end (the 24s measurement above, at Sonnet 5.5 prices). The window is the record's
  choice, not the relay's: `agents/lane.md` stays one fixed body with no window in it, and an
  explicit `--for` still wins. After the Workflow, `hippo dispatch
  --batch <manifest>` harvests; like any rerun it first relaunches what failed with a cause a
  relaunch could clear, so after a failure it goes the one-row way. Each relay runs its own
  lane as a background call of its own, so each lane has its own deadline (the lane agent
  above): the face is not bounded by the host's limit as a whole.
- **One row — a wide batch.** `Agent(subagent_type: "hippo:lane", description: <batch scope>,
  prompt: "hippo dispatch --batch <manifest>")`. A full run prints `batch:<bid>` (`b` + 32 hex)
  first on stdout and keeps `.hippo/lanes/<bid>.json` — `id manifest stem pid started total
  todo skipped launched running ok failed done running_ids last last_at journal harvest`, then
  `status` (`exited|killed`), `signal`, `rc`, `error` when the run died (an unrouted entry, a
  wrapper exception), and `ended` last — rewritten whole by the batch process alone, at every
  lane start and exit and at the end. The relay takes whichever of `batch:<id>` and `dispatch:<id>` comes first in its
  output, and `--watch <bid>` reads the record: running, one line — `batch <stem> running ·
  <elapsed> · <r> running · <d>/<t> done · <f> failed · last: <scope>: <event>`, the newest of
  the batch's own events (a lane started, exited) and its running lanes' — and exit 3; ended,
  `batch <stem> exited rc=1 after 12m03s · 7 launched · 5 ok · 2 failed · 3 skipped`, then the
  harvest, and exit 0. The harvest is the run's stdout from the table on, kept as `<bid>.out`;
  up to 40 lines it is printed whole, past that by path with the summary line — the relay
  copies its last call's output into its reply verbatim. A path keeps a 222-row table out of
  the reply, including when the model relays it. The agent's row
  reads the same (§3.6, "The row"). An x on it is SIGTERM to the relay's shells, which reaches
  the batch's handler: the lanes are signalled as before, and the batch record says `killed`
  within 0.5s — the main thread wakes twice a second while lanes run. Outside the lanes, in the
  plan pass or the harvest, the signal now ends the run where it stands and is recorded, where
  before it took its default action with nothing on record. The whole batch is one background
  call, so the host's deadline bounds the whole batch — two hours unless `BASH_MAX_TIMEOUT_MS`
  is raised (the lane agent above); a wide batch that may run longer needs it raised, or the
  Workflow face.

Codex has no agent panel and keeps the plain Bash form of both.

**One entry** (`--entry <id>`) is the Workflow face's call — its generated script makes it, and
main never types it (§4). It runs exactly one entry through the batch machinery: manifest
validation, the journal and its resume decision for that entry, the breaker, `check`, parent
stamping, usage, triage, the kill trap — and when a lane runs, prints its `dispatch:<id>` first,
as a single dispatch does, for the relay to grep. The journal decides as it does for a full
run. A done entry launches nothing and prints `dispatch:<the lane that did it>` with that
lane's final lines (exit 0), so its relay's watch ends at once on the same lines. An entry
whose latest launch has no exit while the process that launched it still runs — the launch
line carries that `pid` — launches nothing and names that lane (exit 0). A held entry — its
latest triage named `capability` or `spec` — launches nothing and says why (exit 5), and a
breaker stop says why on stderr (exit 2): neither has a lane, so neither prints an id, and the
relay passes the text on from its output file (lane.md step 4). An entry with no `model` takes
the routing its dry run recorded in `<manifest>.plan.jsonl`, or, with no record, is planned
alone as a full run would plan it and its record merged into the file; with neither it stops
before the launch (`model is required`), and the dry run names such entries when it writes
the face.

Two faces can overlap on one journal — main runs the harvest while the Workflow's relays still
launch — so a launch decision is read twice: once up front (a full run's resume split; an
`--entry` before it is routed), and again in the locked region that appends the launch line,
where an entry another process launched, finished or held meanwhile is not launched after all
(a full run says so on stderr and counts it skipped; `--entry` answers as above). One read and
one launch line under one lock: no entry runs twice, and an attempt number names one launch —
measured before this, two `--entry` processes started together both launched attempt 1. The
harvest leaves out an entry whose newer attempt runs in another process and names it under
the table: its latest exit is stale. Several processes append to one journal, so every journal
write — and every read a launch decision rests on, and the breaker's admit-then-record region
— holds an `flock` on the manifest file beside the in-process lock: the manifest always
exists, and locking it creates nothing the journal logic would read. Which exit or triage is
an entry's latest is read off its attempt, never its place in the file.

### 3.6b The distiller split — the clerk writes the page, the code does the sums

`hippo prior distill` computes the whole scorecard itself — the dispatch ⋈ outcome join, the
first-pass rate per `kind × exec`, the refuted+revised share per exec, attribution, unjoined
outcomes, stale dispatches, open reviews, clerk overhead — and hands the clerk a fact sheet
instead of the ledger. The clerk writes every sentence of PRIORS.md; it writes no number that is
not already on the sheet.

This is not a style preference. Measured on a consuming project (293 events): **all seven cells
the clerk produced disagreed with the ledger**, in both directions, and against the formula the
clerk's own prompt states. Two of the errors changed the advice — `no-go` outcomes counted as
failures invented a worst-performing cell (`perf × xhigh` reported 5/8, actually 2/2, below the
sample threshold entirely), and two verify cells read 100% while each hid a refutation, which is
precisely the number the verification-budget advice is derived from. The join is deterministic, so
a model was the wrong instrument (principles 4 and 6), and PRIORS is read as evidence — a page
whose digits cannot be trusted is worse than no page.

The same page measures the judge (1.14.0): a `triage agreement` section tables each triaged
dispatch's route — the latest `ev:triage` recorded before main's first verdict, which is what
main had in front of it — against that verdict, route × result, with one line under it for
`accept-candidate` precision (accepted or revised, of the accept-candidates that got a verdict).
A scribe triage (§3.5.3c) counts wherever it lands: it is written at Stop, usually after a
verdict main typed that turn, and neither main nor the clerk ever sees it — an independent
reading, which is what the table measures. A ledger with no triage row gets no section. The
open items leave out native runs (`ag-` ids) with no verdict and give their count on one line:
hippo records every Agent and Workflow run, so an unjudged quick look-up is not a forgotten
lane, and a list of them would bury the lanes that are.

**The first verdict needs an ended delegation.** Every reader of a verdict — the routing table
and the triage agreement here, and beside the page the in-flight line, the scribe's re-judge
rule, `task:` resolution, main's second-verdict note and the auto-distill count — goes through
one function, `verdict_rows`, which drops a lane's claim (§9.2) and a scribe outcome stamped
before its delegation ended (§3.5.6b). The end is dated by the first row written at it: a
lane's `usage`, which its wrapper writes at the exit, or a native run's `usage` or `triage`,
which the scribe's own code writes in the run that saw the end (§3.5.3c). A lane's `triage`
dates nothing: a batch harvest asks the judge again, on a later run, for a lane whose triage
failed or was off at its exit (§3.6), and a lane with no `usage` — the parse gap a killed lane
can leave — would otherwise have its end dated to that run. The scribe writes the clerk's
events, then a run's end rows, then its own `turn-scribe` meter, so an end row of its own with
no meter between it and the outcome came from the same scribe run: the run ended in the window
the verdict was read from, and the verdict stands — 15 native verdicts in 5 ledgers sit exactly
there, one a second before its usage row, so ledger order decides, not the clock. With no end
row nothing is skipped, since there is nothing to date the verdict against, and the ledger is
never rewritten: the view reads it differently, and re-derivably (principle 5). The lane
record's `ended` is not read here — records are pruned after a week (§3.6), and a view that
read them would change its answer as they go.

Measured over the 13 ledgers on this Mac (2026-10-02): 4 of 77 scribe outcomes are set aside —
steno's two accepts (§3.5.6b), a steno `no-go` stamped 13 seconds after its launch while the
lane ran on for 3.5 minutes and 748k tokens, and an mlx-vlm `accepted` 73 seconds before its
lane's exit, whose own claim then said `revised`. steno's first-pass rate went from 238/288
(82.6%) to 236/287 (82.2%), 107/129 to 105/128 in the 14-day window PRIORS reads, and its
`audit × codex/gpt-6.1-sol/high` cell from 2/4 — a printed 50% — to 0/3, under the bar; its
triage table gained the two routes the premature accepts had hidden, since a route recorded
after the first verdict is not read. A steno checkup had flagged 6 such rows from their notes;
the ones with no end row to date them against stay as they are.

The page no longer waits for a manual run: the scribe regenerates it when it is due (§3.5.8), and
`hippo prior distill` stays for the run nobody wants to wait a week for.

Cells under n=4 get no rate but are still named with their n: a percentage over n=1 reads as
evidence and is not one, while dropping it silently leaves the reader unable to tell a suppressed
cell from an absent one. The raw ledger is deliberately not sent — everything the page needs is on
the sheet, and shipping 300 JSONL lines only offers something to recompute from, badly.

### 3.7 Skills (three)

> Naming: the plugin name is `hippo`, so the slash prefixes are `/hippo:hippo`, `/hippo:checkup`
> and `/hippo:dispatch`; the CLI command (`hippo`), `.hippo/` and the `HIPPO_*` environment
> variables use the same name.

- **`hippo:hippo`** (~3KB) — the main nudge skill. Its description is the fixed line
  "This is your hippocampus. Always use it." — that single line sits in every session's skill list
  and is the only thing that invites use (principle 2: a short description rather than a resident
  injection). The body is the document models actually read — measured 2026-09-23, Codex lanes
  read it 856 times while `--help` was called 405 times in 19 projects — so it carries the whole
  grammar in one block (every command, flag and enum value, held to `build_parser` by a test),
  when to reach for each, and what runs by itself. One screen; anything larger is a regression.
  It names the id a native run is recorded under — `ag-<agentId>`, or `ag-<runId>` for a
  Workflow, whose launch result prints a `Task ID` first and the `Run ID: wf_…` four lines on; a
  ref built from the Task ID names nothing hippo will ever record — and asks main to name exactly
  one task id in a brief or script (the scribe links a run only when its brief names one task id;
  a second, anywhere in it, links none — §3.5.3c) and `ag-wf_…` when it states a Workflow's
  verdict. Measured 2026-09-26: in this repo's ledger 0 of 4 Workflow rows had a verdict — one's
  task done and its branch merged — and 1 of 4 a task, against 2 of 3 subagent rows with a
  verdict; mlx-vlm linked 1 of 17.
- **`hippo:checkup`** (~5KB) — a `/doctor`-style project diagnosis. It reads the ledger, PRIORS,
  failures, cursor gaps, recent transcripts and CLAUDE.md/memory, then reports waste patterns
  (retry loops, limit stalls, orphan dispatches), directive hygiene (stale, contradictory or
  costly directives versus the documents, from the notes `directive list` prints — the pass the
  capsule's `directives:` line points at, §6) and clerk health (gaps,
  failures, overhead, and why PRIORS is stale when auto-distill has not fired). Proposals are
  recommend-first, at most two AskUserQuestion rounds, with reversibility stated. Nothing is
  applied automatically.
- **`hippo:dispatch`** (~10KB, from 16KB — a third of it described batch flags retired in 1.14.0)
  — the revised "fleet-dispatch", now "delegation lanes": the measured lessons only, the flags
  left to `hippo:hippo`. The key revisions (all grounded in the audit and the guide): a verifier
  **reports everything and main filters** (with a literal-minded model, a severity ceiling
  genuinely hides findings); the verification budget is **proportional to the refutation rate
  in PRIORS** rather than a fixed ritual; no re-verifying one's own work (boundary verification
  only); safety statements about GPUs and memory use neutral vocabulary (10 measured
  content-filter false positives); grep the shared and individual brief clauses for
  contradictions before composing them; symbol coupling is checked across lanes; and the gate
  check and the push must always be separate calls. Measured use: 7 invocations plus 37 file
  reads across 28 projects, against 2 for checkup. Its routing table names the shape beside
  the role — one scoped worker to an Agent, a fan-out or a panel read as one result to a
  Workflow (whose `isolation: 'worktree'` replaces the manual worktree step), what PRIORS or a
  directive sends to codex to a codex lane or `--batch` — and leaves the executor to that
  evidence: until 2026-09-26 no passage compared the three, while a live directive in this repo
  sent implementation to Claude subagents. The lane agent's Workflow form (§3.6) sits beside
  its Agent form and `--batch`, whose two faces in Claude Code — a Workflow of relays, one per
  lane, or one relay for the whole batch — it names with their price (1.16.0).

### 3.8 Hosts (Claude Code · Codex CLI · Antigravity)

The same repo is a plugin for three hosts. Three of the four layers (CLI, clerk, skill) were always
host-agnostic and only the hooks were host-bound — and that wall came down when codex grew a hook
engine (measured on 0.144.6). Antigravity (`agy`) is the third host and a partial one: the
capsule and the skills, no scribe (below, §5).

| | Claude Code | Codex CLI | Antigravity (agy) |
|---|---|---|---|
| Manifest | `.claude-plugin/plugin.json` | `.codex-plugin/plugin.json` (names the `skills` and `hooks` paths) | `.antigravity-plugin/plugin.json` (a closed schema; it names no paths — agy finds `skills/`, `agents/` and the root `hooks.json` by itself) |
| Hooks | `hooks/hooks.json` (the default) plus `hooks/claude-hooks.json`, named by the manifest — all four, and the lane-row hooks module (§3.4) | `hooks/hooks.json`, named by the manifest — SessionStart and Stop, **the same file**; event keys (PascalCase), matcher, stdin payload fields and the SessionStart `hookSpecificOutput.additionalContext` envelope are all identical (codex ≥0.146 rejects bare text, §3.4) | the **root `hooks.json`**, a different format (named groups → events → handlers) — SessionStart alone, the same script with `agy` as its argument; stdin is camelCase, the envelope is `injectSteps` (§3.4) |
| Plugin `bin/` | added to PATH automatically | **not added** → a skill resolves `bin/hippo` relative to its own SKILL.md; a dispatched lane gets it from the wrapper (§3.6) | appended to the PATH of the commands the model runs (measured, undocumented); not on a hook's PATH, so the hook calls `bin/hippo` by its own location |
| Transcript | Claude JSONL | codex rollout JSONL — `digest_lite.py` detects the format from the first lines and reduces both to the same line vocabulary | a step JSONL of its own; nothing reads it (§5) |
| Agent panel | `agents/lane.md` (`hippo:lane`) + the `hooks/lane_row.ts` mod drawing its row (§3.6; a build without `AgentRow`, before 2.1.323–2.1.327, draws the default row); a batch is a Workflow of relays (`--dry-run` writes it, each entry `--entry <id>`, polled each minute) or one relay row (`batch:<bid>`) | none — a lane or a batch launches through plain Bash, and `hippo dispatch --watch` works the same on a lane's or a batch's id | none, as for codex; `agents/lane.md` is skipped by agy's loader (below) |

Constraints specific to codex (0.144.6):

- **Hooks are skipped silently until they are trusted.** Review and trust them once through
  `/hooks`, or bypass with `--dangerously-bypass-hook-trust`. If the capsule never appears after
  installing, look here first. The trust is keyed by the hooks file's path in the plugin
  (0.156.1), which is why codex's file never moves (§3.4).
- Installing and trusting hippo in the Codex host is also what gives **dispatched lanes** their
  capsule (start + post-compaction, §3.4): `codex exec` fires plugin hooks — the reason
  `clerk_run.sh` must pass `--disable hooks` — so a lane launched by `hippo dispatch` carries
  the gate's env either way. Smoke-test the exec-mode compact event once per codex upgrade;
  0.144.6 is the measured baseline.
- The project `.codex/` layer loads **only in a trusted project** (plugin hooks are unaffected).
- `"async": true` parses but is **skipped** — a Stop hook earns its non-blocking behavior by
  detaching itself (our `stop.sh` already does, with setsid and all three streams closed).
- The `version` in the three manifests must match (a test, CI and `release.sh` each check it).

Antigravity, every fact measured on agy 1.5.22, macOS, 2026-12-03:

- **Install.** `agy plugin install <dir | https://github.com/<owner>/<repo> | name[@marketplace]>`
  puts the plugin in `~/.gemini/config/plugins/<name>/`. A directory is **copied whole** — the
  working tree arrived with `.git`, `.hippo/`, `tests/` and `.DS_Store`, 23 MB. A repository URL
  is a shallow `git clone` of its default branch (`main`, hippo's release branch — the shipped
  allowlist and nothing else), `.git` kept; `…/tree/<branch>` takes another branch (a missing
  one fails in `git clone`), so `…/tree/dev` installs the development tree. There is no update
  command: installing again replaces the directory ("replaced existing installation"), and
  that is the update. `agy plugin uninstall hippo` removes it.
- **The manifest is what stops a conversion.** A repository with `.claude-plugin/` and no agy
  manifest is not refused: `agy plugin install` converts it (`Source: claude-code`), writing a
  root `plugin.json` and a root `hooks.json` from `hooks/hooks.json` — for 1.20.2's `main` that
  was SessionStart *and Stop*, each `bash "./hooks/<script>.sh"` — and reporting the lane agent
  installed. With `.antigravity-plugin/plugin.json` (it wins over a root `plugin.json`) the
  plugin loads as written (`Source: antigravity`): 3 skills, 1 hook, no agent.
- **Hooks are read only from the root `hooks.json`**; `agy plugin validate` says of
  `hooks/hooks.json` "never loaded". Neither other host reads the root file: Claude Code
  2.1.335 builds a plugin's hooks path as `hooks/hooks.json` plus what the manifest names
  (its loader, and `claude plugin validate .` printed the same report with and without the
  root file and `.antigravity-plugin/`), and codex 0.173.0 reads the path its manifest names,
  `hooks/hooks.json` by default — its bare `hooks.json` is the one in a config folder
  (`~/.codex/`, `.codex/`). The two files never merge: agy's has no `hooks` key and the other
  hosts' has no named groups.
- **The hook process** runs with the plugin root as its working directory and the launching
  process's environment unchanged (`HIPPO_DISPATCH`, `HIPPO_DIR`, `PATH` all arrived), plus
  `PLUGIN_ROOT`, `PLUGIN_DATA` and `ANTIGRAVITY_CONVERSATION_ID`. The command is written
  relative (`./hooks/…`) as agy's docs ask. stdin is one JSON object: `hookEventName`,
  `conversationId`, `rootConversationId`, `cwd` (the session's, not the hook's),
  `workspacePaths`, `transcriptPath`, `artifactDirectoryPath`, `modelName`, `lastUserInput`.
  `cwd` is the one key the script reads, and it has the name the other hosts use.
- **SessionStart** fires once for a new conversation, before the first model call — measured in
  headless `agy -p`, which is how a lane runs; the interactive TUI was not driven — and not on
  `--conversation`. Its stdout is `{"injectSteps": [...]}`;
  the injected text reaches the model as a system message (it quoted a marker back) and is a
  `SYSTEM_MESSAGE` step in the transcript. Output agy cannot parse is logged and ignored
  (measured, §3.4), as its docs say of a non-zero exit. No trust step: an installed plugin's hooks run.
- **Skills** load from `skills/<name>/SKILL.md`: all three (`checkup`, `dispatch`, `hippo`),
  the largest 16 KB and 237 lines against agy's 24,000-byte body limit. The manifest can add
  skill directories, not leave one out.
- **`agents/lane.md` stays out.** It is Claude Code's relay, with Claude Code's tool names, and
  agy's docs warn that an unknown tool name can hang a subagent. agy skips it twice over:
  `tools: Bash, mcp__hippo__codex` does not parse as its list of strings, and with that written
  as a list `model: haiku` is refused as a model tier (both measured: 0 agents installed, `agy
  agents` lists none). The manifest has no field that leaves an agent out, so nothing else
  holds it back, and the price is one line in `agy plugin validate`. A test pins that at least
  one of the two stays true.
- **`agy plugin validate --strict --json`** on this repo: an *error* for `agents/lane.md` (the
  skip above — accepted, it is the wanted outcome, and install exits 0 with it), a *warning*
  that `hooks/hooks.json` is never loaded (accepted: it is the other hosts' file and cannot
  move, §3.4) and a *note* that there is no logo (accepted: the logos are not shipped). So
  `validate` exits non-zero on this repo by design.

### 3.9 The judge (Jev)

TypeSafe's Jev is a judgment-only model: it takes a `state` (a string or a JSON value) and a map of
typed questions, and returns probabilities — it cannot write prose, which is exactly why it is safe
to point at an untrusted transcript. Three question types: `noul` (one yes/no →
`{"noul": 0.87}`), `choice` (pick one of the named options → the option, a confidence and the
distribution) and `score` (an ordered ladder of levels → a number, a confidence and a legend).
`POST https://api.typesafe.ai/v1/systemone`, `Authorization: Bearer $TYPESAFE_API_KEY`, body
`{"model": …, "state": …, "questions": {…}}`; the reply carries `answers` and `usage`.
Measured on this machine (2026-09-23): 0.7–1.5s per request, a 20-question probe and a
77-question probe each answered in one round trip (the 77 in 0.9s). The cost is a third budget —
it is charged to neither the Claude nor the Codex subscription — and is treated as zero here.

**Large context is the point.** What separates this from a BERT-class classifier is that it takes a
large, messy state — a whole digest, a whole lane report, a brief beside the live directive set —
and returns a calibrated judgment over it. Code pre-filters *irrelevant* material and never shrinks
relevant volume. The hard limit is the model's context (32k tokens for the state plus the longest
question, 64k for the request), and the client owns it: `JEV_STATE_BUDGET_CHARS = 110_000`
(≈28k tokens at 4 chars/token, leaving the questions their room). Over budget, `judge` returns a
failure reading `state exceeds jev budget (<n> chars)` and the caller continues as it would on any
other failure — it never truncates, because a shortened state answers a different question. A 422
from the API is the same path.

The known weaknesses (docs.typesafe.ai/model-jaggedness/jev-1.13) shape every use: it reads
literally, does no arithmetic and no counting, loses accuracy when the state carries irrelevant
material, can be moved by adversarial text inside the state, and is weaker on CJK than on English.
So: one narrow judgment per question, criteria that agree with their instruction (a `true` that
describes "no" confuses it), state pre-filtered by code, and every threshold evaluated in code.

- **There is no setting, by design.** The backend is `live` when `TYPESAFE_API_KEY` is set and
  non-empty and `off` otherwise — a machine with the key gets the judge, a machine without it gets
  exactly the plugin as it was, byte for byte, and nothing ever asks the user. `$HIPPO_JEV_BACKEND`
  (`live|mock|off`) exists for developers and for the test suite, not as a user-facing switch, and
  there is deliberately no `config.yaml` key: the clerk has one because a user chooses between two
  real backends there, and here there is nothing to choose. `$HIPPO_JEV_MODEL` overrides the model
  (default `jev-latest`). 20s per request, one retry after 2s on 429/529, nothing else retried.
- **Specs are text** — `clerks/jev/<name>.yaml`, a `questions` map plus an optional `policy` map
  (principle 8: the judgment lives in prose a person tunes, the thresholds in a key code reads).
  `jev_questions(name, **vars)` renders `{var}` placeholders in the question id and in
  `instructions`; `criteria` are copied verbatim, and an unknown `{placeholder}` is left exactly as
  written, so a spec that names a variable its caller did not pass still loads. A brace that is not
  a `{name}` at all is a malformed spec and dies at load, where a test catches it — the same
  treatment a broken clerk prompt gets. A caller fans out over n items by
  calling it once per item and merging the maps — n narrow questions in one request, not one
  question about n things.
- **The specs**, and where each is asked: `scribe-gate` (the scribe's gate, §3.5.3b),
  `task-end` (open tasks a window reads as ended, §3.5.9), `directive` (conflict and audience
  notes, §6), `brief-check` and `route` (before a launch, §3.6), `harvest` (a lane's triage at
  exit, §3.6, and a native run's, §3.5.3c), `failure-cluster` and `verify` (the harvest, §3.6).
- **`judge(hp, name, state, questions) → (answers, meta)`** never raises for a backend or network
  problem. `meta` is `{ok, reason, ms, tokens, model}`; `tokens` is the reply's input+output usage.
  A missing answer for a requested id is a failure like any other. A missing or malformed spec file
  still dies — that is missing infrastructure, like a missing clerk prompt.
- **The mock backend** is how the tests never touch the network: `$HIPPO_JEV_MOCK_OUTPUT` names a
  JSON file `{"answers": {<id>: <answer>}, "default": {"noul": …, "choice": …, "score": …}}` — by
  id first, then by question type, and no default for that type is a failure naming the id.
  `$HIPPO_JEV_MOCK_CAPTURE` receives the request body that would have gone out, so a test asserts
  on what was actually asked (the same contract `HIPPO_MOCK_CAPTURE` has for the clerk). The test
  suite runs with `HIPPO_JEV_BACKEND=off` by default.

## 4. What does not exist (the NOT-list — reintroducing any of it requires revising this document)

| Absent | Why (measured) |
|---|---|
| round / round close | No clear scope criterion, plus waiting on review = development stops. The user had already dismantled it with continuous dispatch |
| review packet, ingest, receipt, attestation | Replies stay raw in the chat (a review saved to a file dies in attention — demonstrated across 6 rounds of whack-a-mole). One field, `ev:review.base`, is enough pinning |
| a delegate surface, role-binding config | Routing comes from main's judgment plus the evidence in PRIORS. Freezing it in config is the source of stale-instruction incidents |
| typed brief facts, assurance DAG | Intent belongs in short documents and conversation. Drift is handled by making it visible, not by control |
| per-call shell hooks and silent hooks (0.x: a PreToolUse read nudge and a PostToolUse guard on `tasks.yaml`, a Stop boundary hook) | The two per-call hooks started bash on every tool call and python on a match — latency on every call — and the guard was the enforcement principle 3 refuses; the Stop hook ran 259 times with no output. What stays out is that cost, that silence and that gate, not the event: a hook on any event, per call or per prompt included, comes in through §3.4's four conditions. (Reworded 2026-10-14: the founding row banned the PreToolUse/PostToolUse/UserPromptSubmit events themselves, wider than its evidence.) The four in §3.4 fire once per session, subagent, compaction or turn; the lane-row hooks module there runs in-process on `hippo:lane` rows alone, every 5s while one is listed, its cost measured in §3.4 |
| OPERATING CONTRACT-style resident injection | 8–14KB re-injected, measured. The only resident thing is the one block in §6 |
| a hand-written PROGRESS.md | It goes stale. Replaced by worklog (generated) + ledger (facts) + PRIORS (distilled) |
| typed refusal gates, frozen sidecars, remote verify | Record, never enforce (principle 3) |
| installing a cron job automatically | A user who wants one sets it up. The plugin does not own a schedule — auto-distill rides the Stop-driven scribe instead: due-when rule, no schedule (§3.5.8) |
| routing.yaml / depth-tier model config | Retired 1.11.0 before being built: prices are `prices.yaml` facts, tier-worth is PRIORS `$/accepted`, the decision between them is main's — frozen config is the stale-instruction shape (§1 principle 9). The runaway worry it addressed is handled by the fan-out circuit breaker (§3.6) instead. The shape it was retired in favour of is the batch plan (§3.6, `--batch --dry-run`, and ahead of every judged launch): the same question answered per batch, computed fresh from the price sheet and the ledger, printed as a suggestion — never a file that outlives the batch |
| batch mode flags (`--harvest`, `--plan`, `--resume`, `--fresh`, `--concurrency`, `--causes`) | Retired 1.14.0. Measured across 28 projects (2026-09-23): zero calls to `--harvest`, `--resume`, `--fresh`, `--concurrency` and `--causes`, six to `--plan` in one project, against 11 `--batch` calls in two — while the flag-free single form carried 1,470 of 1,945 dispatch rows. A feature that needs a flag is a feature main does not use: the journal now decides launch / resume / harvest, the harvest ends every run, `--dry-run` is the plan, and concurrency is the manifest key (§3.6). `--entry <id>` (1.16.0) is not a return of these: main never types it — the Workflow face `--dry-run` writes calls it, one entry per relay — and the journal still decides what it does |
| directive lifetimes (`turn\|phase\|durable`) | Retired 1.14.0 (§3.2). Measured across 28 projects: 63 of 75 live `phase` directives were past 14 days and the aging nudge produced no withdrawals, 34 of 72 withdrawn went within 3 days, and 54 of 55 `turn` directives expired by the clock. One lifetime — until withdrawn — plus an age shown on every line (§6) |
| generic bulk ledger ingest (`log --file`, a bulk endpoint) | It would enlarge the mutation grammar toward the retired ingest family above — facts enter through one door. The accepted shape is the journal-scoped `log outcome --from-batch` (§3.6), which narrows what a row may say instead of widening it |
| `claude -p` dispatch lanes | Retired 1.15.0: ~28k tokens of fixed cache creation per call; 3 wrapper rows ever; native Agent/fork/Workflow do the same work and hippo records them (§3.5.3c). The clerk's own `claude -p` backend (§3.5.4) stays |

## 5. After the MVP (recorded only; not being built now)

- staleness resolver: a stale review reply → a delta digest against the current HEAD (a clerk). The
  base-SHA existence check lives *inside* that service.
- watchman: detect dispatches with no outcome and limit stalls → notify over telegram (mostly
  deterministic).
- Fold a read-oriented exposure of the distilled result (the habit of running `prior show` right
  before delegating) into the dispatch skill.
- Let delegated executors read and write the same `.hippo/` main does, so a brief carries the work
  and not the whole context — drafted in full in §9.
- Antigravity as a *main* host — the scribe. Not built: on agy hippo injects the capsule and
  offers the skills, and records nothing from an agy main session (an agy lane is recorded by
  the wrapper, as any lane). Measured on agy 1.5.22 (2026-12-03): Stop fires at the end of
  each turn, in headless `-p` too, with `conversationId`, `cwd`, `transcriptPath`,
  `terminationReason` (`NO_TOOL_CALL`), `fullyIdle`, `continuationActive` and `executionNum`
  on stdin, and it inherits the environment, so the `HIPPO_DISPATCH` and `HIPPO_CLERK` gates
  would work as they are. `transcriptPath` is
  `~/.gemini/antigravity-cli/brain/<conversationId>/.system_generated/logs/transcript_full.jsonl`
  (a `transcript.jsonl` beside it was byte-identical in every run seen): one step a line with
  `step_index`, `source` (`USER_EXPLICIT`, `MODEL`, `SYSTEM`, `SYSTEM_SDK`), `type`
  (`USER_INPUT`, `PLANNER_RESPONSE`, `GENERIC`, `SYSTEM_MESSAGE`), `status`, `created_at` and
  `content`; a `PLANNER_RESPONSE` adds `model`, `input_tokens`, `cache_read_tokens`,
  `output_tokens` and `tool_calls`; a tool's result is a `MODEL`/`GENERIC` step of plain text
  (`Command exited with code 0. … Command output: …`); the user's words sit inside
  `<USER_REQUEST>…</USER_REQUEST>`, followed by metadata blocks. What it would take: a third
  format in `digest_lite.py` (strip the wrappers, map steps onto the line vocabulary), a Stop
  entry in the root `hooks.json` with `stop.sh` reading the camelCase keys, a measured answer
  to what agy does with a Stop hook's empty stdout, how its subagents (`invoke_subagent`)
  appear in that file before any native-run row is written, and a decision on the clerk's
  backend for a user who has agy alone. Twelve transcripts were read, all of one or two turns:
  too few to build a reader on.

## 6. The capsule (in full — anything larger is a regression)

```
[hippo] tasks 3 open · directives 2 live · priors 07-31 · worklog 07-31
· live(23d): keep review replies in context, never save them to a file
· live: use GPUs 0 and 1 only
· in flight: NVFP4 factor-rebasing 6-part (0h42m), r2 UNCERTAIN 4건 (0h12m)
· last: 07-31 14:05 merged the v2 Pareto duo, full gate green (1421)
· cli: task add|set|note|done|list · log outcome|review|review-status|dispatch (subagent/Workflow runs: recorded, no call) · directive add|withdraw · prior · dispatch [--batch] — flags: /hippo:hippo
```

`last:` is the worklog's latest entry with its date and time (12 chars): a resumed session's
`last:` can be days old, and nothing else on the line said so.

After a compaction (SessionStart source=compact) main's capsule carries, in place of `last:`, the
worklog's last four entries, each dated and cut at 110 chars, under `· last, from the worklog
(now 07-31 14:20):`, then `  - written in hippo, last 3h: task feat/x 14:02, directive gpu-pin
13:40, … also fix/y (+2 more)` — the task ids whose `updated` stamp and the directive ids whose
latest ledger row fall in the last 3 hours, newest first, six with their time and the rest by id,
200 chars at most — and closes on one more line —
``· compact: the summary above may be hours older than this capsule; where it disagrees with the
`last` lines or hippo's lists, they win. Its `## hippo deltas`, if any, are proposals from then:
one on an id hippo wrote since (the `written` line) is older than that write unless the summary
shows it — check `hippo task show <id>` first and never replace newer notes with it; skip any
already recorded or overtaken, and any that are wrong; run the rest`` — because the summary lands in main's context
before the capsule does (measured), and PreCompact asked it for those commands (§3.4). The summary
is not as new as the compaction: measured (1.17.1, 169 compactions of one main session), 4
precomputed summaries were 46–130 minutes old at the boundary and 99 written while main sat idle
~55 minutes; summaries stated things like "the report was not sent" when it had been, and main
repeated finished actions on them (at least 8 hand corrections). The scribe's worklog was a median
4 minutes behind at compaction — the fresher record, and its times and the time now let main
order it against the summary. The deltas are as old as the summary: 216 of 303 delta commands
(71%) targeted an id main had already written in the 24h before, and 166 were written again —
hence "proposals", skipped where already recorded or overtaken, instead of "run those first". The
`written` line is the store's side of the same check, since the hook can neither read the summary
nor tell what time it covers (it lands after the hook returns): the host keeps the latest messages
verbatim and summarizes without them, and a second report measured summaries 1.5–2h behind whose
deltas restated what later turns had changed — a `task set … notes` that would put an older note
over a newer one, a directive re-added after its withdrawal. 3 hours covers the oldest summary
measured (precomputed 46–130 minutes, idle ~55) with room for the span it summarizes; a wider
window names writes the summary saw anyway. Together the additions cost under 1k chars. "Has", not "ends with": the host appends its own paragraphs
after the summary. The section is conditional for Codex, which fires SessionStart(compact) but
gets no PreCompact. A lane's capsule keeps the one `last:` line. A native subagent gets none of this
block: SubagentStart hands it the `[hippo] directives N live — this project's recorded rules`
header and its executor-audience directive lines, then the line that hippo's task, directive
and outcome writes are main's unless its brief asks for one, nothing else, and so does the
SessionStart(compact) of its own compaction, a worktree-isolated agent's included, which the
host fires as main's (§3.4 — except while main, at the same prompt, waits on its own reply, or
runs its own manual compaction).

The `cli:` line is main's only (a lane has its `report:` line instead): the command grammar,
because the capsule is what re-arrives after a compaction and that is exactly when the grammar
was being re-read — measured, 405 `--help` calls across 19 projects, and 59 of Codex's 96 (61%)
came within 30 tool calls of a compaction. `log dispatch` carries its one caveat, because offered
bare it read as the way to record every launch: measured (mlx-vlm, 2026-09-27), main logged 8 of
8 Workflow runs by hand though the scribe records them (§3.5.3c), split one run into two ids
(its cost landed on one) and wrote model aliases (`workflow/opus/high` beside the scribe's
`workflow/claude-opus-5-5/high`) that split PRIORS rows. The call is for work hippo cannot see.

A `directives:` line (main's only) appears while the directives one reader carries reach 1600
characters of text — the volume notes' total mark (below), per reader — and names both readers'
share: main's session carries its `main` and `all` directives, every subagent its `executor`
and `all` ones (§9.4) — `· directives: 8422 chars ride into every session, 8137 into every
subagent — /hippo:checkup's directive pass tidies them` — and is absent below it. The notes go
to stderr at `directive add|list`, and main discarded them: measured (2026-09-27), every
`directive add` in mlx-vlm ran with `>/dev/null 2>&1` while two projects grew to 32 and 33 live
directives (8.4k and 7.8k chars), their capsules from 0.5-3.8k to 8.4-9.2k chars, and every
Workflow agent took ~8k of them. Characters, not the count, because they are what every reader
pays: this repo's 11 short directives (670 chars) pass the count mark and cost less than three
long ones. Per reader, not the sum, because that is what an audience moves: a rule re-scoped to
`main` lowers the subagent figure and leaves main's, which one total would hide. Over this
machine's ten projects only mlx-vlm shows it. Like the notes it names a cost and asks nothing of
the text: the pass is the user's call (propose, confirm, apply), and neither a lane's capsule nor
a subagent's slice carries it.

The line names a cost, not a failure of the rules to be applied: volume, order and layout did
not move compliance where it was measured (1.18.0, 2026-11-18; 352 replays on claude-opus-5-5
built from one consumer's real turns: its own last 15 replies, a real compact summary, its
capsule of 32 directives, then a real English lane letter to relay in Korean; scored by regex
against a terminology directive's own word list). With no capsule 38–50% of replies broke the
rule; with it 3–4% (9 of 256), and no variant differed from the baseline within what n=16 a
cell can show (about 20 points): 8 directives in place of 32, the rule first, the directives
after the status lines, the rule rewritten list-first, two headers (every reply / situational),
situational rules collapsed to one line each (45% fewer chars), a closing "re-read" line. So
the capsule's directive block keeps its shape — every rule whole, in ledger order — and the
collapse is not built: it saves characters, buys no compliance, and whether a collapsed rule
is fetched when its situation comes was not measurable there. What did move it is the rule's
own text: words the directive listed stayed out, words that only the guide it pointed at
listed kept appearing (one of them 45 times). Hence the skill's sentence that a directive's
text is all a reader gets. The report that prompted the measurement — a rule ignored "right
after each compaction" — did not hold on the transcript either: over 2,313 replies about 10%
broke it every day, 6.4% in the first five replies after a compaction and 10.9% after the
fortieth, rising with reply length (3% under 300 chars, 22% over 1,000) and mostly when
relaying English text. That residue is distance from the rule in a long tool-heavy context,
which a start-of-session capsule cannot reach; a check on each outgoing reply could, and is
not built — it is a per-reply hook whose cost on the replies it passes is unmeasured (§3.4).

A `check:` line (main's only) names the open tasks whose flag still shows (§3.5.9) —
`· check: feat/x, fix/y look finished or abandoned — close them, or note what is left` — at
every session start, compaction included, in tasks.yaml order, and is absent when none does. It
is the judge's reading and worded as one, never a status: main closes the task (`task
done|drop`) or writes what is left into its notes, and either write moves the task's `updated`
stamp past the flag, which is what hides it — nothing is deleted by hand and nothing is applied
(staleness is shown, never resolved, as the third rule below says of directives). New work on the
task answers the flag the same way: it is quiet while a delegation on its task is still main's
business (on the in-flight or ended line above), and for good once a dispatch on its task is
recorded after its stamp. Measured (1.17.1, 46 capsules of one main session): of 102 flags shown,
main closed 5; 38 had a dispatch on that task in the 6h before, 12 a lane running on it, and one
task was flagged 15 times. Neither a
lane's capsule nor a subagent's slice carries it: closing a task is main's call, and a worker's
surface is two commands (§9.7). Without the key the scribe never writes the file, so a project
that never had one never sees the line.

A `worker:` line (main's only) names the task, directive and verdict writes a subagent made
that main has not written to since (§3.5.3d), oldest first, each with the run that made it —
`· worker wrote: task done ops/artifact-pruning-20260924 (ag-wf_a868d1a2-52f) — not yours yet:
confirm it with a write of your own, or undo it` — five at most, the rest counted with the
file's name; absent when none shows. A native worker's shell is main's, so each of those writes
landed as main's (src=cli), and the line is where that stops being silent: main re-runs or
touches it to make it its own, or undoes it, and either write hides it, like the `check:`
line. Measured live (2.1.282): main, resumed with two such writes in the line — both ones its
own brief had asked for — confirmed both and the line went; replayed, the only real one in 475
mlx-vlm windows is the example above. It works without the key.

A `scribe:` line (main's only) appears when the latest three or more `ev:clerk name:turn-scribe`
rows all failed — the streak and the newest scribe dump's first line, which carries the backend's
own first words —
`· scribe: the last 7 runs failed — clerk rc=1: codex: ERROR: unexpected status 401 Unauthorized… (.hippo/failures/)`.
Measured on b200 (2026-09-24): the scribe failed 7 runs in a row on an expired codex login and
nothing said so, and each dump read `clerk rc=1` over an empty stderr — `clerk_run.sh` threw the
backend's stderr away. It now keeps it in a temp file and, on a non-zero exit, prints the last
error lines, the cause first — only lines shaped like the backend's own errors (`ERROR:`, a
timestamped tracing line), because codex echoes its whole prompt, digest included, to stderr and
an unanchored search promoted a transcript line to "the cause"; a timeout or a signal is named
from the exit code. One failure is noise (a timeout, a flaky network); three in a row is an organ
that stopped working.

`in flight` is delegations launched within 24h and not known to have ended, **counting only what
a launcher wrote** (`src` `wrapper`/`cli`). A lane's self-report does not land an entry — it rides
it, subject visible (`pass2 tensorize (running 0h42m · claims accepted)`): an executor-sourced
statement never renders as a flat fact (§9.3), and only main's verdict clears the line. It is the
one part of "where was I" that is a fact rather than a plan, and it is the reason it belongs here
instead of in a hand-kept file: measured on a consuming project, this query returned exactly the
three lanes that project was listing by hand, while the same query over every writer returned 16
— scribe-inferred rows swamp it. With nothing flying the line is absent; a dispatch older than a
day is not in flight but forgotten, and `prior distill` already reports those as open items.

A wrapper lane's record in `.hippo/lanes/` says whether it still runs, read as `--watch` reads it
(no `ended` and the wrapper alive). Running, it reads `running <age since launch>` — judged or
not, a judged one marked `judged <verdict>`, since main may judge early and the lane still runs
and costs. Ended (or lost: the wrapper gone with no end recorded) and not judged, it leaves this
line for main's own line `· ended, awaiting your verdict: r2 kernel (rc=1 · ended 2h05m ago)` —
`killed by SIGTERM` or `timed out` in place of the rc, `lost: …, last seen …` for a lost one;
judged and ended, it is on neither. A launch with no record (a `log dispatch` by hand) keeps the
bare age: nothing tells whether it runs. Measured (1.17.1, 46 capsules of one main session):
194 of the line's 285 entries (68%) were lanes that had ended, up to 23.7h before, shown with
their age since launch as if flying; and lanes main judged while their wrappers still ran
vanished from it (7 wrappers alive, 1 shown). A lane's capsule has no ended line — a verdict is
main's.

After a compaction the line also names main's native runs still out (§3.5.3c) —
`build:parser (workflow · 0h12m)` — read from main's transcript, not the ledger: launched in the
background, its answer to the brief not complete yet, and not ended by the scribe's end rule
(§3.5.3c): no TaskStop of main's naming it, and for a Workflow no run file saying `killed` or
`failed` for this launch. The summary can drop a launch, and then main no longer knows a result
is owed (measured: main compacting with a Workflow of its own still out got `wf-sleeper
(workflow · 0h00m)`). "Not
complete" is the rule the scribe reads an answer by (`native_answer`): no notification, or only
interim ones — the agent stopped with background work of its own still running, which promises
a final one — while that work runs and main has not messaged the agent since. Two runs on this
machine sent an interim report that held no result ("Command is running in the background…")
and their real one 122s and 124s later, so counting any notification as back would drop such a
run exactly while its result is owed; counting only a final one would list forever the 5 of 9
interim-first runs here that never got one — each one's work has since ended with the agent
idle, and none is listed. A run main stopped never notifies (measured, mlx-vlm: 4 of 4
Workflow runs, their run files `killed`, none notified across two later restarts), so its
TaskStop is what ends it — or, for a Workflow stopped or failed with no TaskStop of main's, its
run file; a run whose process ended is notified `stopped` when the session resumes (measured,
2.1.282, a process ended by SIGTERM). Only after a compaction: at startup
nothing is out yet, and a resume notifies the old process's runs itself. A `hippo:lane` relay
is left out: its lane is the ledger's own entry. So is a run main logged itself, under its bare
id or with its description as the scope: the scribe takes that row as the run's record
(§3.5.3c), and the line lists the row already — probed, the run showed twice, under two names
and two ages. And so, for this line only, is a Workflow whose run file says `completed` for this
launch: one that finished while main compacted has its notification queued until the compaction
ends, while its result is in that file already (measured live, 2.1.282: the run file written
0.2s into a 15s compaction, the notification delivered 0.5s after the capsule, which had listed
the run); the scribe still ends the run at that notification.

Everything else such a file carries has a home already: the current phase is a directive,
what shipped is the worklog, ordering is `task deps`, and a merge hazard belongs in the brief for
the lane that will cause it (dispatch skill §5). A re-entry document is what appears when those
surfaces go unused — not a gap in this design.

When the reader is a dispatched lane (`HIPPO_DISPATCH` set), a three-line operating tail is
appended —

```
· report: hippo log outcome --result … --note '…' — no --ref needed; recorded as your claim, main judges
· depth 0: do not re-delegate — implement it yourself; no codex exec, no subagent, no workflow
· discipline: report no-go early when the premise does not hold; long runs go to background — never poll with a foreground sleep
```

— the lane's whole operating contract, generated where the lane reads it (principle 5) instead
of hand-copied into every brief. The depth line follows `HIPPO_DEPTH` (§9.5): at depth ≥ 1 it
grants dispatching children instead, and notes they start at depth 0.
When hippo assigns a khala parent, the capsule appends the letter rule from §3.6.

Four rules govern the directive block:

- **Nothing is folded away.** Every active directive addressed to the reader is injected, in
  full, in ledger order (audience §9.4: a lane's capsule carries `executor|all`, main's carries
  `main|all`). A user
  ruling that is invisible at session start is effectively not there, and a cap does not fix that
  problem — it makes it quiet. Newlines are collapsed (a multi-line value would break the
  one-per-line shape); the text itself is never cut — nor in the scribe's roster, where a
  cut text is what a clerk's update replaces the whole directive from (§3.5.5).
- **Volume is a warning, never a limit** (principle 3). The write always goes through; what follows
  it, on stderr, is what the live set now costs: any directive over 200 chars, named by id and
  size → compress it and re-add under the same `--id`; 8 or more live, or 1600 characters in total
  → compress, or withdraw the stale ones.
  The notes describe the **whole live set, not the text just written**, and both `directive add`
  and `directive list` emit them. Warning only at write time is the failure this fixes: the
  expensive directives are usually the ones already resident, so the one moment they were
  mentionable had already passed and every session went on paying in silence. Once one reader
  carries 1600 characters, main's capsule says so too (the `directives:` line above): a note on
  stderr can be discarded, and was.
- **Staleness is shown, never resolved.** A directive lives until it is withdrawn, so its age is
  the one thing about it that changes: every live line carries its age from 14 days
  (`live(23d): …`), counted from the id's first `directive add` (since it was last withdrawn,
  if it was), with a later change of its text named beside it (`live(37d, rewritten 2d ago):
  …`) — measured (1.17.1), counted from the latest write, a rule shown `live(37d)` showed no
  age once re-added under its id; and the volume notes name every directive 30 days or older with the one
  question that matters — still true? The lifetimes this replaced (§4) sorted directives by how
  long they *should* hold, and the measurement says nobody closed them: 63 of 75 live `phase`
  directives were past 14 days, and the phase-only nudge produced no withdrawals. Age applies to
  every line because a `durable` ruling goes stale too — it just takes longer to notice. Nothing
  is withdrawn automatically, and
  the scribe may not infer a withdrawal from anything but the user saying so — measured
  (2026-08-02), a clerk once withdrew a live hold because an assistant report mentioned its
  keyword. Nor may it overwrite main: an explicit write beats an inference, so a scribe write on
  an id main wrote within the scribe's window is set aside (§3.5.6b) — measured, 20 of 28 scribe
  directive writes in one project restated main's fresh text, most of them shorter. Automation
  that decides is the failure mode; visibility is the fix, and the verdict stays with main and
  the user.
- **Content is judged, never enforced.** The three rules above count characters and days; what
  the directives *say* went unread, and an obedient model is most dangerous where two live
  clauses contradict each other (measured: a fail-closed NO-GO out of two GPU clauses). At
  `directive add` and at every human-facing `directive list` the judge (§3.9) reads the whole
  live set and notes probable conflicts and audience mismatches — by itself, never behind a
  flag (the flagged form measured 8 calls in one project of 28). A note is the whole of it: the
  stored value never changes, nothing is refused, and with no key there is no judge and no note.
  The threshold is deliberately conservative and the reading is two-stage — a probe over this
  repo's live set (8 directives + 3 planted, 77 questions, 0.9s) ranked the two planted conflicts
  first (0.83, 0.82) and the planted non-conflict under 0.25, but scored two *unrelated* pairs at
  0.66-0.74 with the whole set in view, so a pair that stage 1 flags is asked again alone
  (`recheck_at` 0.5) and only reported when it survives (`report_at` 0.7).

## 7. Testing policy

Tests are a means: CLI round trips (add/set/list with multi-filter/done), log validation (valid and
malformed, fail-closed), the directive lifecycle, status --inject (present and absent, silent), the
whole scribe pipeline (mock backend: cursor advance, ledger append, worklog append, lock contention,
malformed JSON isolated into failures), and digest_lite basics. Around twenty of them. `uv run pytest`.

## 8. Salvage record

- The audit's digest logic (digest.py, proven on 479MB) → `scripts/digest_lite.py`. Its line
  vocabulary and `[N]` prefix stay; its per-line caps were replaced (2026-10-01) by kept-by-role
  and one budget (§3.5 step 2) — they were the audit's, and cut what the scribe records from
- The task registry concept (1,081 voluntary uses even after the plugin was switched off = revealed
  preference) → a thin rewrite
- The body of the "fleet-dispatch" skill → the revised `skills/dispatch`
- Everything else from 0.x → retired to the `legacy` branch. Audit report:
  `~/workspace/b200-2-research-cc-audit/`

## 9. The shared brain (§9.2–9.4 shipped in 1.8.0, §9.5 depth in 1.9.0, §9.6 cost in 1.10.0; routing.yaml retired to §4 — nothing in this section remains unbuilt)

Today a delegated executor starts blind. Everything it needs — the live directives, the task it
serves, what has already been tried — is re-typed by hand into a brief, which is why `COMMON.md`
exists and why briefs keep growing. The abstract *intent* behind an instruction does not survive
that transcription at all; only the instruction does.

The proposal is to let executors read and write the same `.hippo/` main does. Hierarchy is kept —
main still decides — but the memory is one memory.

### 9.1 The plumbing already exists

`.hippo/` is found by walking **up** from cwd (§3.3), and an editing lane's worktree is
`{repo}/.claude/worktrees/<name>` — inside the repo. One thing did need wiring (found while
building 1.8.0): the walk used to stop at the worktree's own `.git` *file*, exactly the boundary
this section assumed it crossed. It now crosses a `.git` file and stops only at a `.git`
directory — a real repo root. A lane whose worktree sits *outside* the repo never reached it, so
the wrapper also plants `HIPPO_DIR` and every resolution — the CLI's and both hooks' — takes it
before walking (1.14.0; 12% of lane outcomes had been refused for it). After 1.18.0 the crossing
lands in the main worktree itself (its `.git` file's `commondir`), wherever the worktree sits,
and a `.hippo/` checked out inside a worktree is skipped as a copy (§3.3) — a project that
tracked `.hippo/` had forked its state into its lanes' worktrees. Everything else was policy,
which is why it was worth writing down before building.

### 9.2 Observation and verdict, not read and write

An access-control list is the wrong instrument, and would be the first thing in this project to
break principle 3. It also would not work: an executor has a shell, and `>> .hippo/ledger.jsonl`
costs it nothing. Pretending to prevent what cannot be prevented is the failure this repo keeps
declining.

The distinction that does hold is not read/write but **what kind of statement is being made**:

| An executor may record | Why |
|---|---|
| what it observed — what it did, what broke, that the premise did not reproduce | it is the only witness; today that reaches main only through a report file |
| — but not that its own work is accepted, or that a task is done | it cannot be the judge of its own output (constitution: main owns acceptance) |

This is a statement about honesty, not permission. An executor saying "it works" *is* a claim, not
a fact, and hippo only has to render it as one.

Mechanism: `src` gains a fourth value, `executor` — "the agent that did the work wrote this",
using §3.2's existing term rather than coining one. One environment variable carries it, set by the
dispatch wrapper into the child's environment:

```
HIPPO_DISPATCH=d041     # ⇒ src=executor, and `ref` defaults to d041
```

A self-reported outcome (`src=executor`, `ref` = the writer's own dispatch) is therefore
distinguishable forever from main's judgment on the same dispatch (`src=cli`), and derived views
fold only the latter into acceptance. Two keys, no enforcement. An executor that forges `src=cli`
succeeds — and has now lied in an append-only file, which is a far better place to be than a
blocked write.

### 9.3 The real risk is belief propagation, not writes

Executor A records "implemented"; thirty minutes later executor B is injected with the shared
capsule and reads it. **An unverified claim has become the network's shared fact**, and no
verification gate sits between them. Today this cannot happen because lanes cannot talk to each
other; the isolation that costs so much is also carrying a safety property nobody wrote down.

So the injected capsule must never render an executor-sourced statement as a flat assertion. The
subject has to survive: `· d041 claims: pass2 tensorize lands`. Principle 5 is what makes this
cheap — the view is generated on every read, so one rendering rule changes what the whole network
believes.

### 9.4 Directives need an audience axis

Time was the only directive axis (a `lifetime`, retired in 1.14.0 for an age — §3.2). The missing
one is **audience**, and it is invisible until directives
start reaching executors. Of this repo's own live set: "answer in Korean" governs how main speaks
to the user and is noise or worse to an executor; "every file in the repo is written in English"
is something an executor must know and is today hand-copied into COMMON.md; "bump patch only"
concerns a release an executor never performs.

Injecting all of it into six parallel executors multiplies principle 9 rather than repeating it:
an executor is **more** obedient than main — a cheap model, no context, and no channel to say "this
constraint does not fit what I am looking at". A directive like `no-premature-surrender` (324 chars,
measured on a consuming project) handed to a literal-minded worker is a token fire.

`directive --audience main|executor|all`, defaulting to `all`. A narrow default fails by silently
hiding a constraint from the worker that needed it; a wide default fails by noise, which the
existing volume nudges (§6) already surface. The audience note of §6's fourth rule is how that
wide default gets narrowed in practice: nobody types `--audience` while writing a rule, so the
judge reads the text afterwards and says which axis value it sounds like.

### 9.5 Depth, so the spiral is visible instead of forbidden

Some work is one task and simultaneously the size of a whole session. Such a dispatch should be
allowed to orchestrate: main becomes the orchestrator of orchestrators.

This directly inverts the dispatch skill's "no re-delegation" clause, which exists because of a
measured loss (one lane spiralled through 336k tokens and produced zero commits). The clause should
not be deleted — it should be indexed:

- `--depth 0` (default) — unchanged. The **capsule** carries the no-re-delegation clause
  automatically (built in 1.9.0 — the clause moved out of briefs entirely).
- `--depth 1` — may spawn. Its children are depth 0 and receive that clause.

Recording depth makes an unintended depth 2 an event in the ledger rather than a prohibition nobody
can check (built: the wrapper stamps `parent` from `HIPPO_DISPATCH` on any launch made inside a
lane). An earlier draft of this section wanted a `.hippo/routing.yaml` for depth-tier model
routing; it is **retired, not built** (see §4). §9.6 absorbed both halves: prices are facts in
`prices.yaml`, and which tier earns its price is PRIORS' `$/accepted` — freezing the judgment
between them into config is the stale-instruction shape this design keeps declining. What
survives of the worry is not routing but blast radius, and that is the fan-out circuit breaker
(§3.6).

### 9.6 PRIORS has no cost axis, and that is the actual blocker

PRIORS aggregates quality — refutation and acceptance rates — over `kind × exec`. That was the
right question while every dispatch cost roughly the same. It stops being the right question in two
ways at once: a depth-1 dispatch is a *batch*, not a lane, and filing it beside a single cheap
dispatch under the same `kind` makes the prior lie; and once a cheap tier is genuinely cheap, the
question changes from

> which exec performs best → **what is the cheapest exec that clears the bar**

which the schema before 1.10.0 could not answer at all. (One premise here was optimism, like
§9.1's: the wrapper *exec'd* codex and read no stream — becoming a pass-through observer was
the wiring this section needed, built with `ev:usage` in 1.10.0.) `codex exec` reports its
usage, so recording it at lane exit is collection at the point that
already knows (principle 6). Cost per *accepted* outcome is then derivable, and §9.5's routing stops
being a guess. It also composes with §9.2 for free: children writing to the same ledger under a
parent's dispatch id means a batch's cost sums itself.

### 9.7 Consequences to settle before building

- **The executor gets no scribe** (enforced by the Stop hook's `HIPPO_DISPATCH` gate since
  1.8.1). Running the Stop hook per lane multiplies clerk cost by the batch width. It *does* get
  the capsule — SessionStart's side of the same gate — because a lane that compacts loses its
  brief's constraints exactly the way main used to (§3.4). If a depth-1 orchestrator's reasoning
  is worth keeping, the distillation belongs in the dispatch wrapper at lane exit — not in
  another hook.
- **A discarded lane's events survive in the ledger while its code does not.** This is a feature —
  "this approach was tried and failed" is recorded nowhere today — but it requires the dispatch to
  carry an ending (merged / discarded / killed), or a derived view will present abandoned work as
  done.
- **Concurrent writers.** Short appends are atomic; whole-file rewrites are not. `tools/ledger_edit.py`
  guards on the scribe lock plus a size re-check, and the size re-check is the one that still holds
  when the writers are executors rather than the scribe.
- **The surface handed to an executor should be two commands** — `hippo status --inject` and
  `hippo log outcome`. Not `task`, not `directive add`, not `prior`. A small surface is a small
  policy; most of §9.2 is unnecessary if there is nothing to misuse. A native worker (Agent,
  fork, Workflow) has no `HIPPO_DISPATCH` to turn its writes into claims, and no signal in its
  environment stands in for one (§3.4), so there the same line is text in its SubagentStart
  slice and a record after the fact (§3.5.3d): what it writes anyway shows in main's capsule
  until main makes it its own or undoes it.

### 9.8 Order

§9.2–9.4 are the data plane and stand alone; §9.5–9.6 are the control plane on top of it and are
half-blind without it (an orchestrated batch with no shared memory starves its own children). Build
the data plane first. Its minimum is two things — the `executor` src value and the audience axis —
which is small enough that it may not need a major version at all.
