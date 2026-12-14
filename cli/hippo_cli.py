# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""hippo CLI — ledger/task/directive recording and the clerk pipeline (DESIGN.md §3.2, §3.3, §3.5)."""

import argparse
import collections
import concurrent.futures
import contextlib
import fcntl
import fnmatch
import functools
import hashlib
import io
import json
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CLERKS = ROOT / "clerks"
SCRIPTS = ROOT / "scripts"
TASK_STATUSES = ("pending", "active", "done", "dropped")
OPEN_STATUSES = ("pending", "active")
SCRIBE_TIMEOUT = 120  # DESIGN §3.5.4
DISTILL_TIMEOUT = 300
DISTILL_DAYS = 14  # the ledger window the distiller reads
# Auto-distill at Stop (DESIGN §3.5.8): PRIORS was stale in every one of 28 projects measured,
# `prior distill` having run 18 times ever. Due when the page is this old *and* this many new
# verdicts have landed since the last distiller run.
DISTILL_STALE_DAYS = 7
DISTILL_MIN_NEW = 5
REAP_GRACE = 15  # clerk_run.sh owns the real deadline; we outlive it to read its rc
LOCK_WAIT = 3.0  # brief blocking retry so the tail of the last turn is not lost
SUBSTANTIVE = re.compile(r"^(?:\[\d+\]\s*)?(TOOL|USER)\b")
WORKLOG_ENTRY = re.compile(r"^- (\d\d:\d\d) (.*)$")

# --- ledger schema (DESIGN §3.2 — exactly this) ------------------------------

REQUIRED = {
    "dispatch": ("id", "kind", "exec", "scope"),
    "outcome": ("ref", "result"),
    "review": ("id", "base", "source", "findings"),
    "review-status": ("ref", "addressed"),
    "directive": ("id", "state"),
    "clerk": ("name", "ok"),
    # usage: what a lane actually cost (§9.6) — written by the wrapper at lane exit, from the
    # banner + rollout / footer it observed. tokens is the total; tin/tcached/tout carry the
    # billing breakdown when the rollout gave one.
    "usage": ("ref", "tokens"),
    # triage: the judge's reading of a finished lane (§3.6) — written by the wrapper at lane
    # exit, single dispatch and batch alike. Evidence of a check rc's standing, never a verdict.
    "triage": ("ref", "route"),
}
# Per-ev key whitelist — anything else is rejected. A field that is not in the schema
# (§3.2) would silently poison the derived aggregates (the distiller).
ALLOWED = {
    # depth: how far this lane may re-delegate (§9.5 — 0 = leaf, told not to spawn; the clause
    # is indexed, not deleted). parent: the dispatch id of the lane that launched this one —
    # an unintended depth-2 becomes an event in the ledger, not a prohibition nobody can check.
    # khala / khala_parent: the lane's khala address and its launcher's, where khala is
    # installed (§3.6) — so main knows where to write to a lane.
    "dispatch": ("id", "kind", "exec", "scope", "task", "depth", "parent", "khala",
                 "khala_parent"),
    "outcome": ("ref", "result", "attr", "rework", "by", "note"),
    "review": ("id", "base", "source", "findings"),
    "review-status": ("ref", "addressed", "at"),
    "directive": ("id", "text", "lifetime", "state", "audience"),
    # dropped: the clerk's events a scribe run set aside as restatements of rows already in
    # the ledger (`scribe_restates`) — counted here, never dumped.
    "clerk": ("name", "ok", "ms", "tokens", "restated"),
    "usage": ("ref", "tokens", "model", "tin", "tcached", "tout"),
    # p: the compact probabilities the route was computed from — done, blocked, ask, creep,
    # evidence, and risk (a 0-3 score). A question the reply did not answer is absent.
    # trimmed: the fields of the state that were shortened to fit the judge (§3.6).
    "triage": ("ref", "route", "verify", "cause", "p", "trimmed"),
}
# Fields only the writer stamps. Rejected if a caller (clerk output, log raw, environment)
# supplies them: the scribe reads an untrusted transcript, so it must not be able to forge
# the timestamp or the source.
WRITER_ONLY = ("t", "src")
# executor = "the agent that did the work wrote this" (§9.2). A self-reported outcome is a
# claim, never a verdict: everything that folds outcomes into acceptance skips this src.
SRC_VALUES = ("scribe", "cli", "wrapper", "executor")  # DESIGN §3.2
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
# exec is the second axis PRIORS aggregates on, so its shape is a contract, not a hint:
# exactly executor/model/effort, no whitespace. Measured on a real ledger, a free-form field
# produced 24 spellings for 3 real executors. Of the 11 distinct first slots, 8 were category
# errors — mostly a launch mechanism ("background", "bash", the wrapper's own path) rather than
# the agent that did the work, which is what the old name "vehicle" invited.
EXEC_RE = re.compile(r"^[^/\s]+/[^/\s]+/[^/\s]+$")
# The placeholder words themselves showed up as values ("vehicle/gpt-6-sol/high"): the
# shape was right, so only naming them catches it.
EXEC_PLACEHOLDERS = {"executor", "vehicle", "model", "effort"}
# The two closed slots of exec. They are checked only on the scribe's own output (§3.5.6b), never
# on what main writes: a vocabulary holds where the writer *has* the value and fails where it has
# to infer one. Measured on a consuming project — the wrapper, which reads its own argv, produced
# 0 malformed exec in 110 dispatches; the scribe, reading a transcript, produced 12 in 45.
EXECUTORS = {"codex", "agy", "claude", "fork", "subagent", "workflow"}
EFFORTS = {"low", "medium", "high", "xhigh", "max", "ultra", "persistent", "inherit"}
ENUMS = {
    # dropped: closed with no verdict on the work — a later delegation replaced it, or it is too
    # old for anyone to judge. Measured (steno, 1.17.1): 36 of 38 `lost` outcomes were cleanups
    # of delegations a newer one overtook, main once wrote `no-go` for the same thing ("there is
    # no 'superseded' value"), 37 native runs lost their verdicts to a compaction and 20 old
    # dispatches were written `lost/harness` only to clear them. It mirrors the task status.
    ("outcome", "result"): {"accepted", "revised", "refuted", "no-go", "lost", "dropped"},
    ("outcome", "attr"): {"work", "brief", "harness"},
    ("directive", "state"): {"active", "withdrawn", "expired"},
    # audience is *who* a directive binds (§9.4). Absent = all — a narrow default would silently
    # hide a constraint from the worker that needed it. `lifetime` is still an allowed key (old
    # rows carry it) but no longer a value anything writes, so it is not enumerated (§3.2).
    ("directive", "audience"): {"main", "executor", "all"},
    # addressed is the one field reviews are folded on ("not fully addressed" in the fact
    # sheet), so it is closed like result: a free-form "fully" would read as open forever.
    ("review-status", "addressed"): {"full", "partial", "none"},
    ("triage", "route"): {"accept-candidate", "escalate", "no-go-candidate", "failed"},
    ("triage", "cause"): {"capability", "spec", "environment", "transient"},
}
TRIAGE_P_KEYS = ("done", "blocked", "ask", "creep", "evidence", "risk")
TRIAGE_TRIMMED = ("stderr_tail", "brief", "changes", "report")  # what fit_triage_state may cut
# A directive id is a handle the scribe and the user both have to type from memory, so it is
# kebab ASCII or nothing. An id derived from non-ASCII text collapses to the empty string, and
# an id that is empty (or spelled differently every time) cannot supersede anything.
DIRECTIVE_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
INT_FIELDS = ("findings", "rework", "ms", "tokens", "depth", "tin", "tcached", "tout",
              "restated")


def validate_event(e):
    """Reason string on failure, None when the event is valid."""
    if not isinstance(e, dict):
        return "an event must be a JSON object"
    ev = e.get("ev")
    if ev not in REQUIRED:
        return f"unknown ev: {ev!r} (allowed: {', '.join(sorted(REQUIRED))})"
    for f in WRITER_ONLY:
        if f in e:
            return f"ev={ev}: {f} is stamped by the writer — a caller cannot set it"
    unknown = sorted(k for k in e if k != "ev" and k not in ALLOWED[ev])
    if unknown:
        return (
            f"ev={ev}: key not allowed: {', '.join(unknown)} "
            f"(allowed: {', '.join(ALLOWED[ev])})"
        )
    for f in REQUIRED[ev]:
        if e.get(f) is None or (isinstance(e[f], str) and not e[f].strip()):
            return f"ev={ev}: required field missing: {f}"
    if ev == "directive":
        if not DIRECTIVE_ID_RE.match(str(e["id"])):
            return (
                f"ev=directive: id must be lowercase kebab ascii ([a-z0-9] joined by '-'): "
                f"{e['id']!r}"
            )
        if e["state"] == "active" and not e.get("text"):
            return "ev=directive state=active: required field missing: text"
    for (evn, field), allowed in ENUMS.items():
        if ev == evn and field in e and e[field] not in allowed:
            return f"ev={ev}: {field}={e[field]!r} — allowed: {', '.join(sorted(allowed))}"
    for f in INT_FIELDS:
        if f in e and (isinstance(e[f], bool) or not isinstance(e[f], int)):
            return f"ev={ev}: {f} must be an integer"
    if ev == "clerk" and not isinstance(e["ok"], bool):
        return "ev=clerk: ok must be true or false"
    if ev == "triage":
        if "verify" in e and not isinstance(e["verify"], bool):
            return "ev=triage: verify must be true or false"
        p = e.get("p", {})
        if not isinstance(p, dict) or any(
                k not in TRIAGE_P_KEYS or isinstance(v, bool) or not isinstance(v, (int, float))
                for k, v in p.items()):
            return f"ev=triage: p must be a flat map of numbers over {', '.join(TRIAGE_P_KEYS)}"
        cut = e.get("trimmed", [])
        if not isinstance(cut, list) or any(k not in TRIAGE_TRIMMED for k in cut):
            return f"ev=triage: trimmed must be a list of {', '.join(TRIAGE_TRIMMED)}"
    if ev == "dispatch":
        ex = str(e["exec"])
        if not EXEC_RE.match(ex) or EXEC_PLACEHOLDERS & set(ex.split("/")):
            return (
                f"ev=dispatch: exec must be executor/model/effort with no spaces: {ex!r} "
                "(executor is the agent that did the work — codex|claude|fork|subagent|workflow "
                "— not how it was launched)"
            )
    # review.base is the whole of SHA pinning (§3.2) — refuse placeholders like "unknown".
    if ev == "review" and not SHA_RE.match(str(e["base"])):
        return f"ev=review: base must be a 7-40 char hex sha: {e['base']!r}"
    return None


# --- basics -------------------------------------------------------------------


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def one_line(text, limit=None):
    """Fold a string onto one line, and cap it when a limit is given (§6).

    A directive's text is written by the scribe from an untrusted transcript, so the newlines
    always have to go — a multi-line value would break the one-directive-per-line shape of the
    resident surface. Length is a different matter: truncating a directive silently drops the
    tail the author cared about, so directives are folded but never cut (principle 3, record
    rather than enforce). `hippo directive add` warns about length instead."""
    s = " ".join(str(text or "").split())
    return s if limit is None or len(s) <= limit else s[: limit - 1] + "…"


ACTIVE_PARSER = None  # usage to attach to errors (m7 — main() fills it in after parsing)


def die(msg, code=1):
    print(msg, file=sys.stderr)
    if ACTIVE_PARSER is not None:
        print(ACTIVE_PARSER.format_usage().rstrip(), file=sys.stderr)
    sys.exit(code)


def find_hippo():
    """$HIPPO_DIR when it names a directory; otherwise the project that owns cwd (walk_hippo).

    HIPPO_DIR is planted by the dispatch wrapper into a lane's environment so a lane reports to
    the ledger that launched it, wherever its cwd is — measured, 12% of lane outcomes (141 of
    1,167) were refused for a ref the lane's own `.hippo/` had never seen."""
    env = os.environ.get("HIPPO_DIR")
    if env and Path(env).is_dir():
        return Path(env)
    return walk_hippo(Path.cwd().resolve())


def walk_hippo(start):
    """The .hippo/ that owns `start`, walking up — or None. hooks/lib.sh `project_root` is the
    same rule in shell (§3.3); the two must agree.

    - A `.git` *directory* is a repository's root: the walk ends there, never adopting a project
      from beyond it.
    - A `.git` *file* is a linked worktree's root (or a submodule's). A `.hippo/` found at or
      below it is a checked-out copy, never the project's state — measured (steno, 1.17.1): the
      project tracked `.hippo/` in git, every lane worktree got a copy, and 8 of 38 held scribe
      rows, worklog entries and even the wrapper's dispatch and usage rows the real ledger never
      saw. The walk continues in the main worktree (gitdir → commondir, read from disk, no git
      spawn), so a lane's or worker's hippo call reaches the project's real .hippo/ wherever the
      worktree sits (§9.1); a `.git` file with no commondir (a submodule) continues upward.
    - `$HOME` ends the walk unless it is `start` itself: ~/.hippo belongs to a session whose
      cwd is home, never to every directory under it — measured, a session in a sibling
      directory with no .hippo/ wrote its scribe rows and CLI writes to ~/.hippo for six days.
      Nothing above home is adopted either: an ancestor's .hippo/ may be another user's."""
    try:
        home = Path.home().resolve()
    except (RuntimeError, OSError):
        home = None
    found, d = None, start
    while True:
        if d == home and d != start:
            return found
        if found is None and (d / ".hippo").is_dir():
            found = d / ".hippo"
        git = d / ".git"
        if git.is_dir():
            return found
        if git.exists():
            main = main_worktree(d)
            if main is not None:
                return main / ".hippo" if (main / ".hippo").is_dir() else None
            found = None
        if d == home or d.parent == d:
            return found
        d = d.parent


def main_worktree(wt):
    """The main worktree of the linked worktree rooted at `wt` (its `.git` file → gitdir →
    commondir, which is `<main>/.git`), or None: a submodule's gitdir has no commondir, and a
    bare repository has no main worktree."""
    try:
        line = (wt / ".git").read_text(encoding="utf-8").splitlines()[0]
        if not line.startswith("gitdir:"):
            return None
        gitdir = wt / line[len("gitdir:"):].strip()  # an absolute gitdir replaces wt
        common = (gitdir / (gitdir / "commondir").read_text(encoding="utf-8").strip()).resolve()
    except (OSError, IndexError, UnicodeDecodeError):
        return None
    return common.parent if common.name == ".git" else None


def linked_worktree_main(start):
    """The main worktree when `start` lies inside a linked worktree, else None."""
    for p in [start, *start.parents]:
        if (p / ".git").is_dir():
            return None
        if (p / ".git").exists():
            return main_worktree(p)
    return None


def resolve_src(src=None):
    """src ∈ scribe|cli|wrapper|executor (DESIGN §3.2, §9.2). The built-in surfaces pass it
    programmatically (`hippo dispatch` stamps wrapper itself). HIPPO_DISPATCH — planted by the
    wrapper into the lane's environment — makes every write from that lane src=executor: the
    agent that did the work wrote this. HIPPO_SRC remains for an *external* launch wrapper
    declaring itself one — and either env value dies loudly if it is off the whitelist. An
    executor that forges its way around this succeeds, and has now lied in an append-only
    file — a better place for it than a blocked write (§9.2)."""
    v = (src
         or ("executor" if os.environ.get("HIPPO_DISPATCH") else None)
         or os.environ.get("HIPPO_SRC") or "cli")
    if v not in SRC_VALUES:
        die(f"src must be one of {'|'.join(SRC_VALUES)}: {v!r} (check HIPPO_SRC)")
    return v


def append_event(hp, e, src=None):
    # t/src are always stamped by the writer: anything a caller sent is dropped here
    # (validate_event refuses it upstream anyway) and replaced with the verified value.
    body = {k: v for k, v in e.items() if k not in WRITER_ONLY}
    rec = {"t": now_iso(), **body, "src": resolve_src(src)}
    with (hp / "ledger.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def read_ledger(hp):
    p = hp / "ledger.jsonl"
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


# What a delegation's end writes: the wrapper at a lane's exit, the scribe's own code at a
# native run's (§3.5.3c). Any of them says the delegation has ended (`still_running`).
EXIT_EVS = ("usage", "triage")
# The ones that also say *when* (`verdict_rows`), being written only at the end itself. A
# lane's triage is not one: a batch harvest asks the judge again for a lane whose triage failed
# or was off at its exit (§3.6), on a later run of the batch — any time after the lane ended.
END_ROWS = {("usage", "wrapper"), ("usage", "scribe"), ("triage", "scribe")}


def verdict_rows(rows):
    """The outcome rows that are verdicts, in ledger order. Two kinds of outcome row are not.

    An executor's self-report (src=executor) is a claim, not a verdict (§9.2). And a scribe
    outcome stamped before its delegation ended is a reading of a launch, not of work (§3.5.6b)
    — measured (steno, 2026-10-01): "No verdict yet. I just launched two lanes" became two
    `accepted` rows that PRIORS read as first-pass accepts, while the lanes ran on for 16 and 30
    minutes and main later judged them `revised` and `lost`. The end is dated by the first row
    written at it (END_ROWS): a lane's `usage`, which its wrapper writes at the exit, or a native
    run's `usage` or `triage`, which the scribe's code writes in the run that saw the end. The
    scribe writes the clerk's events, then a run's end rows, then its own `turn-scribe` meter,
    so an end row of its own with no meter between it and the outcome came from the same scribe
    run: the run ended in the window the verdict was read from, and the verdict stands. No end
    row, no skip — nothing is guessed. The ledger is never rewritten; this is the one place
    every reader of a verdict asks."""
    run, end, outs = 0, {}, []  # run: how many scribe runs had closed before a row
    for i, e in enumerate(rows):  # append-only, so file order is write order
        ev, src = e.get("ev"), e.get("src")
        if ev == "outcome" and src != "executor":
            outs.append((i, run, e))
        elif (ev, src) in END_ROWS:
            end.setdefault(e.get("ref"), (i, run if src == "scribe" else None))
        elif ev == "clerk" and e.get("name") == "turn-scribe" and src == "scribe":
            run += 1

    def early(i, r, e):
        at, by_run = end.get(e.get("ref"), (None, None))
        return e.get("src") == "scribe" and at is not None and at > i and by_run != r

    return [e for i, r, e in outs if not early(i, r, e)]


def judged_refs(rows):
    """Dispatch ids that carry a *verdict* (`verdict_rows`). A lane's claim and a scribe reading
    of a launch never count as judged anywhere that word matters: the in-flight line, the
    scribe's re-judge rule, the task: ref resolution, the priors join."""
    return {e.get("ref") for e in verdict_rows(rows)}


def executor_claims(rows):
    """ref → the lane's latest word for it (§9.3: rendered as a claim, subject visible, never
    as a flat fact). Last claim wins: a lane revising itself (accepted → no-go) should be shown
    saying what it currently says."""
    out = {}
    for e in rows:
        if e.get("ev") == "outcome" and e.get("src") == "executor":
            out[e.get("ref")] = e.get("result")
    return out


def directives(hp):
    """id → current state (the last event for an id is the truth — no derived file).

    Directive events written by a lane (src=executor) are recorded but never fold: a directive
    is a standing rule for every reader, and a lane adding or withdrawing one for the whole
    network is exactly the belief propagation §9.3 exists to prevent. The attempt stays in the
    ledger — visible to checkup and grep — it just does not become what the capsule believes.
    Same shape as outcomes: an executor may record, and the derived views decide what a
    recording means.

    `lifetime` is retired (§3.2), but old rows carry it. A row whose latest active write said
    `turn` expired by the old rule at the next Stop, and nothing runs that sweep any more — so
    the view says it is expired instead of a migration rewriting the ledger."""
    cur = {}
    for e in read_ledger(hp):
        if e.get("ev") != "directive" or not e.get("id"):
            continue
        if e.get("src") == "executor":
            continue
        d = cur.setdefault(e["id"], {"id": e["id"]})
        if e.get("state") == "active":
            d.pop("lifetime", None)  # a re-add replaces the old lifetime, it does not inherit it
        d.update({k: v for k, v in e.items() if k not in ("ev", "src")})
    for d in cur.values():
        if d.get("state") == "active" and d.get("lifetime") == "turn":
            d["state"] = "expired"
    return cur


# Where an unreadable tasks.yaml's one line goes instead of ending the command: None everywhere
# but `status`, whose capsule must survive the file (cmd_status).
TASKS_UNREADABLE = None


def tasks_load(hp):
    """tasks.yaml → {tasks: [...]}; a file that does not parse, or is not that shape, ends the
    command with one line naming the file, where and why, and a non-zero exit.

    Measured (steno, 1.17.1): a script editing tasks.yaml by hand left it unparseable — the
    change was committed and pushed — and every hippo command then printed a raw PyYAML
    traceback. Not an empty list either: a write would then save an empty registry over it.
    `status` alone carries on (TASKS_UNREADABLE), with the line in what it prints, so the
    capsule a session starts with still has its directives and says what is broken."""
    p = hp / "tasks.yaml"
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) if p.exists() else None
    except yaml.YAMLError as ex:
        mark = getattr(ex, "problem_mark", None)
        where = f"line {mark.line + 1}, column {mark.column + 1}" if mark else "somewhere"
        why = " ".join(filter(None, (getattr(ex, "problem", None),
                                     getattr(ex, "context", None)))) or str(ex)
        return tasks_unreadable(p, f"does not parse at {where}: {one_line(why)}")
    data = data or {}
    if not isinstance(data, dict) or not isinstance(data.get("tasks", []), list):
        return tasks_unreadable(p, "is not {tasks: [...]}")
    data.setdefault("tasks", [])
    return data


def tasks_unreadable(p, what):
    line = (f"hippo: {p} {what} — fix the file by hand (plain YAML); no task command runs "
            "until it reads")
    if TASKS_UNREADABLE is None:
        # One line on stderr, exit 1 — no usage block to bury it; the SystemExit carries the
        # line, so a dump of a caught exit (native_guard) says what happened too.
        sys.exit(line)
    if line not in TASKS_UNREADABLE:
        TASKS_UNREADABLE.append(line)
    return {"tasks": []}


def write_durable(p, text):
    """Replace `p` with `text` so that a crash at any instant leaves the old file or the new
    one, never an empty or half-written one. Measured on b200 (2026-09-23): a node failure
    during the scribe's worklog rewrite left steno's 412KB worklog.md at 0 bytes — it was
    rewritten in place (truncate, then write), and the shared filesystem kept the truncation
    but not the data. A tmp file in the same directory (os.replace needs one filesystem),
    flushed and fsync'd before the rename, closes both halves of that window."""
    tmp = p.with_name(p.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)
    try:  # the rename itself lives in the directory entry; best effort where dirs can't be opened
        fd = os.open(p.parent, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def tasks_save(hp, data):
    write_durable(hp / "tasks.yaml",
                  yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=100))


def find_task(data, tid):
    for t in data["tasks"]:
        if t.get("id") == tid:
            return t
    return None


def config(hp):
    p = hp / "config.yaml"
    if not p.exists():
        return {}
    return yaml.safe_load(p.read_text(encoding="utf-8")) or {}


def clerk_env(hp, timeout):
    env = dict(os.environ)
    env["HIPPO_CLERK_TIMEOUT"] = str(timeout)
    backend = (config(hp).get("clerk") or {}).get("backend")
    if backend:  # config.yaml > $HIPPO_CLERK_BACKEND (DESIGN §3.5.4)
        env["HIPPO_CLERK_BACKEND"] = str(backend)
    return env


def run_clerk(hp, prompt_path, input_text, timeout):
    """Call clerk_run.sh → (stdout, stderr, rc, ms, tokens).
    Missing infrastructure is always a hard error. tokens is a chars/4 estimate (m2)."""
    script = SCRIPTS / "clerk_run.sh"
    if not script.exists():
        die(f"no clerk runner: {script}")
    if not prompt_path.exists():
        die(f"no clerk prompt: {prompt_path}")
    prompt_text = prompt_path.read_text(encoding="utf-8")
    # Scratch files live outside .hippo/ (system temp dir) — the contents of .hippo/
    # must stay exactly what §3.1 documents.
    fd, tmp_name = tempfile.mkstemp(prefix="hippo-clerk-", suffix=".txt")
    tmp = Path(tmp_name)
    os.close(fd)
    tmp.write_text(input_text, encoding="utf-8")
    t0 = time.monotonic()
    try:
        r = subprocess.run(
            [str(script), str(prompt_path), str(tmp)],
            capture_output=True,
            text=True,
            timeout=timeout + REAP_GRACE,
            env=clerk_env(hp, timeout),
        )
        out, err, rc = r.stdout, r.stderr, r.returncode
    except subprocess.TimeoutExpired:
        out, err, rc = "", f"timeout {timeout}s", -1
    finally:
        tmp.unlink(missing_ok=True)
    tokens = (len(prompt_text) + len(input_text) + len(out)) // 4
    return out, err, rc, int((time.monotonic() - t0) * 1000), tokens


# --- the judge (DESIGN §3.9) --------------------------------------------------

JEV_URL = "https://api.typesafe.ai/v1/systemone"
JEV_TIMEOUT = 20  # seconds per request — measured 0.7–1.5s, so this is slack, not a budget
JEV_DIR = CLERKS / "jev"  # question specs live as text (principle 8)
# The model takes 32k tokens of state plus the longest question. 110k characters is ~28k tokens
# at 4 chars/token, which leaves the questions their room. The client owns the limit because
# the API's own answer to an oversize state is a 422 — a gate that fails silently is worse
# than one that says the state was too large.
JEV_STATE_BUDGET_CHARS = 110_000
# The judge's view of a scribe window (DESIGN §3.5 step 2). The clerk's digest budget (300k)
# is far past the state limit, so a longer digest is made again under this bound — oldest
# entries left out first, under an OMITTED line. 10k under the state budget: room for JSON
# escaping (a char per line, quotes) and the task-end roster beside the digest.
JEV_DIGEST_CHARS = 100_000
JEV_RETRY_STATUS = (429, 529)  # the two transient ones; every other status is the answer
JEV_RETRY_WAIT = 2.0
JEV_SPECS = {}  # per-process cache: a spec file is read once


class _SpecVars(dict):
    """Leaves an unknown `{placeholder}` exactly as it was written — a spec is prose a person
    tunes, and most of the braces in it are not placeholders."""

    def __missing__(self, key):
        return "{" + key + "}"


def jev_spec(name):
    """Load `clerks/jev/<name>.yaml`. A missing or malformed spec dies: the specs are
    infrastructure, like a clerk prompt, not a runtime condition to be survived."""
    if name not in JEV_SPECS:
        p = JEV_DIR / f"{name}.yaml"
        if not p.exists():
            die(f"no jev spec: {p}")
        try:
            spec = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as e:
            die(f"malformed jev spec {p}: {one_line(e, 200)}")
        if not isinstance(spec, dict) or not isinstance(spec.get("questions"), dict):
            die(f"malformed jev spec {p}: a `questions` map is required")
        JEV_SPECS[name] = spec
    return JEV_SPECS[name]


def jev_questions(name, **variables):
    """The rendered questions map of a spec: `{var}` is substituted in the question id and in
    its instructions, criteria are copied verbatim. A caller fans out over several items by
    calling this once per item (`i=1`, `i=2`, …) and merging the maps — one narrow judgment
    per question is what the model is accurate at (jaggedness)."""
    path = JEV_DIR / f"{name}.yaml"
    out = {}
    for qid, q in jev_spec(name)["questions"].items():
        if not isinstance(q, dict):
            die(f"malformed jev spec {path}: question {qid} is not a map")
        try:
            rid = str(qid).format_map(_SpecVars(variables))
            body = dict(q)
            body["instructions"] = str(q.get("instructions", "")).format_map(
                _SpecVars(variables)
            )
        except (ValueError, IndexError) as e:
            die(f"malformed jev spec {path}: question {qid}: {e}")
        out[rid] = body
    return out


def jev_policy(name):
    """The spec's `policy` map. Thresholds sit in the text next to the questions they belong
    to, but they are read and applied by code: the judge answers, it never decides (§3.9)."""
    return jev_spec(name).get("policy") or {}


def jev_backend(_hp):
    """`live` when TYPESAFE_API_KEY is set and non-empty, `off` otherwise — and there is no
    setting. $HIPPO_JEV_BACKEND (live|mock|off) is a developer and test knob, never something a
    user is asked about: a machine with the key gets the judge, a machine without it gets the
    plugin exactly as it was. The clerk backend has a config.yaml override because a user picks
    between real backends there; here there is nothing to pick (§3.9)."""
    b = os.environ.get("HIPPO_JEV_BACKEND")
    if b:
        return str(b)
    return "live" if os.environ.get("TYPESAFE_API_KEY") else "off"


def jev_mock(questions, body):
    """Test backend → (answers, reason). Answers come from $HIPPO_JEV_MOCK_OUTPUT, and
    $HIPPO_JEV_MOCK_CAPTURE receives the request body that would have gone out — tests assert
    on what was actually asked, the way HIPPO_MOCK_CAPTURE does for the clerk."""
    capture = os.environ.get("HIPPO_JEV_MOCK_CAPTURE")
    if capture:
        Path(capture).write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    path = os.environ.get("HIPPO_JEV_MOCK_OUTPUT")
    if not path:
        return None, "mock: no $HIPPO_JEV_MOCK_OUTPUT"
    try:
        mock = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        return None, f"mock: {one_line(e, 200)}"
    canned = mock.get("answers") or {}
    default = mock.get("default") or {}
    answers = {}
    for qid, q in questions.items():
        if qid in canned:
            answers[qid] = canned[qid]
            continue
        kind = q.get("type")
        if kind not in default:
            return None, f"mock: no answer for {qid}"
        v = default[kind]
        if kind == "choice":
            answers[qid] = {"choice": v, "confidence": 1.0, "probabilities": {v: 1.0}}
        elif kind == "score":
            answers[qid] = {"score": v, "confidence": 1.0}
        else:
            answers[qid] = {"noul": v}
    return answers, None


def judge(hp, name, state, questions):
    """Ask the judge one map of typed questions over one state → (answers, meta).

    It never raises for a backend or a network problem: every caller has a path that runs
    without an answer, and the gap is recorded rather than filled (§3.9). Only a programming
    error — a missing or malformed spec — dies. `name` is the spec the questions came from,
    which is also what the caller's self-metering row is named after."""
    model = os.environ.get("HIPPO_JEV_MODEL") or "jev-latest"
    t0 = time.monotonic()

    def meta(ok, reason=None, tokens=0):
        return {"ok": ok, "reason": reason, "ms": int((time.monotonic() - t0) * 1000),
                "tokens": tokens, "model": model}

    backend = jev_backend(hp)
    if backend == "off":
        return None, meta(False, "off")
    size = len(json.dumps(state, ensure_ascii=False))
    if size > JEV_STATE_BUDGET_CHARS:
        # Never truncate. The state is what the question is about, so a silently shortened one
        # answers a different question — the caller continues as it would on any other failure.
        return None, meta(False, f"state exceeds jev budget ({size} chars)")
    body = {"model": model, "state": state, "questions": questions}
    if backend == "mock":
        answers, reason = jev_mock(questions, body)
        return (answers, meta(True)) if answers is not None else (None, meta(False, reason))
    if backend != "live":
        return None, meta(False, f"unknown jev backend: {backend}")
    key = os.environ.get("TYPESAFE_API_KEY")
    if not key:
        return None, meta(False, "no TYPESAFE_API_KEY")
    req = urllib.request.Request(
        JEV_URL,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    for attempt in (0, 1):
        try:
            with urllib.request.urlopen(req, timeout=JEV_TIMEOUT) as r:
                obj = json.loads(r.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as e:
            if e.code in JEV_RETRY_STATUS and attempt == 0:
                time.sleep(JEV_RETRY_WAIT)
                continue
            # The body of a 422 names the malformed question, which is the whole diagnosis.
            try:
                detail = e.read().decode("utf-8", "replace")
            except OSError:
                detail = str(e.reason)
            return None, meta(False, one_line(f"http {e.code}: {detail}", 200))
        except (urllib.error.URLError, OSError, ValueError) as e:
            return None, meta(False, one_line(f"{type(e).__name__}: {e}", 200))
    answers = obj.get("answers") if isinstance(obj, dict) else None
    if not isinstance(answers, dict):
        return None, meta(False, "no answers in the response")
    usage = obj.get("usage") or {}
    tokens = int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
    model = obj.get("model") or model  # what actually answered, for the metering row
    missing = [q for q in questions if q not in answers]
    if missing:
        return None, meta(False, f"no answer for {missing[0]}", tokens)
    return answers, meta(True, None, tokens)


def dump_failure(hp, kind, text):
    d = hp / "failures"
    d.mkdir(exist_ok=True)
    # A second-resolution timestamp alone lets two failures in the same second overwrite each other.
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    p = d / f"{stamp}-{kind}-{os.getpid()}-{uuid.uuid4().hex[:6]}.txt"
    p.write_text(text, encoding="utf-8")
    return p


def load_json_object(hp, name, kind):
    """A JSON object hippo generated under .hippo/: an unreadable one is dumped as a `kind`
    failure and read as empty — its writer writes it whole again."""
    p = hp / name
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError) as ex:
        dump_failure(hp, kind, f"{type(ex).__name__}: {ex}\n")
        return {}
    if not isinstance(data, dict):
        dump_failure(hp, kind, f"{name} is not an object: {data!r}\n")
        return {}
    return data


def extract_json(text):
    """Lenient JSON object extraction: tolerates surrounding noise and code fences."""
    dec = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch == "{":
            try:
                obj, _ = dec.raw_decode(text[i:])
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                return obj
    return None


# --- commands -----------------------------------------------------------------


def cmd_init(_args):
    """A linked worktree is refused: a .hippo/ there is a copy every walk skips (walk_hippo),
    so `created` would be a success that records nothing."""
    main = linked_worktree_main(Path.cwd().resolve())
    if main is not None:
        die(f"hippo init: this is a linked git worktree of {main} — its project's .hippo/ "
            f"belongs there (run `hippo init` in {main})")
    hp = Path.cwd() / ".hippo"
    if hp.is_dir():
        print(f"already exists: {hp}")
        return
    hp.mkdir(parents=True)
    (hp / "failures").mkdir()
    # briefs/ is never read by hippo — created so the brief convention (§3.1) is discoverable
    # instead of every batch reinventing an absolute scratchpad path. The COMMON.md seed is
    # written once and never read back: it bootstraps every lane to the capsule, which is
    # where the usage contract actually lives (single source, generated).
    (hp / "briefs").mkdir()
    (hp / "briefs" / "COMMON.md").write_text(
        "# COMMON — shared brief clauses (hand-maintained; hippo never reads this file)\n"
        "\n"
        "Lane bootstrap: run `hippo status --inject` before starting. Its `live(…)` lines are\n"
        "standing constraints, and its `report:` line tells you how to record your outcome.\n"
        "Re-run it after any context compaction — constraints do not survive compaction on\n"
        "their own.\n",
        encoding="utf-8",
    )
    (hp / "ledger.jsonl").touch()
    tasks_save(hp, {"tasks": []})
    print(f"created: {hp}")
    print(
        "next: `hippo directive add --text \"…\"` for a standing instruction, "
        "`hippo task add <type>/<slug> --title …` for work, `hippo status` to see both.",
    )
    print(
        ".hippo/ is this project's memory (ledger, tasks, worklog) — most projects gitignore "
        "it; commit it only if collaborators should share one memory.",
    )


# Nudge thresholds for the directive block (DESIGN §6). None of these is enforced: every active
# directive is injected in full, whatever the totals say. They exist so the surfaces that touch
# directives can name the cost while the author can still do something about it — silently folding
# a ruling away is the failure mode principle 9 is about, and a cap is just a quieter way to lose it.
DIRECTIVE_TEXT_NUDGE = 200  # one directive this long is asking to be compressed
DIRECTIVE_COUNT_NUDGE = 8  # this many live at once is asking for a hygiene pass
DIRECTIVE_TOTAL_NUDGE = 1600  # total characters resident in every session from here on
# Staleness is shown, never resolved (a scribe once withdrew a live hold because a report
# mentioned its keyword — automation that decides is the failure, visibility is the fix). Every
# live directive ages the same way: measured, of 75 live `phase` directives 63 were past 14 days
# and the phase-only nudge produced no withdrawals — the lifetime label was not what got read.
DIRECTIVE_AGE_SHOW_D = 14  # a directive this old carries its age in the capsule line
DIRECTIVE_STALE_NUDGE_D = 30  # this old, the volume notes ask whether it still holds


def directive_volume_notes(hp):
    """Notes about what the live directive set currently costs, or [] when it costs little.

    Measured against the set as it stands, not against the one directive being written: the
    expensive ones are usually the ones already resident, and warning only at write time leaves
    them permanently unmentioned — every session pays and nobody is ever told."""
    live = [d for d in directives(hp).values() if d.get("state") == "active"]
    sized = [(d["id"], len(one_line(d.get("text", "")))) for d in live]
    total = sum(n for _, n in sized)
    long = sorted([(i, n) for i, n in sized if n > DIRECTIVE_TEXT_NUDGE], key=lambda x: -x[1])
    notes = []
    if long:
        listed = ", ".join(f"{i} ({n})" for i, n in long)
        notes.append(
            f"note: {len(long)} directive(s) over {DIRECTIVE_TEXT_NUDGE} chars — {listed}. "
            "Compress and re-add under the same --id."
        )
    if len(live) >= DIRECTIVE_COUNT_NUDGE or total >= DIRECTIVE_TOTAL_NUDGE:
        notes.append(
            f"note: {len(live)} live directives, {total} chars — all of it rides every session "
            "from here on (each reader gets its audience's slice). Compress them, or withdraw "
            "the stale ones (`hippo directive withdraw <id>`)."
        )
    now = datetime.now(timezone.utc)
    stale = sorted(
        ((d["id"], (now - t).days) for d in live
         if (t := event_time(d)) and (now - t).days >= DIRECTIVE_STALE_NUDGE_D),
        key=lambda x: -x[1],
    )
    if stale:
        listed = ", ".join(f"{i} ({n}d)" for i, n in stale)
        notes.append(
            f"note: directives {DIRECTIVE_STALE_NUDGE_D}d or older — {listed}. Still true? "
            "Withdraw the ones that are not (`hippo directive withdraw <id>`)."
        )
    return notes


def directive_volume_line(hp):
    """Main's capsule line once one reader carries DIRECTIVE_TOTAL_NUDGE chars (§6), or None.

    The notes above go to stderr at `directive add|list`, where main discarded them (measured,
    2026-09-27: `>/dev/null 2>&1` on every add in mlx-vlm) while two projects grew to 32 and 33
    live directives, 8.4k and 7.8k chars: capsules of 8.4-9.2k chars, ~8k into every Workflow
    agent. Characters, not the count, since they are what every reader pays — a project's 11
    short directives (670 chars) are not the problem three long ones are. Counted per reader,
    main's session and a subagent apart (live_directives), because that is what an audience
    moves: a rule re-scoped to `main` leaves main's figure and lowers the subagents'."""
    session, worker = (sum(len(one_line(d.get("text", ""))) for d in live_directives(hp, reader))
                       for reader in ("main", "executor"))
    if max(session, worker) < DIRECTIVE_TOTAL_NUDGE:
        return None
    return (f"· directives: {session} chars ride into every session, {worker} into every "
            "subagent — /hippo:checkup's directive pass tidies them")


# --- what the judge reads in the directives themselves (DESIGN §6, fourth rule) ------------
# The volume notes above count characters; nothing counted the *content* of the set. These do,
# and they stay on the same side of the line: a note on stderr after a write that already landed
# or after a listing, never a refusal and never a stored change. The thresholds sit in
# clerks/jev/directive.yaml, next to the questions they belong to.


def directive_as_state(d):
    """What the judge is told about one directive. `audience` is normalized because an absent
    one *is* `all` (§9.4): the question is whether the text agrees with the effective value."""
    return {
        "id": d.get("id", ""),
        "audience": d.get("audience") or "all",
        "text": one_line(d.get("text", "")),
    }


def directive_questions(ids, **variables):
    """The questions one request asks, picked out of the rendered `directive` spec.

    `jev_questions` renders every shape the spec carries (the three states a conflict is read in,
    the two subjects an axis is read on); a request asks the ids it needs and no others, because
    irrelevant material in a request is exactly what costs the model accuracy (§3.9)."""
    rendered = jev_questions("directive", **variables)
    return {qid: rendered[qid] for qid in ids}


def jev_directive_meter(hp, meta):
    """One self-metering row per request (§2, judge guardrails). A judge that failed has to be
    visible as a gap in the ledger rather than as silence on the terminal."""
    append_event(hp, {"ev": "clerk", "name": "jev-directive", "ok": meta["ok"],
                      "ms": meta["ms"], "tokens": meta["tokens"]})


def jev_noul(answers, qid):
    """The probability of one yes/no answer, or None when it is missing or malformed."""
    a = (answers or {}).get(qid)
    v = a.get("noul") if isinstance(a, dict) else None
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def jev_choice(answers, qid):
    """(option, confidence) of one choice answer, or (None, 0.0) when it is missing or malformed.
    A missing confidence reads as no confidence: every caller gates on it."""
    a = (answers or {}).get(qid)
    if not isinstance(a, dict) or not isinstance(a.get("choice"), str):
        return None, 0.0
    c = a.get("confidence")
    ok = isinstance(c, (int, float)) and not isinstance(c, bool)
    return a["choice"], float(c) if ok else 0.0


def directive_recheck(hp, a, b):
    """Stage 2: the one pair, alone in the state, asked again with the same wording.

    Stage 1 reads the whole set in one request, which is wide and cheap; the probe that measured
    it scored two unrelated pairs at 0.66-0.74 there. Nothing is reported until it survives being
    asked on its own."""
    answers, meta = judge(
        hp, "directive", {"a": directive_as_state(a), "b": directive_as_state(b)},
        directive_questions(["conflict"]),
    )
    jev_directive_meter(hp, meta)
    return jev_noul(answers, "conflict")


def directive_audience_notes(answers, d, policy, suffix="", prefix=""):
    """The audience line for one directive — or none, when the judge reads it the way it is
    already stored. A suggestion that agrees with the stored value is not news, and one the
    model is unsure of is a coin toss between three options. The note names the flag that acts
    on it: it is only worth printing if it says what to type."""
    stored = d.get("audience") or "all"
    pick, conf = jev_choice(answers, f"audience{suffix}")
    if pick is None or pick == stored or conf < float(policy.get("suggest_at", 1.0)):
        return []
    return [f"note: {prefix}audience reads as {pick} ({conf:.2f}) — stored as {stored}; "
            f"re-add with --audience {pick} if that is what was meant"]


def directive_content_notes(hp, new):
    """What the judge reads in the directive just written: a probable conflict with something
    already live, and an audience that reads differently from the stored value.

    The write has already landed and nothing here changes it — a note is the whole of it. With
    the judge off there is no request, no row and no note: the command is what it always was."""
    if jev_backend(hp) == "off":
        return []
    # Every live directive except this id. A re-add under the same --id is an update, so
    # comparing the text with its own previous version would report every edit as a conflict.
    live = [d for d in directives(hp).values()
            if d.get("state") == "active" and d.get("id") != new.get("id")]
    policy = jev_policy("directive")
    max_live = int(policy.get("max_live") or 0)
    if max_live and len(live) > max_live:
        return [f"note: {len(live)} live directives — more than the {max_live} the judge is "
                "asked about in one request, so the content notes are skipped. Withdraw the "
                "stale ones (`hippo directive withdraw <id>`)."]
    questions = directive_questions(["audience"])
    for i in range(len(live)):
        questions.update(directive_questions([f"conflict_{i}"], i=i))
    state = {"new": directive_as_state(new),
             "directives": [directive_as_state(d) for d in live]}
    answers, meta = judge(hp, "directive", state, questions)
    jev_directive_meter(hp, meta)
    if answers is None:
        return []
    recheck_at = float(policy.get("recheck_at", 1.0))
    report_at = float(policy.get("report_at", 1.0))
    flagged = []
    for i, d in enumerate(live):
        p = jev_noul(answers, f"conflict_{i}")
        if p is None or p < recheck_at:
            continue
        p2 = directive_recheck(hp, new, d)
        if p2 is not None and p2 >= report_at:
            flagged.append((p2, d))
    notes = [f"note: may conflict with {d['id']} ({p:.2f}): {one_line(d.get('text', ''), 80)}"
             for p, d in sorted(flagged, key=lambda x: -x[0])]
    return notes + directive_audience_notes(answers, new, policy)


def directive_hygiene_notes(hp):
    """`directive list`: the same reading over the whole live set — every pair of it, and each
    directive's own audience — whenever there is a judge. Automatic, never a flag: the flagged
    form was called 8 times in one project across 28 measured, and a note nobody asks for is a
    note nobody sees. With the judge off there is nothing — the listing and the volume notes are
    exactly what they were (§3.9)."""
    if jev_backend(hp) == "off":
        return []
    live = [d for d in directives(hp).values() if d.get("state") == "active"]
    policy = jev_policy("directive")
    max_live = int(policy.get("max_live") or 0)
    if max_live and len(live) > max_live:
        # Pairs grow as n². Saying so beats sending a request the model cannot hold and
        # reporting whatever comes back from the failure.
        return [f"hygiene: {len(live)} live directives — past {max_live} the pairs (n²) are "
                "more than one request can carry. Withdraw the stale ones first."]
    if not live:
        return []
    questions = {}
    for i in range(len(live)):
        questions.update(directive_questions([f"audience_{i}"], i=i))
        for j in range(i + 1, len(live)):
            questions.update(directive_questions([f"conflict_{i}_{j}"], i=i, j=j))
    answers, meta = judge(
        hp, "directive", {"directives": [directive_as_state(d) for d in live]}, questions
    )
    jev_directive_meter(hp, meta)
    if answers is None:
        return [f"hygiene: the judge did not answer ({meta['reason']})"]
    recheck_at = float(policy.get("recheck_at", 1.0))
    report_at = float(policy.get("report_at", 1.0))
    flagged = []
    for i in range(len(live)):
        for j in range(i + 1, len(live)):
            p = jev_noul(answers, f"conflict_{i}_{j}")
            if p is None or p < recheck_at:
                continue
            p2 = directive_recheck(hp, live[i], live[j])
            if p2 is not None and p2 >= report_at:
                flagged.append((p2, live[i], live[j]))
    notes = [f"note: {a['id']} may conflict with {b['id']} ({p:.2f})"
             for p, a, b in sorted(flagged, key=lambda x: -x[0])]
    for i, d in enumerate(live):
        notes += directive_audience_notes(answers, d, policy, f"_{i}", f"{d['id']}: ")
    return notes


IN_FLIGHT_WINDOW_H = 24


def age_label(t, now):
    mins = int((now - t).total_seconds()) // 60
    return f"{mins // 60}h{mins % 60:02d}m"


def delegations(hp, rows):
    """The launches still main's business → [(dispatch row, lane state, lane record)]: launched
    within IN_FLIGHT_WINDOW_H by a launcher (`wrapper`/`cli`), and either not judged yet or
    judged while its lane still runs. The state is `watch_state` of the lane's record in
    .hippo/lanes/ (`running`, `ended`, `lost`), or None for a launch with no record — a `log
    dispatch` by hand, or a record that could not be written — which nothing can call running
    or ended.

    Only launcher-written dispatches count: those are the ones somebody chose to launch and will
    come back to. Scribe-inferred rows would swamp it — measured on a consuming project, the same
    query over all writers returned 16 where three lanes were actually flying, and restricting
    it to the launcher returned exactly those three, matching by hand the list the project was
    maintaining in a file. A dispatch older than a day is not in flight, it is forgotten; `prior
    distill` already reports those as open items, which is the right place for them."""
    judged = judged_refs(rows)
    now = datetime.now(timezone.utc)
    out = []
    for e in rows:
        if e.get("ev") != "dispatch" or e.get("src") not in ("wrapper", "cli"):
            continue
        t = event_time(e)
        if not t or (now - t) > timedelta(hours=IN_FLIGHT_WINDOW_H):
            continue
        did = str(e.get("id") or "")
        rec = read_record(hp / "lanes" / f"{did}.json") if SAFE_ID_RE.fullmatch(did) else None
        state = watch_state(rec) if rec else None
        if did in judged and state != "running":
            continue
        out.append((e, state, rec))
    return out


def in_flight(hp):
    """`in flight` (§6): the delegations not known to have ended — the one part of "where was
    I" that is a fact. A lane whose record says it runs reads `running <age>`, judged or not
    (main may judge a lane early; it still runs, and costs); a launch with no lane record keeps
    the bare age since launch, since nothing tells whether it still runs. A lane that ended is
    not here but on `lanes_ended`'s line: measured (1.17.1, 46 capsules of one main session),
    194 of the line's 285 entries (68%) were lanes that had already ended, up to 23.7h old and
    shown with their age since launch, while lanes main had judged as their wrappers ran
    vanished (7 wrappers alive, 1 shown).

    A lane's self-reported outcome does not end an entry: the claim rides along, subject
    visible (§9.3), and the entry leaves only when main's verdict arrives. The judge's latest
    route rides the same way — evidence beside the claim, never a verdict (§3.6)."""
    rows = read_ledger(hp)
    now = datetime.now(timezone.utc)
    verdicts = {e.get("ref"): e.get("result") for e in reversed(verdict_rows(rows))}
    out = []
    for e, state, _ in delegations(hp, rows):
        if state in ("ended", "lost"):
            continue
        age = age_label(event_time(e), now)
        head = [f"running {age}" if state == "running" else age]
        if e.get("id") in verdicts:
            head.append(f"judged {verdicts[e.get('id')]}")
        out.append(_delegation_item(e, rows, head))
    return out


def lanes_ended(hp):
    """The capsule's `ended, awaiting your verdict:` line, or None (§6, main's only): the lanes
    whose record says they ended — or were lost, their wrapper gone with no end recorded — and
    that main has not judged, each with how it ended and how long ago. Its own line, so an
    ended lane can never read as running (`in_flight`)."""
    rows = read_ledger(hp)
    now = datetime.now(timezone.utc)
    items = []
    for e, state, rec in delegations(hp, rows):
        if state not in ("ended", "lost"):
            continue
        if state == "lost":
            how = "lost: wrapper gone, no end recorded"
        elif rec.get("signal"):
            how = f"killed by {rec['signal']}"
        else:
            how = ("timed out" if rec.get("timed_out") else
                   f"rc={rec['rc']}" if rec.get("rc") is not None else rec.get("status", "ended"))
        at = _iso_time(rec.get("ended") or rec.get("last_at") or rec.get("started"))
        when = f"{'last seen' if state == 'lost' else 'ended'} {age_label(at, now)} ago"
        items.append(_delegation_item(e, rows, [how, when] if at else [how]))
    return f"· ended, awaiting your verdict: {', '.join(items)}" if items else None


def _delegation_item(e, rows, head):
    """`scope (head · claims … · triage …)` — one entry of the in-flight or ended line: the
    lane's latest claim and the judge's latest route ride beside what is known of its run."""
    did = e.get("id")
    parts = list(head)
    claim = executor_claims(rows).get(did)
    if claim:
        parts.append(f"claims {claim}")
    tri = next((r for r in reversed(rows) if r.get("ev") == "triage" and r.get("ref") == did),
               None)
    if tri:
        parts.append(f"triage {tri.get('route')}")
        if tri.get("verify") is True:
            parts.append("verify")
    return f"{one_line(e.get('scope', ''), 44)} ({' · '.join(parts)})"


SCRIBE_FAILING_AT = 3  # this many turn-scribe runs failed in a row earns a capsule line


def scribe_failing(hp):
    """The capsule line for a scribe that keeps failing, or None (§6, main's capsule only).

    Measured on b200 (2026-09-24): the scribe failed 7 runs in a row on an expired codex login
    and nothing said so — every dump sat in failures/, which nothing mentions until checkup
    runs. One failure is noise (a timeout, a flaky network), so the line waits for three in a
    row, and it quotes the newest scribe dump's first line: the reason, carrying the backend's
    own first words when it said any (clerk_run.sh puts the cause first)."""
    runs = [e.get("ok") for e in read_ledger(hp)
            if e.get("ev") == "clerk" and e.get("name") == "turn-scribe"]
    n = 0
    for ok in reversed(runs):
        if ok is not False:
            break
        n += 1
    if n < SCRIBE_FAILING_AT:
        return None
    # A dump name starts with its second-resolution stamp, so name order is time order.
    dumps = sorted((hp / "failures").glob("*-scribe-*"))
    head = (_read_text(dumps[-1]) or "").strip().splitlines() if dumps else []
    cause = f" — {one_line(head[0], 100)}" if head else ""
    return f"· scribe: the last {n} runs failed{cause} (.hippo/failures/)"


TASK_FLAGS = "task-flags.json"  # generated: open tasks the judge read as ended (§3.5.9)


def task_flags(hp):
    """task id → {t, p}: the open tasks a window's digest read as finished or abandoned, `t`
    being when the scribe read the task (§3.5.9). Only the scribe writes it, under its lock;
    what shows is derived from it and tasks.yaml at every read (`task_flag_shows`). An
    unreadable file is dumped and read as empty — the next judged window writes it whole again."""
    return load_json_object(hp, TASK_FLAGS, "task-flags")


def task_flag_shows(task, flag):
    """A flag shows while its task is open and untouched since the scribe read it. Every task
    write — `set`, `done`, `drop` — moves `updated`, so a later stamp is main having looked:
    the flag goes quiet by itself, and nobody deletes it by hand."""
    t = _iso_time(flag.get("t")) if isinstance(flag, dict) else None
    if task is None or t is None or task.get("status") not in OPEN_STATUSES:
        return False
    u = _iso_time(task["updated"]) if task.get("updated") else None
    return u is None or u <= t


def task_check(hp, tasks):
    """The capsule's `check:` line, or None (§6, main's capsule only): the flags that still
    show, in tasks.yaml order. Closing a task is main's call, so the line asks and never acts.

    New work on a task answers its flag as a task write does: a flag is quiet while a
    delegation on its task is still main's business (`delegations`: running, or not judged
    yet), and for good once a dispatch on its task is recorded after its stamp. Measured
    (1.17.1, 46 capsules of one main session): of 102 flags shown, main closed 5; 38 had a
    dispatch on that task in the 6h before, 12 a lane running on it, and one task was flagged
    15 times."""
    flags = task_flags(hp)
    rows = read_ledger(hp)
    busy = {e.get("task") for e, _, _ in delegations(hp, rows)}
    worked = {}
    for e in rows:
        if e.get("ev") == "dispatch" and e.get("task") and (t := event_time(e)):
            worked[e["task"]] = max(t, worked.get(e["task"], t))

    def shows(task):
        tid, flag = task["id"], flags.get(task["id"])
        if not task_flag_shows(task, flag) or tid in busy:
            return False
        return tid not in worked or worked[tid] <= _iso_time(flag["t"])

    ids = [t["id"] for t in tasks if isinstance(t.get("id"), str) and shows(t)]
    if not ids:
        return None
    if len(ids) == 1:
        return f"· check: {ids[0]} looks finished or abandoned — close it, or note what is left"
    return (f"· check: {', '.join(ids)} look finished or abandoned — close them, "
            "or note what is left")


WORKER_WRITES = "worker-writes.json"  # generated: hippo writes a subagent made (§3.5.3d)
WORKER_SHOW_MAX = 5  # writes the `worker:` line names; the rest it counts


def worker_write_shows(key, entry, tasks, rows):
    """A write a worker made (`task:<id>`, `directive:<id>` or `outcome:<dispatch id>`, stamped
    `t` as the state stamped it) shows until main has written to the same thing after it: a task
    until its `updated` stamp passes `t` — every task write moves it — or it leaves tasks.yaml; a
    directive or a verdict until a later event on it from main's side, the CLI or the scribe
    recording main's conversation. Derived at every read, like a task flag (§3.5.9)."""
    t = _iso_time(entry.get("t")) if isinstance(entry, dict) else None
    noun, _, ident = key.partition(":")
    if t is None or noun not in ("task", "directive", "outcome"):
        return False
    if noun == "task":
        task = tasks.get(ident)
        u = _iso_time(task["updated"]) if task and task.get("updated") else None
        return task is not None and (u is None or u <= t)
    field = "id" if noun == "directive" else "ref"
    return not any(e.get("ev") == noun and e.get(field) == ident
                   and e.get("src") in ("cli", "scribe") and (event_time(e) or t) > t
                   for e in rows)


def worker_line(hp, tasks):
    """The capsule's `worker:` line, or None (§6, main's capsule only): the task, directive and
    verdict writes a subagent made that main has not written to since, oldest first. A native
    worker's shell is main's, so its writes landed as main's (src=cli); the line asks main to
    make each one its own or undo it, and never acts."""
    entries = load_json_object(hp, WORKER_WRITES, "worker-writes")
    if not entries:
        return None
    by_id = {t["id"]: t for t in tasks if isinstance(t.get("id"), str)}
    rows = read_ledger(hp)
    shown = sorted((e for k, e in entries.items() if worker_write_shows(k, e, by_id, rows)),
                   key=lambda e: str(e.get("t")))
    if not shown:
        return None
    items = [f"{one_line(e.get('op'), 80)} ({e.get('run')})" for e in shown[:WORKER_SHOW_MAX]]
    if len(shown) > WORKER_SHOW_MAX:
        items.append(f"{len(shown) - WORKER_SHOW_MAX} more in .hippo/{WORKER_WRITES}")
    return (f"· worker wrote: {', '.join(items)} — not yours yet: confirm it with a write of "
            "your own, or undo it")


def live_directives(hp, reader):
    """The active directives addressed to `reader` (§9.4): `all`, and absent, reach both."""
    return [d for d in directives(hp).values() if d.get("state") == "active"
            and (d.get("audience") or "all") in (reader, "all")]


def directive_ages(hp):
    """id → (since, rewritten): when the id's current live run began — its first active write
    after it was last not live — and when that run's text last changed, or None. The rows
    `directives` folds (a lane's never count).

    A re-add under the same id is how a directive is updated (`--id` reuse), so the latest
    row's stamp is the age of the wording, not of the rule: measured (1.17.1), a rule shown
    `live(37d)` showed no age once re-added under its id — the staleness question it carried
    went with it."""
    out, prev = {}, {}
    for e in read_ledger(hp):
        if e.get("ev") != "directive" or not e.get("id") or e.get("src") == "executor":
            continue
        did, t, last = e["id"], event_time(e), prev.get(e["id"])
        if e.get("state") != "active":
            out.pop(did, None)
        elif last is None or last.get("state") != "active":
            out[did] = (t, None)
        elif one_line(e.get("text", "")) != one_line(last.get("text", "")):
            out[did] = (out[did][0], t)
        prev[did] = e
    return out


def directive_lines(hp, live):
    """One `· live: …` line per directive, in ledger order and in full.

    Every active directive appears whole: a directive that is invisible at session start is
    effectively not there (principle 9, read backwards), and that is as true of the ninth one as
    of the first. Volume is handled by warning the author at `directive add` time and, past
    the total mark, in main's capsule (directive_volume_line) — never by dropping text here.
    Age is the whole staleness mechanism (nothing expires by itself — the verdict stays with
    main and the user), so it is shown only once it is worth a glance. It counts from the start
    of the directive's live run (`directive_ages`), and a later rewrite of its text is named
    beside it: `live(37d, rewritten 2d ago)`."""
    ages = directive_ages(hp)
    now = datetime.now(timezone.utc)
    out = []
    for d in live:
        # Absent only when withdrawn between the two ledger reads: no age, as for a new rule.
        since, rewritten = ages.get(d["id"], (None, None))
        age = (now - since).days if since else 0
        label = "live"
        if age >= DIRECTIVE_AGE_SHOW_D:
            new = (now - rewritten).days if rewritten else age
            label = f"live({age}d, rewritten {new}d ago)" if new < age else f"live({age}d)"
        out.append(f"· {label}: {one_line(d.get('text', ''))}")
    return out


def status_lines(hp, compacted=False, transcript=None):
    """DESIGN §6 resident surface (header + live directives + in flight + last).

    Audience (§9.4): inside a dispatched lane (HIPPO_DISPATCH set) the capsule carries the
    directives addressed to executors; everywhere else, the ones addressed to main. `all`
    (and absent, its default) reaches both. `compacted` is SessionStart's source=compact: main's
    capsule then closes on the line that points at the summary's `## hippo deltas` (§3.4), and
    its in-flight line adds the native runs main's `transcript` shows still out."""
    data = tasks_load(hp)
    n_open = sum(1 for t in data["tasks"] if t.get("status") in OPEN_STATUSES)
    reader = "executor" if os.environ.get("HIPPO_DISPATCH") else "main"
    live = live_directives(hp, reader)

    def stamp(name):
        p = hp / name
        return (
            datetime.fromtimestamp(p.stat().st_mtime).strftime("%m-%d")
            if p.exists()
            else "—"
        )

    lines = [
        (
            f"[hippo] tasks {n_open} open · directives {len(live)} live "
            f"· priors {stamp('PRIORS.md')} · worklog {stamp('worklog.md')}"
        )
    ]
    lines += directive_lines(hp, live)
    # Nothing flying → no line. The capsule only spends a line on a question that has an answer.
    flying = in_flight(hp)
    if compacted and reader == "main":
        flying += native_in_flight(hp, transcript)
    if flying:
        lines.append(f"· in flight: {', '.join(flying)}")
    ended = lanes_ended(hp) if reader == "main" else None  # a verdict is main's to give
    if ended:
        lines.append(ended)
    recent = compacted and reader == "main"
    entries = worklog_latest(hp, WORKLOG_AFTER_COMPACT if recent else 1)
    written = store_written(hp, data["tasks"]) if recent else ""
    if recent and (entries or written):
        lines.append(f"· last, from the worklog (now {datetime.now().strftime('%m-%d %H:%M')}):")
        lines += [f"  - {at} {one_line(text, WORKLOG_AFTER_COMPACT_CHARS)}" for at, text in entries]
        if written:
            lines.append(f"  - written in hippo, last {STORE_WRITTEN_H}h: {written}")
    elif entries:
        at, text = entries[-1]
        lines.append(f"· last: {at} {one_line(text, 120)}")
    if reader == "executor":
        # The lane's whole operating contract, generated where the lane actually reads
        # (principle 5): briefs no longer hand-copy any of it, and it survives the lane's own
        # compaction wherever the SessionStart gate re-injects this capsule. The re-delegation
        # clause is indexed by depth (§9.5) — never enforced, the wrapper records what happens.
        try:
            depth = int(os.environ.get("HIPPO_DEPTH", "0"))
        except ValueError:
            depth = 0
        lines.append(
            "· report: hippo log outcome --result accepted|revised|refuted|no-go|lost "
            "--note '…' — no --ref needed; recorded as your claim, main judges"
        )
        if depth <= 0:
            lines.append(
                "· depth 0: do not re-delegate — implement it yourself; "
                "no codex exec, no subagent, no workflow"
            )
        else:
            lines.append(
                f"· depth {depth}: you may dispatch children (`hippo dispatch …`) — "
                "each child starts at depth 0 and is told not to re-delegate"
            )
        lines.append(
            "· discipline: report no-go early when the premise does not hold; "
            "long runs go to background — never poll with a foreground sleep"
        )
        if letter_rule := khala_letter_rule():
            lines.append(letter_rule)
    else:
        check = task_check(hp, data["tasks"])
        if check:
            lines.append(check)
        worker = worker_line(hp, data["tasks"])
        if worker:
            lines.append(worker)
        failing = scribe_failing(hp)
        if failing:
            lines.append(failing)
        volume = directive_volume_line(hp)
        if volume:
            lines.append(volume)
        # The grammar, where main re-reads after a compaction. Measured: 405 `--help` calls in
        # 19 projects, 59 of Codex's 96 within 30 tool calls of a compaction — the moment this
        # capsule re-arrives. A lane has its `report:` line instead. `log dispatch` carries its
        # one caveat: offered bare, main logged 8 of 8 Workflow runs by hand in mlx-vlm, split
        # one run into two ids and wrote model aliases that split PRIORS rows (2026-09-27).
        lines.append(
            "· cli: task add|set|note|done|list · log outcome|review|review-status|dispatch "
            "(subagent/Workflow runs: recorded, no call) · directive add|withdraw · prior "
            "· dispatch [--batch] — flags: /hippo:hippo"
        )
        if compacted:
            # The summary lands in main's context before this capsule does (measured), so the
            # pointer reads "above". "Has", not "ends with": the host appends its own paragraphs
            # after the summary (measured). Worded as a condition because Codex fires
            # SessionStart(compact) too but gets no PreCompact, so its summary has no such
            # section. The summary can be older than the compaction and the deltas are as old
            # as it is, so the worklog lines and hippo's lists win where they disagree
            # (worklog_latest): measured (1.17.1), 216 of 303 delta commands targeted an id main
            # had written in the 24h before, and 166 were written again. A delta on an id the
            # store wrote since is older than that write (store_written).
            lines.append(
                "· compact: the summary above may be hours older than this capsule; where it "
                "disagrees with the `last` lines or hippo's lists, they win. Its `## hippo "
                "deltas`, if any, are proposals from then: one on an id hippo wrote since (the "
                "`written` line) is older than that write unless the summary shows it — check "
                "`hippo task show <id>` first and never replace newer notes with it; skip any "
                "already recorded or overtaken, and any that are wrong; run the rest"
            )
    return lines


WORKLOG_AFTER_COMPACT = 4  # worklog entries main's capsule carries after a compaction
WORKLOG_AFTER_COMPACT_CHARS = 110  # per entry: four of them stay near 500 chars
STORE_WRITTEN_H = 3  # hours of task and directive writes main's capsule names after a compaction
STORE_WRITTEN_TIMED = 6  # writes named with their time; the rest by id
STORE_WRITTEN_CHARS = 200  # the whole list: with the rest, the compact capsule adds under 1k


def store_written(hp, tasks):
    """The task and directive ids hippo's store was written to in the last STORE_WRITTEN_H
    hours, newest first → `task feat/a 11:02, directive gpu-pin 10:15, … also feat/b`, or ""
    — the first STORE_WRITTEN_TIMED with their local time, the rest by id, cut at
    STORE_WRITTEN_CHARS with the rest counted. A task's write is its `updated` stamp, a
    directive's its latest ledger row (an add, a rewrite or a withdrawal; a lane's never folds).

    The hook cannot read the summary or tell what time it covers (it lands after the hook
    returns), so the capsule names the writes it may not know of: the host keeps the latest
    messages verbatim and summarizes without them, and its `## hippo deltas` then restate what
    later turns changed — measured (1.17.1), summaries 1.5–2h behind whose deltas would have
    put an older note over a newer one and re-added a withdrawn directive. 3h covers the oldest
    summary measured (precomputed ones 46–130 minutes old, idle ones ~55) with room for its own
    span; a wider window names writes the summary saw anyway."""
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=STORE_WRITTEN_H)
    writes = {}
    for t in tasks:
        u = _iso_time(t["updated"]) if t.get("updated") else None
        if isinstance(t.get("id"), str) and u and u >= since:
            writes[f"task {t['id']}"] = u
    for e in read_ledger(hp):
        t = event_time(e)
        if (e.get("ev") == "directive" and e.get("id") and e.get("src") != "executor" and t
                and t >= since):
            writes[f"directive {e['id']}"] = t
    order = sorted(writes, key=writes.get, reverse=True)
    items = [f"{k} {writes[k].astimezone().strftime('%H:%M')}" if i < STORE_WRITTEN_TIMED
             else ("also " if i == STORE_WRITTEN_TIMED else "") + k.split(" ", 1)[1]
             for i, k in enumerate(order)]
    shown = len(items)
    while shown and len(", ".join(items[:shown])) > STORE_WRITTEN_CHARS:
        shown -= 1
    rest = f" (+{len(items) - shown} more)" if shown < len(items) else ""
    return ", ".join(items[:shown]) + rest


def worklog_latest(hp, n):
    """The last `n` entries the scribe wrote to worklog.md → [("MM-DD HH:MM", text)], oldest
    first. Only `- HH:MM …` lines count, each dated by the `## YYYY-MM-DD` section above it:
    a nested or free-form human bullet is not an entry (it must not read as `last`).

    Every entry carries its date and time, `last:` included (12 chars): a resumed session's
    `last:` can be days old, and nothing else on the line says so. After a compaction main's
    capsule carries the last WORKLOG_AFTER_COMPACT, with the time now, because the summary
    above it can be older than the compaction and state finished work as unfinished: measured
    (1.17.1, 169 compactions of one main session), 4 precomputed summaries were 46–130 minutes
    old at the boundary and 99 idle-time ones ~55 minutes; summaries stated things like "the
    report was not sent" when it had been, and main repeated finished actions on them (at
    least 8 hand corrections).
    The worklog was a median 4 minutes behind at compaction — the fresher record, ordered by
    its times against the summary."""
    p = hp / "worklog.md"
    if not p.exists():
        return []
    out, day = collections.deque(maxlen=n), ""
    for ln in p.read_text(encoding="utf-8").splitlines():
        if ln.startswith("## "):
            m = re.match(r"## \d{4}-(\d\d-\d\d)\b", ln)
            day = m.group(1) if m else ""
        elif m := WORKLOG_ENTRY.match(ln):
            out.append((f"{day} {m.group(1)}".strip(), m.group(2).strip()))
    return list(out)


WORKER_RULE = ("· hippo task, directive and outcome writes are main's — run one only when your "
               "brief asks for it, otherwise put what should change in your report")


def subagent_lines(hp):
    """What SubagentStart injects into a native subagent (§3.4): the live directives addressed
    to executors, then the one line that says which hippo writes are main's.

    The header names the directives as the project's record, not as the user speaking: a
    Workflow agent's harness tells it the relayed request is the only user voice (measured,
    2.1.282), and a header claiming "the user's standing rules" competed with that. The writes
    line is there whether or not a directive is: a native worker's shell is main's, so what it
    writes lands as main's (src=cli) — measured, a Workflow agent closed a task on a real
    project and nothing recorded it was not main. It leaves main's own ask standing: worded
    without "when your brief asks", both sonnet workers of a live run declined the write their
    brief asked for, and that real close was one main's script asked for. The scribe records
    every such write for main to confirm or undo (§3.5.3d).

    Not a lane's capsule. No `report:` line: a native worker's `log outcome` would land as
    main's verdict on its own work, while the scribe already records the run and main's verdict
    at the end of the turn (§3.5.3c). No depth line: HIPPO_DEPTH indexes wrapper lanes (§9.5),
    and a subagent's nesting is main's call in its brief. No tasks, in-flight or last: those are
    main's state, and a worker acts on them through main's brief, not beside it (principle 2)."""
    live = live_directives(hp, "executor")
    head = ([f"[hippo] directives {len(live)} live — this project's recorded rules",
             *directive_lines(hp, live)] if live else [])
    return [*head, WORKER_RULE]


PRECOMPACT_CAP = 3000  # chars of the whole text: it is appended to every compaction's instructions
PRECOMPACT_ITEM = 80  # chars of a task's notes or a directive's text per list line


def short_age(t, now):
    """`45m`, `7h`, `12d` — how long ago `t` was, in the one unit that reads at a glance."""
    mins = max(0, int((now - t).total_seconds()) // 60)
    return f"{mins}m" if mins < 60 else f"{mins // 60}h" if mins < 48 * 60 else f"{mins // 1440}d"


def precompact_lines(hp):
    """What PreCompact appends to the compaction instructions (§3.4): end the summary with
    `## hippo deltas` — the exact commands that would record what this conversation changed and
    hippo's lists do not show yet — then those lists.

    Measured (2026-09-24, Claude Code 2.1.281, manual and auto compaction): the summarizer wrote
    a requested section like this with the right statuses, but its formatting drifted (bullets
    added, a prefix dropped). So each line asks for a whole command main can read, check and run
    or skip after the compaction — never a shape a parser depends on; the capsule's `compact:`
    line is where main is told to (status_lines). With this text (haiku, manual /compact) the
    section held the three commands the conversation called for, and main, resumed, ran them.

    Main's audience only (§9.4): a manual /compact writes this text into the transcript main
    reads next. Open tasks run most-recently-updated first and directives newest first, the ones
    this conversation most likely touched. Tasks, which most deltas are about, keep two thirds of
    the room whatever the directives need: measured (mlx-vlm, 2026-09-27), 32 live directives
    filled all of it, the summarizer saw none of 18 open tasks, and it proposed re-adding a
    directive recorded two minutes earlier — the newest, cut by the old oldest-first order. What
    does not fit whole is listed by id, a whole line giving way only when that brings every id
    in; what does not fit even so is cut, oldest first, and counted.

    A task's line shows how long ago it was updated and the newest part of its notes — the last
    item of a list, else the tail — because the head of long notes is boilerplate: measured
    (1.17.1, one main session), 216 of 303 delta commands (71%) targeted an id main had written
    in the 24h before, the summarizer unable to see what was recorded. The request says to
    leave out what the lists show."""
    head = [
        "hippo: end the summary with a section headed exactly `## hippo deltas`: one line per "
        "change this conversation made that hippo's lists below do not show yet, each written as "
        "the exact command that records it —",
        "  hippo task done <id> --note '…'   (a listed task that is finished)",
        "  hippo task note <id> '…'   (a listed task that moved on; appends, never replaces)",
        "  hippo directive withdraw <id>   (only if the user said so)",
        "  hippo directive add --id <id> --text '…'   (the user changed it)",
        "  edit <file>: '<old>' → '<new>'   (a memory or doc line that is now false)",
        "or the single line `none` if nothing changed. They are run after the compaction, so "
        "write each one complete.",
        "Leave out anything the lists below already show: each task's latest notes and how long "
        "ago it was updated are there.",
    ]
    now = datetime.now(timezone.utc)

    def latest_notes(t):
        n = t.get("notes") or []
        s = one_line(n[-1] if isinstance(n, list) else n) if n else ""
        return s if len(s) <= PRECOMPACT_ITEM else "…" + s[1 - PRECOMPACT_ITEM:]

    def updated(t):
        u = _iso_time(t["updated"]) if t.get("updated") else None
        return f"{short_age(u, now)} ago" if u else ""

    def size(lines):
        return sum(len(ln) + 1 for ln in lines)

    def fit(whole, ids, room, also):
        """The first `whole` lines that fit in `room`, the rest on one `also` line by id (the
        last ids dropped when not even those fit), and how many are left out altogether.

        A whole line gives way to ids only when that brings every id in: when not even the ids
        alone fit, trading would strip the newest items of their text and cut the oldest ids
        anyway, so the whole lines keep what room one more id leaves them."""
        def listed(k, rest):
            return [*whole[:k], *([also + ", ".join(rest)] if rest else [])]

        every_id = size(listed(0, ids)) <= room
        k = len(whole)
        while k and size(listed(k, ids[k:] if every_id else ids[k:k + 1])) > room:
            k -= 1
        rest = ids[k:]
        while rest and size(listed(k, rest)) > room:
            rest = rest[:-1]
        return listed(k, rest), len(ids) - k - len(rest)

    tasks = sorted((t for t in tasks_load(hp)["tasks"] if t.get("status") in OPEN_STATUSES),
                   key=lambda t: str(t.get("updated") or ""), reverse=True)
    t_items = [" — ".join(filter(None, (f"- {t.get('id')}", one_line(t.get("title", ""), 100),
                                        updated(t), latest_notes(t))))
               for t in tasks]
    live = sorted(live_directives(hp, "main"), key=lambda d: str(d.get("t") or ""), reverse=True)
    d_items = [f"- {d['id']} — {one_line(d.get('text', ''), PRECOMPACT_ITEM)}" for d in live]
    t_head = ["open tasks (id — title — updated — latest notes):", *([] if t_items else ["(none open)"])]
    d_head = ["live directives (id — text):", *([] if d_items else ["(none live)"])]
    room = PRECOMPACT_CAP - size([*head, *t_head, *d_head]) - 66  # 66: the cut line, 4-digit count
    t_kept, t_cut = fit(t_items, [str(t.get("id")) for t in tasks],
                        max(room * 2 // 3, room - size(d_items)), "- also open (id only): ")
    d_kept, d_cut = fit(d_items, [d["id"] for d in live], room - size(t_kept),
                        "- also live (id only): ")
    lines = [*head, *t_head, *t_kept, *d_head, *d_kept]
    cut = t_cut + d_cut
    if cut:
        lines.append(f"({cut} more not shown: `hippo task list` / `hippo directive list`)")
    return lines


def cmd_status(args):
    """A tasks.yaml that does not read costs status its task lines, never the rest: what it can
    print, then the file's one line (in the capsule itself under --inject, where the hook keeps
    stdout only), exit 1 (tasks_load)."""
    global TASKS_UNREADABLE
    TASKS_UNREADABLE = []
    try:
        status_print(args)
    finally:
        broken, TASKS_UNREADABLE = TASKS_UNREADABLE, None
    if broken:
        print("\n".join(broken), file=sys.stdout if args.inject else sys.stderr)
        sys.exit(1)


def status_print(args):
    hp = args.hp
    if args.inject:
        # The hook names its moment in HIPPO_INJECT — internal, never a flag (§3.4): SessionStart
        # passes its source, SubagentStart `subagent`, PreCompact `precompact`. SessionStart
        # passes `worktree-compact` for a compaction whose cwd reached this project only through
        # a worktree's .git file: an isolation:"worktree" agent's, or a main session's run there.
        moment = os.environ.get("HIPPO_INJECT", "")
        transcript = os.environ.get("HIPPO_TRANSCRIPT")
        # An agent's own compaction reaches both compaction hooks as main's (§3.4): it is asked
        # for no deltas, and once compacted gets what SubagentStart gave it — a fork too, since
        # the capsule it carried from main is what its compaction summarized away.
        agent = (compaction_agent(transcript, os.environ.get("HIPPO_PROMPT"),
                                  os.environ.get("HIPPO_TRIGGER"))
                 if moment in ("precompact", "compact", "worktree-compact") else None)
        if agent is not None:
            lines = ([] if moment == "precompact" or agent.get("agentType") == "hippo:lane"
                     else subagent_lines(hp))
        elif moment == "worktree-compact":
            lines = []  # main in a worktree: no capsule after a compaction, as at its startup
        else:
            lines = (subagent_lines(hp) if moment == "subagent"
                     else precompact_lines(hp) if moment == "precompact"
                     else status_lines(hp, compacted=moment == "compact", transcript=transcript))
        if lines:
            print("\n".join(lines))
        return
    print("\n".join(status_lines(hp)))
    open_tasks = [
        t for t in tasks_load(hp)["tasks"] if t.get("status") in OPEN_STATUSES
    ]
    if open_tasks:
        print("\ntasks:")
        for t in open_tasks:
            print(f"  {t['id']}  [{t.get('status', '?')}]  {t.get('title', '')}")


def task_value(field, value):
    """A task field as tasks.yaml stores the CLI's value for it: deps a list of the
    comma-separated names, notes a one-item list (empty for no text), the rest as given."""
    if field == "deps":
        return [d.strip() for d in (value or "").split(",") if d.strip()]
    if field == "notes":
        return [value] if value else []
    return value


def cmd_task_add(args):
    data = tasks_load(args.hp)
    if find_task(data, args.id):
        die(f"task id already exists: {args.id}")
    t = {
        "id": args.id,
        "title": args.title,
        "status": args.status,
        "notes": task_value("notes", args.notes),
        "deps": task_value("deps", args.deps),
        "updated": now_iso(),
    }
    if t["status"] not in TASK_STATUSES:
        die(f"status must be one of {'|'.join(TASK_STATUSES)}: {t['status']}")
    data["tasks"].append(t)
    tasks_save(args.hp, data)
    print(f"added {args.id}")


def cmd_task_set(args):
    data = tasks_load(args.hp)
    t = find_task(data, args.id)
    if not t:
        die(f"no such task id: {args.id}")
    field, value = args.field, args.value
    if field not in ("title", "status", "notes", "deps"):
        die("field must be one of title|status|notes|deps")
    if field == "status" and value not in TASK_STATUSES:
        die(f"status must be one of {'|'.join(TASK_STATUSES)}: {value}")
    t[field] = task_value(field, value)
    t["updated"] = now_iso()
    tasks_save(args.hp, data)
    print(f"{args.id}.{field} = {value}")


def cmd_task_done(args):
    data = tasks_load(args.hp)
    t = find_task(data, args.id)
    if not t:
        die(f"no such task id: {args.id}")
    t["status"] = "done"
    if args.note:
        note_append(t, args.note)
    t["updated"] = now_iso()
    tasks_save(args.hp, data)
    print(f"done {args.id}")


def note_append(t, text):
    """Append one note to task `t` as `<YYYY-MM-DDTHH:MMZ> <text>`: notes is a list of strings,
    oldest first, the latest last. A hand-edited scalar becomes the list's first item."""
    notes = t.get("notes")
    notes = [] if notes is None else notes if isinstance(notes, list) else [notes]
    notes.append(f"{now_iso()[:16]}Z {text}")
    t["notes"] = notes


def cmd_task_note(args):
    """`task note <id> <text>`: one timestamped note appended, nothing replaced (`task set …
    notes` stays the replace).

    Measured (steno, 13 days on 1.17.1): 524 `task set <id> notes` calls, 225 of them over
    1,500 chars — the whole notes re-sent to add a line — notes up to 13 KB, one overwrite that
    lost notes, and 61 scripts editing tasks.yaml by sed or python, one of which left it
    unparseable. Append was the operation wanted and the CLI had none. Not a worker write
    (§3.5.3d): a note claims no state — the task's status, title and deps are untouched."""
    if not args.text.strip():
        die("task note: the text is empty — nothing to append")
    data = tasks_load(args.hp)
    t = find_task(data, args.id)
    if not t:
        die(f"no such task id: {args.id}")
    note_append(t, args.text)
    t["updated"] = now_iso()
    tasks_save(args.hp, data)
    print(f"{args.id}: note {len(t['notes'])} appended")


def cmd_task_drop(args):
    data = tasks_load(args.hp)
    t = find_task(data, args.id)
    if not t:
        die(f"no such task id: {args.id}")
    t["status"] = "dropped"
    t["updated"] = now_iso()
    tasks_save(args.hp, data)
    print(f"dropped {args.id}")


def unmet_deps(tasks, t):
    """The deps of `t` that are not finished — i.e. why it cannot be started yet.

    `deps` was write-only until this existed: two writers, no reader, no output that mentioned it.
    Measured on a consuming project, 4 of 98 tasks used it — which is the rational response to a
    field that does nothing, not a sign nobody wanted ordering. That project was keeping its
    ordering in a hand-written re-entry document instead, with the reasons attached.

    A dep naming no task is marked `?` rather than passed over: it is the same silent shape as a
    dangling `ref` — it validates, it sits there, and it quietly stops meaning anything."""
    by_id = {x.get("id"): x for x in tasks}
    out = []
    for d in t.get("deps") or []:
        dep = by_id.get(d)
        if dep is None:
            out.append(f"{d}?")
        elif dep.get("status") not in ("done", "dropped"):
            out.append(d)
    return out


def cmd_task_list(args):
    tasks = tasks_load(args.hp)["tasks"]
    if not args.all:
        want = (
            [s.strip() for s in args.status.split(",") if s.strip()]
            if args.status
            else list(OPEN_STATUSES)
        )
        bad = [s for s in want if s not in TASK_STATUSES]
        if bad:
            die(f"unknown status: {', '.join(bad)} (allowed: {'|'.join(TASK_STATUSES)})")
        tasks = [t for t in tasks if t.get("status") in want]
    if args.json:
        print(json.dumps(tasks, ensure_ascii=False, indent=2))
        return
    everything = tasks_load(args.hp)["tasks"]
    for t in tasks:
        print(f"{t.get('id')}  [{t.get('status', '?')}]  {t.get('title', '')}")
        # A second line only when there is something to say — the same rule the directive notes
        # follow. A task with nothing in its way should read as one line.
        waiting = unmet_deps(everything, t)
        if waiting:
            print(f"    waiting on: {', '.join(waiting)}")


def cmd_task_show(args):
    t = find_task(tasks_load(args.hp), args.id)
    if not t:
        die(f"no such task id: {args.id}")
    if args.json:
        print(json.dumps(t, ensure_ascii=False, indent=2))
        return
    print(yaml.safe_dump(t, allow_unicode=True, sort_keys=False).rstrip())


# ev -> the ev its `ref` must point at.
REF_TARGET = {"outcome": "dispatch", "review-status": "review", "usage": "dispatch",
              "triage": "dispatch"}
REF_HINT = {
    "outcome": " — a task id is not a dispatch id; the launcher prints the id as `dispatch:<id>`, "
               "or pass `--ref task:<task-id>` to have it resolved",
    "review-status": "",
}


def check_ref(hp, e):
    """`ref` must name an event that actually exists in this ledger.

    Measured on a real ledger: 54% of outcomes never joined to a dispatch — half of them because
    a caller passed a task id, the other half because the scribe invented an id of the right
    shape. Both look like data and both vanish from the priors, so this is fail-closed."""
    target = REF_TARGET.get(e.get("ev"))
    if target is None:
        return None
    ref = e.get("ref")
    known = {x.get("id") for x in read_ledger(hp) if x.get("ev") == target}
    if ref in known:
        return None
    if isinstance(ref, str) and ref.startswith(NATIVE_PREFIX):
        bare = ref[len(NATIVE_PREFIX):]
        if bare in known:  # main logged the run itself at launch: that row is its record
            return (f"ev={e['ev']}: ref={ref!r} is not in the ledger — this run's record is the "
                    f"row you wrote at launch: --ref {bare}")
        if not ref.startswith(NATIVE_ID_PREFIXES):
            # A Workflow launch prints its Task ID first: a ref built from it names no run, and
            # "no call needed" would drop the verdict main is typing.
            return (f"ev={e['ev']}: ref={ref!r} is not a run id — a subagent's is "
                    "ag-<agentId> (ag-a…), a Workflow's ag-<runId> (ag-wf_…: the launch's Run "
                    "ID, not its Task ID)")
        # main saw the id at launch and reached for the CLI: the row lands when the turn ends
        # (§3.5.3c), and so does the verdict main just typed — the clerk reads it off the turn.
        return (f"ev={e['ev']}: ref={ref!r} is not recorded yet — a native run (Agent, fork, "
                "Workflow) lands in the ledger at the end of a turn — a Workflow's at the end "
                "of the turn it finishes in — and hippo records your verdict from the "
                "conversation then: no call needed")
    return (
        f"ev={e['ev']}: ref={ref!r} is not a known {target} id"
        f"{REF_HINT.get(e['ev'], '')}. Find it with `hippo log tail --ev {target}`"
    )


def resolve_ref(hp, ref):
    """`task:<task-id>` → the dispatch id it stands for. Anything else is passed through.

    What lands in the ledger is still a dispatch id — the contract of §3.2 is untouched. This only
    removes the grep: a task id is what an operator actually remembers, while a dispatch id is a
    hash they have to go find, and the old answer to that friction was to pass the task id *as* the
    ref, which stored a join that silently never resolved (half of the measured 54% of unjoined
    outcomes). Resolving at write time keeps the join real and lets the caller say what they know.

    Resolution is over the task's dispatches that have no outcome yet, because that is the one an
    outcome is about. Two candidates is a genuine ambiguity between parallel lanes, so it lists
    them and fails rather than guessing. An unjudged native row (`ag-`, §3.5.3c) is no candidate
    while any other dispatch is: the scribe tags every subagent whose brief names the task, and
    most of those — look-ups, surveys, checks — never get a verdict (the reason `prior_facts`
    leaves them out of the open items), so counting them would make `task:` fail for good the
    first time a subagent named the task (13 such rows for one task in a replayed mlx-vlm
    session). Alone, a native row is still the one."""
    if not isinstance(ref, str) or not ref.startswith("task:"):
        return ref
    task = ref[len("task:"):]
    rows = read_ledger(hp)
    judged = judged_refs(rows)  # a lane's claim leaves its dispatch still awaiting the verdict
    hits = [e for e in rows if e.get("ev") == "dispatch" and e.get("task") == task]
    if not hits:
        die(f"--ref {ref}: no dispatch recorded for task {task!r}")
    open_ = [e for e in hits if e.get("id") not in judged]
    open_ = [e for e in open_ if not str(e.get("id", "")).startswith(NATIVE_PREFIX)] or open_
    if len(open_) == 1:
        return open_[0]["id"]
    if not open_:
        listed = ", ".join(str(e.get("id")) for e in hits)
        die(f"--ref {ref}: every dispatch for task {task!r} already has an outcome ({listed}). "
            "Pass the dispatch id explicitly to record a second one.")
    listed = "\n".join(f"  {e.get('id')}  {one_line(e.get('scope', ''), 60)}" for e in open_)
    die(f"--ref {ref}: task {task!r} has {len(open_)} dispatches awaiting an outcome — "
        f"name one explicitly:\n{listed}")


def validate_scribe_event(e):
    """Extra rules for the clerk's own output. Main's writes never see these.

    The line is not "who is trusted" — it is who *observed* the value. The launcher builds `exec`
    from its own argv, so a vocabulary it is handed holds (0 malformed in 110, and `kind` has held
    the same way with no validation at all). The scribe infers `exec` from a transcript, and
    inference is where a vocabulary stops working: 12 malformed in 45, every one of them
    scribe-written — `background/CPU/sol-high`, `unknown/GPT-5.6/unknown`, `bash/unknown/unknown`.

    Constraining the clerk is not enforcement in the sense principle 3 guards against. The clerk is
    a component hippo spawns with its tools disabled and whose every event it already parses and
    can reject; it is not a party whose work is being restricted. Rejected events land in
    `failures/` like any other, so nothing disappears quietly.

    A codex launch belongs to the wrapper, which was there when it happened. The scribe recording
    one produces either a duplicate (measured: every confirmed pair was scribe-vs-launcher) or a
    record of a launch that bypassed the wrapper — and that is a gap worth seeing as a gap, not
    worth filling with an inferred row that then dilutes the priors. What the scribe alone can
    see, and must keep recording, is everything the wrapper cannot cover: fork, subagent,
    workflow, claude."""
    if e.get("ev") == "usage":
        # Same line as the codex-dispatch rule: the wrapper observed the cost from the banner
        # and rollout; a scribe would be inferring it from a paraphrase.
        return "ev=usage: the wrapper records usage — it was there when the lane ran"
    if e.get("ev") == "triage":
        # The judge read the lane's own report at its exit; the scribe would be restating a
        # route from a paraphrase of it.
        return "ev=triage: the wrapper records triage — it was there when the lane exited"
    if e.get("ev") != "dispatch":
        return None
    # validate_event has already guaranteed the three-slot shape by the time this runs.
    parts = str(e.get("exec", "")).split("/")
    executor, effort = parts[0], parts[-1]
    if executor in LANE_EXECUTORS:  # codex, agy: the wrapper's own launches
        return (f"ev=dispatch: the scribe does not record {executor} launches — `hippo dispatch` "
                "records those when it runs them. If it did not run, the gap is the record.")
    if executor not in EXECUTORS:
        return (f"ev=dispatch: executor must be one of {'|'.join(sorted(EXECUTORS))}: "
                f"{executor!r} (it is the agent that did the work, not how it was launched)")
    if effort not in EFFORTS:
        return (f"ev=dispatch: effort must be one of {'|'.join(sorted(EFFORTS))}: {effort!r} "
                "(use `inherit` when the executor takes its setting from its parent)")
    # A pair that cannot exist. Measured (steno, 1.17.1): 17 `claude/gpt-6.1-sol/high` rows under
    # coined ids — the clerk's reading of `hippo:lane` relays, whose prompt names the codex
    # lane's model. A Claude Code session runs a Claude model; a gpt model is a codex lane.
    if executor == "claude" and parts[1].lower().startswith("gpt-"):
        return (f"ev=dispatch: a claude executor does not run {parts[1]!r} — a gpt model is a "
                "codex lane, which `hippo dispatch` records (a hippo:lane agent is its relay)")
    return None


def check_scribe_outcome(hp, e, native=None, held=None):
    """Scribe-only, like validate_scribe_event: a second verdict for a dispatch is rejected, and
    so is a verdict on a delegation in flight — when the roster was built (`held`, ref → why,
    from `dispatch_roster`) or now (`still_running`). The roster's reading is the one the
    clerk's window matches: a lane that ends while the clerk reads (steno: a median 7s, up to
    88s) is still a launch in that window, and its exit row lands before the verdict, so no
    view would set the verdict aside either.

    The prompt has always said "at most one outcome per dispatch", and the roster marks the
    judged ones — and the clerk re-judged anyway, measured on this repo's own ledger: one
    dispatch judged `revised` was re-judged `accepted` by two later scribe runs, and a verdict
    main had recorded through the CLI was restated by the scribe 26 seconds later. Same lesson
    as the dispatch roster (§3.5.5): a prompt cannot hold a rule its writer does not check.
    The prompt also said "never attach an outcome to a delegation still in flight", and a
    medium-effort clerk read "No verdict yet. I just launched two lanes" as two acceptances
    (steno, 2026-10-01) — the same lesson again.

    Main is different on purpose. A deliberate re-verdict (say, `revised` upgraded after
    rework) is main's call to make; it gets a stderr note, never a refusal — and the priors
    read the first verdict either way (the routing table is a first-pass rate)."""
    if e.get("ev") != "outcome":
        return None
    rows = read_ledger(hp)
    # A lane's self-report is a claim, not a verdict (§9.2): the scribe recording main's
    # explicit acceptance signal *after* a claim is the normal flow, not a re-judgment.
    last = [x for x in verdict_rows(rows) if x.get("ref") == e.get("ref")]
    if last:  # one that agrees never gets here (`scribe_restates`): this one disagrees
        return (f"ev=outcome: ref={e.get('ref')!r} already has a verdict ("
                f"{last[-1].get('result')}, {last[-1].get('src')}) and this one says "
                f"{e.get('result')!r} — the scribe does not re-judge (at most one outcome per "
                "dispatch; a second verdict belongs to main)")
    why = (held or {}).get(e.get("ref")) or still_running(hp, e.get("ref"), rows, native)
    if why:
        return (f"ev=outcome: ref={e.get('ref')!r} was still running when this window was read: "
                f"{why}. A verdict needs an ended delegation; a launch or a progress line is "
                "not one")
    return None


def scribe_restates(hp, e, native=None):
    """True for a clerk event that only restates what the ledger already holds: set aside with
    no dump, counted on the run's meter (`restated`) — a restatement is no failure.

    Measured (steno, 13 days on 1.17.1): 371 of 385 failure dumps were "N events rejected", and
    324 of the 471 rejected events were the scribe re-emitting a verdict main had already
    written — agreeing with it in 318. The dumps buried the few that mattered. So: an outcome
    whose ref's latest verdict has the same result; a dispatch under an id the ledger already
    has; and a dispatch naming a run hippo skips as a relay (NATIVE_SKIP — a hippo:lane agent
    babysits a codex lane its wrapper records), bare or `ag-`-prefixed. A verdict that
    disagrees with the recorded one is not a restatement and is still dumped
    (`check_scribe_outcome`)."""
    if not isinstance(e, dict):
        return False
    if e.get("ev") == "outcome":
        last = [x for x in verdict_rows(read_ledger(hp)) if x.get("ref") == e.get("ref")]
        return bool(last) and last[-1].get("result") == e.get("result")
    if e.get("ev") != "dispatch" or not isinstance(e.get("id"), str):
        return False
    did = e["id"]
    if any(x.get("ev") == "dispatch" and x.get("id") == did for x in read_ledger(hp)):
        return True
    runs = (native or {}).get("runs", {})
    run = runs.get(did) or runs.get(NATIVE_PREFIX + did)
    return run is not None and run["skip"]


def still_running(hp, ref, rows, native=None):
    """Why the delegation `ref` names is in flight right now → a reason, or None once it has
    ended — or when nothing can tell, since a guess here would block a real verdict.

    A native run (§3.5.3c) is read from this window's index (`native`): a notification, a
    TaskStop or a run file's end. A wrapper lane from its record, as `--watch` reads it: no
    `ended` and the wrapper alive is running; a wrapper that is gone ended or was lost, and a
    lost lane is not in flight — it must never hold a verdict off forever. With no record (it
    could not be written, or was removed), a wrapper launch with no exit row in the ledger may
    still run within the day the capsule calls in flight (IN_FLIGHT_WINDOW_H): measured over
    454 wrapper launches in 13 ledgers (2026-10-02), the longest ran 3.6h to its exit row, and
    11 never wrote one. Any other dispatch — main's own row, a clerk's — has no end to wait
    for."""
    runs = (native or {}).get("runs", {}).values()
    run = next((r for r in runs if ref in (r["id"], r["ref"])), None)
    if run is not None:
        return None if run["ended"] else (f"native run {run['id']} has not ended (no "
                                          "notification, TaskStop or end in its run file yet)")
    rec = lane_record(hp, ref)
    if rec:
        return lane_running(rec)
    launch = next((e for e in rows if e.get("ev") == "dispatch" and e.get("id") == ref
                   and e.get("src") == "wrapper"), None)
    t, now = event_time(launch or {}), datetime.now(timezone.utc)
    if (t is None or now - t > timedelta(hours=IN_FLIGHT_WINDOW_H)
            or any(e.get("ev") in EXIT_EVS and e.get("ref") == ref for e in rows)):
        return None
    return f"no lane record and no exit row yet, launched {age_label(t, now)} ago"


def lane_record(hp, ref):
    """The wrapper lane record `ref` names, or {} — none, or `ref` is no lane id."""
    if not isinstance(ref, str) or not SAFE_ID_RE.fullmatch(ref):
        return {}
    return _read_json(hp / "lanes" / f"{ref}.json")


def lane_running(rec):
    """Why the lane on record `rec` is running right now → a reason, or None — read as `--watch`
    reads it (watch_state): no end on record and its wrapper alive. A record left behind by a
    wrapper that died says nothing new from then on, and its dead pid is what tells it apart:
    such a lane reads ended or lost, never running, so nothing it holds waits forever."""
    if watch_state(rec) != "running":
        return None
    return f"its lane record has no end and its wrapper (pid {rec.get('pid')}) is alive"


def verdict_on_running(hp, ref):
    """Main's verdict on a lane still running → the one-line refusal, or None.

    Measured (steno, 13 days on 1.17.1): main's cleanup loop wrote `lost/harness` on 7 lanes
    that were mid-run, and six of them ran on to finish with `lost` as the first verdict —
    the one PRIORS reads. The scribe was already held to an ended delegation
    (`check_scribe_outcome`); main's own door had no such check. Only the positive reading
    refuses: a running wrapper on record. The scribe's fallback for a launch with no record
    (`still_running`) stays the scribe's — main typing a verdict on a lane whose record could
    not be written must not wait out a day. A lane's own claim (src=executor) is written while
    it runs by design and never reaches here."""
    why = lane_running(lane_record(hp, ref))
    if why is None:
        return None
    return (f"outcome: {ref} is still running ({why}) — nothing recorded. A verdict needs an "
            f"ended lane: wait (`hippo dispatch --watch {ref}`) or stop it, then judge it")


def check_scribe_directive(hp, e, start):
    """Scribe-only: an explicit write beats an inference (§3.5.6b).

    A scribe directive event on an id is not written when the ledger — read now, so a write
    main made while this detached clerk was still running counts — holds a later explicit
    write on that id: any src but the scribe's own and a lane's (which never folds, §3.2),
    stamped at or after `start`, the window's first transcript time cut to the whole second
    the ledger stamps. With no readable start there is nothing to compare against, and no
    guess: any explicit write on the id wins. Measured (iislab-slurm, 2026-09-30): 20 of 28
    active scribe directive writes reused an id main had just written, most within the
    minute, and most shrank it — `storage-iisdata` 368→90 chars, `a-quota-unit` 178→43."""
    if e.get("ev") != "directive":
        return None
    did = e.get("id")
    last = None
    for r in read_ledger(hp):
        if (r.get("ev") == "directive" and r.get("id") == did
                and r.get("src") not in ("scribe", "executor")):
            last = r
    if last is None:
        return None
    if start is None:
        return (f"ev=directive: {did} was written explicitly at {last.get('t')} and the window "
                "has no timestamp to tell whether that was before it — the explicit write wins")
    t = event_time(last)
    if t is not None and t >= start:
        return (f"ev=directive: {did} was written explicitly at {last.get('t')}, inside this "
                f"window (from {start:%Y-%m-%dT%H:%M:%SZ}) — the explicit write wins")
    return None


def window_start(transcript, since, end):
    """The time of the first stamped line after the cursor, to the whole second — or None.

    Both hosts stamp every conversational line with a top-level `timestamp` (a Claude Code
    session line, a codex rollout line); a line without one (a host's bookkeeping) is passed
    over to the next that has one."""
    with transcript.open("r", encoding="utf-8", errors="replace") as f:
        for i, raw in enumerate(f, 1):
            if i <= since:
                continue
            if i > end:
                break
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            ts = rec.get("timestamp") if isinstance(rec, dict) else None
            t = _iso_time(ts) if isinstance(ts, str) else None
            if t is not None:
                return t.astimezone(timezone.utc).replace(microsecond=0)
    return None


def log_and_print(hp, e):
    err = validate_event(e) or check_ref(hp, e)
    if err:
        die(f"validation failed: {err}")
    rec = append_event(hp, e)
    print(json.dumps(rec, ensure_ascii=False))


# What a bulk verdict row may say, and nothing else. ref is derived from the journal and
# t/src stay writer-stamped, so a row can never smuggle an identity the journal did not mint.
BULK_ROW_KEYS = ("entry", "attempt", "result", "note", "attr", "rework", "by")


def log_outcome_bulk(args):
    """`log outcome --from-batch <journal>`: verdict rows as stdin JSON-lines, resolved
    through the batch journal (§3.6) — serialization after verification, never verification.

    One call replaces the N scalar calls a judged batch used to take (measured: 222), but the
    narrowing is the point, not the batching: a row resolves only through this journal's
    latest exited attempt, only onto a dispatch whose executor claim still awaits main's
    verdict. Everything exceptional — an earlier attempt, a deliberate re-verdict, a lane
    that never claimed — keeps the scalar command, where the exception stays visible in the
    typing. Fail-closed and total like load_manifest: every problem lands with its line
    number, and nothing is appended until the whole input validates."""
    scalars = [f for f in ("ref", "result", "attr", "rework", "by", "note")
               if getattr(args, f) is not None]
    if scalars:
        die("outcome --from-batch: the scalar flags are the other mode: "
            + ", ".join("--" + s for s in scalars), 2)
    jp = Path(args.from_batch)
    if not jp.is_file():
        die(f"outcome --from-batch: no such journal: {jp}", 2)
    exits, latest = {}, {}
    for line in jp.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("event") == "exit" and isinstance(rec.get("attempt"), int):
            exits.setdefault((rec.get("id"), rec["attempt"]), []).append(rec)
            latest[rec.get("id")] = max(latest.get(rec.get("id"), 0), rec["attempt"])
    if not exits:
        die(f"outcome --from-batch: no exit records in {jp} — nothing is judgeable yet", 2)

    ledger = read_ledger(args.hp)
    known = {e.get("id") for e in ledger if e.get("ev") == "dispatch"}
    judged = judged_refs(ledger)
    claims = executor_claims(ledger)
    claiming = resolve_src() == "executor"  # from inside a lane: claims, written while it runs
    rows, problems, seen = [], [], {}
    for n, raw in enumerate(sys.stdin.read().splitlines(), 1):
        if not raw.strip():
            continue
        where = f"line {n}"
        try:
            row = json.loads(raw)
        except json.JSONDecodeError as ex:
            problems.append(f"{where}: JSON parse failed: {ex}")
            continue
        if not isinstance(row, dict):
            problems.append(f"{where}: a row must be a JSON object")
            continue
        for k in sorted(set(row) - set(BULK_ROW_KEYS), key=repr):
            problems.append(f"{where}: key not allowed: {k} (allowed: "
                            f"{', '.join(BULK_ROW_KEYS)} — ref is derived from the journal, "
                            "t/src are writer-stamped)")
        entry, attempt, note = row.get("entry"), row.get("attempt"), row.get("note")
        bad_shape = False
        if not isinstance(entry, str) or not entry.strip():
            problems.append(f"{where}: entry is required (the journal's per-entry id)")
            bad_shape = True
        if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
            problems.append(f"{where}: attempt must be a positive integer")
            bad_shape = True
        if not isinstance(note, str) or not note.strip():
            # Scalar mode leaves the note optional; a bulk row is judged sight-unseen by
            # every later reader, so it carries its rationale or it does not land.
            problems.append(f"{where}: note is required in bulk mode — the row is a verdict "
                            "and carries its own rationale")
            bad_shape = True
        if bad_shape:
            continue
        if entry in seen:
            problems.append(f"{where}: duplicate row for entry {entry!r} "
                            f"(first at line {seen[entry]})")
            continue
        seen[entry] = n
        if entry not in latest:
            problems.append(f"{where}: entry {entry!r} has no exit in the journal")
            continue
        if attempt != latest[entry]:
            problems.append(f"{where}: attempt {attempt} is not entry {entry!r}'s latest "
                            f"exited attempt ({latest[entry]}) — earlier attempts keep the "
                            "scalar command")
            continue
        recs = exits[(entry, attempt)]
        if len(recs) > 1:
            problems.append(f"{where}: the journal holds {len(recs)} exits for {entry!r} "
                            f"attempt {attempt} — ambiguous; judge by dispatch id with the "
                            "scalar command")
            continue
        ref = recs[0].get("dispatch")
        e = {"ev": "outcome", "ref": ref, "result": row.get("result"), "note": note}
        for k in ("attr", "rework", "by"):
            if k in row:
                e[k] = row[k]
        bad = validate_event(e)
        if bad:
            problems.append(f"{where}: {bad}")
            continue
        # check_ref's semantic against one ledger read: N rows must not cost N file reads —
        # that ceremony is the thing this mode exists to remove.
        if ref not in known:
            problems.append(f"{where}: {entry!r} resolved to {ref!r}, which this ledger never "
                            "recorded (the launch's record failed) — the gap is the record")
            continue
        if ref in judged:
            problems.append(f"{where}: {ref} already has a verdict — a deliberate re-verdict "
                            "keeps the scalar command")
            continue
        if ref not in claims:
            problems.append(f"{where}: {ref} has no executor claim yet — judging an unclaimed "
                            "lane keeps the scalar command")
            continue
        refusal = None if claiming else verdict_on_running(args.hp, ref)
        if refusal:
            problems.append(f"{where}: {refusal}")
            continue
        rows.append(e)
    if problems:
        die(f"outcome --from-batch: {len(problems)} problem(s), nothing written\n"
            + "\n".join(f"  - {p}" for p in problems), 2)
    if not rows:
        die("outcome --from-batch: no verdict rows on stdin", 2)
    written = 0
    if not args.dry_run:
        for e in rows:
            append_event(args.hp, e)
            written += 1
    # Recomputed from the file, not inferred: a bulk call from inside a lane writes claims
    # (src=executor), and claims judge nothing — the re-read tells that truth by itself.
    after = read_ledger(args.hp) if written else ledger
    judged_after, claims_after = judged_refs(after), executor_claims(after)
    journal_refs = {r.get("dispatch") for recs in exits.values() for r in recs}
    summary = {"src": resolve_src(), "validated": len(rows), "written": written,
               "remaining_pending": sum(1 for r in journal_refs
                                        if r in claims_after and r not in judged_after),
               "results": dict(collections.Counter(e["result"] for e in rows))}
    if args.dry_run:
        summary["dry_run"] = True
    print(json.dumps(summary, ensure_ascii=False))


def directive_id(text):
    """The id `directive add` derives from --text when --id is omitted (§3.2): a kebab slug of
    its first 20 characters plus 4 of the full text's hash — a content fingerprint — or None
    when the text has no [a-z0-9] to build one from."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:20].strip("-")
    return f"{slug}-{hashlib.sha1(text.encode()).hexdigest()[:4]}" if slug else None


def cmd_log(args):
    e = {"ev": args.ev}
    prior_verdicts = []
    if args.ev == "dispatch":
        e.update(id=args.id, kind=args.kind, exec=args.exec, scope=args.scope)
        if args.task:
            e["task"] = args.task
        if args.depth is not None:
            e["depth"] = args.depth
        if args.parent:
            e["parent"] = args.parent
    elif args.ev == "outcome":
        if args.from_batch:
            return log_outcome_bulk(args)
        if args.dry_run:
            die("outcome: --dry-run belongs to --from-batch", 2)
        if args.result is None:  # required in scalar mode; bulk rows carry their own
            die("outcome: --result is required", 2)
        # Inside a dispatched lane, HIPPO_DISPATCH names the one dispatch the writer is (§9.2):
        # the lane does not have to know its own hash to report what it observed.
        ref = args.ref or os.environ.get("HIPPO_DISPATCH")
        if not ref:
            die("outcome: --ref is required (inside a dispatched lane HIPPO_DISPATCH supplies it)")
        e.update(ref=resolve_ref(args.hp, ref), result=args.result)
        refusal = None if resolve_src() == "executor" else verdict_on_running(args.hp, e["ref"])
        if refusal:
            # One line and no usage block: the command was right, the moment was not.
            print(refusal, file=sys.stderr)
            sys.exit(1)
        for k in ("attr", "rework", "by", "note"):
            if getattr(args, k) is not None:
                e[k] = getattr(args, k)
        # Claims (src=executor) do not make this "a second verdict" — main judging a claimed
        # dispatch is the intended sequence, and the note would train the reader to skim. Nor
        # does a scribe reading of the launch: PRIORS reads main's verdict as the first.
        prior_verdicts = [x for x in verdict_rows(read_ledger(args.hp))
                          if x.get("ref") == e["ref"]]
    elif args.ev == "review":
        e.update(id=args.id, base=args.base, source=args.source, findings=args.findings)
    elif args.ev == "review-status":
        e.update(ref=args.ref, addressed=args.addressed)
        if args.at:
            e["at"] = args.at
    elif args.ev == "directive":
        did = args.id
        if not did:
            if args.state != "active" or not args.text:
                die("directive: --id may be omitted only for a new (active) directive that carries --text")
            did = directive_id(args.text)
            if not did:
                # Text with no ascii letters (Korean, for one) slugs to the empty string, and the
                # old fallback turned every such directive into "directive-<hash>" — an id nobody
                # can recall or reuse. Refusing is the honest move: name it yourself.
                die(
                    "directive: --text has no [a-z0-9] to build an id from — pass --id explicitly "
                    "(lowercase kebab ascii, e.g. --id gpu-pinning)"
                )
        e.update(id=did, state=args.state)
        if args.text:
            e["text"] = args.text
        if args.lifetime:
            print("note: lifetime is no longer recorded — a directive lives until "
                  "'hippo directive withdraw <id>'", file=sys.stderr)
        if getattr(args, "audience", None):
            e["audience"] = args.audience
        # Length is not warned about here: the set-wide notes emitted after the write name every
        # oversized directive by id and size, including this one. Saying it twice trains the
        # reader to skim the notes.
    log_and_print(args.hp, e)
    if args.ev == "directive":
        # After the write, so the notes describe the set the next session will actually carry.
        # The judge's notes come first because they are about this directive; the volume notes
        # are about the set it just joined. A withdrawal carries no text to read, so only an
        # active write is judged.
        if e.get("state") == "active" and e.get("text"):
            for note in directive_content_notes(args.hp, e):
                print(note, file=sys.stderr)
        for note in directive_volume_notes(args.hp):
            print(note, file=sys.stderr)
    # Write-time notes (never refusals — the record always went through, principle 3):
    elif args.ev == "outcome" and prior_verdicts:
        # A deliberate re-verdict is legal for main; what it must not be is invisible. The
        # routing table is a *first-pass* rate, so a second verdict changes nothing there.
        first = prior_verdicts[0]
        print(
            f"note: {e['ref']} already had a verdict ({first.get('result')} at "
            f"{first.get('t')}) — recorded as a second one; priors read the first "
            "(first-pass rate).",
            file=sys.stderr,
        )
    elif args.ev == "review":
        # The one moment the closing half of the loop is on the caller's mind. Without this,
        # a recorded review stays "not fully addressed" in every distill, forever.
        print(
            f"note: when its findings are addressed, record `hippo log review-status "
            f"--ref {e['id']} --addressed full|partial|none [--at <sha>]`.",
            file=sys.stderr,
        )


def cmd_log_raw(args):
    try:
        e = json.loads(args.json)
    except json.JSONDecodeError as ex:
        die(f"JSON parse failed: {ex}")
    log_and_print(args.hp, e)


def cmd_directive_withdraw(args):
    d = directives(args.hp).get(args.id)
    if not d:
        die(f"no such directive id: {args.id}")
    log_and_print(args.hp, {"ev": "directive", "id": args.id, "state": "withdrawn"})


def cmd_directive_list(args):
    ds = list(directives(args.hp).values())
    if args.active:
        ds = [d for d in ds if d.get("state") == "active"]
    if args.json:
        print(json.dumps(ds, ensure_ascii=False, indent=2))
    else:
        for d in ds:
            aud = d.get("audience")
            tag = f"/{aud}" if aud and aud != "all" else ""
            print(
                f"{d['id']}  [{d.get('state', '?')}{tag}]  "
                f"{d.get('text', '')}"
            )
    # Reviewing the set is the other moment the author can act on what it costs. On stderr, so
    # the listing itself stays a clean, pipeable record of the directives. The judge reads the
    # content beside the volume notes, by itself, for the human-facing listing; a --json read is
    # a machine's, and stays free of the second's latency and of any note, as it always was.
    notes = [] if args.json else directive_hygiene_notes(args.hp) + directive_volume_notes(args.hp)
    for note in notes:
        print(note, file=sys.stderr)


def cmd_log_tail(args):
    # Note: the `log` subparser's dest is ev, so args.ev == "tail" here — the filter flag
    # `--ev` steps aside as dest=ev_filter (the surface matches the old `ledger tail`).
    p = args.hp / "ledger.jsonl"
    lines = p.read_text(encoding="utf-8").splitlines() if p.exists() else []
    if args.ev_filter:
        keep = []
        for ln in lines:
            try:
                if json.loads(ln).get("ev") == args.ev_filter:
                    keep.append(ln)
            except json.JSONDecodeError:
                pass
        lines = keep
    for ln in lines[-args.n :]:
        print(ln)


def cmd_prior_show(args):
    p = args.hp / "PRIORS.md"
    print(
        p.read_text(encoding="utf-8").rstrip()
        if p.exists()
        else f"not yet — the scribe writes it once {DISTILL_MIN_NEW} verdicts have landed "
        "(or run hippo prior distill)"
    )


PRIOR_MIN_SAMPLE = 4


def event_time(e):
    try:
        return datetime.strptime(e.get("t", ""), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return None


def prior_cells(rows, prices=None):
    """The kind × exec cells: the dispatch ⋈ first-outcome join, counted and priced.

    Both readers of the ledger's routing evidence come through here — PRIORS.md renders these
    cells, and the batch plan (§3.6) reads the same ones to move a suggestion. A second
    implementation of the join would be a second answer to the same question."""
    prices = prices or load_prices()
    first = {}
    # Claims and scribe readings of a launch are not verdicts (`verdict_rows`): they enter no
    # cell, no attribution count, no unjoined count. The scorecard folds only judgments.
    for e in verdict_rows(rows):  # the ledger is append-only, so file order is chronological
        first.setdefault(e.get("ref"), e)
    usage = {}
    for e in rows:  # the last row per (dispatch, model): a native run's rows are cumulative,
        if e.get("ev") == "usage":  # one per model (§3.5.3c); a codex lane has one model
            usage.setdefault(e.get("ref"), {})[e.get("model")] = e

    cells = {}
    for d in rows:
        if d.get("ev") != "dispatch":
            continue
        f = first.get(d.get("id"))
        if not f:
            continue
        b = cells.setdefault((d.get("kind"), d.get("exec")),
                             {"judged": 0, "accepted": 0, "revised": 0, "refuted": 0,
                              "no-go": 0, "lost": 0, "dropped": 0, "rework": 0, "tokens": 0,
                              "usd": 0.0,
                              "priced": 0, "unpriced": 0,
                              "unpriced_models": collections.Counter()})
        b["judged"] += 1
        b[f.get("result")] = b.get(f.get("result"), 0) + 1
        b["rework"] += int(f.get("rework") or 0)
        # Cost lands on the kind × exec cell only (§9.6): tokens always; dollars only when
        # the sheet can price them honestly — an unpriced row is counted and named, not guessed.
        # A dispatch is priced only when every model it ran on is: half a bill is no price.
        us = list(usage.get(d.get("id"), {}).values())
        if us:
            b["tokens"] += sum(int(u.get("tokens") or 0) for u in us)
            usd = [price_usd(u, prices) for u in us]
            if None in usd:
                b["unpriced"] += 1
                for u, x in zip(us, usd):
                    if x is None:
                        b["unpriced_models"][u.get("model") or "(no model)"] += 1
            else:
                b["usd"] += sum(usd)
                b["priced"] += 1
    return cells


def prior_n(b):
    """The denominator of a first-pass rate: a no-go never started, a lost result was never
    seen and a dropped one was closed unjudged, so none is a judgment of the work."""
    return b["judged"] - b["no-go"] - b["lost"] - b["dropped"]


AGREEMENT_ROUTES = ("accept-candidate", "escalate", "no-go-candidate", "failed")
AGREEMENT_RESULTS = ("accepted", "revised", "refuted", "no-go", "lost", "dropped")


def triage_agreement(rows):
    """The judge measured the way PRIORS measures an executor: each triaged dispatch's route
    against main's first verdict on it (§3.6). The route that counts is the latest one recorded
    before that verdict — what main had in front of it when judging; a wrapper re-read after
    the verdict may have been shaped by it. A scribe triage (a native run's report, read at
    Stop — §3.5.3c) counts wherever it lands: it is written after a verdict main typed that
    same turn, main never sees it, and it never reaches the clerk that reads the verdict off
    the transcript, so it is an independent reading either way. A ledger with no triage row
    gets no section: with no key the page is exactly what it was. The verdict is the first of
    `verdict_rows`: a scribe reading of the launch is not one, and a route recorded after it is
    still before the verdict."""
    tri, first = {}, {}
    counted = {id(e) for e in verdict_rows(rows)}
    for e in rows:  # chronological, so "before the verdict" is file order
        ref = e.get("ref")
        if e.get("ev") == "triage" and (ref not in first or e.get("src") == "scribe"):
            tri[ref] = e.get("route")
        elif id(e) in counted:
            first.setdefault(ref, e.get("result"))
    if not tri:
        return []
    table = {r: collections.Counter() for r in AGREEMENT_ROUTES}
    for ref, route in tri.items():
        if ref in first and route in table:
            table[route][first[ref]] += 1
    lines = ["", "## triage agreement — the judge's route against main's first verdict", ""]
    shown = [r for r in AGREEMENT_ROUTES if sum(table[r].values()) >= PRIOR_MIN_SAMPLE]
    thin = [f"{r} (n={sum(table[r].values())})" for r in AGREEMENT_ROUTES
            if 0 < sum(table[r].values()) < PRIOR_MIN_SAMPLE]
    if shown:
        lines += ["| route | n | " + " | ".join(AGREEMENT_RESULTS) + " |",
                  "|---|---:|" + "---:|" * len(AGREEMENT_RESULTS)]
        for r in shown:
            lines.append(f"| {r} | {sum(table[r].values())} | "
                         + " | ".join(str(table[r][k]) for k in AGREEMENT_RESULTS) + " |")
    elif not thin:
        lines.append("(no triaged dispatch has a verdict yet)")
    if thin:
        lines += ["", f"below the n={PRIOR_MIN_SAMPLE} threshold, no row reported "
                      f"({len(thin)}): " + ", ".join(thin)]
    acc = table["accept-candidate"]
    b = sum(acc.values()) - acc["dropped"]  # closed unjudged: neither right nor wrong
    if b:
        a = acc["accepted"] + acc["revised"]
        rate = f" ({100 * a / b:.1f}%)" if b >= PRIOR_MIN_SAMPLE else f" (n={b}, no rate)"
        lines += ["", f"accept-candidate precision {a}/{b}{rate} — accepted or revised of "
                      "accept-candidates that got a verdict"]
    return lines


def prior_facts(rows, now, prices=None):
    """Every number in PRIORS.md, computed here instead of by the clerk.

    Measured on a consuming project (293 events): all seven cells the clerk produced disagreed
    with the ledger, in both directions, and against the formula the clerk prompt itself states.
    Two of the errors changed the advice — `no-go` counted as failure invented a worst-performing
    cell that was really 2/2, and two verify cells read 100% while each hid a refutation. The join
    is deterministic (dispatch ⋈ outcome on ref, then count), so a model was the wrong instrument
    for it: principles 4 and 6. The clerk still writes every sentence of the page; it no longer
    does the sums, and it is no longer handed the raw ledger to do them from."""
    prices = prices or load_prices()
    disp = [e for e in rows if e.get("ev") == "dispatch"]
    # Claims and scribe readings of a launch are not verdicts (`verdict_rows`): they enter no
    # cell, no attribution count, no unjoined count. The scorecard folds only judgments.
    outs = verdict_rows(rows)
    first = {}
    for e in outs:  # the ledger is append-only, so file order is chronological
        first.setdefault(e.get("ref"), e)
    known = {e.get("id") for e in disp}

    cells = prior_cells(rows, prices)
    # Per exec is the same join one axis wider, so it is folded from the cells rather than
    # counted a second time — one counting rule, one place it can be wrong.
    per_exec, unpriced_models = {}, collections.Counter()
    for (_, ex), b in cells.items():
        p = per_exec.setdefault(ex, {"judged": 0, "accepted": 0, "revised": 0, "refuted": 0,
                                     "no-go": 0, "lost": 0, "dropped": 0})
        for k in p:
            p[k] += b[k]
        unpriced_models.update(b["unpriced_models"])

    # Cells under the threshold are named but never given a rate: a percentage over n=1 reads as
    # evidence and is not one. Naming them keeps the omission visible instead of silent.
    lines = ["## routing — accepted / (judged − no-go − lost − dropped), per kind × exec", "",
             f"prices as of {prices.get('as_of') or 'unknown'} (prices.yaml); "
             "cost columns cover measured usage only",
             "",
             "| kind | exec | n | first-pass | revised | rework | tokens | $ | $/accepted "
             "| verdicts |",
             "|---|---|---:|---:|---:|---:|---:|---:|---:|---|"]
    thin = []
    for (kind, ex), b in sorted(cells.items(), key=lambda kv: -prior_n(kv[1])):
        n = prior_n(b)
        if n < PRIOR_MIN_SAMPLE:
            thin.append(f"{kind}×{ex} (n={n})")
            continue
        verdicts = ", ".join(f"{k} {b[k]}" for k in ("accepted", "revised", "refuted", "no-go",
                                                     "lost", "dropped") if b[k])
        tok = f"{b['tokens']:,}" if b["tokens"] else "—"
        star = "*" if b["unpriced"] else ""
        usd_s = f"${b['usd']:.2f}{star}" if b["priced"] else ("—" + star)
        per_acc = (f"${b['usd'] / b['accepted']:.2f}"
                   if b["priced"] and b["accepted"] else "—")
        lines.append(f"| {kind} | {ex} | {n} | {b['accepted']}/{n} "
                     f"({100 * b['accepted'] / n:.1f}%) | {b['revised']} | {b['rework']} "
                     f"| {tok} | {usd_s} | {per_acc} | {verdicts} |")
    if thin:
        lines += ["", f"below the n={PRIOR_MIN_SAMPLE} threshold, no rate reported "
                      f"({len(thin)}): " + ", ".join(thin)]
    dropped = sum(b["dropped"] for b in cells.values())
    if dropped:
        lines += ["", f"dropped: {dropped} — closed with no verdict on the work (replaced by a "
                      "later delegation, or too old to judge); in no rate or loss count here"]
    if unpriced_models:
        lines += ["", "unpriced usage (* above — model not on the price sheet, or no billing "
                      "breakdown): " + ", ".join(f"{m}×{c}" for m, c in
                                                 unpriced_models.most_common())]

    # Refs, not claim events: one lane may claim twice, and the number main acts on is how
    # many judgments are owed. Measured (algo200): 222 claims-only outcomes rendered a fully
    # empty page with no hint that data was waiting on main.
    pending = {e.get("ref") for e in rows
               if e.get("ev") == "outcome" and e.get("src") == "executor"} - set(first)
    if pending:
        lines += ["", f"claims pending verdict: {len(pending)} — executor self-reports "
                      "awaiting main's judgment; they enter no cell above (§9.2)"]

    lines += ["", "## verification signal — refuted+revised share of judged, per exec", "",
              "| exec | judged | refuted+revised | rate |", "|---|---:|---:|---:|"]
    thin_exec = []
    for ex, b in sorted(per_exec.items(), key=lambda kv: -kv[1]["judged"]):
        bad, n = b["refuted"] + b["revised"], b["judged"] - b["dropped"]
        if n < PRIOR_MIN_SAMPLE:
            thin_exec.append(f"{ex} (n={n})")
            continue
        lines.append(f"| {ex} | {n} | {bad} | {100 * bad / n:.1f}% |")
    if thin_exec:
        lines += ["", f"below the n={PRIOR_MIN_SAMPLE} threshold, no rate reported "
                      f"({len(thin_exec)}): " + ", ".join(thin_exec)]

    lines += triage_agreement(rows)

    attr = collections.Counter(e.get("attr") for e in outs
                               if e.get("result") not in ("accepted", "dropped"))
    unjoined = sum(1 for e in outs if e.get("ref") not in known)
    lines += ["", "## attribution of non-accepted outcomes", "",
              f"work {attr['work']} / brief {attr['brief']} / harness {attr['harness']} "
              f"/ unattributed {attr[None]}", "",
              f"## unjoined outcomes\n\n{unjoined}", "", "## open items — no outcome, launched "
              "more than 24h ago", ""]
    stale, native = [], 0
    for d in disp:
        t = event_time(d)
        if d.get("id") in first or not t or (now - t) < timedelta(hours=24):
            continue
        # hippo records every native run (§3.5.3c) — a quick look-up that nobody judged is
        # not a forgotten lane, and a list of them would bury the lanes that are.
        if str(d.get("id", "")).startswith(NATIVE_PREFIX):
            native += 1
            continue
        h, m = divmod(int((now - t).total_seconds()) // 60, 60)
        stale.append(f"- {d.get('id')} ({h}h{m:02d}m)")
    lines += stale or ["(none)"]
    if native:
        lines += ["", f"native runs (`{NATIVE_PREFIX}`) with no verdict, left out of this list: "
                      f"{native}"]

    status = {}
    for e in rows:
        if e.get("ev") == "review-status":
            status[e.get("ref")] = e.get("addressed")
    open_reviews = [f"- {e.get('id')} base={e.get('base')} addressed={status.get(e.get('id'), 'none')}"
                    for e in rows if e.get("ev") == "review" and status.get(e.get("id")) != "full"]
    lines += ["", "## reviews not fully addressed", ""] + (open_reviews or ["(none)"])

    clerks = [e for e in rows if e.get("ev") == "clerk"]
    fails = sum(1 for e in clerks if e.get("ok") is False)
    tokens = sum(int(e.get("tokens") or 0) for e in clerks)
    # Broken down by name: the turn clerk, the judge gate and the distiller are different
    # instruments at wildly different prices, and one total hides which one is spending.
    by_name = collections.Counter(e.get("name") or "?" for e in clerks)
    detail = f" ({', '.join(f'{n} {c}' for n, c in by_name.most_common())})" if by_name else ""
    lines += ["", "## clerk overhead", "",
              f"{len(clerks)} runs{detail}, {fails} failures, ~{tokens} tokens"]
    return "\n".join(lines)


def distill(hp, days, src=None):
    """Regenerate PRIORS.md from the last `days` of ledger → (ok, message). The distiller row
    is its own meter, failed or not; a failure leaves its dump under failures/."""
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    kept = []
    for e in read_ledger(hp):
        t = event_time(e)
        if t and t >= cutoff:
            kept.append(e)
    if not kept:
        # Same deterministic prefilter as the scribe (§3.5.3): there is nothing to distill from
        # an empty window, so do not spend a model call proving it.
        return True, f"no ledger events in the last {days} days — nothing to distill"
    priors = (
        (hp / "PRIORS.md").read_text(encoding="utf-8")
        if (hp / "PRIORS.md").exists()
        else "(none)"
    )
    # The raw ledger is deliberately not sent: everything the page needs is in the fact sheet,
    # and handing over 300 JSONL lines only offers something to compute from — badly — and to
    # quote from.
    # The generation time is on the sheet because the clerk may not invent numbers — without
    # it, a disciplined clerk correctly writes "Generated: unavailable" (observed 2026-08-02).
    payload = (
        f"# computed facts (generated {now_iso()}, window: {days} days, "
        f"{len(kept)} events)\n\n"
        + prior_facts(kept, now)
        + "\n\n# current PRIORS.md\n\n"
        + priors
        + "\n"
    )
    out, err, rc, ms, tokens = run_clerk(
        hp, CLERKS / "distiller.md", payload, DISTILL_TIMEOUT
    )
    meter = {"ev": "clerk", "name": "distiller", "ms": ms, "tokens": tokens}
    if rc != 0 or not out.strip():
        reason = f"rc={rc}" if rc != 0 else "the clerk returned nothing"
        p = dump_failure(
            hp, "distill", f"rc={rc}\n--- stderr ---\n{err}\n--- stdout ---\n{out}"
        )
        append_event(hp, {**meter, "ok": False}, src=src)
        return False, f"distill failed ({reason}) — dump: {p}"
    write_durable(hp / "PRIORS.md", out.strip() + "\n")
    append_event(hp, {**meter, "ok": True}, src=src)
    return True, f"PRIORS.md regenerated ({len(kept)} events / {days} days, {ms}ms)"


def cmd_distill(args):
    ok, msg = distill(args.hp, args.days)
    if not ok:
        die(msg)
    print(msg)


def distill_due(hp):
    """§3.5.8: PRIORS is missing or older than DISTILL_STALE_DAYS, and DISTILL_MIN_NEW verdicts
    (`verdict_rows` — the ones PRIORS reads) landed after the last distiller row. Counted from
    the ledger, never a counter file. A failed run resets the count too: a dead clerk must not
    be re-billed at every Stop (the cursor rule of §3.5.6)."""
    p = hp / "PRIORS.md"
    if p.exists() and time.time() - p.stat().st_mtime < DISTILL_STALE_DAYS * 86400:
        return False
    rows = read_ledger(hp)
    counted = {id(e) for e in verdict_rows(rows)}
    new = 0
    for e in rows:
        if e.get("ev") == "clerk" and e.get("name") == "distiller":
            new = 0
        elif id(e) in counted:
            new += 1
    return new >= DISTILL_MIN_NEW


def auto_distill(hp):
    """The scribe's last step, on its success and failure paths alike: it already holds the
    lock and runs detached, so the distiller's 300s blocks nothing."""
    if distill_due(hp):
        _, msg = distill(hp, DISTILL_DAYS, src="scribe")
        print(f"auto-distill: {msg}", file=sys.stderr)


# --- scribe (DESIGN §3.5) -----------------------------------------------------


def worklog_append(hp, text):
    p = hp / "worklog.md"
    now = datetime.now()
    hdr = f"## {now.strftime('%Y-%m-%d')}"
    entry = f"- {now.strftime('%H:%M')} {text}"
    lines = p.read_text(encoding="utf-8").splitlines() if p.exists() else []
    if hdr in lines:
        i = lines.index(hdr) + 1
        while i < len(lines) and not lines[i].startswith("## "):
            i += 1
        while i > 0 and not lines[i - 1].strip():
            i -= 1
        lines.insert(i, entry)
    else:
        if lines and lines[-1].strip():
            lines.append("")
        lines += [hdr, "", entry]
    write_durable(p, "\n".join(lines) + "\n")


def load_cursors(hp):
    """A failed read beats losing every cursor — dump the original and start empty."""
    return load_json_object(hp, "cursors.json", "cursors")


def save_cursors(hp, cursors):
    write_durable(hp / "cursors.json", json.dumps(cursors, ensure_ascii=False, indent=2) + "\n")


DISPATCH_USAGE = (
    "usage: hippo dispatch --kind <kind> --scope <scope> [--task <task-id>] [--depth N] "
    "[--fast] [--executor codex|agy] [--] <codex exec args...>\n"
    "       everything after -- goes to codex exec verbatim, even if it looks like a wrapper flag\n"
    "       --executor agy: the lane runs on the Antigravity CLI instead of codex (the default);\n"
    "       the rest is then agy's own arguments — the prompt in -p, a leading `-C <dir>` for\n"
    "       the working directory (agy has no such flag), no output format of its own: the\n"
    "       wrapper reads agy's stream-json events and prints the final message as the report\n"
    "       a resume (`-- … resume <session> …`) may omit --kind, --scope, --task and --depth:\n"
    "       each is taken from the newest lane record of that session\n"
    "       --depth 0 (default): the lane is told not to re-delegate; --depth 1: it may spawn\n"
    "       children, which start at depth 0 (§9.5 — the clause is indexed, never enforced)\n"
    '       --fast: launch on codex\'s fast service tier (-c service_tier="fast"); '
    "the exec axis is unchanged\n"
    "       batch form: hippo dispatch --batch <manifest.yaml> [--dry-run | --entry <id>]\n"
    "       watch form: hippo dispatch --watch <dispatch-id|batch-id> [--for SECONDS] — blocks\n"
    "       until the lane or batch ends (exit 0, its final lines) or SECONDS pass (exit 3, its\n"
    "       state); default 540, or 60 for a lane launched by --entry (the Workflow face)"
)


def split_dispatch_argv(argv):
    """Strip dispatch's own flags and hand everything else to codex exec untouched.

    Why not argparse: the remaining arguments are codex's grammar (-m, -c k=v, -C dir …) and
    this parser has no business interpreting them. After `--`, even wrapper-shaped flags pass.
    A missing --kind or --scope is resumed_labels' to fill or refuse; an absent --depth is None.
    `--executor` names whose grammar the rest is (LANE_EXECUTORS; codex when absent)."""
    fields = {"kind": "", "scope": "", "task": "", "depth": "", "executor": ""}
    fast = False
    rest = []
    i, n = 0, len(argv)
    while i < n:
        a = argv[i]
        if a == "--":
            rest.extend(argv[i + 1 :])
            break
        if a == "--fast":
            fast, i = True, i + 1
            continue
        for key in fields:
            name = f"--{key}"
            if a == name:
                if i + 1 >= n:
                    die(f"dispatch: {name} has no value\n{DISPATCH_USAGE}", 2)
                fields[key], i = argv[i + 1], i + 2
                break
            if a.startswith(name + "="):
                fields[key], i = a[len(name) + 1 :], i + 1
                break
        else:
            rest.append(a)
            i += 1
            continue
    if fields["depth"]:
        try:
            fields["depth"] = int(fields["depth"])
        except ValueError:
            die(f"dispatch: --depth must be an integer: {fields['depth']!r}\n{DISPATCH_USAGE}", 2)
    else:
        fields["depth"] = None
    ex = LANE_EXECUTORS.get(fields["executor"] or "codex")
    if ex is None:
        die(f"dispatch: --executor must be {'|'.join(LANE_EXECUTORS)}: {fields['executor']!r}\n"
            f"{DISPATCH_USAGE}", 2)
    return fields["kind"], fields["scope"], fields["task"], fields["depth"], fast, rest, ex


def exec_label(rest):
    """Read (do not consume) model/effort from the arguments bound for codex — the point that
    already knows them from its own argv is exactly the point to collect them (principle 6)."""
    model = effort = ""
    for i, a in enumerate(rest):
        nxt = rest[i + 1] if i + 1 < len(rest) else ""
        if a in ("-m", "--model"):
            model = nxt
        elif a == "-c" and nxt.startswith("model_reasoning_effort="):
            effort = nxt[len("model_reasoning_effort=") :].strip('"')
    return f"codex/{model or 'unset'}/{effort or 'unset'}"


def relay_label(executor, model, effort):
    """What a hippo:lane relay is shown as in Claude Code, in place of a model (§3.6, "What a
    relay is shown as"): `hippo[<model>:<effort>]`, `hippo[<model>]` with no effort known,
    `hippo[<executor>]` with no model known. Only what a screen keeps is written. The same
    function as `relayLabel` in hooks/lane.ts, which names a relay's agent so at its spawn
    (tests/relay_labels.ts holds both to the same strings)."""
    model, effort = (re.sub(r"[^A-Za-z0-9._:/@-]", "", s or "") for s in (model, effort))
    return f"hippo[{(f'{model}:{effort}' if effort else model) if model else executor}]"


FANOUT_BUDGET_USD = 500.0  # per parent per 24h — override: config.yaml dispatch.max_wave_usd
FANOUT_RESERVE_MTOK = (1.0, 0.2)  # nominal (input, output) Mtok reserved per unfinished child


def _reserve_usd(model, prices):
    """Nominal launch-time reservation for a lane whose real cost is not yet measured.

    A burst launches everything before anything finishes, so a breaker fed only measured
    usage would see $0 exactly when it matters. The nominal token figure is a guard's
    arithmetic, not data — nothing of it reaches the ledger, and the moment the lane exits,
    its measured usage replaces the reservation. An unknown model reserves at the most
    expensive tier on the sheet: a typo must not dodge the breaker. A lane on a `legacy` model
    reserves at that model's own price; a legacy row is never the tier a typo is read as."""
    mtin, mtout = FANOUT_RESERVE_MTOK
    m = prices["models"].get(model)
    if m is None:
        tiers = routable_models(prices).values()
        if not tiers:
            return None
        return max(mtin * v["input"] + mtout * v["output"] for v in tiers)
    return mtin * m["input"] + mtout * m["output"]


def fanout_verdict(hp, parent, child_model):
    """The fan-out circuit breaker (§3.6): the one check that lives inside this service —
    denominated in dollars, never in lanes. Returns (None | "warn" | "stop", msg); the caller
    decides what a verdict becomes — single dispatch dies on stop, a batch must keep
    collecting the children already running.

    Guards exactly one measured disaster shape: a lane machine-gunning expensive children
    through the sanctioned path (the 336k-token re-delegation spiral, and its §9.5 sequel).
    A thousand luna-class children clear a budget two dozen astra-class ones exhaust — count was
    the wrong axis, price × count is the real one. Lane-origin launches only: main is never
    gated — a session-launched batch of any size is main's judgment, and gating it would be the
    enforcement principle 3 rejects. A lane that bypasses the wrapper still succeeds; this
    stops accidents, not adversaries, and every measured failure was an accident."""
    if not parent or hp is None:
        return None, ""
    prices = load_prices()
    if not prices["models"]:
        return None, ""  # no sheet, no cost reasoning — the breaker cannot price what it cannot see
    budget = float((config(hp).get("dispatch") or {}).get("max_wave_usd")
                   or FANOUT_BUDGET_USD)
    now = datetime.now(timezone.utc)
    rows = read_ledger(hp)
    usage = {e.get("ref"): e for e in rows if e.get("ev") == "usage"}
    measured = reserved = 0.0
    n = 0
    for e in rows:
        if e.get("ev") != "dispatch" or e.get("parent") != parent:
            continue
        t = event_time(e)
        if not t or (now - t) > timedelta(hours=IN_FLIGHT_WINDOW_H):
            continue
        n += 1
        u = usage.get(e.get("id"))
        usd = price_usd(u, prices) if u else None
        if usd is not None:
            measured += usd
        else:
            model = (str(e.get("exec", "")).split("/") + ["", ""])[1]
            reserved += _reserve_usd(model, prices) or 0.0
    total = measured + reserved + (_reserve_usd(child_model, prices) or 0.0)
    if total > budget:
        return "stop", (
            f"dispatch: this lane's children would reach ~${total:.0f} of its ${budget:.0f} budget — "
            f"lane {parent} has {n} children in 24h (${measured:.2f} measured + "
            f"${reserved:.0f} reserved for lanes still running). Stop and report instead: "
            "`hippo log outcome --result no-go --note '…'`; main decides — the budget is "
            ".hippo/config.yaml dispatch.max_wave_usd.")
    if total >= budget / 2:
        return "warn", (
            f"dispatch: note — lane {parent}'s children are at ~${total:.0f} of its "
            f"${budget:.0f} budget ({n} children in 24h, ${measured:.2f} measured).")
    return None, ""


def check_fanout(hp, parent, child_model):
    """The single-dispatch face of the breaker: die on stop, stderr on warn."""
    verdict, msg = fanout_verdict(hp, parent, child_model)
    if verdict == "stop":
        die(msg, 2)
    if verdict == "warn":
        print(msg, file=sys.stderr)


def lane_path():
    """$PATH for a lane: this plugin's bin/ first, so a lane's bare `hippo` is the hippo that
    launched it on either host (Codex puts no plugin bin/ on PATH) and no brief has to pin a
    versioned cache path — one that the next plugin update deletes."""
    bin_dir = str(ROOT / "bin")
    parts = [d for d in os.environ.get("PATH", "").split(os.pathsep) if d and d != bin_dir]
    return os.pathsep.join([bin_dir, *parts])


# --- lanes: what a running codex lane is doing (DESIGN §3.6) ------------------

LANE_KEEP_DAYS = 7  # a lane's files outlive it by a week; the next lane start prunes them
LANE_EVERY = 3.0  # seconds: at most one compact line — and one record write — this often
LANE_EXEC_CHARS = 100
LANE_SAID_CHARS = 120
LANE_SCOPE_CHARS = 48
LANE_KILL_GRACE = 5.0  # seconds codex gets after a forwarded signal before its group is killed
LANE_DRAIN = 2.0  # seconds stderr may stay open after codex exits (a child it left behind)
LANE_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
# codex runs every command through the user's shell and prints it on the line after an `exec`
# header as `/bin/zsh -lc '<command>' in <cwd>` — 1,657 of 1,657 in sixteen real lane logs
# (0.156.1). Only a line of that shape counts as a command, so a bare `exec` inside some
# command's output never does.
CODEX_EXEC_RE = re.compile(r"^(?:\S*/)?(?:ba|z|da|k)?sh -l?c (['\"])(.*?)(?:\1 in [/~].*)?$")
SENTENCE_RE = re.compile(r"^(.+?[.!?。！？])(?=\s|$)")
# The rest of a command codex prints over several lines (a heredoc) ends on `<quote> in <cwd>`.
CODEX_EXEC_END_RE = re.compile(r"['\"] in [/~][^'\"]*$")
CODEX_EXEC_FULL_RE = re.compile(r"^(\S*sh -l?c (['\"]).*\2) in ([/~][^'\"]*)$", re.S)
# How codex ends a command (0.159–0.160: 9,228 of 9,228 ends in 86 real lane logs are the first two).
CODEX_DONE_RE = re.compile(r"^ (succeeded|exited (-?\d+)|declined\b.*?) in (\d+)ms:$")
CODEX_NOISE_RE = re.compile(r"^\d{4}-\d\d-\d\dT\S+ +(ERROR|WARN|INFO) ")
# The headers that open an item block, by the kind LaneItems writes ("skip": read past, unwritten).
LANE_ITEM_HEADERS = {"codex": "said", "thinking": "thinking", "apply patch": "patch",
                     "user": "skip", "tokens used": "skip", "context compacted": "skip"}
LANE_ITEMS_CHARS = 4000  # one output or message in <id>.events.jsonl; the raw log keeps the rest
LANE_ITEMS_IDLE = 0.3  # seconds of stderr silence that close the open block
# A model-capacity failure, as codex prints it: its own `ERROR: ` line on stderr as the
# attempt's last word — nothing after it but the footer — then a non-zero exit. Measured once
# (b200-cluster, 2026-10-01T15:59Z, codex-cli 0.159.2, gpt-6.1-sol high, 5 minutes in): an
# agent message, `ERROR: Selected model is at capacity. Please try a different model.` twice,
# the footer, rc 1 — and the same session resumed by hand was accepted at once. Only a line
# seen in a real log joins this tuple: a guessed one would resume a lane whose failure a resume
# repeats.
CAPACITY_SIGNATURES = ("Selected model is at capacity",)
CAPACITY_WAITS = (60, 120, 240)  # seconds before resume 1, 2, 3 of a lane at capacity
RESUME_CONTINUE = ("Continue the same task from where you stopped; do not redo finished steps; "
                   "end with the report your original prompt asked for.")
CAPACITY_CONTINUE = ("Your previous turn stopped on a server capacity error before you "
                     "finished. " + RESUME_CONTINUE)


def lane_elapsed(seconds):
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{s % 3600 // 60:02d}m"


def unprompt(text):
    """A compact line that cannot read as an interactive prompt.

    Claude Code wakes main when a background shell has not grown for 45s and its last line
    looks like a prompt: `(y/n)`, `[y/n]`, `(yes/no)`, `Do you|Would you|Shall I|Are you
    sure|Ready to … ?` at the end, `Press any key|Enter` (anywhere, `express any key` too),
    `Continue?` or `Overwrite?` — seven patterns, read from the 2.1.281 binary. A lane
    thinking for a minute after `said: Shall I start with the parser?` would wake main for
    nothing. Each shape needs a literal `?`, the plain space after `press` or the plain slash
    in `y/n`, so exactly those are swapped for look-alikes — a person reads the same line."""
    text = text.replace("?", "\uff1f")
    text = re.sub(r"(?i)(press) (any key|enter)", "\\1\u00a0\\2", text)
    return re.sub(r"(?i)\b(y|yes)/(n|no)\b", "\\1\u2215\\2", text)


def codex_command(line):
    """The command on the line after an `exec` header, or None when the line has not that shape."""
    m = CODEX_EXEC_RE.match(line)
    return None if m is None else one_line(m.group(2), LANE_EXEC_CHARS)


def first_sentence(text):
    s = one_line(text)
    m = SENTENCE_RE.match(s)
    return one_line(m.group(1) if m else s, LANE_SAID_CHARS)


def lanes_dir(hp):
    """.hippo/lanes/, with files a week old pruned — a new lane start is the one moment this
    directory is written anyway, so no schedule is needed (§4). Called once per wrapper run:
    batch lanes share it. (The `.statusline` pointer older versions kept here is pruned like
    any other file once it is a week old.)"""
    d = hp / "lanes"
    d.mkdir(exist_ok=True)
    cutoff = time.time() - LANE_KEEP_DAYS * 86400
    for p in d.iterdir():
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
        except OSError:
            pass  # a directory, or a concurrent prune got there first
    return d


def lanes_dir_or_note(hp):
    """lanes_dir, or None with one stderr line: an unwritable .hippo/lanes/ costs the lane its
    record, never its launch."""
    try:
        return lanes_dir(hp)
    except OSError as err:
        print(f"dispatch: .hippo/lanes/ is not writable ({err}) — no lane record; the raw log "
              "goes to a temp file", file=sys.stderr)
        return None


class LaneItems:
    """codex's items, one JSON line each, in .hippo/lanes/<id>.events.jsonl (§3.6): what a viewer
    draws as rows without reading codex's log grammar itself — the hippo:lane mod (`hooks/lane.ts`)
    shows them as the relay agent's own transcript. Fed every raw stderr line by Lane.feed:

      exec      a command as it starts — `n`, `cmd` (the shell's argument, exact), `cwd`
      done      its end — `n`, `rc`, `ms`, `out`. codex prints no id, so among the commands still
                running it is the one whose age is nearest the printed duration (the newest on a
                tie: the shorter of two calls made together ends first)
      said      an agent message, `text`
      thinking  a reasoning summary, `text`
      patch     an applied patch, `text` (its status line, files and diff)
      end       the wrapper is done — `status`, `rc` (Lane.finish; a SIGKILLed wrapper writes none)

    A block (an output, a message) closes at the next header or after LANE_ITEMS_IDLE of silence:
    codex prints each item whole, so its lines arrive in one burst. Texts past LANE_ITEMS_CHARS
    keep their head and tail; the raw log keeps everything. A lost write costs the viewer its rows,
    never the lane, and makes one sound."""

    def __init__(self, path):
        self.path = path
        self.n = 0
        self.running = {}  # command number → monotonic start, until its `done`
        self.block = None  # [kind, lines, started, extra]
        self.seen = time.monotonic()
        self.exec_header = False  # the last line was a bare `exec`
        self.failed = False

    def feed(self, bare):
        now = self.seen = time.monotonic()
        s = bare.strip()
        if self.exec_header:
            self.exec_header = False
            if CODEX_EXEC_RE.match(s):
                self.close()
                self.block = ["exec", [s], now, None]
                if CODEX_EXEC_END_RE.search(s):
                    self.close()
                return
            self.add("exec")  # an `exec` inside some output, not a header
        if s == "exec":
            self.exec_header = True
            return
        kind = LANE_ITEM_HEADERS.get(s)
        m = None if kind else CODEX_DONE_RE.match(bare)
        if kind or m:
            self.close()
            self.block = [kind or "done", [], now, m]
            return
        if bare.startswith("hook: ") or CODEX_NOISE_RE.match(bare):
            return
        self.add(bare)
        if self.block and self.block[0] == "exec" and CODEX_EXEC_END_RE.search(s):
            self.close()

    def add(self, line):
        if self.block:
            self.block[1].append(line)

    def idle(self):
        """Close a block codex has gone quiet on (Lane.tick, at least twice a second)."""
        if self.block and time.monotonic() - self.seen >= LANE_ITEMS_IDLE:
            self.close()

    def close(self):
        if self.block is None:
            return
        kind, lines, at, m = self.block
        self.block = None
        text = "\n".join(lines).strip("\n")
        if kind == "exec":
            self.n += 1
            self.running[self.n] = at
            self.write({"k": "exec", "n": self.n, **codex_exec_parts(text)})
        elif kind == "done":
            ms = int(m.group(3))
            n = min(self.running, default=None,
                    key=lambda k: (abs((at - self.running[k]) * 1000 - ms), -k))
            self.running.pop(n, None)
            rc = 0 if m.group(1) == "succeeded" else int(m.group(2)) if m.group(2) else None
            self.write({"k": "done", "n": n, "rc": rc, "ms": ms, "out": cut_middle(text),
                        "lines": len(lines)})
        elif kind != "skip" and text.strip():
            self.write({"k": kind, "text": cut_middle(text.strip())})

    def end(self, status, rc):
        self.close()
        self.write({"k": "end", "status": status, "rc": rc})

    def write(self, item):
        if self.path is None or self.failed:
            return
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"t": now_iso(), **item}, ensure_ascii=False) + "\n")
        except OSError as err:
            self.failed = True
            print(f"dispatch: lane items not written ({err}) — the lane runs on", file=sys.stderr)


def codex_exec_parts(text):
    """{cmd, cwd} from codex's `<shell> -lc '<command>' in <cwd>` (the command may span lines):
    the command as the shell received it, quoting undone, or as printed when it will not split."""
    m = CODEX_EXEC_FULL_RE.match(text)
    if m is None:
        return {"cmd": text}
    try:
        argv = shlex.split(m.group(1))
    except ValueError:
        argv = []
    return {"cmd": argv[2] if len(argv) == 3 else m.group(1), "cwd": m.group(3)}


def cut_middle(text, limit=None):
    limit = limit or LANE_ITEMS_CHARS
    if len(text) <= limit:
        return text
    half = limit // 2
    return (f"{text[:half]}\n… {len(text) - 2 * half:,} characters cut here — the raw log has "
            f"them …\n{text[-half:]}")


class Lane:
    """A codex lane as its wrapper sees it (§3.6). It reads codex's raw stderr line by line and
    turns it into three things: the compact event stream on the wrapper's stderr (one line per
    command and per agent message, at most one per LANE_EVERY), the record in
    .hippo/lanes/<id>.json — the few facts the rollout cannot give back cheaply — and codex's
    items as rows for a viewer (LaneItems). It also owns the lane's signal: codex runs in a
    session of its own, so a signal reaches it only here.

    `kind`, `task`, `depth` and `codex_args` (codex's arguments without the prompt — None when
    there is no prompt to take off) are what a `resume:` line is made of (resume_command):
    on record from the start, because a killed wrapper may not live to print one."""

    def __init__(self, did, scope, exec_, record, log, report, kind, task="", depth=0,
                 codex_args=None, out=None, face=None, khala=None):
        self.path = record  # None: no .hippo/, no record — the stream still runs
        self.out = out or sys.stderr
        self.label = one_line(scope, LANE_SCOPE_CHARS)
        self.t0 = time.monotonic()
        self.since = time.time()  # what the session's rollout held before this is not its cost
        self.rec = {"id": did, "scope": scope, "kind": kind, "exec": exec_, "pid": os.getpid(),
                    "pgid": None, "started": now_iso(), "codex_session": None, "cmds": 0,
                    "last": None, "last_at": None, "log": str(Path(log).absolute()),
                    "report": str(Path(report).absolute()) if report else None}
        if task:
            self.rec["task"] = task
        if depth:
            self.rec["depth"] = depth
        if codex_args is not None:
            self.rec["codex_args"] = codex_args
        self.rec["attempts"] = []
        if face:  # `workflow`: launched by `--batch … --entry`, so --watch polls each minute
            self.rec["face"] = face
        self.rec.update(khala_fields(khala))  # its khala address, as its claim wrote it
        self.session_id = self.model = ""
        self.footer_total = None
        self.response = None  # the final message, when the wrapper itself extracts it (AgyLane)
        self.capacity = False  # this attempt's stderr ends on a CAPACITY_SIGNATURES line (feed)
        self.tail = collections.deque(maxlen=400)  # what triage reads of stderr — never more
        self.signal = None
        self._signal_at = None
        self._forced = False
        self._prev = ""
        self._header = None
        self._pending = None
        self._said = float("-inf")
        self._write_failed = False
        self.items = LaneItems(record.with_name(f"{did}.events.jsonl") if record else None)
        self.write()

    def launched(self, pgid):
        self.rec["pgid"] = pgid
        if self.signal is not None:  # the signal came before the group existed
            self.kill(self.signal)
        self.write()

    def feed(self, line):
        """One raw stderr line: the banner facts usage collection has always read, then the
        two event shapes."""
        self.tail.append(line)
        bare = ANSI_RE.sub("", line).rstrip()
        self.items.feed(bare)
        s = bare.strip()
        # A capacity line counts while it is the attempt's last word: codex's own, at the start
        # of the line, followed by nothing but blank lines and the footer. Any other line ends
        # it — so a command whose output quotes one (a lane reading another lane's log), then a
        # failure of some other kind, is never taken for a capacity loss and resumed.
        if any(bare.startswith(f"ERROR: {sig}") for sig in CAPACITY_SIGNATURES):
            self.capacity = True
        elif s and s != "tokens used" and self._prev != "tokens used":
            self.capacity = False
        if not self.session_id and s.startswith("session id:"):
            self.session_id = s.split(":", 1)[1].strip()
            self.rec["codex_session"] = self.session_id
            self._event(f"started: {self.model or 'codex'} · session {self.session_id}")
        elif not self.model and s.startswith("model:"):
            self.model = s.split(":", 1)[1].strip()
        elif self._prev == "tokens used":
            try:
                self.footer_total = int(s.replace(",", ""))
            except ValueError:
                pass
        header, self._header = self._header, None
        if s in ("exec", "codex"):
            self._header = s
        elif header == "exec":
            cmd = codex_command(s)
            if cmd is not None:
                self.rec["cmds"] += 1
                self._event(f"exec: {cmd}")
        elif header == "codex":
            if s:
                self._event(f"said: {first_sentence(s)}")
            else:
                self._header = header  # the message starts on the next non-blank line
        self._prev = s

    def streams(self, child):
        """The pipes pump_lane reads line by line, into the raw log and through feed."""
        return (child.stderr,)

    def usage(self):
        """What the lane cost, as an ev:usage row's fields, or None (collect_usage)."""
        return collect_usage(self.session_id, self.model, self.footer_total, self.since)

    def excerpt(self):
        """What triage reads in place of the raw log: the end of it, less codex's noise."""
        return strip_codex_noise("".join(self.tail))

    def _event(self, text):
        self.rec["last"], self.rec["last_at"] = text, now_iso()
        self._pending = text
        self.tick()

    def say(self, text):
        """One line of the compact stream, never shaped like a prompt."""
        line = f"lane {self.label} · {lane_elapsed(time.monotonic() - self.t0)} · {text}"
        self.out.write(unprompt(line) + "\n")
        self.out.flush()

    def announce(self, text):
        """An event of the wrapper's own, on the stream and the record at once — after any
        event still pending, so the stream keeps its order."""
        if self._pending is not None:
            self.say(self._pending)
            self._pending = None
        self._said = time.monotonic()
        self.rec["last"], self.rec["last_at"] = text, now_iso()
        self.say(text)
        self.write()

    def attempt_started(self):
        self.capacity, self._prev, self._header = False, "", None
        self.rec.pop("waiting", None)
        self.rec["attempts"].append({"started": now_iso(), "rc": None, "reason": None})
        self.write()

    def attempt_ended(self, rc, timed_out):
        """→ why this attempt ended: `signal`, `timeout`, `capacity` (non-zero, its stderr
        ending on a CAPACITY_SIGNATURES line) or `exit`. On record with the next write."""
        reason = ("signal" if self.signal is not None else "timeout" if timed_out else
                  "capacity" if rc != 0 and self.capacity else "exit")
        self.rec["attempts"][-1].update(rc=rc, reason=reason)
        return reason

    def wait_to_resume(self, seconds, n):
        """The wait before resume `n`: on the stream, on record for --watch (`waiting`), and cut
        short by a stop — a signal now ends the lane at once → False. The kill trap is the same
        one: the handlers stay installed, and the caller goes straight to finish. No codex runs
        while it waits, so there is no group to forward a stop to — and the last attempt's group
        id, its members gone, may already name another process's group."""
        self.rec["pgid"] = None
        of = len(CAPACITY_WAITS)
        until = datetime.fromtimestamp(time.time() + seconds, timezone.utc)
        self.rec["waiting"] = {"resume": n, "of": of,
                               "until": until.strftime("%Y-%m-%dT%H:%M:%SZ")}
        self.announce(f"model at capacity — resuming in {seconds:g}s (resume {n} of {of})")
        end = time.monotonic() + seconds
        while self.signal is None and (left := end - time.monotonic()) > 0:
            time.sleep(min(0.2, left))
        return self.signal is None

    def tick(self):
        """Emit the newest pending event and write the record, when the cadence allows — and a
        stop at once, whatever the cadence (see stop)."""
        self.items.idle()
        stopped = self.signal is not None and "status" not in self.rec
        if stopped:
            self.rec.update(status="killed", signal=signal.Signals(self.signal).name)
        if self._pending is not None and time.monotonic() - self._said >= LANE_EVERY:
            self._said = time.monotonic()
            self.say(self._pending)
            self._pending = None
            self.write()
        elif stopped:
            self.write()

    def write(self):
        if self.path is None:
            return
        try:
            write_durable(self.path, json.dumps(self.rec, ensure_ascii=False))
        except OSError as err:
            if not self._write_failed:  # a lost record makes a sound, once
                self._write_failed = True
                print(f"dispatch: lane record not written ({err}) — the lane runs on",
                      file=sys.stderr)

    def stop(self, signum):
        """A signal to the wrapper: remembered, and forwarded to codex's process group. The
        record learns of it on pump_lane's next wake (≤0.5s), not when codex has exited: Claude
        Code SIGKILLs the tree 1.5s after its SIGTERM, and a codex slower than that to exit left
        no status at all (measured, a stub taking 3s). Not written from here: a handler that
        interrupts a write in progress would rewrite the same tmp file under it. rc follows
        in finish, when there is one."""
        if self.signal is None:
            self.signal, self._signal_at = signum, time.monotonic()
        self.kill(signum)

    def kill(self, signum):
        if self.rec["pgid"]:
            try:
                os.killpg(self.rec["pgid"], signum)
            except (ProcessLookupError, PermissionError):
                pass

    def overdue(self):
        """True once: codex outlived a forwarded signal by LANE_KILL_GRACE."""
        if self._signal_at is None or self._forced:
            return False
        if time.monotonic() - self._signal_at < LANE_KILL_GRACE:
            return False
        self._forced = True
        return True

    def finish(self, rc, status):
        """Status and rc go on record before anything slow — usage, the judge: Claude Code's own
        kill SIGKILLs the whole tree 1.5s after its SIGTERM (measured, 2.1.281)."""
        if self._pending is not None:
            self.say(self._pending)
            self._pending = None
        self.rec.pop("waiting", None)
        self.rec.update({"status": status, "rc": rc})
        if self.signal is not None:
            self.rec["signal"] = signal.Signals(self.signal).name
            self.kill(signal.SIGKILL)  # a stopped lane leaves nothing of its group behind
        self.write()
        self.items.end(status, rc)

    def close(self, t=None):
        """The triage `t` (the judge's reading, or None) as its line and its cause, then
        `ended`, written last: a reader that sees it has every final line."""
        if t and t.get("route"):
            self.rec["triage"] = triage_line(t)
        if t and triage_cause(t) in CAUSES:
            self.rec["cause"] = triage_cause(t)
        self.rec["ended"] = now_iso()
        self.write()


def run_lane(lane, run_once, raw, codex_args, deadline=None):
    """codex for one lane, launch to end (§3.6) → (rc, timed_out) of its last attempt.
    `run_once(tail)` runs codex once — as launched when `tail` is None, else as `codex exec
    <codex_args> <tail>` — and returns (rc, timed_out). An attempt that ended non-zero on a
    CAPACITY_SIGNATURES line (its last word, Lane.feed), unsignalled and in time, with a
    session to resume, is followed by a resume of that session after the next wait in
    CAPACITY_WAITS — a harness loss recovered, not a judgment: the verdict stays main's and
    every attempt is on record. It stays one lane: one record (its `attempts`), one raw log (a
    separator line before each resume), the last attempt's report, and the caller's one usage
    row and one triage."""
    tail, of = None, len(CAPACITY_WAITS)
    while True:
        lane.attempt_started()
        rc, timed_out = run_once(tail)
        n = len(lane.rec["attempts"])  # the resume this one would be
        if (lane.attempt_ended(rc, timed_out) != "capacity" or codex_args is None
                or not lane.session_id):
            return rc, timed_out
        if n > of:
            lane.announce(f"model at capacity — all {of} resumes used; the lane ends")
            return rc, timed_out
        wait = CAPACITY_WAITS[n - 1]
        if deadline is not None and time.monotonic() + wait >= deadline:
            lane.announce("model at capacity — not resumed: the entry's timeout ends first")
            return rc, timed_out
        if not lane.wait_to_resume(wait, n):
            return rc, timed_out
        sep = (f"\n--- hippo: resume {n} of {of} of session {lane.session_id} after a "
               f"model-capacity error · {now_iso()} ---\n")
        raw.write(sep.encode())
        raw.flush()
        lane.tail.append(sep)  # the judge reads where one attempt ends and the next begins
        lane.announce(f"resumed: session {lane.session_id} (resume {n} of {of})")
        tail = ["resume", lane.session_id, CAPACITY_CONTINUE]


def pump_lane(child, lane, raw, deadline=None):
    """Read the lane's streams (Lane.streams: codex's stderr; agy's stdout and stderr) to their
    end — every line into the raw log (bytes, unmodified), every
    line through the lane's parser — while the compact stream keeps its cadence through
    codex's silences: a reader thread feeds a queue and this loop wakes twice a second. Stops
    LANE_DRAIN after codex exits even if a child it left behind still holds stderr open — and
    keeps writing to it: a cutoff checked only on a silent poll never fired for a child that
    logs every 0.2s, and held a batch lane until its timeout killed it (measured). What codex
    itself left in the pipe is one buffer, read in milliseconds.
    Returns whether `deadline` (monotonic) had to kill the lane."""
    lines = queue.Queue()

    def read(pipe):
        for line in iter(pipe.readline, b""):
            lines.put(line)
        lines.put(None)

    streams = lane.streams(child)
    for pipe in streams:
        threading.Thread(target=read, args=(pipe,), daemon=True).start()
    timed_out, exited_at, reading = False, None, len(streams)
    while True:
        try:
            line = lines.get(timeout=0.5)
        except queue.Empty:
            line = b""
        if line is None:
            reading -= 1
            if not reading:
                return timed_out
            line = b""
        if line:
            raw.write(line)
            lane.feed(line.decode("utf-8", errors="replace"))
        lane.tick()
        now = time.monotonic()
        if deadline is not None and not timed_out and now > deadline:
            timed_out = True
            lane.kill(signal.SIGKILL)
        if lane.overdue():
            lane.kill(signal.SIGKILL)
        if exited_at is None and child.poll() is not None:
            exited_at = now
        if exited_at is not None and now - exited_at > LANE_DRAIN:
            return timed_out


def tee_stdout(src, copy):
    """codex's stdout, passed through byte for byte and kept in `copy`: the agent's final
    message is the lane's report, and a lane launched through hippo:lane has no other reader
    for it. A reader of ours that went away costs the pass-through, never the copy."""
    dst = sys.stdout.buffer
    alive = True
    while True:
        chunk = src.read1(65536)
        if not chunk:
            return
        if alive:
            try:
                dst.write(chunk)
                dst.flush()
            except (BrokenPipeError, OSError):
                alive = False
        if copy is not None:
            try:
                copy.write(chunk)
                copy.flush()
            except (ValueError, OSError):  # closed under us: codex exited, a child of it did not
                return


# --- a lane's environment: no Claude session, and a khala name of its own (§3.6) -----------

# A Claude Code session's own variables: every CLAUDE_CODE_* (its id, messaging socket and
# token, bridge id, entrypoint, …), CLAUDECODE, CLAUDE_PID and CLAUDE_EFFORT (the effort of
# that session's current turn). Main's Bash calls carry them, and a codex lane is not that
# session: one that bound khala's Claude path with them would ring main's doorbell for its own
# mail. Nothing in hippo reads them inside a lane. Other CLAUDE_* names (CLAUDE_CONFIG_DIR,
# CLAUDE_PLUGIN_ROOT, …) are configuration, not the session: they pass.
CLAUDE_SESSION_PREFIX = "CLAUDE_CODE_"
CLAUDE_SESSION_VARS = ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT")
KHALA_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")  # khala's rule for a session or node name
KHALA_ADDRESS_RE = re.compile(r"([a-z0-9][a-z0-9-]*)@([a-z0-9][a-z0-9-]*)")
KHALA_RESERVED = frozenset(("conduit", "khala", "khala-gateway", "gateway", "operator", "user"))
KHALA_WHOAMI_TIMEOUT = 10  # seconds
KHALA_CODEX_SESSION = ".khala-codex-session"  # the name khala-codex binds a session in its cwd as
KHALA_LEDGER = ("khala", "khala_parent")  # what of a lane's identity rides its ev:dispatch row


def lane_env(base, khala=None):
    """A codex lane's environment: `base` without a Claude session's own variables and, when
    khala is installed, with the lane's identity — KHALA_SESSION, and KHALA_PARENT only when
    main's address is known (an inherited one names whoever launched main)."""
    env = {k: v for k, v in base.items()
           if not k.startswith(CLAUDE_SESSION_PREFIX) and k not in CLAUDE_SESSION_VARS}
    env.pop("HIPPO_KHALA_PARENT", None)
    if khala is not None:
        env.pop("KHALA_PARENT", None)
        env["KHALA_SESSION"] = khala["name"]
        if khala.get("khala_parent"):
            env["KHALA_PARENT"] = khala["khala_parent"]
            env["HIPPO_KHALA_PARENT"] = khala["khala_parent"]
    return env


def khala_letter_rule():
    """The capsule names only the parent this wrapper assigned, never an inherited address."""
    parent = os.environ.get("HIPPO_KHALA_PARENT", "")
    if os.environ.get("HIPPO_DISPATCH") and KHALA_ADDRESS_RE.fullmatch(parent):
        return (
            f"· khala: Write to your parent ({parent}) only when you need a decision or are "
            "blocked and cannot continue. Put progress and results in your report. The relay "
            "already tells your parent when the lane ends. Write to peers named in your brief "
            "as instructed."
        )
    return ""


def khala_name_ok(name):
    return bool(KHALA_NAME_RE.fullmatch(name or "")) and name not in KHALA_RESERVED


def khala_name(text):
    """`text` as a khala name — lowercased, every other character a `-`, runs collapsed, ends
    trimmed — or "" when nothing usable is left."""
    name = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return name if khala_name_ok(name) else ""


def khala_main(base):
    """None when khala is not on PATH — then a lane gets no identity and hippo does nothing
    khala-shaped. Otherwise (main's address, None), or (None, why not): `<identity>@<node>` as
    `khala whoami` prints it for the caller — the session that launches the lane. Never guessed:
    no directory name stands in for it."""
    khala = shutil.which("khala", path=base.get("PATH"))
    if khala is None:
        return None
    try:
        r = subprocess.run([khala, "whoami"], env=base, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=KHALA_WHOAMI_TIMEOUT)
    except subprocess.TimeoutExpired:
        return None, f"`khala whoami` did not answer in {KHALA_WHOAMI_TIMEOUT}s"
    except OSError as err:
        return None, f"`khala whoami` could not run ({err})"
    out = r.stdout.strip()
    if r.returncode != 0:
        said = one_line(r.stderr or r.stdout, 120) or "no output"
        return None, f"`khala whoami` exited {r.returncode} ({said})"
    if not KHALA_ADDRESS_RE.fullmatch(out):
        return None, f"`khala whoami` printed no <identity>@<node> ({one_line(out, 80)!r})"
    return out, None


def khala_records(ld):
    for p in ld.glob("d*.json") if ld is not None else ():
        rec = read_record(p)
        if rec and isinstance(rec.get("khala"), str):
            yield rec


def resumed_session(args):
    """The codex session id `args` resume (`… resume <session> …`), or None — they resume none,
    or name none (`resume --last`)."""
    at = codex_resume_at(args)
    if at is None:
        return None
    after = args[at + 1:]
    return next((a for i, a in enumerate(after) if not a.startswith("-")
                 and (i == 0 or after[i - 1] not in CODEX_VALUE_OPTIONS)), None)


def resumed_exec(hp, rest, label, ex):
    """A resume's exec label: the slots its own argv leaves `unset` taken from the lane whose
    session it resumes → (label, a stderr note or None).

    Measured (steno, 13 days on 1.17.1): 78 of 641 dispatches (12%) were resumes typed as
    `-- -C <dir> resume <session> "…"` — no `-m`, no effort — and recorded `codex/unset/unset`,
    which made PRIORS a `research × codex/unset/unset` row of n=61; every one of the 78 resumed a
    session another lane record of the project names with its model and effort. The model and
    effort codex resumes on are the session's own, so the resumed lane's are the honest
    label: from the newest record of that session that has the slot (`.hippo/lanes/`, kept a
    week), the model else from its `ev:usage` row (written from codex's banner). Argv still
    wins — a `-m` on the resume is what codex runs. Nothing found is said, not guessed.
    The same holds for a resumed agy conversation, read through its executor `ex`."""
    _, model, effort = label.split("/")
    sid = ex.session(rest)
    if "unset" not in (model, effort) or sid is None or hp is None:
        return label, None
    recs = sorted((r for r in session_records(hp, ex, sid) if isinstance(r.get("exec"), str)),
                  key=lambda r: r.get("started") or "", reverse=True)
    used = {r.get("id"): r.get("model") for r in read_ledger(hp)
            if r.get("ev") == "usage" and r.get("src") == "wrapper"} if recs else {}
    found = {}
    for r in recs:
        parts = r["exec"].split("/")
        slots = {"model": parts[1], "effort": parts[2]} if len(parts) == 3 else {}
        if slots.get("model") in (None, "unset") and used.get(r.get("id")):
            slots["model"] = used[r.get("id")]
        for k, v in slots.items():
            if v and v != "unset":
                found.setdefault(k, (v, r.get("id")))
    have = {"model": model, "effort": effort}
    taken = {k: found[k] for k in have if have[k] == "unset" and k in found}
    have.update({k: v for k, (v, _) in taken.items()})
    new = f"{ex.name}/{have['model']}/{have['effort']}"
    if not taken:
        return label, (f"no lane record of it names a model or effort — recorded as {label}; "
                       f"{ex.label_hint}")
    froms = ", ".join(sorted({d for _, d in taken.values()}))
    return new, f"exec {new}, taken from lane {froms}"


def resumed_labels(hp, rest, kind, scope, task, depth, ex):
    """A resume's kind, scope, task and depth: what its command line leaves out taken from the
    newest lane record of the session it resumes → (kind, scope, task, depth, a stderr note or
    None). The scope gets " (resumed)", as on the wrapper's own `resume:` line.

    Measured (one consumer, 2026-11-18): a resume typed as `-- -C <dir> resume <session> "…"`
    failed on a missing --scope — main's own restart checklist had dropped it — while the lane
    record of that session held the scope, the kind and the task. The record is the durable
    source: the `ev:dispatch` row holds the same labels but not the session id. Depth comes along
    for the same reason resume_command carries it: it is the session's, and HIPPO_DEPTH sets the
    re-delegation clause the session's capsule re-injects — a depth-1 lane resumed as depth 0
    would be told the opposite of its launch. The command line always wins. Not a resume, or no
    record of the session: a missing --kind/--scope stays the usage error, never a guess."""
    sid = ex.session(rest)
    recs = session_records(hp, ex, sid)
    rec = max(recs, key=lambda r: r.get("started") or "") if recs else {}
    taken = {}
    if rec:  # a lane record always holds kind and scope (Lane.__init__)
        if not kind:
            kind = taken["kind"] = rec["kind"]
        if not scope:
            s = rec["scope"]
            scope = taken["scope"] = s if s.endswith(" (resumed)") else f"{s} (resumed)"
        if not task and rec.get("task"):
            task = taken["task"] = rec["task"]
        if depth is None and rec.get("depth"):
            depth = taken["depth"] = rec["depth"]
    if not kind or not scope:
        if sid is None:
            die(DISPATCH_USAGE, 2)
        die(f"dispatch: --kind and --scope are required — no lane record of session {sid} to "
            f"take them from\n{DISPATCH_USAGE}", 2)
    if not taken:
        return kind, scope, task, depth or 0, None
    said = ", ".join(f"{k} {shlex.quote(str(v)) if k == 'scope' else v}" for k, v in taken.items())
    return kind, scope, task, depth or 0, f"{said}, taken from lane {rec.get('id')}"


def khala_resumed(ld, args, ex):
    """The name of the lane whose session `args` resume (codex: `… resume <session> …`), off
    that lane's record — None when they resume none, or no record of it names one."""
    sid = ex.session(args)
    recs = [r for r in khala_records(ld) if sid and r.get("codex_session") == sid
            and lane_executor(r) is ex]
    name = max(recs, key=lambda r: r.get("started") or "")["khala"].split("@")[0] if recs else ""
    return name if khala_name_ok(name) else None


@contextlib.contextmanager
def lanes_claim(ld):
    """An flock on .hippo/lanes/ itself — no lock file a prune could take away — across the
    processes and threads that start lanes on this checkout (an flock is per open file)."""
    if ld is None:
        yield
        return
    fd = os.open(ld, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def khala_session_file(workdir, name):
    """`<workdir>/.khala-codex-session` = `name`, so a resume of the lane's session binds the
    same name — only in a lane's own worktree (`.claude/worktrees/<w>/…`): the main checkout's
    file is main's — and the file kept out of the lane's commits (khala_exclude). → notes: the
    file holds another name (never overwritten), or it or the exclude could not be written."""
    d = Path(workdir).resolve()
    parts = d.parts
    if not d.is_dir() or not any(parts[i:i + 2] == (".claude", "worktrees")
                                 for i in range(len(parts) - 2)):
        return []
    p, notes = d / KHALA_CODEX_SESSION, []
    try:
        with open(p, "x", encoding="utf-8") as f:
            f.write(name + "\n")
    except FileExistsError:
        held = _read_text(p)
        if held is None or held.splitlines() != [name]:
            notes.append(f"{p} names {one_line(held, 40)!r}, not {name} — left as it is")
    except OSError as err:
        return [f"{p} not written ({err})"]
    note = khala_exclude(d)
    return notes + [note] if note else notes


def khala_exclude(workdir):
    """The exact line `.khala-codex-session` in the repository's own `info/exclude` — shared by
    all its worktrees, untracked — so a lane's `git add -A` never commits the file; the tracked
    .gitignore is the project's and is never touched. → a note when it could not be added, else
    None (outside a git repository nothing can commit it)."""
    try:
        r = subprocess.run(["git", "-C", str(workdir), "rev-parse", "--git-common-dir"],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as err:
        return (f"info/exclude not checked ({err}) — a lane's commit could carry "
                f"{KHALA_CODEX_SESSION}")
    if r.returncode != 0:
        return None
    p = Path(workdir) / r.stdout.strip() / "info" / "exclude"  # relative to workdir, or absolute
    try:
        text = p.read_text(encoding="utf-8") if p.exists() else ""
        if KHALA_CODEX_SESSION not in text.splitlines():
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as f:
                f.write(("\n" if text and not text.endswith("\n") else "") + KHALA_CODEX_SESSION
                        + "\n")
    except OSError as err:
        return f"{p} not updated ({err}) — a lane's commit could carry {KHALA_CODEX_SESSION}"
    return None


def khala_lane(main, base, did, task, args, workdir, ld, ex=None):
    """The lane's khala identity (§3.6) — {name, khala, khala_parent, khala_note, why} — or None
    when khala is not on PATH (`main`, from khala_main). The name, the first that applies:
      - the caller's choice: an inherited KHALA_SESSION that is a usable name and not main's
        own. One equal to main's, or not provably different because main's address is
        unknown, is never taken — a lane must never answer as main;
      - a resume's: the name on the record of the lane whose session it resumes, as it was;
      - the slug of `--task <type>/<slug>` (khala_name), else `lane-<8 hex of the dispatch id>`.
    Any but a resume's gets `-2`, `-3`, … while main or a lane this checkout's records show
    running holds it: a batch's lanes share one environment, and two running lanes never share
    a name. Chosen under lanes_claim and claimed by the lane's record, written before the lock
    goes — so lanes starting together, in one batch or in separate processes, never collide.
    `ex` is the lane's executor (codex when not given): it reads which session `args` resume,
    and only a codex lane gets `.khala-codex-session`."""
    if main is None:
        return None
    ex = ex or CodexExec
    address, why = main
    me, _, node = (address or "").partition("@")
    held, notes = base.get("KHALA_SESSION") or "", []
    chosen = held if khala_name_ok(held) and me and held != me else ""
    if held and not khala_name_ok(held):
        notes.append(f"KHALA_SESSION={held!r} is no khala name — replaced")
    elif held and not me:
        notes.append(f"KHALA_SESSION={held} may be main's own name (main's address is "
                     "unknown) — replaced")
    with lanes_claim(ld):
        name = None if chosen else khala_resumed(ld, args, ex)
        if name is None:
            stem = chosen or khala_name(task.split("/", 1)[-1]) or f"lane-{did[1:9]}"
            taken = {me} | {r["khala"].split("@")[0] for r in khala_records(ld)
                            if watch_state(r) == "running"}
            name, n = stem, 1
            while name in taken:
                n += 1
                name = f"{stem}-{n}"
        kh = {"name": name, "khala": f"{name}@{node}" if node else name, "why": why}
        if address:
            kh["khala_parent"] = address
        if ld is not None:
            try:
                write_durable(ld / f"{did}.json", json.dumps(
                    {"id": did, "pid": os.getpid(), "started": now_iso(), "khala": kh["khala"]}))
            except OSError:
                pass  # the lane's own record makes the sound (Lane.write)
        # Under the lock too: lanes of one repository append to one info/exclude.
        for note in khala_session_file(workdir, name) if ex.session_file else ():
            print(f"dispatch: {note}", file=sys.stderr)
            notes.append(note)
    if why:
        notes.append(f"no KHALA_PARENT: {why}")
    if notes:
        kh["khala_note"] = "; ".join(notes)
    return kh


def khala_fields(kh, keys=(*KHALA_LEDGER, "khala_note")):
    """What of a lane's identity goes on record: its lane record by default, `KHALA_LEDGER` for
    its ev:dispatch row — {} without one."""
    return {k: kh[k] for k in keys if k in kh} if kh else {}


def khala_said(kh):
    """The launch line's text: the lane's address and its parent's, or why it has none."""
    return f"khala: {kh['khala']} · " + (f"parent {kh['khala_parent']}" if kh.get("khala_parent")
                                         else f"no parent — {kh['why']}")

# --- the agy executor: Google's Antigravity CLI as a lane (DESIGN §3.6) -----------------------

# Measured on agy 1.5.22 (macOS, 2026-12-03); every shape below is from a real run.
AGY_EFFORTS = ("low", "medium", "high", "xhigh", "max")  # `--effort`, and a model slug's suffix
# The flags of `agy --help` that take a value: `--flag value` or `--flag=value`. Go's flag
# package reads `-flag` and `--flag` as one, so names are kept without their dashes.
AGY_VALUE_FLAGS = frozenset((
    "add-dir", "agent", "conversation", "r", "resume", "effort", "input-format", "i",
    "prompt-interactive", "json-schema", "log-file", "mode", "model", "output-format", "p",
    "print", "prompt", "print-timeout", "project", "settings"))
AGY_PROMPT = ("p", "print", "prompt")
AGY_SESSION = ("r", "resume", "conversation")
AGY_CONTINUE = ("c", "continue")  # the most recent conversation: a resume that names none
# The wrapper's own: it reads `--output-format stream-json`, and stdin is closed.
AGY_OWNED = ("output-format", "input-format", "i", "prompt-interactive")
# How `run_command` reports a command's end, ahead of the output itself.
AGY_EXIT_RE = re.compile(r"^Command exited with code (-?\d+)", re.M)
AGY_OUTPUT_MARK = "Command output:\n"
AGY_EXCERPT_CHARS = 600  # of one tool's output in what triage reads


def agy_flags(args):
    """agy's arguments as [(name, value or None, its tokens)] — or ValueError, on a token that
    is no flag where one is due: agy lanes take their prompt in `-p`, and a bare word would be
    read by agy as the end of its flags. A leading `-C <dir>` is the wrapper's (name `C`)."""
    out, i = [], 0
    while i < len(args):
        a = args[i]
        name, eq, val = a.lstrip("-").partition("=")
        if not a.startswith("-") or not name or len(a) - len(a.lstrip("-")) > 2:
            raise ValueError(
                f"unexpected argument {one_line(a, 60)!r} — an agy lane's arguments are flags "
                "(the prompt in -p); give a flag this wrapper does not know its value as "
                "--flag=value")
        if name == "C" and i:
            raise ValueError("-C must come first: `-- -C <dir> …` is the wrapper's (agy has no "
                             "such flag; a batch entry names its directory in `cwd`)")
        if eq:
            out.append((name, val, [a]))
        elif name in AGY_VALUE_FLAGS or name == "C":
            if i + 1 >= len(args):
                raise ValueError(f"{a} has no value")
            out.append((name, args[i + 1], args[i:i + 2]))
            i += 1
        else:
            out.append((name, None, [a]))
        i += 1
    return out


def agy_value(flags, names):
    """The value agy would use of the flags `names`: the last one given, or None."""
    return next((v for n, v, _ in reversed(flags) if n in names), None)


def agy_model(slug):
    """(model, effort) of a model slug: `gemini-4-hydrogen-low` is `gemini-4-hydrogen` at
    `low` — agy lists its models with the effort in the slug and takes the base slug with
    `--effort` as well. A suffix that is not one of agy's efforts is part of the name."""
    base, _, tail = slug.rpartition("-")
    return (base, tail) if base and tail in AGY_EFFORTS else (slug, "")


def agy_problem(rest):
    """Why these arguments cannot be an agy lane → one line, or None."""
    try:
        flags = agy_flags(rest)
    except ValueError as err:
        return str(err)
    for name, _, tokens in flags:
        if name in AGY_OWNED:
            return (f"{tokens[0]} is not the caller's on an agy lane — the wrapper runs agy "
                    "with --output-format stream-json and stdin closed, and reads that stream")
    prompts = [v for n, v, _ in flags if n in AGY_PROMPT]
    if len(prompts) != 1 or not prompts[0]:
        return ("an agy lane takes one prompt, in -p / --print / --prompt — "
                + (f"{len(prompts)} given" if len(prompts) != 1 else "it is empty"))
    baked, effort = agy_model(agy_value(flags, ("model",)) or "")[1], agy_value(flags, ("effort",))
    if baked and effort and baked != effort:  # agy refuses the pair (measured): said before a launch
        return f"--model …-{baked} conflicts with --effort {effort}"
    return None


def agy_label(rest):
    """agy/<model>/<effort> from agy's own flags: `--effort`, else the effort in the slug, else
    `unset` — agy reports no default for either."""
    flags = agy_flags(rest)
    model, baked = agy_model(agy_value(flags, ("model",)) or "")
    effort = agy_value(flags, ("effort",)) or baked
    return f"agy/{model or 'unset'}/{effort or 'unset'}"


def agy_workdir(rest, cwd):
    """Where the lane works: the leading `-C <dir>`, resolved against `cwd`, else `cwd`."""
    flags = agy_flags(rest)
    return Path(cwd) / flags[0][1] if flags and flags[0][0] == "C" else Path(cwd)


def agy_resume_args(rest, cwd):
    """The arguments a resume of this lane's conversation starts from: its own, less the prompt
    and any conversation it was itself resuming, behind an absolute `-C <dir>`."""
    drop = (*AGY_PROMPT, *AGY_SESSION, *AGY_CONTINUE, "C")
    return ["-C", str(agy_workdir(rest, cwd).absolute()),
            *(t for n, _, tokens in agy_flags(rest) if n not in drop for t in tokens)]


def agy_argv(rest):
    """The command the wrapper runs for the caller's arguments: the stream format it reads, and
    the prompt as `--print=<prompt>` — the one form a prompt opening with `---` frontmatter or
    `-m ` survives (as `-p`'s next argument it was "bad flag syntax", measured)."""
    flags = agy_flags(rest)
    keep = [t for n, _, tokens in flags if n not in (*AGY_PROMPT, "C") for t in tokens]
    return ["agy", *keep, "--output-format", "stream-json",
            f"--print={agy_value(flags, AGY_PROMPT)}"]


def _agy_event(line):
    """One line of agy's stream as an event, or None — stderr text, or not JSON at all."""
    try:
        ev = json.loads(line)
    except ValueError:
        return None
    return ev if isinstance(ev, dict) else None


def _agy_tool(step):
    """(tool name, its parameters, its output so far) of a `tool` step."""
    info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
    params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
    return (str(step.get("tool_name") or info.get("name") or "tool"), params,
            str(info.get("output") or ""))


def _agy_target(params):
    """A tool's parameters on one line: the path it writes, the query it runs."""
    return " ".join(str(v) for v in params.values() if isinstance(v, (str, int, float)))


def agy_excerpt(text, limit=None):
    """What triage reads of an agy lane's raw log in place of a stderr tail: agy's stderr lines,
    each finished tool with the end of its output, and an ERROR result's text — never the JSON."""
    keep, errors = [], set()
    for ln in text.splitlines():
        ev = _agy_event(ln)
        if ev is None:
            if ln.strip() and ln.rstrip() not in errors:
                keep.append(ln.rstrip())
            continue
        step, result = ev.get("step_update"), ev.get("result")
        if (isinstance(step, dict) and step.get("step_type") == "tool"
                and step.get("state") == "DONE"):
            name, params, out = _agy_tool(step)
            keep.append(f"{name}: {one_line(_agy_target(params), 200)}")
            if out.strip():
                keep.append(out.strip()[-AGY_EXCERPT_CHARS:])
        elif isinstance(result, dict) and result.get("status") != "SUCCESS":
            err = f"error: {result.get('error') or result.get('status')}"
            if err not in "\n".join(keep):  # agy prints the same lines on stderr, either first
                keep.append(err)
                errors.update(err.splitlines())
    return "\n".join(keep)[-(limit or TRIAGE_STDERR_TAIL):]


class AgyLane(Lane):
    """An agy lane as its wrapper sees it (§3.6, "The agy executor"): the same record, compact
    stream and item rows as a codex lane, read off agy's `--output-format stream-json` — one
    JSON event a line on stdout — instead of codex's stderr grammar. agy's stderr (empty on
    success, `error: …` on a failure) is read with it, line by line into the same raw log.

    What differs from a codex lane is what agy gives: the final message arrives inside the
    `result` event, so the wrapper extracts the report (`response`, `deliver`) rather than
    passing stdout through; usage is in the stream, per model call; and there is no capacity
    signature on record, so `capacity` never turns true and the lane has one attempt. The
    record keeps the field names codex lanes wrote first — `codex_session` holds the
    conversation id, `codex_args` the arguments a resume starts from — and its `exec` slot
    (`agy/…`) says whose they are."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.tools = {}  # step_index → item number of a tool still running
        self.texts = {}  # step_index → an agent message so far (it arrives in small deltas)
        self.spent = {}  # step_index → the usage of one finished model call
        self.error = None  # an ERROR result's text
        self.stderr = []  # agy's first stderr lines: the only word of a run that died early

    def streams(self, child):
        return (child.stdout, child.stderr)

    def feed(self, line):
        self.tail.append(line)
        ev = _agy_event(line)
        if ev is None:
            if line.strip() and len(self.stderr) < 20:
                self.stderr.append(line.strip())
            return
        kind = ev.get("event")
        body = ev.get(kind) if isinstance(kind, str) and isinstance(ev.get(kind), dict) else {}
        if kind == "init":
            self.model = agy_model(str(body.get("model") or ""))[0]  # a resume's init names none
            self.session(ev.get("conversation_id"))
        elif kind == "step_update":
            self.step(body)
        elif kind == "result":
            self.session(body.get("conversation_id"))
            if body.get("status") == "SUCCESS":
                self.response = str(body.get("response") or "")
            else:  # never a report: the lane's end, said as what it is
                self.error = str(body.get("error") or body.get("status") or "no status")
                self._event(f"error: {one_line(self.error, LANE_SAID_CHARS)}")

    def session(self, sid):
        if sid and not self.session_id:
            self.session_id = self.rec["codex_session"] = str(sid)
            self._event(f"started: {self.model or 'agy'} · session {self.session_id}")

    def step(self, step):
        i, done = step.get("step_index"), step.get("state") == "DONE"
        if isinstance(step.get("usage"), dict):
            self.spent[i] = step["usage"]
        if step.get("step_type") == "agent_response":
            self.texts[i] = self.texts.get(i, "") + str(step.get("text_delta") or "")
            if done:
                self.said(i)
        elif step.get("step_type") == "tool":
            name, params, out = _agy_tool(step)
            if i not in self.tools:
                self.items.n += 1
                self.tools[i] = self.items.n
                target = _agy_target(params)
                if name == "run_command":
                    self.rec["cmds"] += 1
                    self._event(f"exec: {one_line(target, LANE_EXEC_CHARS)}")
                else:
                    self._event(f"{name}: {one_line(target, LANE_EXEC_CHARS)}")
                    target = f"{name} {target}".strip()
                self.items.write({"k": "exec", "n": self.tools[i], "cmd": cut_middle(target)})
            if done:
                head, mark, body = out.partition(AGY_OUTPUT_MARK)
                rc = AGY_EXIT_RE.search(head) if name == "run_command" else None
                text = (body if mark else out).replace("\r\n", "\n").strip("\n")
                self.items.write({
                    "k": "done", "n": self.tools.pop(i), "rc": int(rc.group(1)) if rc else None,
                    "ms": int(float(step.get("duration_seconds") or 0) * 1000),
                    "out": cut_middle(text), "lines": len(text.splitlines())})

    def said(self, i):
        """An agent message, whole: one row and one compact line, never one per delta."""
        text = self.texts.pop(i, "").strip()
        if text:
            self.items.write({"k": "said", "text": cut_middle(text)})
            self._event(f"said: {first_sentence(text)}")

    def usage(self):
        """What this run spent: the sum of its model calls' usage. Not the `result` event's —
        that one counts the whole conversation, so a resume would be billed its first turn
        again (measured: 19,454 input after a 9,863 first turn and a 9,591 second) — and a
        fresh run's steps add up to its result exactly. agy's `input_tokens` leave cache reads
        out and `output_tokens` hold the thinking tokens, so they map onto the ledger's fields
        (§3.2: `tin` includes cache reads) as below. No call finished → None."""
        if not self.spent:
            return None
        try:
            fresh, cached, out = (sum(int(u.get(k) or 0) for u in self.spent.values()) for k in
                                  ("input_tokens", "cache_read_tokens", "output_tokens"))
        except (TypeError, ValueError) as err:
            print(f"dispatch: agy usage not read ({err}) — no usage row", file=sys.stderr)
            return None
        u = {"tokens": fresh + cached + out, "tin": fresh + cached, "tcached": cached,
             "tout": out}
        model = self.model or self.rec["exec"].split("/")[1]
        if model and model != "unset":
            u["model"] = model
        return u

    def excerpt(self):
        return agy_excerpt("".join(self.tail))

    def deliver(self, *sinks):
        """The final message, to each open binary file given: the wrapper's own stdout, the
        lane's report. An ERROR result delivers nothing. A reader that went away costs its
        copy only (tee_stdout)."""
        for f in sinks:
            if f is not None and self.response is not None:
                try:
                    f.write(self.response.encode())
                    f.flush()
                except (ValueError, OSError):
                    pass

    def finish(self, rc, status):
        for i in list(self.texts):  # a message a stop cut short
            self.said(i)
        if rc and self.error is None and self.stderr:  # agy died before any result event
            self._event(f"error: {one_line(self.stderr[0], LANE_SAID_CHARS)}")
        super().finish(rc, status)


class CodexExec:
    """`codex exec` as a lane's executor — the first one, and the default. An executor is this
    much: its name on the exec axis, the Lane that reads its stream, and its argv grammar (the
    label, the session a resume names, where the prompt and the working root are)."""
    name = "codex"
    lane = Lane
    ladder = True  # the price sheet's tiers and the plan's suggestions are about its models
    # stdout is the agent's own output: passed through and kept as the report, and the final
    # message alone is asked for in a file (`--output-last-message`) when the judge reads it.
    stdout_report = True
    session_file = True  # khala-codex binds a resumed session by .khala-codex-session
    label_hint = "pass -m and -c model_reasoning_effort=… to label it"

    @staticmethod
    def problem(rest):
        return None  # codex's grammar is codex's to refuse

    @staticmethod
    def label(rest):
        return exec_label(rest)

    @staticmethod
    def session(rest):
        return resumed_session(rest)

    @staticmethod
    def resuming(rest):
        return codex_resume_at(rest[:-1]) is not None

    @staticmethod
    def brief(rest):
        return prompt_of(rest)

    @staticmethod
    def workdir(rest, cwd):
        return lane_dir(rest, cwd)

    @staticmethod
    def resume_args(rest, cwd):
        return codex_resume_args(rest, cwd)

    @staticmethod
    def resume_tail(sid):
        return ["resume", sid]

    @staticmethod
    def entry_args(en):
        """A batch entry's launch shape (prompt always last, behind `--`: a brief opening with
        `---` frontmatter or `-m ` is otherwise argv, not prompt)."""
        return ["-m", en["model"], "-c", f"model_reasoning_effort={en['effort']}", *en["args"],
                "--", en["prompt"]]

    @staticmethod
    def excerpt(text, limit=None):
        return strip_codex_noise(text, limit or TRIAGE_STDERR_TAIL)

    @staticmethod
    def popen(rest, env, cwd, stdout):
        """stdout is the agent's own output — the report — and goes where the caller says."""
        return subprocess.Popen(["codex", "exec", *rest], stdin=subprocess.DEVNULL, stdout=stdout,
                                stderr=subprocess.PIPE, env=env, cwd=cwd, start_new_session=True)


class AgyExec:
    """`agy` (Antigravity CLI) as a lane's executor (§3.6, "The agy executor")."""
    name = "agy"
    lane = AgyLane
    # Its usage is priced off the sheet's gemini rows, but the plan's ladder is codex's
    # (price_ladder reads the gpt rows): nothing suggests an agy model, and none may be unset.
    ladder = False
    stdout_report = False  # stdout is the event stream; the report is extracted (AgyLane)
    session_file = False
    label_hint = "pass --model and --effort to label it"
    problem = staticmethod(agy_problem)
    label = staticmethod(agy_label)
    workdir = staticmethod(agy_workdir)
    resume_args = staticmethod(agy_resume_args)

    @staticmethod
    def session(rest):
        return agy_value(agy_flags(rest), AGY_SESSION)

    @staticmethod
    def resuming(rest):
        return any(n in (*AGY_SESSION, *AGY_CONTINUE) for n, _, _ in agy_flags(rest))

    @staticmethod
    def brief(rest):
        return agy_value(agy_flags(rest), AGY_PROMPT)

    @staticmethod
    def resume_tail(sid):
        return ["--conversation", sid, "-p"]

    @staticmethod
    def entry_args(en):
        return ["--model", en["model"], "--effort", en["effort"], *en["args"],
                f"--print={en['prompt']}"]

    @staticmethod
    def excerpt(text, limit=None):
        return agy_excerpt(text, limit or TRIAGE_STDERR_TAIL)

    @staticmethod
    def popen(rest, env, cwd, stdout):
        """Both pipes are the wrapper's to read (AgyLane.streams); `stdout` is not agy's to
        write — the report is extracted and delivered after. agy has no working-directory
        flag, so the leading `-C <dir>` becomes the child's cwd."""
        return subprocess.Popen(agy_argv(rest), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=env,
                                cwd=agy_workdir(rest, cwd or Path.cwd()), start_new_session=True)


# The executors `hippo dispatch` can run a lane on — single (`--executor`) and batch (the
# manifest's `executor`). Not the ledger vocabulary: EXECUTORS also names what only the scribe sees.
LANE_EXECUTORS = {"codex": CodexExec, "agy": AgyExec}


def lane_executor(rec):
    """Whose lane a record is: the first slot of its `exec`. A record with any other — none at
    all, on one written before there was a second executor — is codex's."""
    return LANE_EXECUTORS.get(str(rec.get("exec") or "").split("/")[0], CodexExec)


def session_records(hp, ex, sid):
    """The lane records of `ex` whose session is `sid` (`.hippo/lanes/`, kept a week)."""
    if not sid or hp is None:
        return []
    return [r for p in (hp / "lanes").glob("d*.json") if (r := read_record(p))
            and r.get("codex_session") == sid and lane_executor(r) is ex]


def run_dispatch(argv):
    """DESIGN §3.6. A failed record never blocks the launch — this surface's real job is running
    the executor (codex, or agy with `--executor agy`: LANE_EXECUTORS) and the ledger is a side
    effect. But a lost record always makes a sound."""
    # After a `--` every token belongs to the executor — a --batch there is not ours to read.
    head = argv[: argv.index("--")] if "--" in argv else argv
    if "--batch" in head:
        return run_batch(argv)
    if "--watch" in head:
        return run_watch(argv)
    kind, scope, task, depth, fast, rest, ex = split_dispatch_argv(argv)
    problem = ex.problem(rest) or (
        "--fast is codex's service tier" if fast and ex is not CodexExec else None)
    if problem:
        die(f"dispatch: {problem}\n{DISPATCH_USAGE}", 2)
    hp = find_hippo()
    kind, scope, task, depth, labels_note = resumed_labels(hp, rest, kind, scope, task, depth,
                                                           ex)
    if fast:
        # Prepended, so a caller's own -c service_tier=… later in argv still wins (codex takes
        # the last -c for a key). exec_label never reads it: the tier is a launch condition,
        # not a routing identity, and the exec axis stays codex/model/effort.
        rest = ["-c", 'service_tier="fast"', *rest]
    did = "d" + os.urandom(16).hex()
    # A launch from inside a lane is a child: record who spawned it (§9.5 — an unintended
    # depth-2 becomes an event in the ledger, not a prohibition nobody can check).
    parent = os.environ.get("HIPPO_DISPATCH", "")
    exec_, exec_note = resumed_exec(hp, rest, ex.label(rest), ex)
    if labels_note or exec_note:  # one line for what a resume took from its lane
        said = "; ".join(n for n in (labels_note, exec_note) if n)
        print(f"dispatch: resume of session {ex.session(rest)}: {said}", file=sys.stderr)
    check_fanout(hp, parent, exec_.split("/")[1])
    # The lane's files (§3.6): the executor's raw stream, the report and the record,
    # written before the id is printed so a watcher never races the record into existence.
    # With no .hippo/ there is no record and the raw log goes to a temp file the last line names.
    ld = lanes_dir_or_note(hp) if hp is not None else None
    # Its khala name, claimed by its record before the ledger row names it.
    workdir = ex.workdir(rest, Path.cwd())
    kh = khala_lane(khala_main(os.environ), os.environ, did, task, rest, workdir, ld, ex)
    bad = "no .hippo/"
    if hp is None:
        print("dispatch: no .hippo/ — skipping the dispatch record", file=sys.stderr)
    else:
        e = {"ev": "dispatch", "id": did, "kind": kind, "exec": exec_, "scope": scope,
             "depth": depth}
        if task:
            e["task"] = task
        if parent:
            e["parent"] = parent
        e.update(khala_fields(kh, KHALA_LEDGER))
        bad = validate_event(e)
        if bad:
            print(f"dispatch: record failed ({bad}) — the delegation proceeds anyway", file=sys.stderr)
        else:
            # The ledger line goes to stderr: stdout's first line belongs to the dispatch id (§3.6).
            print(json.dumps(append_event(hp, e, src="wrapper"), ensure_ascii=False), file=sys.stderr)
    if ld is not None:
        log, report_copy, record = ld / f"{did}.log", ld / f"{did}.out", ld / f"{did}.json"
    else:
        fd, name = tempfile.mkstemp(prefix=f"hippo-{did}-", suffix=".log")
        os.close(fd)
        log, report_copy, record = Path(name), None, None
    lane = ex.lane(did, scope, exec_, record, log, report_copy, kind, task, depth,
                   ex.resume_args(rest, Path.cwd()), khala=kh)
    print(f"dispatch:{did}", flush=True)
    if kh:
        lane.say(khala_said(kh))
    # The lane inherits its own dispatch id (§9.2): every hippo write it makes arrives as
    # src=executor, and `log outcome` needs no --ref. Set even when the record failed — the
    # id was printed and is the lane's name either way. HIPPO_DEPTH indexes the
    # re-delegation clause the lane's capsule will carry (§9.5).
    os.environ["HIPPO_DISPATCH"] = did
    os.environ["HIPPO_DEPTH"] = str(depth)
    if hp is not None:
        os.environ["HIPPO_DIR"] = str(hp)
    os.environ["PATH"] = lane_path()
    env = lane_env(os.environ, kh)
    # The judge, when there is one (§3.6): notes about the brief before the launch, and the
    # lane's final message — captured to a file, so stdout stays untouched — for triage after.
    on = jev_backend(hp) != "off"
    brief, report, own_report = None, None, False
    if on:
        # A dispatch that resumes a session (a `resume:` line) ends on a continuation, not the
        # task — that is in the session. No brief, then: no notes priced on the continuation,
        # and a triage that reads none rather than the wrong text (prompt_of).
        brief = None if ex.resuming(rest) else ex.brief(rest)
        if brief is not None:
            dispatch_launch_notes(hp, kind, scope, brief, rest, ex)
        # codex's final message is asked for in a file; agy's is in its stream (AgyLane).
        report = output_last_message(rest) if ex.stdout_report else None
        if report is None and ex.stdout_report:
            fd, name = tempfile.mkstemp(prefix="hippo-report-", suffix=".txt")
            os.close(fd)
            # Prepended like --fast: an exec-level option, ahead of any subcommand codex takes.
            report, own_report, rest = Path(name), True, ["--output-last-message", name, *rest]
    # A pass-through, not an exec (§9.6): the wrapper stays alive to observe the lane. codex's
    # banner, per-command trace and "tokens used" footer ride *stderr* (measured, 0.144.6 and
    # 0.156.1) and run to megabytes, so stderr goes whole to the raw log and the shell gets the
    # compact stream instead; stdout passes through byte for byte and is kept as the report.
    # The wrapper interprets nothing bound for codex. stdin closed: left open, codex exec
    # blocks. An agy lane's two streams are both the wrapper's to read (AgyExec.popen), and its
    # report is delivered from the stream's last event. A session of its own, so the lane's signal is the wrapper's to forward — from
    # here on, not before: a signal during the launch notes takes its default action, rather
    # than being swallowed while codex starts anyway only to be killed.
    for s in LANE_SIGNALS:
        signal.signal(s, lambda signum, _frame: lane.stop(signum))
    capture = rest[:2] if own_report else []
    with log.open("wb") as raw:

        def run_once(tail):
            if tail is not None and own_report:
                report.write_bytes(b"")  # the last attempt's message, never an earlier one's
            argv = rest if tail is None else [*capture, *lane.rec["codex_args"], *tail]
            try:
                child = ex.popen(argv, env, None, subprocess.PIPE)
            except OSError as err:
                print(f"dispatch: could not run {ex.name}: {err}", file=sys.stderr)
                raw.write(f"could not run {ex.name}: {err}\n".encode())
                return 127, False
            lane.launched(child.pid)
            with contextlib.ExitStack() as files:
                copy = files.enter_context(report_copy.open("wb")) if report_copy else None
                if not ex.stdout_report:
                    pump_lane(child, lane, raw)
                    rc = child.wait()
                    lane.deliver(sys.stdout.buffer, copy)
                    return rc, False
                tee = threading.Thread(target=tee_stdout, args=(child.stdout, copy), daemon=True)
                tee.start()
                pump_lane(child, lane, raw)
                rc = child.wait()
                tee.join(timeout=LANE_DRAIN)
            return rc, False

        rc, _ = run_lane(lane, run_once, raw, lane.rec.get("codex_args"))
    status = "killed" if lane.signal is not None else "exited"
    lane.finish(rc, status)
    usage = lane.usage()
    if bad is None and usage is not None:
        append_event(hp, {"ev": "usage", "ref": did, **usage}, src="wrapper")
    how = f"killed by {lane.rec['signal']}" if lane.signal is not None else "exited"
    tokens = f" · {usage['tokens']:,} tokens" if usage else ""
    lane.say(f"{how} rc={rc} · {lane.rec['cmds']} cmds{tokens} · raw log {log}")
    t = None
    if on:
        exit_ = {"rc": rc, "check_rc": None}
        state = triage_state(scope, kind, brief, exit_,
                             executor_claims(read_ledger(hp)).get(did) if hp else None,
                             (_read_text(report) if report else lane.response) or None,
                             lane.excerpt(), None, workdir)
        t = triage(hp, state, exit_, did if bad is None else None)
        print(f"dispatch: {triage_line(t)}" if t["route"] else
              f"dispatch: no triage — the judge did not answer ({t['jev']['reason']})",
              file=sys.stderr)
        if own_report:
            report.unlink(missing_ok=True)
    lane.close(t)
    cmd = resume_command(lane.rec)
    if cmd:  # last: what main runs to go on from here, read off the record as --watch reads it
        print(f"resume: {cmd}", file=sys.stderr)
    sys.exit(128 + lane.signal if lane.signal is not None else rc)


WATCH_FOR = 540  # seconds: under the Bash tool's 600s ceiling, so one call never outlives it
# A lane launched through `--entry` is relayed from inside a Workflow, where nothing hippo prints
# draws a row (the subagentStatusLine was not run for a Workflow's agents — measured, 2026-10-01;
# whether AgentRow is raised for them is unmeasured)
# and the relay's own tool results are the only live view: one a minute, at ~$0.005 a call.
WATCH_FOR_WORKFLOW = 60
WATCH_POLL = 1.0
WATCH_RUNNING = 3  # exit status while the lane runs on; 0 once it ended, 2 for no such lane
WATCH_USAGE = "usage: hippo dispatch --watch <dispatch-id|batch-id> [--for SECONDS]"
# A batch's harvest up to this many lines is printed by --watch; a longer one is named by path.
# The relay copies its last call's output into its reply verbatim, so a 222-row table would be
# paid again as relay output tokens and copied by a model — the file costs nothing to name.
HARVEST_INLINE_LINES = 40
SAFE_ID_RE = re.compile(r"[A-Za-z0-9_-]+")  # an id that is a filename and nothing else


def parse_watch_argv(argv):
    """→ (id, seconds or None). None leaves the window to the record (watch_window)."""
    did, secs, i = None, None, 0
    while i < len(argv):
        a = argv[i]
        if a in ("--watch", "--for") and i + 1 < len(argv):
            val, i = argv[i + 1], i + 2
        elif a.split("=", 1)[0] in ("--watch", "--for") and "=" in a:
            a, val = a.split("=", 1)
            i += 1
        else:
            die(f"dispatch --watch: unexpected argument {a!r}\n{WATCH_USAGE}", 2)
        if a == "--watch":
            did = val.removeprefix("dispatch:").removeprefix("batch:")
            continue
        try:
            secs = float(val)
        except ValueError:
            secs = -1.0
        if secs < 0:
            die(f"dispatch --watch: --for takes seconds, 0 or more: {val!r}\n{WATCH_USAGE}", 2)
    if not did or not SAFE_ID_RE.fullmatch(did):
        die(f"dispatch --watch: an id is required, as printed on `dispatch:<id>` or "
            f"`batch:<id>`\n{WATCH_USAGE}", 2)
    return did, secs


def watch_window(rec):
    """How long one --watch call blocks when `--for` does not say: a minute for a lane the
    Workflow face launched (its relay's tool results are its only live view), nine minutes
    otherwise (a plain agent row is drawn by hooks/lane_row.ts, so its relay need not poll)."""
    return WATCH_FOR_WORKFLOW if rec.get("face") == "workflow" else WATCH_FOR


def pid_alive(pid):
    if not isinstance(pid, int) or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def watch_state(rec):
    """ended | running | lost. `ended` is the wrapper's last write (Lane.close), and a wrapper
    that died after recording its status — SIGKILLed before codex exited, or while the judge
    was still reading — has ended too; one that recorded nothing and is gone is lost. A batch
    record reads the same way."""
    if rec.get("ended"):
        return "ended"
    if pid_alive(rec.get("pid")):
        return "running"
    return "ended" if rec.get("status") else "lost"


def _iso_seconds(a, b=None):
    try:
        t0 = datetime.strptime(a, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        t1 = (datetime.strptime(b, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
              if b else datetime.now(timezone.utc))
    except (TypeError, ValueError):
        return 0
    return (t1 - t0).total_seconds()


def watch_lines(rec, state):
    """What `--watch` prints: one line while the lane runs, its final lines once it ended."""
    did, cmds = rec.get("id"), rec.get("cmds", 0)
    last = rec.get("last") or "no event yet"
    if state == "running":
        took = lane_elapsed(_iso_seconds(rec.get("started")))
        wait = rec.get("waiting")
        if isinstance(wait, dict):  # between attempts: the wait is what it is doing
            left = lane_elapsed(-_iso_seconds(wait.get("until")))
            return [f"lane {did} running · {took} · {cmds} cmds · model at capacity — resume "
                    f"{wait.get('resume')} of {wait.get('of')} in {left}"]
        return [f"lane {did} running · {took} · {cmds} cmds · last: {last}"]
    if state == "lost":
        return [f"lane {did} lost — its wrapper (pid {rec.get('pid')}) is gone and recorded no "
                f"end · {cmds} cmds · last: {last}", f"raw log: {rec.get('log')}"]
    took = lane_elapsed(_iso_seconds(rec.get("started"), rec.get("ended") or rec.get("last_at")))
    how = (f"killed by {rec['signal']}" if rec.get("signal") else
           "timed out" if rec.get("timed_out") else rec.get("status", "ended"))
    rc = "" if rec.get("rc") is None else f" rc={rec['rc']}"  # none: SIGKILLed before codex exited
    lines = [f"lane {did} {how}{rc} after {took} · {cmds} cmds · {rec.get('scope')}"]
    attempts = rec.get("attempts") or []
    if len(attempts) > 1:  # the wrapper resumed it: every attempt, as it ended
        lines.append("attempts: " + " · ".join(
            f"rc={a.get('rc')}" + (" model at capacity" if a.get("reason") == "capacity" else "")
            for a in attempts))
    if "check_rc" in rec:  # a batch entry's check — evidence its relay's reply must carry
        crc = rec["check_rc"]
        lines.append(f"check: {check_mark(crc)}{'' if crc in (None, 0) else f' rc={crc}'} · "
                     f"{rec.get('check')}")
    if rec.get("triage"):
        lines.append(rec["triage"])
    report = rec.get("report")
    if report and (_read_text(Path(report)) or "").strip():
        lines.append(f"report: {report}")
    else:
        lines.append("report: none — the lane printed no final message")
    lines.append(f"raw log: {rec.get('log')}")
    if rec.get("khala"):  # where its mail goes — main may still write, or read what is left
        lines.append(f"khala: {rec['khala']}"
                     + (f" · parent {rec['khala_parent']}" if rec.get("khala_parent") else ""))
    cmd = resume_command(rec)
    if cmd:
        lines.append(f"resume: {cmd}")
    return lines


def read_record(path):
    """A lane or batch record, or None — absent, or caught mid-replace (a passing moment)."""
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) else None


def batch_last(rec, lanes):
    """A batch's newest event, as `<scope>: <event>` — its own (a lane started or exited) or a
    running lane's latest command or message. Only the lanes the batch record names as running
    are read, never every file in .hippo/lanes/."""
    best, at = rec.get("last"), rec.get("last_at") or ""
    for did in rec.get("running_ids") or []:
        lane = read_record(lanes / f"{did}.json") if SAFE_ID_RE.fullmatch(str(did)) else None
        if lane and lane.get("last") and (lane.get("last_at") or "") >= at:
            best = f"{one_line(lane.get('scope'), LANE_SCOPE_CHARS)}: {lane['last']}"
            at = lane.get("last_at") or ""
    return best or "no event yet"


def batch_counts(rec):
    return (f"{rec.get('running', 0)} running · {rec.get('done', 0)}/{rec.get('todo', 0)} done · "
            f"{rec.get('failed', 0)} failed")


def batch_watch_lines(rec, state, lanes):
    """`--watch` on a batch id: one line while it runs; once it ended, its final lines and the
    harvest — inline up to HARVEST_INLINE_LINES, named by path past that."""
    stem = rec.get("stem")
    if state == "running":
        took = lane_elapsed(_iso_seconds(rec.get("started")))
        return [f"batch {stem} running · {took} · {batch_counts(rec)} · "
                f"last: {batch_last(rec, lanes)}"]
    journal = f"journal: {rec.get('journal')}"
    if state == "lost":
        return [f"batch {stem} lost — its process (pid {rec.get('pid')}) is gone and recorded no "
                f"end · {batch_counts(rec)}", journal]
    took = lane_elapsed(_iso_seconds(rec.get("started"), rec.get("ended") or rec.get("last_at")))
    how = f"killed by {rec['signal']}" if rec.get("signal") else rec.get("status", "ended")
    rc = "" if rec.get("rc") is None else f" rc={rec['rc']}"
    lines = [f"batch {stem} {how}{rc} after {took} · {rec.get('launched', 0)} launched · "
             f"{rec.get('ok', 0)} ok · {rec.get('failed', 0)} failed · "
             f"{rec.get('skipped', 0)} skipped"]
    if rec.get("error"):
        lines.append(f"error: {rec['error']}")
    if rec.get("signal"):
        lines.append(f"the journal holds every exit; `hippo dispatch --batch "
                     f"{rec.get('manifest')}` resumes")
    harvest = _read_text(Path(rec["harvest"])) if rec.get("harvest") else None
    if harvest is None:
        return lines + [journal]
    table = harvest.splitlines()
    if len(table) <= HARVEST_INLINE_LINES:
        return lines + table
    # The run's summary line still rides along: its counts and paths fit in one line.
    return lines + [f"harvest: {rec['harvest']} · {len(table)} lines — read it before any lane",
                    table[-1]]


def run_watch(argv):
    """`hippo dispatch --watch <id> [--for SECONDS]` (§3.6): block until the lane's — or the
    batch's — record says it ended or the window passes, then print its state. Reads
    .hippo/lanes/ only and writes nothing, so the hippo:lane agent can loop it in the
    foreground — a blocking call is what keeps that agent's turn open, and an open turn is one
    final notification instead of an interim one plus an extra wake-up (measured). The record
    chooses the window (watch_window) unless `--for` names one."""
    did, secs = parse_watch_argv(argv)
    hp = find_hippo()
    if hp is None:
        die("dispatch --watch: no .hippo/ found from here — lane records live in .hippo/lanes/", 2)
    lanes = hp / "lanes"
    path = lanes / f"{did}.json"
    t0, window = time.monotonic(), secs
    while True:
        if not path.exists():
            die(f"dispatch --watch: no lane record {path}", 2)
        rec = read_record(path)  # None: replaced whole on every write, so a passing moment
        if rec is not None:
            if window is None:
                window = watch_window(rec)
            lines = (functools.partial(batch_watch_lines, lanes=lanes) if "manifest" in rec
                     else watch_lines)
            state = watch_state(rec)
            if state != "running":
                # The wrapper exits right after its last write; waiting for that lets the shell
                # that ran it finish inside this call, not after the caller's turn.
                gone_by = time.monotonic() + LANE_DRAIN
                while pid_alive(rec.get("pid")) and time.monotonic() < gone_by:
                    time.sleep(0.1)
                print("\n".join(lines(rec, state)))
                sys.exit(0)
        left = t0 + (WATCH_FOR if window is None else window) - time.monotonic()
        if left <= 0:
            if rec is not None:
                print(lines(rec, state)[0])
            sys.exit(WATCH_RUNNING)
        time.sleep(min(WATCH_POLL, left))


def prompt_of(rest):
    """The prompt, read where codex's grammar puts it — last — or None when the last token is
    not one. Short or flag-shaped, it is something else, and a judgment about the wrong text is
    worse than none."""
    last = rest[-1] if rest else ""
    return last if not last.startswith("-") and len(last) > 40 else None


# The options of `codex exec` and `codex exec resume` that take a value (0.159.2 `--help`): the
# token after one is its value, never a subcommand — `-o resume` names a file.
CODEX_VALUE_OPTIONS = frozenset((
    "-c", "--config", "--enable", "--disable", "-i", "--image", "-m", "--model",
    "--local-provider", "-p", "--profile", "-s", "--sandbox", "-C", "--cd", "--add-dir",
    "--thread-source", "--output-schema", "--color", "-o", "--output-last-message"))


def codex_resume_at(args):
    """Where codex's args start a `resume` subcommand, or None: the first `resume` that is not
    an option's value, before any `--`."""
    for i, a in enumerate(args):
        if a == "--":
            return None
        if a == "resume" and (i == 0 or args[i - 1] not in CODEX_VALUE_OPTIONS):
            return i
    return None


def codex_resume_args(args, cwd):
    """codex's arguments to resume a lane's session with → a list, or None when the last
    argument is no prompt. The prompt comes off where codex's grammar puts it — last, with a
    `--` before it — and so does a `resume …` the lane was itself launched with: `resume
    <session> "<prompt>"` is appended to what is left. codex's own options stay before
    `resume`, as `codex exec resume --help` (0.159.2) takes them. The working root is made
    absolute — `-C <cwd>` added when they name none, a relative one resolved against `cwd` as
    codex resolves it — so a resume run from another directory still works where the lane did."""
    if len(args) >= 2 and args[-2] == "--":
        base = args[:-2]
    elif args and not args[-1].startswith("-"):
        base = args[:-1]
    else:
        return None
    at = codex_resume_at(base)
    if at is not None:
        base = base[:at]
    if codex_cd(base) is None:
        return [*base, "-C", str(cwd)]
    out = []
    for i, a in enumerate(base):
        if i and base[i - 1] in ("-C", "--cd"):
            a = str(Path(cwd) / a)
        elif a.startswith("--cd="):
            a = "--cd=" + str(Path(cwd) / a[len("--cd="):])
        elif a.startswith("-C") and len(a) > 2:
            a = "-C" + str(Path(cwd) / a[2:])
        out.append(a)
    return out


def resume_command(rec):
    """The `hippo dispatch` command that resumes a lane's session (a codex session, an agy
    conversation — the record's `exec` says which), from its record — for
    a lane that ended killed, on a model-capacity error the wrapper did not resume away (its
    resumes used up, or a batch entry's timeout too near), or whose triage named a cause a
    resume can clear (transient, environment), and for a lane with a khala name however it
    ended: one that finished can still have letters waiting, and a resume is how it reads them
    (§3.6) — or None. None too without a session id or the arguments to resume with: no line
    rather than a broken command. It launches a new single dispatch — a batch lane's included —
    with the lane's labels and " (resumed)" on its scope; khala_lane gives it the lane's name."""
    at_capacity = (rec.get("attempts") or [{}])[-1].get("reason") == "capacity"
    if not (rec.get("status") == "killed" or at_capacity
            or rec.get("cause") in RELAUNCHABLE_CAUSES or rec.get("khala")):
        return None
    sid, args, kind = rec.get("codex_session"), rec.get("codex_args"), rec.get("kind")
    if not sid or not isinstance(args, list) or not kind:
        return None
    scope = str(rec.get("scope") or "")
    ex = lane_executor(rec)
    argv = ["hippo", "dispatch", *(["--executor", ex.name] if ex is not CodexExec else []),
            "--kind", kind, "--scope",
            scope if scope.endswith(" (resumed)") else f"{scope} (resumed)"]
    if rec.get("task"):
        argv += ["--task", rec["task"]]
    if rec.get("depth"):
        argv += ["--depth", str(rec["depth"])]
    # The continuation is fixed text with nothing a shell expands, so double quotes hold it.
    return f'{shlex.join([*argv, "--", *args, *ex.resume_tail(sid)])} "{RESUME_CONTINUE}"'


def output_last_message(rest):
    """The caller's own `--output-last-message` / `-o` file, or None when there is none."""
    for i, a in enumerate(rest):
        if a == "--":
            break
        if a in ("-o", "--output-last-message") and i + 1 < len(rest):
            return Path(rest[i + 1])
        if a.startswith("--output-last-message="):
            return Path(a.split("=", 1)[1])
    return None


def dispatch_launch_notes(hp, kind, scope, brief, rest, ex):
    """The plan's two readings of one brief, as stderr notes before the launch: a routed tier
    two steps from what the difficulty demands, and a clash with a directive the lane will
    obey. Notes only — the launch goes ahead whatever they say. The tier reading is about the
    price sheet's ladder, so it is asked only for an executor that has one (codex)."""
    ans, _ = route_brief(hp, scope, kind, brief) if ex.ladder else ({}, None)
    scores = plan_scores(ans)
    _, model, effort = ex.label(rest).split("/")
    if scores is not None:
        prices = load_prices()
        note = tier_note(scores, jev_policy("route"), model, effort,
                         price_ladder(prices), prices, verb="launched on")
        if note:
            print(f"dispatch: note — this brief {note}", file=sys.stderr)
    for note in brief_conflicts(hp, brief, executor_directives(hp)):
        print(f"dispatch: note — {note}", file=sys.stderr)


# --- batch dispatch (DESIGN §3.6) -----------------------------------------------

BATCH_USAGE = (
    "usage: hippo dispatch --batch <manifest.yaml> [--dry-run | --entry <id>]\n"
    "       the manifest is per-batch data, authored fresh like a brief — never standing config\n"
    "       the journal beside it decides what a run does: none yet → launch every entry; some\n"
    "       entries unfinished → relaunch those a relaunch could clear; all done → launch\n"
    "       nothing. Every run ends with the harvest table. To start over, delete\n"
    "       <manifest>.journal.jsonl. stdout's first line is batch:<id> (watch it with --watch)\n"
    "       --dry-run launches nothing: it prints the plan (difficulty, suggested exec, notes)\n"
    "       and writes <manifest>.workflow.js, the Workflow face — one hippo:lane per entry\n"
    "       --entry <id>: that one entry, as the Workflow face launches it — never typed. Its\n"
    "       lane's dispatch:<id> comes first; done or running elsewhere, it launches nothing and\n"
    "       names the lane that did or does (exit 0); held — its last triage named capability\n"
    "       or spec — or stopped by the breaker, it says why with no id (exit 5, or 2)"
)
# Retired in 1.14.0 with zero measured calls across 28 projects (DESIGN §4): named so a caller
# typing one learns what replaced it instead of reading a bare usage line.
RETIRED_BATCH_FLAGS = ("--harvest", "--plan", "--resume", "--fresh", "--concurrency", "--causes")

# Everything a manifest entry may set, with the built-in value where one exists. kind and
# model have no default on purpose: they are the axes PRIORS routes on, so the author chooses.
# cwd is the child's working directory and its check's; a lane may name its worktree with
# codex's own `-C` in args instead.
MANIFEST_DEFAULTS = {"kind": None, "executor": "codex", "model": None, "effort": "medium",
                     "depth": 0, "task": "", "args": [], "briefs": [], "check": "",
                     "timeout": 3600, "cwd": ""}
ENTRY_KEYS = ("id", "scope", "brief", "prompt", "vars")
BATCH_EXECUTORS = ("codex", "agy")  # the adapters that exist (LANE_EXECUTORS) — not the ledger vocabulary
# Named so a manifest written for the retired adapter learns what replaced it (DESIGN §4):
# ~28k tokens of fixed cache creation per `claude -p` call, and 3 wrapper rows ever.
RETIRED_CLAUDE = ("executor claude retired in 1.15.0 (claude -p lanes cost ~28k tokens of "
                  "fixed cache creation per call): delegate Claude work with the Agent tool — "
                  "hippo records it at the end of the turn")
CHECK_TIMEOUT = 600
# The ids double as journal keys and <id>.out/.err filenames, so a path-shaped id must not
# validate — the slug alphabet plus the separators an author would reasonably type — and an
# unbounded one must not either: past the filesystem's 255-byte name cap the launch OSErrors
# mid-batch, after the dispatch row already landed.
# fullmatch, never match: `$` would let a trailing newline through, into a shell command.
ENTRY_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
ENTRY_ID_MAX = 100

# append_event was written for one writer per process; batch is the one multi-writer surface.
# One lock for ledger and journal both, reentrant on purpose: each file must interleave in
# whole lines, AND the breaker's admit-then-record region re-acquires it through the append
# helpers — RLock keeps it one lock serving both duties.
BATCH_LOCK = threading.RLock()
# Since 1.16.0 one manifest's journal has several writers: the Workflow face runs every entry
# as a process of its own (`--entry`). So BATCH_LOCK also takes an flock on the manifest file —
# it always exists, and locking it creates nothing whose presence the journal logic would
# read. Held once per process however deep the nesting (a second flock on another descriptor
# of the same file would wait on this process's own lock).
_MANIFEST_FLOCK = {"fd": None, "depth": 0}
BATCH_HELD = 5  # `--entry` exit status: the entry's last triage named capability or spec


@contextlib.contextmanager
def batch_lock(mp):
    """The journal's lock across threads (BATCH_LOCK) and across processes (an flock on the
    manifest): every journal append, every read a launch decision rests on, and the breaker's
    admit-then-record region."""
    with BATCH_LOCK:
        held = _MANIFEST_FLOCK
        if held["depth"] == 0:
            fd = os.open(mp, os.O_RDONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except BaseException:
                os.close(fd)
                raise
            held["fd"] = fd
        held["depth"] += 1
        try:
            yield
        finally:
            held["depth"] -= 1
            if held["depth"] == 0:
                os.close(held["fd"])  # closing the last descriptor releases the flock
                held["fd"] = None


def journal_append(mp, journal, rec):
    """One journal line, whole, under the batch lock: an append from another process's lane
    can never land inside it, whatever its length."""
    with batch_lock(mp):
        with journal.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def parse_batch_argv(argv):
    """→ (manifest, dry_run, entry). What a run does is read off the journal; `--entry` is the
    Workflow face's call (its generated script makes it), never a mode main chooses."""
    manifest, dry_run, entry = None, False, None
    i, n = 0, len(argv)
    while i < n:
        a = argv[i]
        if a in ("--batch", "--entry"):
            if i + 1 >= n:
                die(f"dispatch --batch: {a} has no value\n{BATCH_USAGE}", 2)
            if a == "--batch":
                manifest = argv[i + 1]
            else:
                entry = argv[i + 1]
            i += 2
        elif a == "--dry-run":
            dry_run, i = True, i + 1
        elif a.split("=", 1)[0] in RETIRED_BATCH_FLAGS:
            die(f"dispatch --batch: {a.split('=', 1)[0]} was retired in 1.14.0 — the journal decides what a run "
                f"does, and concurrency is the manifest key\n{BATCH_USAGE}", 2)
        else:
            die(BATCH_USAGE, 2)
    if not manifest or (dry_run and entry is not None):
        die(BATCH_USAGE, 2)
    return manifest, dry_run, entry


def load_manifest(mp, plan=False):
    """(concurrency, fully-resolved entries). Fail-closed and total: every problem is
    collected, then one die — a manifest that half-validates must not launch half a batch.

    With `plan`, `model` and `effort` may be left unset: the plan pass is about to suggest them
    (a dry run, or a launch with the judge on). Everything else validates exactly as it does
    for a launch."""
    if not mp.is_file():
        die(f"dispatch --batch: no such manifest: {mp}", 2)
    try:
        data = yaml.safe_load(mp.read_text(encoding="utf-8"))
    except yaml.YAMLError as ex:
        die(f"dispatch --batch: manifest parse failed: {ex}", 2)
    if not isinstance(data, dict):
        die(f"dispatch --batch: manifest must be a YAML mapping: {mp}", 2)
    problems = []
    # YAML keys need not be strings (an int, or `on:` read as a bool) — sort by repr so a
    # mixed-type key set still joins the problem list instead of raising TypeError.
    for k in sorted(set(data) - {"concurrency", "defaults", "entries"}, key=repr):
        problems.append(f"unknown top-level key: {k}")
    conc = data.get("concurrency", 8)
    if isinstance(conc, bool) or not isinstance(conc, int) or conc < 1:
        problems.append(f"concurrency must be a positive integer: {conc!r}")
        conc = 8
    defaults = data.get("defaults") or {}
    if not isinstance(defaults, dict):
        problems.append("defaults must be a mapping")
        defaults = {}
    for k in sorted(set(defaults) - set(MANIFEST_DEFAULTS), key=repr):
        problems.append(f"defaults: unknown key: {k}")
    base = {**MANIFEST_DEFAULTS,
            **{k: v for k, v in defaults.items() if k in MANIFEST_DEFAULTS}}
    raw = data.get("entries")
    if not isinstance(raw, list) or not raw:
        problems.append("entries must be a non-empty list")
        raw = []

    def text_of(path, where, what):
        p = Path(path)  # relative paths resolve from the invocation cwd, like `$(cat …)`
        if not p.is_file():
            problems.append(f"{where}: {what} file not found: {path}")
            return ""
        try:
            return p.read_text(encoding="utf-8")
        except OSError as ex:
            problems.append(f"{where}: {what} file unreadable: {path} ({ex})")
            return ""

    entries, seen, retired = [], set(), False
    for i, en in enumerate(raw):
        where = f"entry {i + 1}"
        if not isinstance(en, dict):
            problems.append(f"{where}: must be a mapping")
            continue
        scope = en.get("scope")
        if not isinstance(scope, str) or not scope.strip():
            problems.append(f"{where}: scope is required")
            scope = ""
        eid = en.get("id")
        if eid is None:
            eid = re.sub(r"[^a-z0-9]+", "-", scope.lower()).strip("-")
            if scope and not eid:
                problems.append(f"{where}: scope slugs to nothing — an explicit id is required")
        elif not isinstance(eid, str) or not ENTRY_ID_RE.fullmatch(eid):
            problems.append(f"{where}: id must be [A-Za-z0-9._-] and start with an "
                            f"alphanumeric: {eid!r}")
            eid = ""
        if len(eid) > ENTRY_ID_MAX:
            problems.append(f"{where}: id must be at most {ENTRY_ID_MAX} chars "
                            f"(ids become filenames): {eid[:40]!r}…")
            eid = ""
        if eid:
            where = f"entry {i + 1} ({eid})"
            if eid in seen:
                problems.append(f"{where}: duplicate id")
            seen.add(eid)
        for k in sorted(set(en) - set(MANIFEST_DEFAULTS) - set(ENTRY_KEYS), key=repr):
            problems.append(f"{where}: unknown key: {k}")
        cfg = {**base, **{k: v for k, v in en.items() if k in MANIFEST_DEFAULTS}}
        # Unset is exactly None, so `model: ""` is still the error it is for a launch.
        # Only for an executor the plan can route (codex): nothing suggests an agy model.
        routable = getattr(LANE_EXECUTORS.get(cfg["executor"]), "ladder", False)
        unset = {f for f in ("model", "effort") if plan and routable and cfg[f] is None}
        for f in ("kind", "model"):
            if f not in unset and (not isinstance(cfg[f], str) or not cfg[f].strip()):
                problems.append(f"{where}: {f} is required (in defaults or the entry)")
        if cfg["executor"] == "claude":
            retired = True  # one line for the whole manifest, however many entries name it
        elif cfg["executor"] not in BATCH_EXECUTORS:
            problems.append(f"{where}: executor must be {'|'.join(BATCH_EXECUTORS)} "
                            f"(the adapters that exist): {cfg['executor']!r}")
        if "effort" not in unset and (
                not isinstance(cfg["effort"], str) or not cfg["effort"].strip()):
            problems.append(f"{where}: effort must be a non-empty string: {cfg['effort']!r}")
        for f in ("depth", "timeout"):
            if isinstance(cfg[f], bool) or not isinstance(cfg[f], int):
                problems.append(f"{where}: {f} must be an integer: {cfg[f]!r}")
        for f in ("task", "check", "cwd"):
            if not isinstance(cfg[f], str):
                problems.append(f"{where}: {f} must be a string: {cfg[f]!r}")
                cfg[f] = ""
        args = cfg["args"]
        if not isinstance(args, list) or any(not isinstance(a, str) for a in args):
            problems.append(f"{where}: args must be a list of strings")
            args = []
        briefs = cfg["briefs"]
        if not isinstance(briefs, list) or any(not isinstance(b, str) for b in briefs):
            problems.append(f"{where}: briefs must be a list of file paths")
            briefs = []
        parts = [text_of(b, where, "briefs") for b in briefs]
        brief = en.get("brief")
        if brief is not None:
            if not isinstance(brief, str):
                problems.append(f"{where}: brief must be a file path")
            else:
                parts.append(text_of(brief, where, "brief"))
        ptext = en.get("prompt")
        if ptext is not None and not isinstance(ptext, str):
            problems.append(f"{where}: prompt must be a string")
            ptext = None
        if brief is None and ptext is None:
            problems.append(f"{where}: at least one of brief/prompt is required")
        if ptext is not None:
            parts.append(ptext)
        prompt = "".join(parts)
        vars_ = en.get("vars")
        if vars_ is None:
            vars_ = {}
        if not isinstance(vars_, dict) or any(
            not isinstance(k, str) or isinstance(v, bool) or not isinstance(v, (str, int))
            for k, v in vars_.items()
        ):
            problems.append(f"{where}: vars must be a flat str -> str|int map")
            vars_ = {}
        check, cwd = cfg["check"], cfg["cwd"]
        # Literal {k} tokens only — code braces in a prompt pass through untouched.
        for k, v in vars_.items():
            prompt = prompt.replace("{" + k + "}", str(v))
            check = check.replace("{" + k + "}", str(v))
            cwd = cwd.replace("{" + k + "}", str(v))
        # Resolved now, from the invocation cwd: the worktree exists before the batch call
        # (dispatch skill §5), and a missing one would otherwise fail mid-batch as an rc 127.
        cwd = Path(cwd).resolve() if cwd else Path.cwd()
        if not cwd.is_dir():
            problems.append(f"{where}: cwd is not a directory: {cfg['cwd']}")
        en = {"id": eid, "scope": scope, "kind": cfg["kind"],
              "executor": cfg["executor"], "model": cfg["model"],
              "effort": cfg["effort"], "depth": cfg["depth"], "task": cfg["task"],
              "args": args, "check": check, "timeout": cfg["timeout"],
              "prompt": prompt, "cwd": str(cwd)}
        ex = LANE_EXECUTORS.get(cfg["executor"])
        if ex is not None and all(isinstance(en[f], str) for f in ("model", "effort")):
            bad = ex.problem(ex.entry_args(en))  # what a single launch would refuse, said here
            if bad:
                problems.append(f"{where}: {bad}")
        entries.append(en)
    if retired:
        problems.append(RETIRED_CLAUDE)
    if problems:
        die(f"dispatch --batch: {mp}: {len(problems)} problem(s)\n"
            + "\n".join(f"  - {p}" for p in problems), 2)
    return conc, entries


def journal_state(journal):
    """Previous attempts per id, the ids that are DONE (latest exit line has rc==0 and
    check_rc null-or-0), and the latest exit and triage record per id. A relaunch mints a NEW
    dispatch id — two launches are two facts, and two triages of one lane are two facts too:
    the latest is what a reader reads, and neither replaces the other in the file. Several
    processes append to one journal (the Workflow face), so a record's place in the file says
    nothing about its attempt: attempts are compared, never positions."""
    attempts, latest_exit, latest_triage = {}, {}, {}
    for line in journal.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        eid, n = rec.get("id"), rec.get("attempt")
        if rec.get("event") in ("launch", "exit") and isinstance(n, int):
            attempts[eid] = max(attempts.get(eid, 0), n)
        if rec.get("event") == "exit":
            if (latest_exit.get(eid) or {}).get("attempt", 0) <= (n or 0):
                latest_exit[eid] = rec
        elif rec.get("event") == "triage":
            if (latest_triage.get(eid) or {}).get("attempt", 0) <= (n or 0):
                latest_triage[eid] = rec
    done = {i for i, r in latest_exit.items()
            if r.get("rc") == 0 and r.get("check_rc") in (None, 0)}
    return attempts, done, latest_exit, latest_triage


def journal_launches(journal):
    """Each entry's latest launch record, by attempt — what an exit may still be owed by."""
    out = {}
    for line in journal.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("event") == "launch" and isinstance(rec.get("attempt"), int):
            if rec["attempt"] >= (out.get(rec.get("id")) or {}).get("attempt", 0):
                out[rec.get("id")] = rec
    return out


# --- harvest triage (DESIGN §3.6 — the judge reads, main routes) --------------

TRIAGE_STDERR_TAIL = 4000
TRIAGE_GIT_LINES = 80
TRIAGE_GIT_TIMEOUT = 30
# Trim order and caps for an over-budget state, applied only as far as the budget needs.
TRIAGE_TRIM = (("stderr_tail", 1000), ("brief", 6000), ("changes", 3000))
# A structured report (a Workflow's JSON result) is fitted by cutting every string in it to one
# length. Below about a sentence per item it no longer says what the result said, so a report
# that needs a shorter cut is left whole and the judge refuses it as over budget.
TRIAGE_LEAF_MIN = 120
CLUSTER_EXCERPT_LINES = 40
CLUSTER_ERROR_RE = re.compile(r"(?i)(error|traceback|failed|exception|no such|not found)")
# codex's stderr opens with a launch banner and closes with the "tokens used" footer. Neither
# says anything about why a lane ended as it did, and accuracy drops with irrelevant material
# in the state (§3.9) — so exactly this is filtered out, and nothing else is.
CODEX_NOISE_RE = re.compile(
    r"^(?:\[[^]]*\]\s*)?(?:-{3,}$|workdir:|model:|provider:|approval:|sandbox:"
    r"|reasoning effort:|reasoning summaries:|session id:|tokens used$|OpenAI Codex v)"
)
# Reading order for the table: what needs main's eyes first, what needs them last.
ROUTE_ORDER = ("escalate", "no-go-candidate", "failed", "accept-candidate")
CAUSES = ("capability", "spec", "environment", "transient")
# The two a relaunch can actually clear. A capability or spec failure needs a different brief,
# and re-running it unchanged buys the same failure twice.
RELAUNCHABLE_CAUSES = ("transient", "environment")


def _num(v):
    """A number the judge actually returned, or None. A bool is not one."""
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _thr(policy, key, default):
    """A threshold from the spec's `policy` map, or the built-in. The spec is where a person
    tunes it; the comparison happens here, in code, always (§2 judge guardrails)."""
    v = _num(policy.get(key))
    return default if v is None else v


def _read_text(path):
    """A lane's output file, or None when there is none — a gap stays a gap."""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def stderr_excerpt(path, ex, limit=TRIAGE_STDERR_TAIL):
    """The tail of a batch lane's raw log (`<id>.err`) as its executor `ex` reads it for triage:
    codex's stderr with the banner and footer dropped, agy's stream as its errors and tool ends."""
    text = _read_text(path)
    return None if text is None else ex.excerpt(text, limit)


def strip_codex_noise(text, limit=TRIAGE_STDERR_TAIL):
    """The tail of stderr text with the codex banner and footer dropped."""
    keep, prev = [], ""
    for ln in text.splitlines():
        noise = CODEX_NOISE_RE.match(ln.strip()) or (
            prev == "tokens used" and ln.strip().replace(",", "").isdigit())
        prev = ln.strip()
        if not noise:
            keep.append(ln)
    return "\n".join(keep)[-limit:]


def codex_cd(args):
    """The working root codex's args name with `-C`/`--cd`, as given, or None."""
    for i, a in enumerate(args or []):
        if a == "--":
            break
        if a in ("-C", "--cd") and i + 1 < len(args):
            return args[i + 1]
        if a.startswith("--cd="):
            return a[len("--cd="):]
        if a.startswith("-C") and len(a) > 2:
            return a[2:]
    return None


def lane_dir(args, cwd):
    """Where the lane worked: `-C <worktree>` when its codex args carry one (dispatch skill §5),
    resolved the way codex resolves it — against the child's own cwd — else that cwd: the
    entry's `cwd` in a batch."""
    raw = codex_cd(args)
    if raw:
        p = Path(raw)
        return p if p.is_absolute() else Path(cwd) / p
    return Path(cwd)


def git_changes(d):
    """What the lane actually changed: `git status --short` plus `git diff --stat HEAD`, or
    None when that directory is not a git repository. A git failure never breaks a harvest —
    the point of reading the tree is to catch scope creep the report did not mention, and an
    unreadable tree is simply no evidence either way."""
    def git(*args):
        try:
            r = subprocess.run(["git", "-C", str(d), *args], capture_output=True, text=True,
                               timeout=TRIAGE_GIT_TIMEOUT)
        except (OSError, subprocess.SubprocessError):
            return None
        return r.stdout if r.returncode == 0 else None

    status = git("status", "--short")
    if status is None:
        return None
    # A repository with no commit yet has no HEAD to diff against; its status still counts.
    diff = git("diff", "--stat", "HEAD") or ""
    return "\n".join(status.splitlines()[:TRIAGE_GIT_LINES]
                     + diff.splitlines()[:TRIAGE_GIT_LINES])


def cap_leaves(v, cap):
    """`v` with every string in it longer than `cap` cut to its first `cap` characters and an
    ellipsis; keys, items and every other value as they were."""
    if isinstance(v, str):
        return v if len(v) <= cap else v[:cap] + "…"
    if isinstance(v, list):
        return [cap_leaves(x, cap) for x in v]
    if isinstance(v, dict):
        return {k: cap_leaves(x, cap) for k, x in v.items()}
    return v


def fit_triage_state(state):
    """Fit a triage state to JEV_STATE_BUDGET_CHARS, trimming in one fixed order and only as
    far as the budget needs → the list of what was trimmed. `report` goes last. A text report
    is cut from the HEAD, because a lane's summary of itself is at the end. A structured one —
    a Workflow's JSON result — keeps its shape: every key and item stays, and every string in
    it is cut to the longest length that fits, keeping the head of each, where a finding or a
    field states its point. Nothing is shortened silently: what was cut is named in the triage
    record, and an oversize state that no trim rescues reaches `judge` and comes back as the
    over-budget failure it is (§3.9)."""
    def size():
        return len(json.dumps(state, ensure_ascii=False))

    trimmed = []
    for key, cap in TRIAGE_TRIM:
        if size() <= JEV_STATE_BUDGET_CHARS:
            return trimmed
        v = state.get(key)
        if isinstance(v, str) and len(v) > cap:
            state[key] = v[:cap]
            trimmed.append(key)
    report = state.get("report")
    if size() <= JEV_STATE_BUDGET_CHARS or not report:
        return trimmed
    if isinstance(report, str):
        trimmed.append("report")
        while state["report"] and size() > JEV_STATE_BUDGET_CHARS:
            state["report"] = state["report"][size() - JEV_STATE_BUDGET_CHARS + 512:]
        return trimmed
    # The longest cut that fits, by bisection; no string is longer than the whole report.
    low, high = TRIAGE_LEAF_MIN, len(json.dumps(report, ensure_ascii=False))
    state["report"] = cap_leaves(report, low)
    if size() > JEV_STATE_BUDGET_CHARS:
        state["report"] = report
        return trimmed
    while low < high:
        mid = (low + high + 1) // 2
        state["report"] = cap_leaves(report, mid)
        if size() <= JEV_STATE_BUDGET_CHARS:
            low = mid
        else:
            high = mid - 1
    state["report"] = cap_leaves(report, low)
    trimmed.append("report")
    return trimmed


def triage_state(scope, kind, brief, ex, claim, report, stderr_tail, check_output, workdir):
    """One finished lane, whole, as the judge receives it.

    Large context is the instrument's point (§3.9): the entire report, the entire brief and
    the entire check output go in. Code filters only what is irrelevant — codex's banner
    noise — and never shrinks what is not. `workdir=None` reads no tree: a native run's
    changes come from its own transcript instead (§3.5.3c), because main's checkout also holds
    main's work."""
    return {
        "scope": scope,
        "kind": kind,
        "brief": brief,
        "exit": {"rc": ex.get("rc"), "check_rc": ex.get("check_rc"),
                 "timed_out": bool(ex.get("timed_out"))},
        "claim": claim,
        "report": report,
        "stderr_tail": stderr_tail,
        "check_output": check_output,
        "changes": None if workdir is None else git_changes(workdir),
    }


def triage_answers(questions, answers):
    """The reply compacted to what the journal keeps: a noul is its probability, a choice and
    a score keep their value and their confidence. An answer whose shape is not what the
    question asked for lands as null — the reader sees the gap, never an invented number."""
    out = {}
    for qid, q in questions.items():
        a, kind, val = answers.get(qid), q.get("type"), None
        if isinstance(a, dict):
            if kind == "noul":
                val = _num(a.get("noul"))
            elif kind == "choice" and isinstance(a.get("choice"), str):
                val = {"choice": a["choice"], "confidence": _num(a.get("confidence"))}
            elif kind == "score" and _num(a.get("score")) is not None:
                val = {"score": _num(a["score"]), "confidence": _num(a.get("confidence"))}
        out[qid] = val
    return out


def triage_route(ex, ans, policy):
    """The route and the verify hint → (route, verify). Computed here and only here: the judge
    answers, the policy decides (§2). `failed` comes from the exit codes rather than from any
    probability — a rc is a fact and outranks a judgment about one. A probability the reply
    did not carry fails its comparison, so a half-answered lane lands in `escalate`, the
    bucket that costs main one read, and never in accept."""
    def ge(v, t):
        return isinstance(v, float) and v >= t

    def le(v, t):
        return isinstance(v, float) and v <= t

    risk = ans.get("risk")
    risk = risk.get("score") if isinstance(risk, dict) else None
    evidence = ans.get("evidence")
    if ex.get("rc") != 0 or ex.get("check_rc") not in (None, 0):
        route = "failed"
    elif ge(ans.get("reports_blocked"), _thr(policy, "no_go_at", 0.7)):
        route = "no-go-candidate"
    elif (ge(ans.get("claims_done"), _thr(policy, "done_at", 0.7))
          and le(ans.get("reports_blocked"), _thr(policy, "blocked_below", 0.2))
          and le(ans.get("needs_decision"), _thr(policy, "decision_below", 0.3))
          and le(ans.get("scope_creep"), _thr(policy, "creep_below", 0.3))):
        route = "accept-candidate"
    else:
        route = "escalate"
    # A hint that this lane deserves a verification lane (dispatch skill §4), never a gate.
    verify = ge(risk, _thr(policy, "verify_risk_at", 2.0)) or (
        isinstance(evidence, float) and evidence < _thr(policy, "evidence_below", 0.3))
    return route, verify


# The ev:triage `p` map ← the harvest questions it compacts. risk is the 0-3 score.
TRIAGE_P = (("done", "claims_done"), ("blocked", "reports_blocked"), ("ask", "needs_decision"),
            ("creep", "scope_creep"), ("evidence", "evidence"))


def triage(hp, state, ex, ref, src="wrapper"):
    """One calibrated read of a whole finished lane — the one triage single dispatch, batch
    and the scribe's native runs all use (§3.6, §3.5.3c) → {answers, route, verify, trimmed,
    jev}.

    The judge reads the report so that main does not have to; what comes back is a route —
    evidence of the same standing as a check rc, never a verdict. It lands as `ev:triage` on
    the dispatch it read, stamped with whoever observed the lane's exit (the wrapper, or the
    scribe reading a native run's notification), so PRIORS can measure the judge against
    main's verdicts. A judge failure is a null route and an ok:false metering row, and no
    triage row: the gap is the record, and the lane is untouched."""
    trimmed = fit_triage_state(state)
    questions = jev_questions("harvest")
    answers, meta = judge(hp, "harvest", state, questions)
    out = {"answers": None, "route": None, "verify": None, "trimmed": trimmed, "jev": meta}
    if hp is not None:
        with BATCH_LOCK:
            append_event(hp, {"ev": "clerk", "name": "jev-harvest", "ok": meta["ok"],
                              "ms": meta["ms"], "tokens": meta["tokens"]}, src=src)
    if answers is None:
        return out
    ans = triage_answers(questions, answers)
    route, verify = triage_route(ex, ans, jev_policy("harvest"))
    out.update(answers=ans, route=route, verify=verify)
    if hp is None or not ref:
        return out
    risk = ans.get("risk") if isinstance(ans.get("risk"), dict) else {}
    p = {k: ans.get(q) for k, q in TRIAGE_P}
    p["risk"] = risk.get("score")
    e = {"ev": "triage", "ref": ref, "route": route, "verify": verify,
         "p": {k: v for k, v in p.items() if isinstance(v, float)}}
    if triage_cause(out) in CAUSES:
        e["cause"] = triage_cause(out)
    if trimmed:
        e["trimmed"] = trimmed
    with BATCH_LOCK:
        bad = validate_event(e) or check_ref(hp, e)
        if bad:
            print(f"{'native' if src == 'scribe' else 'dispatch'}: triage record failed ({bad})",
                  file=sys.stderr)
        else:
            append_event(hp, e, src=src)
    return out


def triage_line(t):
    """The route, the cause when the judge named one — what the ev:triage row records — and
    the numbers behind the route, as one line reads them: `triage failed · cause transient
    (done .03 · blocked .23 · ask .14 · creep .15 · verify yes)`. The one shape every surface
    prints: the wrapper's stream, the lane record, --watch."""
    a = t["answers"] or {}
    nums = " · ".join(f"{label} {_pp(a.get(q))}" for label, q in
                      (("done", "claims_done"), ("blocked", "reports_blocked"),
                       ("ask", "needs_decision"), ("creep", "scope_creep")))
    cause = triage_cause(t)
    named = f" · cause {cause}" if cause in CAUSES else ""
    return f"triage {t['route']}{named} ({nums} · verify {'yes' if t['verify'] else 'no'})"


def lane_report(en, outdir):
    """What the lane said: its stdout, which codex keeps for the agent's own output (the
    banner and footer ride stderr)."""
    return _read_text(outdir / f"{en['id']}.out")


def triage_entry(hp, en, ex, outdir, claim, jrnl):
    """A batch lane's triage → its journal record. The files in the outdir are the lane."""
    eid = en["id"]
    state = triage_state(en.get("scope"), en.get("kind"), en.get("prompt"), ex, claim,
                         lane_report(en, outdir),
                         stderr_excerpt(outdir / f"{eid}.err", LANE_EXECUTORS[en["executor"]]),
                         _read_text(outdir / f"{eid}.check"),
                         LANE_EXECUTORS[en["executor"]].workdir(en.get("args") or [],
                                                                en["cwd"]))
    t = triage(hp, state, ex, ex.get("dispatch"))
    rec = {"t": now_iso(), "event": "triage", "id": eid, "attempt": ex.get("attempt"),
           "dispatch": ex.get("dispatch"), **t}
    jrnl(rec)
    return rec


def triage_cause(rec):
    """The cause a triage record names, or None when there is no triage or it named none."""
    c = ((rec or {}).get("answers") or {}).get("cause")
    return c.get("choice") if isinstance(c, dict) else None


def cluster_excerpt(en, outdir):
    """What one failure looks like, in as few lines as still identify it: the tail of the
    check output when there was a check, else of stderr, plus the first line of the report
    that names an error. Short on purpose — the question asked of it is sameness, and the
    rest of a report is volume without signal for that one."""
    text = _read_text(outdir / f"{en['id']}.check")
    if text is None:
        text = stderr_excerpt(outdir / f"{en['id']}.err", LANE_EXECUTORS[en["executor"]]) or ""
    parts = ["\n".join(text.splitlines()[-CLUSTER_EXCERPT_LINES:])]
    for ln in (_read_text(outdir / f"{en['id']}.out") or "").splitlines():
        if CLUSTER_ERROR_RE.search(ln):
            parts.append(ln)
            break
    return "\n".join(p for p in parts if p.strip())


def cluster_failures(hp, failed, jrnl):
    """Greedy one-pass clustering of a batch's failures → id → cluster name (§3.6).

    Each failure is asked once against the representatives found so far, and the first one
    above `same_cause_at` takes it. One pass and a high threshold, because the reason to
    cluster is to stop paying N repair lanes for one defect (measured: 130 identical import
    failures, one missing pytest.ini) — not to find the optimal partition. A wrong merge
    hides a defect behind another one's diagnosis; a wrong split costs a second read."""
    at = _thr(jev_policy("failure-cluster"), "same_cause_at", 0.7)
    reps, members = [], []
    for item in failed:
        hit = None
        if reps:
            questions = {}
            for k in range(len(reps)):
                questions.update(jev_questions("failure-cluster", k=k))
            state = {"a": item, "reps": reps}
            answers, meta = judge(hp, "failure-cluster", state, questions)
            if hp is not None:
                with BATCH_LOCK:
                    append_event(hp, {"ev": "clerk", "name": "jev-cluster", "ok": meta["ok"],
                                      "ms": meta["ms"], "tokens": meta["tokens"]},
                                 src="wrapper")
            # A judge failure is not evidence of sameness: the entry keeps its own cluster.
            for k in range(len(reps)):
                a = (answers or {}).get(f"same_{k}")
                p = _num(a.get("noul")) if isinstance(a, dict) else None
                if p is not None and p >= at:
                    hit = k
                    break
        if hit is None:
            reps.append(item)
            members.append([item["id"]])
        else:
            members[hit].append(item["id"])
    out = {}
    for k, (rep, ids) in enumerate(zip(reps, members), 1):
        name = f"c{k}"
        out.update({i: name for i in ids})
        jrnl({"t": now_iso(), "event": "cluster", "cluster": name, "cause": rep["cause"],
              "members": ids, "excerpt": one_line(rep["excerpt"], 200)})
    return out


def _pp(v):
    """A probability as the table prints it: `.91`, or `-` when there is none."""
    return f"{v:.2f}".lstrip("0") if isinstance(v, float) else "-"


def _rel(p, cwd):
    try:
        return str(Path(p).relative_to(cwd))
    except ValueError:
        return str(p)


def check_mark(check_rc):
    return "-" if check_rc is None else ("pass" if check_rc == 0 else "fail")


def harvest_row(r, clusters, outdir, cwd):
    """One table line. The report column points where the diagnosis actually is: stderr for a
    lane that died, the check output when only the check did, the report otherwise."""
    en, ex, ans = r["en"], r["ex"], r["answers"]
    if ex.get("rc") != 0:
        ext = "err"
    elif ex.get("check_rc") not in (None, 0):
        ext = "check"
    else:
        ext = "out"
    cause = ans.get("cause") if isinstance(ans.get("cause"), dict) else {}
    if r["route"] == "failed":
        route = f"failed {clusters.get(en['id'], '-')} {cause.get('choice') or '-'}"
        numbers = f"cause {_pp(cause.get('confidence'))}"
    elif ans:
        # A lane that did not fail may still carry a cause (an escalation over a missing tool):
        # named where the judge named one, as on every triage line.
        named = cause.get("choice") in CAUSES
        route = (r["route"] or "-") + (f" {cause['choice']}" if named else "")
        numbers = (f"done {_pp(ans.get('claims_done'))} "
                   f"blocked {_pp(ans.get('reports_blocked'))} "
                   f"ask {_pp(ans.get('needs_decision'))} "
                   f"creep {_pp(ans.get('scope_creep'))}")
    else:
        route, numbers = r["route"] or "-", "-"
    report = _rel(outdir / f"{en['id']}.{ext}", cwd)
    return [en["id"], str(ex.get("rc")), check_mark(ex.get("check_rc")),
            r["claim"] or "-", route, "yes" if r["verify"] else "-", numbers,
            f"→ {report}"]


# A finding starts at a bullet, a numbered item or a heading and runs to the next one — the
# shape a verification report actually has. Prose with none of them is not a list of findings,
# and splitting it on sentences would invent boundaries the lane did not write.
FINDING_START_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)]|#{1,6})\s+")
# One request carries two questions per finding. The cap is the request's size, not a judgment
# about the report: past it the first 60 are ranked and the rest are named on stderr.
FINDINGS_MAX = 60


def split_findings(report):
    """A verifier's report split into findings. Nothing is paraphrased and nothing is dropped:
    a finding is the lines from its bullet to the next one, so what gets ranked is what the
    lane wrote."""
    blocks = []
    for ln in (report or "").splitlines():
        if FINDING_START_RE.match(ln):
            blocks.append([ln])
        elif blocks:
            blocks[-1].append(ln)
    return [t for t in ("\n".join(b).strip() for b in blocks) if t]


def rank_findings(hp, en, report, attempt, jrnl):
    """A verification lane's findings, scored and sorted → the ranking (§3.6).

    A verifier is told to report everything and let the collection side filter (dispatch skill
    §4), and that filtering was a main turn per verifier. Here it is one request that scores
    each finding on its own, so main reads the top of a sorted list instead of the whole
    report. Severity and reality are separate questions on purpose: a confident style
    preference is not a blocking defect."""
    findings = split_findings(report)
    if not findings:
        return []  # a prose report has no findings to rank, and nothing is asked about it
    if len(findings) > FINDINGS_MAX:
        print(f"{en['id']}: {len(findings)} findings — ranking the first {FINDINGS_MAX}",
              file=sys.stderr)
        findings = findings[:FINDINGS_MAX]
    questions = {}
    for k in range(len(findings)):
        questions.update(jev_questions("verify", k=k))
    answers, meta = judge(hp, "verify", {"scope": en.get("scope"), "findings": findings},
                          questions)
    if hp is not None:
        with BATCH_LOCK:
            append_event(hp, {"ev": "clerk", "name": "jev-verify", "ok": meta["ok"],
                              "ms": meta["ms"], "tokens": meta["tokens"]}, src="wrapper")
    if answers is None:
        # The ok:false row is the record. An empty ranking would read as a report that found
        # nothing, which is the opposite of what happened.
        return []
    ans = triage_answers(questions, answers)
    ranked = []
    for k, text in enumerate(findings):
        sev = ans.get(f"severity_{k}")
        ranked.append({"k": k, "severity": sev.get("score") if isinstance(sev, dict) else None,
                       "real": ans.get(f"real_{k}"),
                       # Folded to one line: the head is a table cell, and the whole finding
                       # is still in the lane's own report.
                       "head": one_line(text, 100)})

    def order(f):
        # An unanswered finding sorts last: a gap is not a severity of zero.
        return (-(f["severity"] if f["severity"] is not None else -1.0),
                -(f["real"] if f["real"] is not None else -1.0))

    ranked.sort(key=order)
    jrnl({"t": now_iso(), "event": "findings", "id": en["id"], "attempt": attempt,
          "ranked": ranked})
    return ranked


def finding_line(f):
    """One ranked finding, printed under its entry's row in the harvest table."""
    sev = f"{f['severity']:.1f}" if isinstance(f["severity"], float) else "-"
    return f"  ▸ {sev} real {_pp(f['real'])}  {f['head']}"


def run_harvest(mp, entries, journal, outdir, hp, fresh=()):
    """The end of every batch run (DESIGN §3.6): read everything, launch nothing → the counts
    the run's summary line carries.

    Every exited entry is read — its latest attempt's triage when the lane exit already wrote
    one, a fresh triage when it did not (the judge was off or failed then) — the failures are
    clustered, and the result is one table main can scan instead of N reports main would have
    to open. With the judge off the deterministic half still prints: the table is a reading of
    the journal first and a reading of the judge second, and the half that needs no key must
    not vanish with it."""
    on = jev_backend(hp) != "off"
    if not on:
        print("harvest: judge off — no TYPESAFE_API_KEY; showing the deterministic part only",
              file=sys.stderr)
    cwd = Path.cwd()
    with batch_lock(mp):
        state, launches = journal_state(journal), journal_launches(journal)
    _, _, exits, triages = state
    # A newer attempt live in another process (the Workflow face) makes the latest exit stale:
    # read now, it would be triaged and counted as a failure a rerun relaunches.
    running = [en["id"] for en in entries
               if entry_decision(state, launches, en["id"])[0] == "running"]
    claims = executor_claims(read_ledger(hp)) if hp is not None else {}

    def jrnl(rec):
        journal_append(mp, journal, rec)

    rows, failed = [], []
    for en in entries:
        ex = exits.get(en["id"])
        if ex is None or en["id"] in running:
            continue  # never exited, or running again: there is nothing to read yet
        r = {"en": en, "ex": ex, "claim": claims.get(ex.get("dispatch")),
             "route": None, "verify": None, "answers": {}, "findings": []}
        rec = triages.get(en["id"])
        # A triage of this very attempt is reused: a second read of an unchanged lane would be
        # a second ev:triage row for one fact. One that failed is asked again — on a later
        # run, not seconds after the same judge just failed at this run's lane exit.
        reuse = rec and rec.get("attempt") == ex.get("attempt") and (
            rec.get("route") or en["id"] in fresh)
        if not reuse:
            rec = triage_entry(hp, en, ex, outdir, r["claim"], jrnl) if on else None
        if rec:
            r.update(route=rec["route"], verify=rec["verify"], answers=rec["answers"] or {})
        if on and en.get("kind") == "verify":
            r["findings"] = rank_findings(hp, en, lane_report(en, outdir),
                                          ex.get("attempt"), jrnl)
        rows.append(r)
        if r["route"] == "failed":
            failed.append({"id": en["id"], "cause": triage_cause(r),
                           "excerpt": cluster_excerpt(en, outdir)})
    clusters = cluster_failures(hp, failed, jrnl) if failed else {}

    rows.sort(key=lambda r: ROUTE_ORDER.index(r["route"])
              if r["route"] in ROUTE_ORDER else len(ROUTE_ORDER))
    head = ["id", "rc", "check", "claim", "route", "verify", "key numbers", "→ report"]
    table = [harvest_row(r, clusters, outdir, cwd) for r in rows]
    widths = [max(len(line[i]) for line in [head] + table) for i in range(len(head))]

    def fmt(line):
        return "  ".join(c.ljust(w) for c, w in zip(line, widths)).rstrip()

    ranked = any(r["findings"] for r in rows)
    top = int(_thr(jev_policy("verify"), "show_top", 5)) if ranked else 0
    print(fmt(head))
    for r, line in zip(rows, table):
        print(fmt(line))
        # A verification lane's findings ride under its own row, worst first: the table stays
        # one read, and the ranking is next to the lane it is about.
        for f in r["findings"][:top]:
            print(finding_line(f))
    if running:
        print(f"not in the table — running in another process: {', '.join(running)}")

    counts = collections.Counter(r["route"] or "-" for r in rows)
    verdicts = mp.parent / f"{mp.stem}.verdicts.jsonl"
    vrows = [{"entry": r["en"]["id"], "attempt": r["ex"].get("attempt"), "result": "accepted",
              "note": f"triage accept-candidate: done {r['answers'].get('claims_done'):.2f}, "
                      f"check {check_mark(r['ex'].get('check_rc'))}; confirmed by main"}
             for r in rows if r["route"] == "accept-candidate"
             and isinstance(r["answers"].get("claims_done"), float)]
    if on:
        # Rewritten every harvest, never appended to: a stale row from an earlier harvest
        # would be piped into the ledger as this one's verdict.
        verdicts.write_text("".join(json.dumps(v, ensure_ascii=False) + "\n" for v in vrows),
                            encoding="utf-8")
    if rows and on:
        print()
        print("routes: " + ", ".join(f"{k} {n}" for k, n in counts.most_common()))
    by_cluster = collections.Counter(clusters.values())
    for name in sorted(by_cluster, key=lambda n: int(n[1:])):
        # Assignment is greedy, so a cluster's first member is the representative it was
        # opened with — the excerpt every other member was judged the same as.
        rep = next(f for f in failed if clusters.get(f["id"]) == name)
        n = by_cluster[name]
        print(f"{name} · {rep['cause'] or '-'} · {n} lane{'' if n == 1 else 's'} · "
              f"{one_line(rep['excerpt'], 120)}")
    relaunchable = sorted({f["cause"] for f in failed
                           if f["cause"] in RELAUNCHABLE_CAUSES})
    if relaunchable:
        print(f"hippo dispatch --batch {_rel(mp, cwd)}  # a rerun relaunches the "
              f"{', '.join(relaunchable)} failures")
    if vrows:
        print(f"hippo log outcome --from-batch {_rel(journal, cwd)} < {_rel(verdicts, cwd)}")
    out = {"harvested": len(rows), "clusters": len(by_cluster),
           "verdicts": str(verdicts) if on else None}
    if on and rows:
        out["routes"] = dict(counts)
    return out


# --- the plan (DESIGN §3.6 — the judge measures the brief, code prices it) ------

PLAN_TIERS = ("cheap", "mid", "top")


def price_ladder(prices):
    """The codex lane's three tiers, read off the gpt rows' *distinct input prices*: the
    lowest price level is `cheap`, the highest is `top`, the second highest is `mid`. Levels,
    not rows — two generations of one model can sit at the same price (the sheet has carried
    fable-5 and fable-5-1, opus-4-8 and opus-5), and "second most expensive row" would make
    `mid` a `top` twin. Within a level the sheet's first row wins, because the sheet lists the
    current model first. A `legacy` row is no level at all: back on the sheet, gpt-5.6-sol at
    $4 would be `mid` in place of gpt-6-sol at $2. Read at call time, so a price refresh moves
    the ladder — the frozen version of this is the routing.yaml the NOT-list retired (§4)."""
    by_price = {}
    for m, v in routable_models(prices).items():
        if str(m).startswith("gpt-"):
            by_price.setdefault(float((v or {}).get("input", 0.0)), m)
    if not by_price:
        return {}
    levels = [by_price[p] for p in sorted(by_price)]
    # A sheet carrying one or two gpt levels still has three tiers: they
    # collapse onto what exists rather than naming a model that does not.
    return dict(zip(PLAN_TIERS, (levels[0], levels[max(0, len(levels) - 2)], levels[-1])))


def entry_exec(en):
    """The exec an entry already names, or None when the plan is being asked to fill it in."""
    return f"{en['executor']}/{en['model']}/{en['effort'] or '-'}" if en["model"] else None


def plan_scores(ans):
    """The three difficulty scores, or None when the reply did not carry all three. A score
    that did not come back is not a low one, so a partial reply suggests nothing at all."""
    out = []
    for qid in ("scope", "novelty", "spec"):
        a = ans.get(qid)
        v = _num(a.get("score")) if isinstance(a, dict) else None
        if v is None:
            return None
        out.append(v)
    return out


def plan_tier(scores, policy):
    """The tier this brief's difficulty demands, before any evidence. The judge scored the
    three ladders; every comparison against them happens here (§2 judge guardrails)."""
    scope, novelty, spec = scores
    if (novelty >= _thr(policy, "top_novelty", 2.0) or spec >= _thr(policy, "top_spec", 2.0)
            or scope >= _thr(policy, "top_scope", 2.5)):
        return "top"
    if novelty >= _thr(policy, "mid_novelty", 1.0) or scope >= _thr(policy, "mid_scope", 1.5):
        return "mid"
    return "cheap"


def plan_kinds():
    """The kind vocabulary, read from the spec's own `kind_fit` criteria. The scribe's table is
    copied into exactly one place, and a second copy in code is how two of them drift."""
    return set(jev_spec("route")["questions"]["kind_fit"].get("criteria") or {})


def plan_evidence(cells, kind, ex):
    """What the ledger says about this kind × exec → (the text the table prints, the first-pass
    rate or None). A cell under the sample threshold is named with its n rather than dropped:
    the reader must be able to tell a thin cell from an absent one (§3.6b), and neither of them
    moves a suggestion."""
    b = cells.get((kind, ex))
    if b is None:
        return "no evidence", None
    n = prior_n(b)
    if n < PRIOR_MIN_SAMPLE:
        return f"no evidence (n={n})", None
    return f"priors {kind}×{ex} {b['accepted']}/{n}", b["accepted"] / n


def plan_adjust(en, effort, tier, ladder, cells, policy):
    """Difficulty picked a tier; the ledger moves it at most one step → (tier, evidence, note).

    The candidate's own record is read first: a tier this kind keeps failing at argues against
    itself more directly than a cheaper tier's record argues for the drop. Then the cheapest
    tier whose record clears the bar, which is the question §9.6 said routing actually asks."""
    def ex_of(t):
        return f"{en['executor']}/{ladder[t]}/{effort}"

    i = PLAN_TIERS.index(tier)
    text, rate = plan_evidence(cells, en["kind"], ex_of(tier))
    below = _thr(policy, "bump_below", 0.5)
    if rate is not None and rate < below and i + 1 < len(PLAN_TIERS):
        up = PLAN_TIERS[i + 1]
        note = f"{tier} → {up}: {text} is under {below:.2f} first-pass"
        return up, plan_evidence(cells, en["kind"], ex_of(up))[0], note
    at = _thr(policy, "drop_at", 0.8)
    for t in PLAN_TIERS[:i]:
        t_text, t_rate = plan_evidence(cells, en["kind"], ex_of(t))
        if t_rate is not None and t_rate >= at:
            return t, t_text, f"{tier} → {t}: {t_text} is at or over {at:.2f} first-pass"
    return tier, text, None


def model_tier(model, ladder, prices):
    """The tier a model sits on, read by its price level against the ladder's ends — a model
    between them is `mid`. None off the sheet: no guess. None on a `legacy` row too: a replaced
    model's price is not a tier (gpt-5.6-luna costs twice gpt-6-luna and would read `mid`)."""
    m = routable_models(prices).get(model) if ladder else None
    if m is None:
        return None
    price = float(m.get("input", 0.0))
    if price <= float(prices["models"][ladder["cheap"]].get("input", 0.0)):
        return "cheap"
    if price >= float(prices["models"][ladder["top"]].get("input", 0.0)):
        return "top"
    return "mid"


def tier_note(scores, policy, model, effort, ladder, prices, verb="routed to"):
    """A routed model two tiers away from what the brief's difficulty demands → one note, or
    None. Never a gate: main routed it, and main may know what the brief does not say."""
    demand, have = plan_tier(scores, policy), model_tier(model, ladder, prices)
    if have is None or abs(PLAN_TIERS.index(demand) - PLAN_TIERS.index(have)) < 2:
        return None
    scope, novelty, spec = scores
    return (f"reads {demand}-tier (scope {scope:.1f}, novelty {novelty:.1f}, spec {spec:.1f}) "
            f"— {verb} {model}/{effort}")


def route_brief(hp, scope, kind, brief):
    """The route spec asked over one brief → (compact answers, meta), metered as jev-plan."""
    questions = jev_questions("route")
    answers, meta = judge(hp, "route", {"scope": scope, "kind": kind, "brief": brief},
                          questions)
    if hp is not None:
        append_event(hp, {"ev": "clerk", "name": "jev-plan", "ok": meta["ok"],
                          "ms": meta["ms"], "tokens": meta["tokens"]}, src="wrapper")
    return (triage_answers(questions, answers) if answers is not None else {}), meta


def executor_directives(hp):
    """The live directives a lane's capsule will carry: audience executor or all (§9.4)."""
    if hp is None:
        return []
    return [d for d in directives(hp).values() if d.get("state") == "active"
            and (d.get("audience") or "all") in ("executor", "all")]


def brief_conflicts(hp, brief, live):
    """The brief beside the directives its lane will obey, one question per directive → the
    notes for those at or over `report_at`, worst first. A brief and a standing rule that
    contradict each other are a NO-GO the lane cannot avoid (measured) — cheaper said before
    the launch than read in the report after it."""
    if not brief or not live:
        return []
    questions = {}
    for i in range(len(live)):
        questions.update(jev_questions("brief-check", i=i))
    answers, meta = judge(hp, "brief-check",
                          {"brief": brief, "directives": [directive_as_state(d) for d in live]},
                          questions)
    if hp is not None:
        append_event(hp, {"ev": "clerk", "name": "jev-brief", "ok": meta["ok"],
                          "ms": meta["ms"], "tokens": meta["tokens"]}, src="wrapper")
    at = _thr(jev_policy("brief-check"), "report_at", 0.7)
    hits = [(jev_noul(answers, f"conflict_{i}"), d) for i, d in enumerate(live)]
    return [f"brief may conflict with directive {d['id']} ({p:.2f}): "
            f"{one_line(d.get('text', ''), 80)}"
            for p, d in sorted((h for h in hits if h[0] is not None and h[0] >= at),
                               key=lambda h: -h[0])]


def plan_entry(hp, en, cells, ladder, policy, prices, live):
    """One entry: one request about its brief and one about the directives its lane will
    obey, then everything code derives from the answers (§3.6) → the table row, the notes it
    earned and the `.plan.jsonl` record."""
    ans, meta = route_brief(hp, en.get("scope"), en.get("kind"), en.get("prompt"))
    scores = plan_scores(ans)
    notes, tier, model, effort = [], None, None, None
    if scores is not None and en["model"]:
        note = tier_note(scores, policy, en["model"], en["effort"], ladder, prices)
        if note:
            notes.append(note)
    if scores is not None and ladder and LANE_EXECUTORS[en["executor"]].ladder:
        effort = "high" if scores[1] >= _thr(policy, "high_effort_novelty", 2.0) else "medium"
        tier, evidence, note = plan_adjust(en, effort, plan_tier(scores, policy), ladder,
                                           cells, policy)
        model = ladder[tier]
        if note:
            notes.append(note)
    else:
        # No difficulty, no suggestion — inventing a tier out of a failed request is the one
        # thing this must not do. What the entry already routes to is still worth its evidence.
        cur = entry_exec(en)
        evidence = plan_evidence(cells, en["kind"], cur)[0] if cur else "-"
    verifiable = ans.get("verifiable")
    if (isinstance(verifiable, float) and verifiable < _thr(policy, "check_below", 0.3)
            and not en["check"]):
        notes.append("add a check — the brief names no machine-verifiable completion")
    fit = ans.get("kind_fit") if isinstance(ans.get("kind_fit"), dict) else {}
    conf = fit.get("confidence")
    # PRIORS aggregates on kind, so a stray tag is a column of one — worth saying while the
    # manifest is still being edited, and only when the judge is confident about the reading.
    if (en["kind"] not in plan_kinds() and isinstance(conf, float)
            and conf >= _thr(policy, "kind_at", 0.7)):
        notes.append(f'kind "{en["kind"]}" reads as {fit["choice"]} ({conf:.2f})')
    notes += brief_conflicts(hp, en["prompt"], live)

    def cell(qid):
        a = ans.get(qid)
        v = a.get("score") if isinstance(a, dict) else None
        return f"{v:.2f}" if isinstance(v, float) else "-"

    row = [en["id"], cell("scope"), cell("novelty"), cell("spec"), _pp(verifiable),
           entry_exec(en) or "-",
           f"{en['executor']}/{model}/{effort}" if model else "-", evidence]
    rec = {"t": now_iso(), "id": en["id"],
           "difficulty": {q: ans.get(q) for q in ("scope", "novelty", "spec", "verifiable")},
           "kind_fit": ans.get("kind_fit"), "suggested": {"model": model, "effort": effort},
           "evidence": evidence, "jev": meta}
    return {"id": en["id"], "row": row, "notes": notes, "rec": rec, "tier": tier}


def plan_pass(mp, entries, hp, out, write=True):
    """The plan (DESIGN §3.6): the judge measures each brief, code prices it → the rows, printed
    to `out` — stdout for a dry run, stderr ahead of a launch. `write=False` leaves
    `<manifest>.plan.jsonl` to the caller (one `--entry` merges its own record into it).

    §9.6 turned routing into "the cheapest exec that clears the bar", and PRIORS answers half
    of it — what a kind × exec has cost and returned. The half it cannot know before a launch
    is how hard *this* brief is. The judge measures the brief, code maps that onto the price
    sheet and the ledger's cells: the suggestion is computed fresh per batch and expires with
    it, which is the shape routing.yaml was retired in favour of (§4)."""
    on = jev_backend(hp) != "off"
    prices = load_prices()
    cells = prior_cells(read_ledger(hp), prices) if hp is not None else {}
    policy = jev_policy("route")
    live = executor_directives(hp) if on else []

    ladder = price_ladder(prices)
    print("ladder codex: "
          + (" · ".join(f"{t} {ladder[t]}" for t in PLAN_TIERS) if ladder
             else "no codex model on the price sheet — no suggestion"), file=out)

    rows = []
    for en in entries:
        if on:
            rows.append(plan_entry(hp, en, cells, ladder, policy, prices, live))
            continue
        # The deterministic half: what the manifest already routes to, and what the ledger
        # says about it. It must not vanish with the key (§3.9).
        cur = entry_exec(en)
        rows.append({"id": en["id"], "notes": [], "rec": None, "tier": None,
                     "row": [en["id"], "-", "-", "-", "-", cur or "-", "-",
                             plan_evidence(cells, en["kind"], cur)[0] if cur else "-"]})

    head = ["id", "scope", "novelty", "spec", "verifiable", "exec now", "suggested",
            "evidence"]
    table = [r["row"] for r in rows]
    widths = [max(len(line[i]) for line in [head] + table) for i in range(len(head))]
    for line in [head] + table:
        print("  ".join(c.ljust(w) for c, w in zip(line, widths)).rstrip(), file=out)
    notes = [(r["id"], n) for r in rows for n in r["notes"]]
    if notes:
        print(file=out)
        for eid, note in notes:
            print(f"{eid}: {note}", file=out)

    if on and write:
        # Rewritten every run, never appended to: a batch has one routing decision, and a
        # stale record beside a fresh one would be joined as this one's.
        plan = mp.parent / f"{mp.stem}.plan.jsonl"
        plan.write_text("".join(json.dumps(r["rec"], ensure_ascii=False) + "\n" for r in rows),
                        encoding="utf-8")
    return rows


def plan_records(mp):
    """`<manifest>.plan.jsonl` → {entry id: record}; empty when there is none."""
    out = {}
    for line in (_read_text(mp.parent / f"{mp.stem}.plan.jsonl") or "").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            out[rec.get("id")] = rec
    return out


def js(value):
    """A JSON value as JavaScript source. ensure_ascii, so no quote, backslash, newline or
    U+2028/2029 a manifest carries can end a string or a line early."""
    return json.dumps(value, ensure_ascii=True)


def routed(plan, en):
    """(model, effort) an entry launches on: its own, else what the plan suggested for it
    (route_one) — model None where neither names one."""
    if en["model"] is not None:
        return en["model"], en["effort"]
    suggested = (plan.get(en["id"]) or {}).get("suggested") or {}
    return suggested.get("model"), suggested.get("effort") or en["effort"]


def workflow_face(mp, concurrency, entries, plan):
    """`<manifest>.workflow.js`, the batch's Workflow face (§3.6): every entry runs as `hippo
    dispatch --batch <manifest> --entry <id>` under a hippo:lane relay, at most `concurrency`
    at once, and the run returns {entry id: the relay's reply}. Each relay is given its lane's
    label as its model (relay_label, off the entry as `plan` routes it): that is what a queued
    agent is shown as, and what the mod keeps once it runs — an `--entry` command names no
    model for it to read. Rules a Workflow script must
    keep: `meta` first and a pure literal (here, JSON), plain JavaScript, no clock or randomness,
    nothing but the agent() global — and every string from the manifest is JSON-encoded."""
    mp = mp.resolve()
    kinds = list(dict.fromkeys(en["kind"] for en in entries))
    meta = {"name": "hippo-batch-" + (re.sub(r"[^a-z0-9]+", "-", mp.stem.lower()).strip("-")
                                      or "manifest"),
            "description": f"{len(entries)} codex lanes of {mp.name}, "
                           f"{min(concurrency, len(entries))} at once — "
                           "hippo dispatch --batch, one hippo:lane relay per entry",
            "phases": [{"title": k} for k in kinds]}
    lanes = [{"id": en["id"], "label": one_line(en["scope"], LANE_SCOPE_CHARS),
              "phase": en["kind"], "model": relay_label(en["executor"], *routed(plan, en)),
              "cmd": f"hippo dispatch --batch {shlex.quote(str(mp))} --entry "
                     f"{shlex.quote(en['id'])}"}
             for en in entries]
    path = mp.parent / f"{mp.stem}.workflow.js"
    path.write_text(
        f"export const meta = {js(meta)}\n\n"
        "// Written by hippo dispatch --batch <manifest> --dry-run (hippo DESIGN 3.6) and\n"
        "// rewritten by every dry run. The harvest is hippo dispatch --batch <manifest>, after.\n"
        f"const CONCURRENCY = {concurrency}\n"
        "const LANES = [\n" + "".join(f"  {js(lane)},\n" for lane in lanes) + "]\n\n"
        "const replies = Object.fromEntries(LANES.map(lane => [lane.id, null]))\n"
        "let next = 0\n"
        "async function relay() {\n"
        "  while (next < LANES.length) {\n"
        "    const lane = LANES[next++]\n"
        "    replies[lane.id] = await agent(lane.cmd,\n"
        "      {agentType: 'hippo:lane', label: lane.label, phase: lane.phase, "
        "model: lane.model})\n"
        "  }\n"
        "}\n"
        "await Promise.all(Array.from({length: Math.min(CONCURRENCY, LANES.length)}, relay))\n"
        "return replies\n", encoding="utf-8")
    return path


def run_dry(mp, entries, hp, concurrency):
    """`--batch <manifest> --dry-run`: launches nothing, prints the plan, and writes the
    Workflow face. The manifest is not modified — main edits it, or launches it as it is and
    lets an unrouted entry take the suggestion."""
    on = jev_backend(hp) != "off"
    if not on:
        print("--dry-run: judge off — no TYPESAFE_API_KEY; showing the deterministic part only",
              file=sys.stderr)
    rows = plan_pass(mp, entries, hp, sys.stdout)
    # What `--entry` would route each model-less entry by (route_one), read off the plan file
    # this dry run just wrote — or, with the judge off, one an earlier dry run left.
    plan = plan_records(mp)
    face = workflow_face(mp, concurrency, entries, plan)
    bare = [en["id"] for en in entries if routed(plan, en)[0] is None]
    if bare:
        why = ("the judge suggested none" if on else
               "no plan record routes them and the judge is off (no TYPESAFE_API_KEY)")
        print(f"dispatch --batch: no model for {', '.join(bare)} — {why}: their relays would "
              "stop at `model is required`; set model in defaults or the entry, then dry-run "
              "again", file=sys.stderr)
    print(f"dispatch --batch: Workflow face written — run it as Workflow({{scriptPath: "
          f"{json.dumps(str(face), ensure_ascii=False)}}}), then `hippo dispatch --batch "
          f"{shlex.quote(str(mp))}` for the harvest", file=sys.stderr)
    tiers = collections.Counter(r["tier"] for r in rows if r["tier"])
    summary = {"total": len(entries), "suggested": sum(tiers.values()),
               "plan": str(mp.parent / f"{mp.stem}.plan.jsonl") if on else None,
               "manifest": str(mp), "workflow": str(face)}
    if tiers:
        summary["tiers"] = dict(tiers)
    print(json.dumps(summary, ensure_ascii=False))
    sys.exit(0)


def held_cause(triage):
    """The cause a relaunch cannot clear that the latest triage named, or None."""
    cause = triage_cause(triage)
    return cause if cause in CAUSES and cause not in RELAUNCHABLE_CAUSES else None


def entry_decision(state, launches, eid):
    """What the journal says to do with one entry → (what, detail):

    - `done` and its exit record: the latest exit and its check passed;
    - `running` and that lane's dispatch id: the latest launch has no exit yet, and the process
      that launched it still runs — another process's lane, live (the Workflow face runs each
      entry in a process of its own, beside any full run);
    - `held` and the cause: the latest triage named one a relaunch cannot clear — `capability`
      or `spec` needs a different brief, and running it unchanged buys the same failure twice;
    - `launch` and the attempt it would be. No triage, or a triage that named no cause,
      relaunches: a filter that cannot read the cause must not be the reason a lane is dropped,
      and a launch whose process died before its exit line (SIGKILLed) relaunches too."""
    attempts, done, exits, triages = state
    if eid in done:
        return "done", exits[eid]
    launch = launches.get(eid)
    if (launch is not None and isinstance(launch.get("dispatch"), str)
            and (exits.get(eid) or {}).get("attempt", 0) < launch["attempt"]
            and pid_alive(launch.get("pid"))):
        return "running", launch["dispatch"]
    cause = held_cause(triages.get(eid))
    if cause:
        return "held", cause
    return "launch", attempts.get(eid, 0) + 1


def journal_decisions(journal, ids):
    """{id: entry_decision} off one read of the journal; with none yet, every id launches as
    attempt 1. Read under the batch lock — and before a launch, in the very region that appends
    the launch line (BatchRun.run_entry), so no two processes launch one entry, and an attempt
    number names one launch."""
    if not journal.exists():
        return {eid: ("launch", 1) for eid in ids}
    state, launches = journal_state(journal), journal_launches(journal)
    return {eid: entry_decision(state, launches, eid) for eid in ids}


def resume_split(entries, journal):
    """What a run over an existing journal relaunches → (done, todo, held, running): the
    entries in entry_decision's four answers — done ids, entries to launch, (entry, cause)
    pairs and {id: dispatch id of the live lane}."""
    ids = journal_decisions(journal, [en["id"] for en in entries])
    done, todo, held, running = set(), [], [], {}
    for en in entries:
        what, detail = ids[en["id"]]
        if what == "done":
            done.add(en["id"])
        elif what == "running":
            running[en["id"]] = detail
        elif what == "held":
            held.append((en, detail))
        else:
            todo.append(en)
    return done, todo, held, running


class BatchRecord:
    """`.hippo/lanes/<bid>.json` — a full batch run as one row (§3.6): the counts, the lanes
    running now, the newest event, and at the end its status and where its harvest is. Written
    whole, by this process alone, at every lane start and exit and at the end; `--watch <bid>`
    and hooks/lane_row.ts read it with the running lanes' own records. Without .hippo/ there is
    no record, as there is none for a lane."""

    def __init__(self, bid, ld, mp, journal, total, todo):
        self.path = ld / f"{bid}.json" if ld is not None else None
        self.out = ld / f"{bid}.out" if ld is not None else None
        self.rec = {"id": bid, "manifest": str(mp.absolute()), "stem": mp.stem,
                    "pid": os.getpid(), "started": now_iso(), "total": total, "todo": todo,
                    "skipped": total - todo, "launched": 0, "running": 0, "ok": 0, "failed": 0,
                    "done": 0, "running_ids": [], "last": None, "last_at": None,
                    "journal": str(journal.absolute()), "harvest": None}
        self._write_failed = False
        self.write()

    def write(self):
        if self.path is None:
            return
        with BATCH_LOCK:
            try:
                write_durable(self.path, json.dumps(self.rec, ensure_ascii=False))
            except OSError as err:
                if not self._write_failed:  # a lost record makes a sound, once
                    self._write_failed = True
                    print(f"dispatch --batch: batch record not written ({err}) — the batch "
                          "runs on", file=sys.stderr)

    def event(self, text, counts):
        with BATCH_LOCK:
            self.rec.update(counts, last=text, last_at=now_iso())
            self.write()

    def killed(self, signum):
        """On record at once, not when the lanes have exited: Claude Code SIGKILLs the tree
        1.5s after its SIGTERM (§3.6, the kill trap)."""
        with BATCH_LOCK:
            if "status" not in self.rec:
                self.rec.update(status="killed", signal=signal.Signals(signum).name)
                self.write()

    def close(self, rc, harvest=None, error=None):
        """The harvest is kept beside the record — the table main reads, after the run's own
        shell is gone — and `ended` is written last."""
        if harvest is not None and self.out is not None:
            try:
                write_durable(self.out, harvest)
                self.rec["harvest"] = str(self.out.absolute())
            except OSError as err:
                print(f"dispatch --batch: harvest not kept ({err}) — it was printed above",
                      file=sys.stderr)
        if error:
            self.rec["error"] = one_line(error, 400)
        self.rec.setdefault("status", "exited")
        self.rec.update(rc=rc, ended=now_iso())
        self.write()


class BatchRun:
    """One process's share of a batch (§3.6): the journal, the lanes it runs, the signal that
    stops them, and the counts. A full run and an `--entry` run are the same machinery over a
    different set of entries; `face` marks the lanes the Workflow face launched."""

    def __init__(self, mp, hp, on, n, ld, record=None, face=None):
        self.mp, self.hp, self.on, self.n, self.ld = mp, hp, on, n, ld
        self.journal = mp.parent / f"{mp.stem}.journal.jsonl"
        self.outdir = mp.parent / f"{mp.stem}.out"
        self.parent = os.environ.get("HIPPO_DISPATCH", "")
        self.khala = khala_main(os.environ)  # main's khala address, asked once per run
        self.record, self.face = record, face
        self.stop = threading.Event()
        self.state = {"launched": 0, "ok": 0, "failed": 0, "done": 0, "warned": False,
                      "stopped": False}
        self.running, self.signaled = set(), []
        self.refused = {}  # id → (what, detail): the journal said no at the launch (run_entry)
        self.lanes_phase = False

    def jrnl(self, rec):
        journal_append(self.mp, self.journal, rec)

    def on_signal(self, signum, _frame):
        """While lanes can run, a signal stops further launches and is forwarded to every
        running lane's process group — each lane records itself killed, as a single dispatch
        does — and the run exits 128+signal once they have. Outside that phase (the plan pass,
        the harvest) it stops the run where it stands, and the batch record says so: kept
        swallowed there, a SIGTERM during the harvest once let the batch exit 0."""
        with BATCH_LOCK:
            if not self.signaled:
                self.signaled.append(signum)
            if not self.lanes_phase:
                raise SystemExit(128 + signum)
            self.stop.set()
            for lane in self.running:
                lane.stop(signum)

    def note(self, text):
        """The batch record learns of a lane start or exit."""
        if self.record is None:
            return
        with BATCH_LOCK:
            ids = [lane.rec["id"] for lane in sorted(self.running, key=lambda lane: lane.t0)]
            todo = self.n - len(self.refused)
            self.record.event(text, {"running": len(ids), "running_ids": ids, "todo": todo,
                                     "skipped": self.record.rec["total"] - todo,
                                     **{k: self.state[k] for k in
                                        ("launched", "ok", "failed", "done")}})

    def refuse(self, en, what, detail):
        """An entry the journal says not to launch: done or held is journaled as a skip, as at
        a run's start. A full run says so on stderr; an `--entry` run's caller answers the
        relay (entry_answer)."""
        if what in ("done", "held"):
            self.jrnl({"t": now_iso(), "event": "skip", "id": en["id"],
                       **({"why": f"cause {detail}"} if what == "held" else {})})
        with BATCH_LOCK:
            self.refused[en["id"]] = (what, detail)
        if self.face:
            return
        why = {"done": "another process finished it meanwhile",
               "running": f"running in another process since, as lane {detail} — a later "
                          "harvest reads it",
               "held": f"its latest triage named cause {detail} meanwhile"}[what]
        print(f"dispatch --batch: {en['id']} not launched — {why}", file=sys.stderr)
        self.note(f"{one_line(en['scope'], LANE_SCOPE_CHARS)}: not launched ({what})")

    def run_entry(self, en):
        """One entry's lane, start to finish: the launch decision, breaker, ledger row,
        journal, launch, check, usage, triage — the deterministic half of one delegation."""
        if self.stop.is_set():
            return
        hp = self.hp
        did = "d" + os.urandom(16).hex()
        e = {"ev": "dispatch", "id": did, "kind": en["kind"],
             "exec": f"{en['executor']}/{en['model']}/{en['effort']}",
             "scope": en["scope"], "depth": en["depth"]}
        if en["task"]:
            e["task"] = en["task"]
        if self.parent:
            e["parent"] = self.parent
        bad = validate_event(e)
        # Decision, verdict, dispatch record and launch line are ONE locked region. The verdict
        # prices the batch from the ledger, so each admitted child's row must land before the
        # next verdict reads — priced outside the lock, every worker admits against the
        # pre-batch total (measured: 4 sol children through a $20 budget). And the journal is
        # read again here: what this process read before — at a full run's start, before an
        # `--entry` was routed — may be stale, since other processes run this manifest's
        # entries too (the Workflow face). The lock spans processes, so a decision and its
        # launch line can never be split by another process's launch.
        with batch_lock(self.mp):
            what, detail = journal_decisions(self.journal, [en["id"]])[en["id"]]
            if what != "launch":
                self.refuse(en, what, detail)
                return
            attempt = detail
            verdict, msg = fanout_verdict(hp, self.parent, en["model"])
            if verdict == "stop":
                first = not self.state["stopped"]
                self.state["stopped"] = True
                self.stop.set()
                if first:
                    print(msg, file=sys.stderr)
                    self.jrnl({"t": now_iso(), "event": "stopped", "reason": msg})
                return
            if verdict == "warn":
                first = not self.state["warned"]
                self.state["warned"] = True
                if first:
                    print(msg, file=sys.stderr)
            ex = LANE_EXECUTORS[en["executor"]]
            rest = ex.entry_args(en)
            kh = khala_lane(self.khala, os.environ, did, en["task"], rest,
                            ex.workdir(rest, en["cwd"]), self.ld, ex)
            e.update(khala_fields(kh, KHALA_LEDGER))
            if bad:
                # Same stance as single dispatch: a lost record makes a sound, never a blocked launch.
                print(f"dispatch --batch: {en['id']}: record failed ({bad}) — the launch "
                      "proceeds anyway", file=sys.stderr)
                self.jrnl({"t": now_iso(), "event": "record_failed", "id": en["id"],
                           "dispatch": did, "reason": bad})
            elif hp is not None:
                append_event(hp, e, src="wrapper")
            # `pid`: while that process runs and no exit line follows, the launch is live.
            self.jrnl({"t": now_iso(), "event": "launch", "id": en["id"], "attempt": attempt,
                       "dispatch": did, "pid": os.getpid()})
        with BATCH_LOCK:
            self.state["launched"] += 1
        out_p, err_p = self.outdir / f"{en['id']}.out", self.outdir / f"{en['id']}.err"
        env = lane_env({**os.environ, "HIPPO_DISPATCH": did, "HIPPO_DEPTH": str(en["depth"]),
                        "PATH": lane_path(), **({"HIPPO_DIR": str(hp)} if hp is not None else {})},
                       kh)
        # The same lane machinery as a single dispatch (§3.6): <id>.err keeps its shape (the
        # raw stderr, byte for byte), the compact stream joins the batch's own stderr, and the
        # record lands in .hippo/lanes/ under the dispatch id.
        lane = ex.lane(did, en["scope"], e["exec"], self.ld / f"{did}.json" if self.ld else None,
                       err_p, out_p, en["kind"], en["task"], en["depth"],
                       ex.resume_args(rest, en["cwd"]), face=self.face, khala=kh)
        if self.face:
            # The Workflow face's relay greps this, as it does a single dispatch's — printed
            # once the record exists, so a watcher never races it into existence.
            print(f"dispatch:{did}", flush=True)
        if kh:
            lane.say(khala_said(kh))
        # The entry's timeout bounds the whole lane, capacity waits and resumes included.
        deadline = None if en["timeout"] is None else time.monotonic() + en["timeout"]

        def run_once(tail):
            argv = rest if tail is None else [*lane.rec["codex_args"], *tail]
            with out_p.open("wb") as fo:  # the report is the last attempt's
                try:
                    child = ex.popen(argv, env, en["cwd"], fo)
                except OSError as oe:
                    fe.write(f"could not run {ex.name}: {oe}\n".encode())
                    return 127, False
                lane.launched(child.pid)
                if tail is None:
                    self.note(f"{lane.label}: started")
                timed_out = pump_lane(child, lane, fe, deadline)
                rc = child.wait()
                if not ex.stdout_report:
                    lane.deliver(fo)
                return rc, timed_out

        # Running from before the launch to after the last attempt: a signal reaches the lane
        # in a capacity wait too, and one that lands before codex starts kills it as it starts.
        with BATCH_LOCK:
            self.running.add(lane)
            if self.signaled:
                lane.stop(self.signaled[0])
        try:
            with err_p.open("wb") as fe:
                rc, timed_out = run_lane(lane, run_once, fe, lane.rec.get("codex_args"),
                                         deadline)
        finally:
            with BATCH_LOCK:
                self.running.discard(lane)
        if timed_out:
            lane.rec["timed_out"] = True
        lane.finish(rc, "killed" if lane.signal is not None or timed_out else "exited")

        # Cost was incurred whatever rc says; a parse gap stays a gap in the ledger too.
        usage = lane.usage()
        # A usage row must join to a dispatch row: when the dispatch record failed, the
        # tokens still reach the journal below, just not the ledger.
        if usage is not None and hp is not None and bad is None:
            with BATCH_LOCK:
                append_event(hp, {"ev": "usage", "ref": did, **usage}, src="wrapper")

        check_rc = None
        if en["check"]:
            try:
                r = subprocess.run(en["check"], shell=True, cwd=en["cwd"],
                                   capture_output=True, text=True, timeout=CHECK_TIMEOUT)
                check_rc, check_out = r.returncode, (r.stdout or "") + (r.stderr or "")
            except subprocess.TimeoutExpired:
                check_rc, check_out = -1, f"timeout {CHECK_TIMEOUT}s\n"
            check_p = self.outdir / f"{en['id']}.check"
            check_p.write_text(check_out, encoding="utf-8")
            # On the lane's record too: its relay's reply is what main reads of this lane.
            lane.rec.update(check_rc=check_rc, check=str(check_p.absolute()))

        rec = {"t": now_iso(), "event": "exit", "id": en["id"], "attempt": attempt,
               "dispatch": did, "rc": rc, "check_rc": check_rc}
        if timed_out:
            rec["timed_out"] = True
        rec["tokens"] = usage["tokens"] if usage else None
        self.jrnl(rec)

        # Triage at lane exit (§3.6): one calibrated read of the whole report, while the
        # files are hot and main is not in the loop. With the judge off it does not exist —
        # no record, no column, no changed line.
        route = t = None
        if self.on:
            claim = executor_claims(read_ledger(hp)).get(did) if hp is not None else None
            t = triage_entry(hp, en, rec, self.outdir, claim, self.jrnl)
            route = t["route"]
        lane.close(t)

        ok = rc == 0 and check_rc in (None, 0)
        with BATCH_LOCK:
            self.state["ok" if ok else "failed"] += 1
            self.state["done"] += 1
            line = (f"[{self.state['done']}/{self.n}] {en['id']} rc={rc} "
                    f"check={check_mark(check_rc)} {did}")
            if self.on:
                # A triage that failed shows as "-": the gap is a fact about the batch too.
                line += f" triage={route or '-'}"
                if lane.rec.get("cause"):
                    line += f" cause={lane.rec['cause']}"
            print(line, file=sys.stderr)
        how = (f"killed by {lane.rec['signal']}" if lane.rec.get("signal") else
               "timed out" if timed_out else f"exited rc={rc}")
        self.note(f"{lane.label}: {how}"
                  + (f" · check {check_mark(check_rc)}" if en["check"] else ""))

    def run_all(self, todo, concurrency):
        """The fan-out. The main thread wakes twice a second, so a signal is on the batch
        record within 0.5s, as it is on each lane's."""
        with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
            pending = {pool.submit(self.run_entry, en) for en in todo}
            while pending:
                finished, pending = concurrent.futures.wait(pending, timeout=0.5)
                for f in finished:
                    f.result()  # a wrapper bug dies loudly, never as a silently thinner batch
                if self.signaled and self.record is not None:
                    self.record.killed(self.signaled[0])

    def full(self, entries, split, concurrency, resumed):
        """A full run: the resume decision said, the plan ahead of the launch, the lanes, and
        the harvest → (rc, the harvest as printed)."""
        done_ids, todo, held, running = split
        mp = self.mp
        if resumed and (todo or held):
            print(f"resuming {mp}: {len(todo)} to relaunch, {len(held)} skipped",
                  file=sys.stderr)
        by_cause = {}
        for en, cause in held:
            by_cause.setdefault(cause, []).append(en["id"])
        for cause, ids in by_cause.items():
            print(f"skipped {len(ids)} (cause {cause}): {', '.join(ids)} — a different brief, "
                  "then a new entry", file=sys.stderr)
        if running:
            print(f"left alone {len(running)} still running in another process: "
                  f"{', '.join(running)} — a later harvest reads them",
                  file=sys.stderr)

        if todo and self.on:
            # Auto-routing: the plan runs over what is about to launch, and an entry that left
            # model unset takes the suggestion. The table goes to stderr — stdout is the harvest's.
            self.note(f"planning {len(todo)} entries")
            rows = {r["id"]: r for r in plan_pass(mp, todo, self.hp, sys.stderr)}
            unrouted = []
            for en in todo:
                if en["model"] is None:
                    suggested = rows[en["id"]]["rec"]["suggested"]
                    if suggested["model"] is None:
                        unrouted.append(en["id"])
                    else:
                        en["model"], en["effort"] = suggested["model"], suggested["effort"]
            if unrouted:
                msg = (f"dispatch --batch: {mp}: model is required — the judge suggested none "
                       f"for {', '.join(unrouted)}; set it in defaults or the entry")
                if self.record is not None:
                    self.record.rec["error"] = msg
                die(msg, 2)
        self.outdir.mkdir(parents=True, exist_ok=True)

        for en in entries:
            if en["id"] in done_ids:
                self.jrnl({"t": now_iso(), "event": "skip", "id": en["id"]})
        for en, cause in held:
            self.jrnl({"t": now_iso(), "event": "skip", "id": en["id"], "why": f"cause {cause}"})
        if todo:
            self.lanes_phase = True
            try:
                self.run_all(todo, concurrency)
            finally:
                self.lanes_phase = False
        if self.signaled:
            # The harvest is a judge pass over every lane; a batch being stopped does not start
            # one. The journal holds every exit, so the same command resumes.
            print(f"dispatch --batch: stopped by {signal.Signals(self.signaled[0]).name} — "
                  f"running lanes were signalled and recorded; `hippo dispatch --batch {mp}` "
                  "resumes", file=sys.stderr)
            return 128 + self.signaled[0], None

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            harvest = run_harvest(mp, entries, self.journal, self.outdir, self.hp,
                                  {en["id"] for en in todo} - set(self.refused))
        total = len(entries)
        summary = {"total": total, "launched": self.state["launched"], "ok": self.state["ok"],
                   "failed": self.state["failed"],
                   "skipped": total - len(todo) + len(self.refused),
                   "stopped": self.state["stopped"], **harvest, "journal": str(self.journal),
                   "outdir": str(self.outdir)}
        text = buf.getvalue() + json.dumps(summary, ensure_ascii=False) + "\n"
        sys.stdout.write(text)
        sys.stdout.flush()
        # The rc is about this run's launches: a harvest-only run launched nothing, so nothing
        # it did failed — what the lanes did is in the table.
        return 2 if self.state["stopped"] else (1 if self.state["failed"] else 0), text


def run_full(mp, hp, on, concurrency, entries):
    """`hippo dispatch --batch <manifest>`: every entry the journal leaves to launch, then the
    harvest. stdout's first line is `batch:<bid>` — the one-row face: a hippo:lane relay greps
    it and watches the batch record, so a batch of any width is one agent row."""
    journal = mp.parent / f"{mp.stem}.journal.jsonl"
    resumed = journal.exists()
    split = (set(), entries, [], {})
    if resumed:
        with batch_lock(mp):
            split = resume_split(entries, journal)
    ld = lanes_dir_or_note(hp) if hp is not None else None
    bid = "b" + os.urandom(16).hex()
    record = BatchRecord(bid, ld, mp, journal, len(entries), len(split[1]))
    print(f"batch:{bid}", flush=True)
    run = BatchRun(mp, hp, on, len(split[1]), ld, record)
    prev = {s: signal.signal(s, run.on_signal) for s in LANE_SIGNALS}
    try:
        rc, harvest = run.full(entries, split, concurrency, resumed)
        if run.signaled:
            record.killed(run.signaled[0])
        record.close(rc, harvest)
    except BaseException as ex:  # die(), a signal outside the lanes, or a wrapper bug
        if run.signaled:
            record.killed(run.signaled[0])
        code = ex.code if isinstance(ex, SystemExit) else None
        record.close(code if isinstance(code, int) else 1,
                     error=None if isinstance(ex, SystemExit) else f"{type(ex).__name__}: {ex}")
        raise
    finally:
        for s, handler in prev.items():
            signal.signal(s, handler)
    sys.exit(rc)


def route_one(mp, hp, on, en):
    """An `--entry` with no model takes the routing the plan recorded for it — the dry run
    that wrote the Workflow face — or, with no record, is planned alone as a full run would
    plan it, and its record merged into the plan file. Never launched unrouted."""
    suggested = (plan_records(mp).get(en["id"]) or {}).get("suggested") or {}
    if not suggested.get("model") and on:
        (row,) = plan_pass(mp, [en], hp, sys.stderr, write=False)
        suggested = row["rec"]["suggested"]
        with batch_lock(mp):
            recs = {**plan_records(mp), en["id"]: row["rec"]}
            write_durable(mp.parent / f"{mp.stem}.plan.jsonl",
                          "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs.values()))
    if not suggested.get("model"):
        why = (f"the judge suggested none for {en['id']}" if on else
               f"no plan record routes {en['id']} and the judge is off (no TYPESAFE_API_KEY)")
        die(f"dispatch --batch: {mp}: model is required — {why}; set it in defaults or the "
            "entry", 2)
    en["model"], en["effort"] = suggested["model"], suggested.get("effort") or en["effort"]


def entry_answer(hp, outdir, eid, what, detail):
    """What `--entry` prints when the journal says not to launch → its exit status. A done or
    running entry names its lane first, as `dispatch:<id>`, so its relay watches that lane —
    ended, its final lines at once. A held entry has no lane to watch: it says why on stdout,
    and its relay, finding no id, passes the text on (agents/lane.md step 4)."""
    if what == "held":
        print(f"entry {eid} held — its last triage named cause {detail}: a relaunch buys the "
              "same failure; a different brief, then a new entry")
        return BATCH_HELD
    if what == "running":
        print(f"dispatch:{detail}")
        print(f"entry {eid} is running already, launched by another process — nothing "
              f"launched; its lane is {detail}")
        return 0
    did = detail.get("dispatch")
    did = did if isinstance(did, str) and SAFE_ID_RE.fullmatch(did) else None
    print(f"dispatch --batch: {eid} is done (attempt {detail.get('attempt')}) — nothing "
          "launched", file=sys.stderr)
    rec = read_record(hp / "lanes" / f"{did}.json") if hp is not None and did else None
    if did:
        print(f"dispatch:{did}")
    print("\n".join(watch_lines(rec, watch_state(rec)) if rec else [
        f"entry {eid} done · attempt {detail.get('attempt')} · {did or 'no dispatch id'} rc=0 · "
        f"check {check_mark(detail.get('check_rc'))}",
        f"report: {(outdir / f'{eid}.out').absolute()}"]))
    return 0


def run_one(mp, hp, on, entries, eid):
    """`hippo dispatch --batch <manifest> --entry <id>`: the Workflow face's call — one entry
    through the batch machinery, in a process of its own, beside the other entries' processes.
    When a lane runs, stdout's first line is its `dispatch:<id>`, as a single dispatch prints
    it. The journal decides as it does for a full run: a done entry launches nothing and prints
    its lane's final lines (exit 0), a held one launches nothing and says why (exit
    BATCH_HELD), one running in another process launches nothing and names that lane (exit 0).
    Read here first, so a done entry is never routed, and again where the launch line is
    written (run_entry), so a process that launched it meanwhile is never doubled."""
    en = next((e for e in entries if e["id"] == eid), None)
    if en is None:
        die(f"dispatch --batch: {mp}: no entry {eid!r}\n{BATCH_USAGE}", 2)
    run = BatchRun(mp, hp, on, 1, lanes_dir_or_note(hp) if hp is not None else None,
                   face="workflow")
    with batch_lock(mp):
        what, detail = journal_decisions(run.journal, [eid])[eid]
    if what == "launch":
        if en["model"] is None:
            route_one(mp, hp, on, en)
        run.outdir.mkdir(parents=True, exist_ok=True)
        # Only while the lane can run, as for a single dispatch: a signal during the plan above
        # took its default action.
        run.lanes_phase = True
        prev = {s: signal.signal(s, run.on_signal) for s in LANE_SIGNALS}
        try:
            run.run_entry(en)
        finally:
            for s, handler in prev.items():
                signal.signal(s, handler)
        if run.signaled:
            sys.exit(128 + run.signaled[0])
        if eid not in run.refused:
            sys.exit(2 if run.state["stopped"] else (1 if run.state["failed"] else 0))
        what, detail = run.refused[eid]  # another process launched it while this one routed
    else:
        run.refuse(en, what, detail)
    sys.exit(entry_answer(hp, run.outdir, eid, what, detail))


def run_batch(argv):
    """DESIGN §3.6, batch: the deterministic half of a batch of lanes — fan-out, concurrency,
    id capture, parent stamping, usage collection, breaker checks, journaling, resume and the
    harvest — with no mode flags: the journal beside the manifest decides what a run does.
    Selection (the manifest) and judgment (verdicts) stay with the model: a check result or a
    triage route is journal evidence, and batch never writes ev:outcome. Two faces in Claude
    Code: the full run as one row (`batch:<bid>`), or `--dry-run`'s Workflow face, which runs
    each entry as `--entry <id>` under a relay of its own."""
    manifest, dry_run, entry = parse_batch_argv(argv)
    mp = Path(manifest)
    hp = find_hippo()
    on = jev_backend(hp) != "off"
    # An unrouted entry is valid exactly when something will route it before its launch: the
    # plan pass, or for one entry the plan record its dry run left (route_one).
    concurrency, entries = load_manifest(mp, plan=dry_run or on or entry is not None)
    if hp is None:
        print("dispatch --batch: no .hippo/ — skipping the ledger records", file=sys.stderr)
    if dry_run:
        run_dry(mp, entries, hp, concurrency)
    if entry is not None:
        run_one(mp, hp, on, entries, entry)
    run_full(mp, hp, on, concurrency, entries)


def _find_key(obj, key):
    """First value for `key` anywhere in a nested JSON object, or None."""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = _find_key(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_key(v, key)
            if r is not None:
                return r
    return None


def _rollout_time(row):
    """A rollout row's own timestamp in epoch seconds, or None when it has none."""
    try:
        return datetime.fromisoformat(row["timestamp"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return None


def collect_usage(session_id, model, footer_total, since=None):
    """What the lane cost, from the best witness available (§9.6).

    Preferred: the rollout's cumulative token count — it carries the billing breakdown
    (input / cached / output+reasoning). A resumed session appends to its rollout and the
    count runs on (measured, codex-cli 0.159.2: 416,650 when a lane stopped at capacity,
    7,653,151 at the end of its resume, no reset in between), so a lane's cost is the count
    at its end less the last one written before it started (`since`, epoch seconds): a lane
    that resumes another's session is not billed that lane's tokens again, and the attempts
    of a lane that resumed itself are one count. Fallback: the "tokens used" footer, total
    only — the session's running count too, so it carries no such baseline. Neither there →
    None; a gap is a gap, and no number is ever invented."""
    def counts(c):
        return {"tokens": int(c["total_tokens"]), "tin": int(c["input_tokens"]),
                "tcached": int(c.get("cached_input_tokens") or 0),
                "tout": (int(c.get("output_tokens") or 0)
                         + int(c.get("reasoning_output_tokens") or 0))}

    u = base = None
    if session_id:
        hits = sorted((Path.home() / ".codex" / "sessions").glob(
            f"*/*/*/rollout-*-{session_id}.jsonl"))
        if hits:
            try:
                for line in hits[-1].read_text(encoding="utf-8",
                                               errors="replace").splitlines():
                    if "total_token_usage" not in line:
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    found = _find_key(row, "total_token_usage")
                    if isinstance(found, dict):
                        u = found  # cumulative — the last one is the session's total
                        t = _rollout_time(row)
                        if since is not None and t is not None and t < since:
                            base = found
            except OSError:
                u = None
    if u is not None:
        try:
            out, past = counts(u), counts(base) if base is not None else None
        except (KeyError, TypeError, ValueError):
            out = past = None
        if out is not None:
            if past is not None and out["tokens"] >= past["tokens"]:  # less: a restarted count
                out = {k: out[k] - past[k] for k in out}
            if model:
                out["model"] = model
            return out
    if footer_total is not None:
        out = {"tokens": footer_total}
        if model:
            out["model"] = model
        return out
    return None


PRICES_PATH = ROOT / "prices.yaml"


def load_prices(path=None):
    """The shipped price sheet (USD per 1M tokens) — refreshed at every release, dated so
    PRIORS can show how stale it is instead of being silently wrong."""
    p = Path(path) if path else PRICES_PATH
    if not p.exists():
        return {"as_of": None, "models": {}}
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return {"as_of": data.get("as_of"), "models": data.get("models") or {}}


def price_usd(u, prices):
    """Dollars for one usage event, or None when it cannot be priced honestly — no billing
    breakdown, or a model absent from the sheet. (tin − tcached)·input + tcached·cached +
    tout·output, all per 1M."""
    m = prices["models"].get(u.get("model"))
    if not m or u.get("tin") is None or u.get("tout") is None:
        return None
    tcached = u.get("tcached") or 0
    return ((u["tin"] - tcached) * m["input"] + tcached * m.get("cached", m["input"])
            + u["tout"] * m["output"]) / 1e6


def routable_models(prices):
    """The sheet's rows a lane may be routed to — every row but the `legacy` ones. A replaced
    model keeps its row only so the usage recorded on it stays priced; `price_usd` reads the
    whole sheet, and anything that ranks or picks a model reads this."""
    return {m: v for m, v in prices["models"].items() if not (v or {}).get("legacy")}


def directive_roster(hp):
    """The live directive ids handed to the scribe with the digest.

    Without it the clerk coins a fresh id for an instruction that already has one, and the two
    sit in the ledger as unrelated directives — the update never lands. Reading the ledger from
    inside the clerk would cost a tool call and a lot of latency for what is a short list.

    Each text is whole (folded onto one line, never cut): an update under a reused id replaces
    the text, so the clerk can only write the whole revised directive if it was shown the
    whole live one. Measured (iislab-slurm, 2026-09-30): handed a 100-char preview, the clerk
    replaced a 224-char allocation rule with the 101-char clause the user had changed."""
    live = [d for d in directives(hp).values() if d.get("state") == "active"]
    if not live:
        return "(none yet)"
    return "\n".join(f"- {d['id']}: {one_line(d.get('text', ''))}" for d in live)


DISPATCH_ROSTER_N = 12
ROSTER_RUNNING = "[running — no verdict yet]"  # turn-scribe.md rule 2 names it verbatim


def dispatch_roster(hp, native=None, held=None):
    """The recent dispatches handed to the scribe with the digest. `held`, when given, collects
    the ids marked running and why, so the writer holds the clerk to what it was shown
    (`check_scribe_outcome`).

    The clerk is told not to record a launch the wrapper already recorded, and until now its only
    way to tell was spotting the wrapper's trace in the digest — which is not something a digest
    guarantees. Measured on a real ledger (361 events): of 66 scribe-written dispatches, 30
    restated a wrapper launch under a *new* id and 6 reused the wrapper's id exactly. The rule was
    not so much broken as unanswerable, and it inflated the PRIORS denominator by ~1.4x.

    Same remedy as directive_roster: hand over the short list instead of asking it to go looking.
    It doubles as the set of ids an outcome may legally ref, which the digest also could not
    guarantee.

    Beside the last DISPATCH_ROSTER_N, every row of this session's native runs (`native`)
    launched within NATIVE_LIST_H that has no verdict yet, each with its task and a Workflow's
    worktrees — what a digest shows of a run when main judges it. Measured (2026-09-25): 0 of
    21 `ag-wf_` rows ever got an outcome, so no Workflow's cost reached PRIORS; main merged
    the work of all three finished runs in hippo, by branch names (`wip/jev-staleness`), and
    the 17 rows that landed in one mlx-vlm window left 5 of them off the last 12."""
    rows = read_ledger(hp)
    judged = judged_refs(rows)
    claims = executor_claims(rows)
    disp = [e for e in rows if e.get("ev") == "dispatch"]
    cut = datetime.now(timezone.utc) - timedelta(hours=NATIVE_LIST_H)
    runs = {r["ref"]: r for r in (native or {}).get("runs", {}).values()
            if r["ref"] and r["ref"] not in judged and (r["t"] is None or r["t"] >= cut)}
    recent = {id(e) for e in disp[-DISPATCH_ROSTER_N:]}
    disp = [e for e in disp if id(e) in recent or e.get("id") in runs]
    if not disp:
        return "(none yet)"

    def about(e):
        run = runs.get(e.get("id"))
        if run is None:
            return ""
        trees = [Path(m["worktreePath"]).name for _, m in run["agents"]
                 if isinstance(m.get("worktreePath"), str)]
        return ((f" · task {e['task']}" if e.get("task") else "")
                + (f" · worktrees {', '.join(trees)}" if trees else ""))

    def marker(did):
        # A claimed dispatch is still awaiting the verdict — and naming the claim keeps the
        # clerk from reading the lane's own report in the digest as an acceptance signal. One
        # still in flight takes no verdict at all, whatever it has claimed (§3.5.6b).
        if did in judged:
            return ""
        why = still_running(hp, did, rows, native)
        if why:
            if held is not None:
                held[did] = why
            return f"  {ROSTER_RUNNING}"
        if did in claims:
            return f"  [claims {claims[did]} — verdict pending]"
        return "  [no outcome yet]"

    return "\n".join(
        f"- {e.get('id')} ({e.get('kind', '?')}): {one_line(e.get('scope', ''), 80)}"
        + about(e) + marker(e.get("id"))
        for e in disp
    )


# --- native runs (DESIGN §3.5.3c) -------------------------------------------------
# Most delegation now goes through the host's own subagents, which the wrapper cannot wrap —
# 30 days on one machine, 49 `hippo log dispatch` calls, nearly all beside an Agent call, and
# not one of those runs' costs reached PRIORS. A Claude Code session keeps every end of such a
# run on disk: the launch and its notifications in main's transcript, and each agent's own
# transcript (model, effort, token usage, edits) under <session>/subagents/. The scribe reads
# them at Stop and records a native run the way the wrapper records a codex lane; the one slot
# that needs a reading of the brief — the kind — comes from the clerk, which reads the turn
# anyway. Nothing here asks the judge except the triage, so it all works without a key.

NATIVE_PREFIX = "ag-"
# A run id main can see: `ag-` + an agentId (`a` + hex) or + a Workflow's runId (`wf_…`). A
# Workflow launch prints its Task ID (`w…`) first; a ref built from that names no run.
NATIVE_ID_PREFIXES = (NATIVE_PREFIX + "a", NATIVE_PREFIX + "wf_")
NATIVE_TOOLS = ("Agent", "Task")  # Task is the Agent tool's older name
LAUNCH_TOOLS = (*NATIVE_TOOLS, "Workflow")
SCAN_TOOLS = (*LAUNCH_TOOLS, "TaskStop")  # main stopping a run: its end when none notifies
# Track B's plugin agent only babysits a codex lane, which the wrapper already records.
NATIVE_SKIP = ("hippo:lane",)
NATIVE_LIST_H = 24  # a run older than this is no longer listed for the clerk
NATIVE_BRIEF_CHARS = 300
# The kind code writes for a run that ended with no row after the clerk had it listed (§3.5.3c):
# code has no honest reading of a brief, and a guessed tag would dilute a real column.
NATIVE_UNREAD_KIND = "unclassified"
# A Workflow's run file says how a launch that never notifies ended (§3.5.3c).
NATIVE_ABORTS = ("killed", "failed")
# Judge calls per window: it bounds the detached scribe's extra work (~1s a call, §3.9).
NATIVE_TRIAGE_MAX = 8
NATIVE_EDIT_TOOLS = ("Edit", "Write", "NotebookEdit", "MultiEdit")
NATIVE_EDITS_HEAD = ("files this agent edited in the project with its edit tools; shell edits "
                     "of files it never read are not visible")
NATIVE_RUN_EDITS_HEAD = ("files the run's agents edited in the project with their edit tools — "
                         "an agent whose worktree git read is shown by that instead; shell edits "
                         "of files an agent never read are not visible")
# A notification's header opens with these, in this order. <tool-use-id> names the call the
# agent is answering — its launch or a SendMessage to it, on Claude Code 2.1.237 and 2.1.280
# alike — and is missing when the agent resumed on its own background work, or (once, on
# 2.1.237) on the end of an agent a SendMessage reached while it was still running; the task-id
# always names the agent.
TASK_NOTE_RE = re.compile(r"<task-notification>\s*<task-id>([^<]*)</task-id>"
                          r"(?:\s*<tool-use-id>([^<]*)</tool-use-id>)?")
TASK_STATUS_RE = re.compile(r"<status>([^<]*)</status>")
# An agent that ends its turn with its own background work still running notifies with this
# note and notifies again when it is done (measured, 43 on this machine): an interim result.
TASK_INTERIM_RE = re.compile(r"<note>[^<]*background work of its own still running")
TaskNote = collections.namedtuple("TaskNote", "line task tuid status report interim t")


def _message_texts(content):
    """The text a message carries: a string, or the text blocks of a list. Never a tool_result
    — that is a tool's output, quoting whatever it happened to read."""
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return []
    return [b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text"
            and isinstance(b.get("text"), str)]


def _flat_text(v):
    s = "\n".join(_message_texts(v)).strip()
    return s or None


def _read_json(p):
    try:
        v = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}


def _iso_time(s):
    try:
        t = datetime.fromisoformat(str(s))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _scope_key(text):
    return one_line(text).casefold()


def _line_time(raw):
    """The top-level timestamp of one transcript line, or None."""
    try:
        rec = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return _iso_time(rec.get("timestamp")) if isinstance(rec, dict) else None


def task_notes(text, line, t=None):
    """The <task-notification> blocks one message carries → [TaskNote]. Status and the interim
    note are read in the header, before `<result>`; the report is everything up to the
    block's last `</result>`, so a report that quotes a tag keeps its text. A block with no
    status — a Monitor's event — is no notification of an end."""
    heads = list(TASK_NOTE_RE.finditer(text))
    out = []
    for k, m in enumerate(heads):
        block = text[m.end(): heads[k + 1].start() if k + 1 < len(heads) else len(text)]
        start, stop = block.find("<result>"), block.rfind("</result>")
        head = block if start < 0 else block[:start]
        status = TASK_STATUS_RE.search(head)
        if status is None:
            continue
        report = block[start + len("<result>"): stop].strip() if 0 <= start < stop else ""
        out.append(TaskNote(line, m.group(1).strip(), (m.group(2) or "").strip() or None,
                            status.group(1).strip(), report or None,
                            bool(TASK_INTERIM_RE.search(head)), t))
    return out


def native_scan(path, end=None, main=True, marks=()):
    """One streaming pass over a Claude Code transcript — main's, or an agent's for the runs
    it launched itself → (launches, notes, times, stops), `times` holding for each line number
    in `marks` the last line's own timestamp at or before it (a quarter of the lines carry
    none), `stops` the line of the first TaskStop call naming each task id.

    `launches` maps an agentId (Agent/Task) or a runId (Workflow) to the call and its launch
    result, for every call the host confirmed: measured on Claude Code 2.1.281, a background
    call's tool_result line carries `toolUseResult` with `status: async_launched` and the id
    (91 on this machine), a foreground Agent call's carries `status: completed` with the
    report inline — a launch and a completion on one pair of lines (2) — and a call that
    failed carries an error string and launched nothing. `notes` is every <task-notification>,
    on a user line (main idle) or a `queued_command` attachment (main mid-turn); the
    `queue-operation` lines around a queued one are bookkeeping and are not read, and Bash
    background tasks notify in the same shape under ids no launch has. A line that does not
    parse is skipped, never raised: the prefilter is a substring test, so a quoted tag costs
    one json.loads."""
    launches, notes, pending, times, stops, stamped = {}, [], {}, {}, {}, None
    try:
        f = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return launches, notes, times, stops
    with f:
        for i, raw in enumerate(f, 1):
            if end is not None and i > end:
                break
            # A file-history snapshot names a timestamp but has none of its own, only its
            # snapshot's: the one such line kind here (397 of 397 on this machine).
            if '"timestamp"' in raw and ('"file-history-snapshot"' not in raw or _line_time(raw)):
                stamped = raw
            if i in marks:
                times[i] = _line_time(stamped)
            call = '"tool_use"' in raw and any(f'"{t}"' in raw for t in SCAN_TOOLS)
            result = bool(pending) and any(t in raw for t in pending)
            note = "<task-notification>" in raw
            if not (call or result or note):
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            # In main's transcript a sidechain line is a subagent's own traffic (older hosts
            # wrote it there), not main's launch; in an agent's transcript every line is one.
            if not isinstance(rec, dict) or (main and rec.get("isSidechain")):
                continue
            kind, msg = rec.get("type"), rec.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            if call and kind == "assistant" and isinstance(content, list):
                for b in content:
                    if not (isinstance(b, dict) and b.get("type") == "tool_use"
                            and isinstance(b.get("input"), dict)):
                        continue
                    if b.get("name") == "TaskStop" and isinstance(b["input"].get("task_id"), str):
                        stops.setdefault(b["input"]["task_id"], i)
                    elif b.get("name") in LAUNCH_TOOLS and isinstance(b.get("id"), str):
                        pending[b["id"]] = b
            if result and kind == "user" and isinstance(content, list):
                tur = rec.get("toolUseResult")
                tur = tur if isinstance(tur, dict) else {}
                for b in content:
                    if not (isinstance(b, dict) and b.get("type") == "tool_result"
                            and b.get("tool_use_id") in pending):
                        continue
                    use = pending.pop(b["tool_use_id"])
                    wf = use["name"] == "Workflow"
                    key, status = tur.get("runId" if wf else "agentId"), tur.get("status")
                    if status not in ("async_launched", "completed") or not isinstance(key, str):
                        continue
                    t = _iso_time(rec.get("timestamp"))
                    launches[key] = {"tool": use["name"], "tuid": use["id"], "input": use["input"],
                                     "result": tur, "line": i, "t": t}
                    if status == "completed" and not wf:
                        report = _flat_text(tur.get("content")) or _flat_text(b.get("content"))
                        notes.append(TaskNote(i, key, use["id"], status, report, False, t))
            if note:
                for text in _note_texts(rec):
                    notes += task_notes(text, i, _iso_time(rec.get("timestamp")))
    return launches, notes, times, stops


def _note_texts(rec):
    """The texts a transcript line can deliver a <task-notification> in: a user message, or a
    `queued_command` attachment."""
    msg = rec.get("message")
    if rec.get("type") == "user" and isinstance(msg, dict):
        return _message_texts(msg.get("content"))
    att = rec.get("attachment")
    if rec.get("type") == "attachment" and isinstance(att, dict) \
            and att.get("type") == "queued_command":
        return _message_texts(att.get("prompt"))
    return []


def native_run(launch, key, session, parent=None):
    """One run as the scribe needs it, from its launch. An agent's executor comes from its
    meta.json (written at launch: `isFork`, `agentType`), a Workflow run is `workflow`; the
    brief is the call's prompt, or a Workflow's script, with a Workflow's `args` — the value its
    script reads — beside it. `note_id` is the id its notifications and a TaskStop name: the
    agentId, or the launch's taskId. `agents` are the transcripts, each with its meta.json,
    whose lines are the run's work: an agent's own, or every one of a Workflow's but a
    hippo:lane's — that agent only babysits a codex lane the wrapper records, as it does beside
    main (measured live: a relay's 17,304 of a run's 41,740 tokens, and its `low` effort tied
    the run's `high` for exec). A Workflow made of nothing else is skipped like one, once it
    has ended (`native_end`): while it runs, its next agent may be another kind."""
    inp, tur, sub = launch["input"], launch["result"], session / "subagents"
    run = {"id": NATIVE_PREFIX + key, "key": key, "line": launch["line"], "t": launch["t"],
           "tuid": launch["tuid"], "parent": parent["id"] if parent else None, "notes": [],
           "ref": None, "meta": {}, "resolved": None, "skip": False, "note_id": key,
           "args": None}
    if launch["tool"] == "Workflow":
        brief, sp, args = inp.get("script"), tur.get("scriptPath"), inp.get("args")
        if not isinstance(brief, str) and isinstance(sp, str) and sp:
            brief = _read_text(Path(sp))
        files = sub / "workflows" / key
        every = [(p, _read_json(p.with_name(f"{p.stem}.meta.json")))
                 for p in sorted(files.glob("agent-*.jsonl"))]
        agents = [(p, m) for p, m in every if m.get("agentType") not in NATIVE_SKIP]
        return {**run, "executor": "workflow", "scope": one_line(tur.get("workflowName")),
                "brief": brief, "files": files, "agents": agents,
                "relays_only": bool(every) and not agents, "note_id": tur.get("taskId"),
                "args": args if args is None or isinstance(args, str)
                else json.dumps(args, ensure_ascii=False),
                "summary": session / "workflows" / f"{key}.json"}
    meta = _read_json(sub / f"agent-{key}.meta.json")
    atype = meta.get("agentType") or inp.get("subagent_type")
    brief = inp.get("prompt") if isinstance(inp.get("prompt"), str) else tur.get("prompt")
    files = sub / f"agent-{key}.jsonl"
    return {**run, "executor": "fork" if meta.get("isFork") is True or atype == "fork"
            else "subagent", "scope": one_line(inp.get("description") or tur.get("description")),
            "brief": brief if isinstance(brief, str) else None, "meta": meta,
            "resolved": tur.get("resolvedModel"), "skip": atype in NATIVE_SKIP,
            "files": files, "agents": [(files, meta)]}


def native_index(transcript, since, end):
    """DESIGN §3.5.3c: every native run main's transcript launched up to `end` → {id: run},
    each flagged with what the window (since, end] did to it — `seen` (launched or notified
    in it), `ended` and `done_now` (it has ended, and did in this window: `native_end`) and
    `first_now` (its answer to its brief became complete in it, `native_answer`; `answer`
    holds that answer's notifications). The whole transcript is read, because a completion in
    this window may belong to a launch long before the cursor.

    Nested runs — an agent's own Agent calls — live in that agent's transcript, and its
    subagents/ entry's meta.json names the parent (`parentAgentId`); they are indexed through
    their parent, carry `parent = ag-<parentAgentId>`, and take the parent's window: a parent
    notifies as done only once no child of its own is still running. A Workflow's own agents
    are not runs — the run is one."""
    launches, notes, times, stops = native_scan(transcript, end, marks=(since, end))
    session = transcript.with_suffix("")
    runs, by_note = {}, {}
    for key, launch in launches.items():
        run = native_run(launch, key, session)
        runs[run["id"]] = run
        by_note[run["note_id"]] = run
        by_note[launch["tuid"]] = run
    for n in notes:
        run = by_note.get(n.task) or by_note.get(n.tuid)
        if run is not None:
            run["notes"].append(n)
    for run in runs.values():
        run["seen"] = run["line"] > since or any(n.line > since for n in run["notes"])
        native_end(run, stops, since, times.get(since))
        run["answer"] = native_answer(run, end, times.get(end))
        run["first_now"] = (run["answer"] is not None
                            and native_answer(run, since, times.get(since)) is None)
    sub = session / "subagents"
    parents = ({_read_json(p).get("parentAgentId") for p in sub.glob("agent-*.meta.json")}
               if runs and sub.is_dir() else set())
    queue = [r for r in runs.values() if r["key"] in parents]
    while queue:
        parent = queue.pop()
        kids, kid_notes, _, kid_stops = native_scan(parent["files"], main=False)
        for key, launch in kids.items():
            if launch["tool"] == "Workflow" or NATIVE_PREFIX + key in runs:
                continue
            run = native_run(launch, key, session, parent)
            run["notes"] = [n for n in kid_notes if n.task == key or n.tuid == launch["tuid"]]
            run["answer"] = native_answer(run, None, times.get(end))
            run.update(seen=parent["seen"], done_now=parent["done_now"],
                       ended=bool(run["notes"]) or key in kid_stops,
                       first_now=parent["first_now"] and run["answer"] is not None)
            runs[run["id"]] = run
            if key in parents:
                queue.append(run)
    return runs


def native_end(run, stops, since, at):
    """Whether the run has ended, and whether it did in the window after line `since` (time
    `at`) → sets `ended` and `done_now`. A run ends at a notification — or, where none comes,
    at main's TaskStop naming it (`stops`), and a Workflow at its run file saying `killed` or
    `failed`: the host writes <session>/workflows/<runId>.json at a launch's end with its
    taskId, status and end time, and a Workflow that was stopped or failed sends no
    notification (measured, mlx-vlm: 4 runs stopped by TaskStop, each `killed`, none notified;
    one had spent 2.59M tokens that no usage row carried). A run file naming another task is an
    earlier launch's: a resume keeps the runId. Sets `skip` too on a Workflow that ended with
    hippo:lane agents only (`native_run`)."""
    stop, aborted, until = stops.get(run["note_id"]), False, None
    if run["executor"] == "workflow" and run["note_id"] and not run["notes"]:
        f = _read_json(run["summary"])
        if f.get("status") in NATIVE_ABORTS and f.get("taskId") == run["note_id"]:
            aborted, until = True, _iso_time(f.get("timestamp"))
    run["ended"] = bool(run["notes"]) or stop is not None or aborted
    run["skip"] = run["skip"] or (run["ended"] and run.get("relays_only", False))
    run["done_now"] = (any(n.line > since for n in run["notes"]) or (stop or 0) > since
                       or (aborted and (at is None or until is None or until > at)))


def native_answer(run, upto, at):
    """The notifications that answer the run's brief, once that answer is complete as of line
    `upto` of the transcript that holds them (None: all of it) and time `at` → [TaskNote], or
    None while it is not.

    The answer is the run's notifications up to the first after its first that names a call
    other than its launch: that one answers a SendMessage to the agent, and a resumed agent's
    later report is not its answer to the brief. The answer is complete at its first final
    notification, and is every one up to it, in order: an interim report before it can be the
    agent's whole report, and the final one a line about its watcher. When every one is
    interim — the agent stopped with background work of its own still running — it is
    complete once the agent has answered a SendMessage (main moved on from the answer), or
    once it has sat idle since the last one with all that work ended (`native_settled`); the
    host's final notification cannot be waited for. Measured (mlx-vlm, 2026-09-23): in 3 of 3
    such runs the work left was a `tail -f` Monitor that expired 5-11 minutes after the agent's
    last report; the host queued the expiry in main's transcript and never delivered it to the
    idle agent, so none resumed and no final notification came in the two days the session ran
    on — while each interim report was the agent's whole report."""
    notes = [n for n in run["notes"] if upto is None or n.line <= upto]
    cut = next((k for k, n in enumerate(notes) if k and n.tuid not in (None, run["tuid"])),
               len(notes))
    chain = notes[:cut]
    final = next((k for k, n in enumerate(chain) if not n.interim), None)
    if final is not None:
        return chain[:final + 1]
    if not chain or cut < len(notes):
        return chain or None
    done = native_settled(run, chain[-1].t)
    return chain if done is not None and at is not None and done <= at else None


def native_settled(run, since):
    """When the agent, idle since `since`, was done — read from its own transcript: the time
    by which every piece of background work it had started ended, with no user or assistant
    line after `since` before then (it was not resumed, by a message or by that work). None
    when that never happened, when `since` is unknown, or when the transcript cannot be read.
    A task ends with its own notification (one with a status) or the agent's TaskStop; a
    Monitor with neither at its deadline: the host kills it at the `timeoutMs` its launch
    result states, whatever the call asked for — 0 for a `persistent` one, which has none
    (hosts 2.1.246-258 ran those, and each ended with a notification). A Monitor's events carry
    no status, its expiry included, and one after `since` only moves that end later, to its own
    time: an expiry that wakes the idle agent just after the deadline leaves the run unsettled
    before it (measured, an agent gets its expiry from 0.40s before the deadline to 0.27s
    after). Never earlier: the host can queue a notice for an idle agent and write it into the
    agent's transcript, under its own earlier time, only once the agent is resumed (measured,
    mlx-vlm: an expiry written almost 9 hours after its time). Anything else — a background
    Bash command, an agent or a workflow of its own — has no deadline: it runs until it says it
    ended. A fixed moment, so a window that finds the run settled is never contradicted by a
    later one."""
    memo = run.setdefault("settled", {})
    if since is None or since in memo:
        return memo.get(since)
    memo[since] = None
    try:
        f = run["files"].open("r", encoding="utf-8", errors="replace")
    except OSError:
        return None
    pending, work, ended, late, resumed = {}, {}, {}, {}, None
    with f:
        for raw in f:
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            t = _iso_time(rec.get("timestamp")) if isinstance(rec, dict) else None
            if t is None:
                continue
            kind, msg, tur = rec.get("type"), rec.get("message"), rec.get("toolUseResult")
            if kind in ("user", "assistant") and t > since and resumed is None:
                resumed = t
            content = msg.get("content") if isinstance(msg, dict) else None
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict):
                    continue
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                if kind == "assistant" and b.get("type") == "tool_use":
                    pending[b.get("id")] = b.get("name")
                    if b.get("name") == "TaskStop" and isinstance(inp.get("task_id"), str):
                        ended.setdefault(inp["task_id"], t)
                if not (kind == "user" and b.get("type") == "tool_result" and t <= since
                        and b.get("tool_use_id") in pending and isinstance(tur, dict)):
                    continue
                name = pending.pop(b["tool_use_id"])
                tid = tur.get("backgroundTaskId") or tur.get("taskId") or (
                    tur.get("agentId") if tur.get("status") == "async_launched" else None)
                if isinstance(tid, str):
                    ms = _num(tur.get("timeoutMs")) if name == "Monitor" else None
                    work[tid] = t + timedelta(milliseconds=ms) if ms else None
            for text in _note_texts(rec):
                for n in task_notes(text, 0):
                    ended.setdefault(n.task, t)
                for m in TASK_NOTE_RE.finditer(text) if t > since else ():
                    late.setdefault(m.group(1).strip(), []).append(t)
    # Each task's end: its own notification, else its deadline or a later notice after `since`;
    # None: still running.
    ends = [ended.get(tid) or deadline and max([deadline, *late.get(tid, ())])
            for tid, deadline in work.items()]
    done = None if None in ends else max([since, *ends])
    memo[since] = done if done is not None and (resumed is None or done < resumed) else None
    return memo[since]


TRANSCRIPT_FLUSH_WAIT = 0.25  # s; Claude Code writes a transcript on a 100ms flush (2.1.282)
# User lines no model turn follows: a local command's (/compact, /context), bash mode's (`!cmd`)
# and an Esc interrupt's — measured over this machine's transcripts, none ever followed by a
# model turn; the next one needs a new prompt, which takes a new prompt id.
NO_TURN_MARKS = ("<command-name>", "<local-command-stdout>", "<bash-input>", "<bash-stdout>",
                 "[Request interrupted by user")
# How old a compacting agent's last line can be at either compaction hook. At PreCompact it is
# under a second old (stamped 25–51ms before the hook starts, §3.4); at SessionStart(compact) as
# old as the summary took, nothing the compaction writes landing before the hook returns —
# measured over 169 compactions of one main session, the slowest summary took 5.5 minutes
# (327s). An idle main compacts ~55 minutes after its last turn (107 of those 169, all past
# 54 minutes), so a dead agent's line is at least that old by then. One bound serves both
# hooks: three times the slowest summary, a quarter of the idle gap.
COMPACTING_AGENT_RECENT = timedelta(minutes=15)


def compaction_agent(transcript, prompt_id, trigger=None):
    """DESIGN §3.4: whose compaction fired this hook → the compacting agent's meta.json ({} when
    it has none), or None when it is main's or cannot be told apart.

    An agent's own compaction reaches PreCompact and SessionStart(compact) as main's: main's
    session and transcript, no agent_id, and the prompt_id main is at — the host stamps one
    prompt id per process, whoever writes (measured, 2.1.282). A compaction starts right before
    a request, and nothing it writes lands before SessionStart and PostCompact have returned
    (measured), so at both hooks the compacting side is still at a compaction point
    (`_compaction_point`). Main's side decides, read once the host's 100ms flush has passed:

    - the hook's prompt not in main's transcript yet is a prompt main just took — a manual
      /compact gets one of its own (measured): main's;
    - main at the hook's prompt and at a compaction point could be the one compacting: main's,
      whatever the agents show — main losing its request is the worse error;
    - main at the hook's prompt and not at a compaction point, or already past that prompt
      (compacting, it could not have moved on), is not compacting: the compaction is that of an
      agent at a compaction point whose last line is recent (COMPACTING_AGENT_RECENT) — any
      `agent-*.jsonl` under the session's subagents/, a Workflow's agents included; the one
      whose line is the latest; with none, main's;
    - a PreCompact with trigger `manual` is main's: only the user types /compact, into main.

    The recency bound is what keeps an idle main's own compaction main's. The host compacts an
    idle main ~55 minutes after its turn ended, and main, its turn ended, is at no compaction
    point; a dead agent's transcript can be at one for good — measured, one `hippo:lane` relay
    whose transcript ended on 2026-11-10 took every later idle compaction of its session (3 of 3),
    and main got neither its deltas request nor its capsule. A compacting agent's last line is
    as old as its summary at most; a line older than that is a dead agent's.

    Left as main's: an agent compacting while main, at the same prompt, waits on its reply, and
    one compacting while main's own compaction runs."""
    if trigger == "manual" or not transcript or not prompt_id:
        return None
    transcript = Path(transcript)
    agents = sorted(transcript.with_suffix("").glob("subagents/**/agent-*.jsonl"))
    if not agents:
        return None  # no agent ever launched, or not a Claude Code transcript
    time.sleep(TRANSCRIPT_FLUSH_WAIT)
    prompts = _main_prompts(transcript)
    if prompt_id not in prompts:
        return None
    if prompts[-1] == prompt_id:
        main = _latest_turn(transcript)
        if not main or _compaction_point(main):
            return None
    since = datetime.now(timezone.utc) - COMPACTING_AGENT_RECENT
    at = [(t, path) for path in agents for recs in [_latest_turn(path, main=False)]
          if _compaction_point(recs) and (t := _iso_time(recs[-1].get("timestamp"))) is not None
          and t >= since]
    if not at:
        return None
    path = max(at)[1]
    return _read_json(path.with_name(path.name.removesuffix(".jsonl") + ".meta.json"))


def _compaction_point(recs):
    """Whether a transcript ending in `recs` (`_latest_turn`) is where a compaction can start:
    in a user line a model turn follows, with no call of its latest response still out — the
    host sends no request until every one is answered, so an agent main runs in the foreground
    beside a call already back keeps main from compacting (measured: two foreground Agent calls
    in one message, one answered 100s before the other). A new prompt after that response drops
    a call left unanswered by a process that died. Not one either: a Workflow agent's end, the
    result of its StructuredOutput call (178 of 178 on this machine, none followed by a line)."""
    if not recs or recs[-1]["type"] != "user":
        return False
    last = recs[-1]
    if (_flat_text((last.get("message") or {}).get("content")) or "").startswith(NO_TURN_MARKS):
        return False
    calls, out = {}, set()
    for rec in recs:
        blocks = _blocks(rec)
        if rec["type"] == "assistant":
            uses = {b["id"]: b.get("name") for b in blocks
                    if b.get("type") == "tool_use" and isinstance(b.get("id"), str)}
            calls |= uses
            out |= set(uses)
        else:
            answered = {b.get("tool_use_id") for b in blocks if b.get("type") == "tool_result"}
            out = out - answered if answered else set()
    return not out and not any(
        calls.get(b.get("tool_use_id")) == "StructuredOutput" and not b.get("is_error")
        for b in _blocks(last) if b.get("type") == "tool_result")


def native_in_flight(hp, transcript):
    """§6: main's native runs still out, for its capsule after a compaction → ["scope (executor
    · age)"] — the summary can drop a launch, and main then does not know a result is owed.

    Out: launched in the background (`async_launched`), with its answer to the brief not
    complete yet (`native_answer`, the scribe's rule: an interim notification — the agent
    stopped with background work of its own still running — promises a final one, unless that
    work has ended or main has messaged the agent since), and not ended by the scribe's end
    rule (`native_end`): no TaskStop of main's naming it, and for a Workflow no run file saying
    killed or failed for this launch. A run main stopped never notifies (measured, mlx-vlm: 4 of
    4 Workflow runs, their run files `killed`, none notified across two later restarts); one
    that died with its process is notified `stopped` when the session resumes (measured,
    2.1.282). A foreground call is not here: main compacts only once it has returned. Nor is a
    run main logged itself: the scribe takes main's row as its record (`native_refs`), and
    `in_flight` lists that row. Nor, for this list only, a Workflow whose run file says
    completed for this launch: one that finished while main compacted has its notification
    queued until the compaction ends (measured live, 2.1.282: the run file written 0.2s into a
    15s compaction, the notification delivered 0.5s after the capsule), while its result is in
    that file already; the scribe still ends it at that notification."""
    if not transcript:
        return []
    transcript = Path(transcript)
    launches, notes, _, stops = native_scan(transcript)
    if not launches:
        return []
    session = transcript.with_suffix("")
    runs = {NATIVE_PREFIX + key: native_run(launch, key, session)
            for key, launch in launches.items()}
    rows = read_ledger(hp)
    native_refs(rows, runs)
    mine = {e["id"] for e in rows
            if e.get("ev") == "dispatch" and e.get("src") == "cli" and e.get("id")}
    now = datetime.now(timezone.utc)
    out = []
    for key, launch in launches.items():
        run = runs[NATIVE_PREFIX + key]
        if launch["result"].get("status") != "async_launched" or run["ref"] in mine:
            continue
        run["notes"] = [n for n in notes if n.task == run["note_id"] or n.tuid == launch["tuid"]]
        native_end(run, stops, 0, None)
        # Stopped by main, or a Workflow whose run file says killed or failed: no answer is owed.
        # One whose run file says completed has its result written: a Workflow that finished
        # while main compacted has its notification queued until the compaction ends.
        filed = _read_json(run["summary"]) if run["executor"] == "workflow" else {}
        if (run["skip"] or stops.get(run["note_id"]) is not None
                or (run["ended"] and not run["notes"]) or native_answer(run, None, now) is not None
                or (filed.get("status") == "completed" and filed.get("taskId") == run["note_id"])):
            continue
        age = f" · {age_label(run['t'], now)}" if run["t"] else ""
        out.append(f"{one_line(run['scope'] or key, 44)} ({run['executor']}{age})")
    return out


def _blocks(rec):
    msg = rec.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _main_prompts(transcript):
    """The promptIds of main's user lines, in the order main took them."""
    prompts = {}
    try:
        f = transcript.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return []
    with f:
        for raw in f:
            if '"promptId"' not in raw:
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if (isinstance(rec, dict) and rec.get("type") == "user" and not rec.get("isSidechain")
                    and isinstance(rec.get("promptId"), str)):
                prompts[rec["promptId"]] = None
    return list(prompts)


def _tail_lines(path, keep, n=128):
    """The last `n` raw lines of a file that `keep` passes — the whole file is streamed, only
    they are held."""
    tail = collections.deque(maxlen=n)
    try:
        f = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return tail
    with f:
        for raw in f:
            if keep(raw):
                tail.append(raw)
    return tail


def _latest_turn(path, main=True):
    """The user and assistant records of a Claude Code transcript from just after its
    second-latest response to the end, oldest first — its latest response whole: that is every
    line with the response's message id, and a response's lines interleave with its tools'
    results (485 of 6,390 responses on this machine). The host's meta messages are kept (a
    channel message arrives as one and starts a turn, measured); in main's, the sidechain lines
    older hosts wrote there for a subagent are left out (an agent's own transcript is all
    sidechain). Only the tail is parsed."""
    out, seen, latest = [], False, None
    for raw in reversed(_tail_lines(path, lambda raw: '"user"' in raw or '"assistant"' in raw)):
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not (isinstance(rec, dict) and rec.get("type") in ("user", "assistant")
                and not (main and rec.get("isSidechain"))):
            continue
        if rec["type"] == "assistant":
            mid = (rec.get("message") or {}).get("id")
            if seen and (mid is None or mid != latest):
                break
            seen, latest = True, mid
        out.append(rec)
    return out[::-1]


def native_refs(rows, runs):
    """Point each run at the dispatch that records it: its own `ag-` row, or one main wrote
    itself (src=cli) for the same run — under the run's bare id, the runId or agentId main sees
    at launch (measured, mlx-vlm: 15 of 17 Workflow runs had a `wf_…` row of main's beside the
    scribe's `ag-wf_…` twin, main's verdicts on one and the cost on the other, so neither
    reached PRIORS), or within the same 24h with a scope equal to the run's description, case
    and spacing aside. The scope match is exact on purpose, and it is the limit: a scope main
    paraphrased is not recognized, so the run is listed and recorded a second time — one
    duplicate row — where a similarity guess would cost a real run its record (§3.5.6b
    measured those). Main does paraphrase: all 4 of its rows for Agent runs in this repo's
    ledger did, so in practice this catches a row main wrote from the launch's own words."""
    ids = {e.get("id") for e in rows if e.get("ev") == "dispatch"}
    cli = [e for e in rows if e.get("ev") == "dispatch" and e.get("src") == "cli"
           and not str(e.get("id", "")).startswith(NATIVE_PREFIX)]
    mine = {e.get("id") for e in cli}
    for run in runs.values():
        if run["id"] in ids:
            run["ref"] = run["id"]
        elif run["key"] in mine:
            run["ref"] = run["key"]
    taken = {r["ref"] for r in runs.values() if r["ref"]}
    for run in runs.values():
        if run["ref"]:
            continue
        key = _scope_key(run["scope"])
        for e in cli:
            t = event_time(e)
            if (e.get("id") in taken or not key or _scope_key(e.get("scope")) != key
                    or (run["t"] and (t is None or abs(t - run["t"]) > timedelta(
                        hours=NATIVE_LIST_H)))):
                continue
            run["ref"] = e.get("id")
            taken.add(run["ref"])
            break


def native_open(hp, transcript, since, end):
    """Step 3c's first half, before the clerk → {runs, listed, window, recorded}, or None when
    the transcript launched nothing (a Codex rollout never does: its spawn_agent children are
    the clerk's, from the digest, as before). `listed` is what the clerk is asked for: each run
    with no row yet, launched within NATIVE_LIST_H — a run the clerk skips stays listed next
    window, until it has ended (`native_settle`). `window` is the top-level runs this window
    touched, which is when a fork, subagent or workflow dispatch under any other id can only be
    a restatement of one. `recorded` collects the runs this clerk output gives a row
    (`native_record`)."""
    runs = native_index(transcript, since, end)
    if not runs:
        return None
    native_refs(read_ledger(hp), runs)
    now = datetime.now(timezone.utc)
    listed = {r["id"]: r for r in runs.values() if not r["ref"] and not r["skip"]
              and (r["t"] is None or now - r["t"] <= timedelta(hours=NATIVE_LIST_H))}
    window = [r for r in runs.values() if r["seen"] and not r["parent"]]
    return {"runs": runs, "listed": listed, "window": window, "recorded": set()}


def native_section(native):
    """The payload section that asks the clerk for each listed run's kind (turn-scribe.md
    rule 1). Absent when nothing is listed, so a window with no native run is what it was."""
    if not native or not native["listed"]:
        return ""
    return "# native runs to record\n\n" + "\n".join(
        f"- {r['id']} · {r['executor']} · {r['scope']} · brief: "
        f"{one_line(r['brief'], NATIVE_BRIEF_CHARS)}" for r in native["listed"].values()) + "\n\n"


def native_model(m):
    """`claude-opus-5-5[1m]` → `claude-opus-5-5`, `claude-haiku-4-5-20251001` →
    `claude-haiku-4-5`: the prices.yaml key. The context tag and the snapshot date name the
    same model."""
    return re.sub(r"-\d{8}$", "", re.sub(r"(?:\[[^\]]*\])+$", "", m.strip()))


def _count(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else 0


def native_files(run):
    """The run's own transcript(s): an agent's, or every agent's of a Workflow run but a
    hippo:lane's (`native_run`)."""
    return [path for path, _ in run["agents"]]


def native_stats(run):
    """One pass over the run's own transcript(s) — an agent's, or every agent's of a Workflow
    run but a hippo:lane's (`native_run`) — cached on the run → {usage: {model: Counter(tin,
    tcached, tout)}, msgs: Counter(model), effort: Counter, edits: {transcript: [path]}}.

    Measured on this machine (Claude Code 2.1.281): one API message spans several assistant
    lines whose output_tokens grow as it streams, so a message counts once, at its last line.
    A fork's transcript opens with the parent's own launching message copied in (main's
    message.id, main's usage) ahead of its first user line — counted, it would bill main's call
    to the fork — so nothing before the first user line counts. `effort` is a top-level field
    of each assistant line, absent on haiku. A `<synthetic>` model line is the host's, not an
    API call. Files an agent changed through the shell show only as `edited_text_file`
    attachments, and only when it had read them first."""
    if "stats" in run:
        return run["stats"]
    usage, msgs, effort, edits = {}, collections.Counter(), collections.Counter(), {}
    for path in native_files(run):
        last, started, mine = {}, False, edits.setdefault(path, {})
        try:
            f = path.open("r", encoding="utf-8", errors="replace")
        except OSError:
            continue
        with f:
            for i, raw in enumerate(f):
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                kind = rec.get("type") if isinstance(rec, dict) else None
                started = started or kind == "user"
                if not started:
                    continue
                if kind == "attachment":
                    att = rec.get("attachment")
                    if (isinstance(att, dict) and att.get("type") == "edited_text_file"
                            and isinstance(att.get("filename"), str)):
                        mine[att["filename"]] = None
                msg = rec.get("message")
                if kind != "assistant" or not isinstance(msg, dict):
                    continue
                model = msg.get("model")
                if isinstance(model, str) and model and not model.startswith("<"):
                    last[msg.get("id") or i] = (model, msg.get("usage"), rec.get("effort"))
                for b in msg.get("content") if isinstance(msg.get("content"), list) else []:
                    inp = b.get("input") if isinstance(b, dict) else None
                    if (isinstance(inp, dict) and b.get("type") == "tool_use"
                            and b.get("name") in NATIVE_EDIT_TOOLS):
                        p = inp.get("file_path") or inp.get("notebook_path")
                        if isinstance(p, str):
                            mine[p] = None
        for model, u, eff in last.values():
            model = native_model(model)
            msgs[model] += 1
            if isinstance(eff, str) and re.fullmatch(r"[a-z]+", eff):
                effort[eff] += 1
            if isinstance(u, dict):
                c = usage.setdefault(model, collections.Counter())
                read = _count(u.get("cache_read_input_tokens"))
                c["tin"] += (_count(u.get("input_tokens")) + read
                             + _count(u.get("cache_creation_input_tokens")))
                c["tcached"] += read
                c["tout"] += _count(u.get("output_tokens"))
    run["stats"] = {"usage": usage, "msgs": msgs, "effort": effort,
                    "edits": {path: list(mine) for path, mine in edits.items()}}
    return run["stats"]


def native_exec(run):
    """exec for a run, from what it ran on: its most-used model (a Workflow run's across its
    agents), else the model the host resolved for it — an Agent launch's `resolvedModel`, a
    Workflow run file's `defaultModel`, observations too — and its effort, `inherit` when no
    line records one. None when no model is readable yet: the row waits."""
    stats = native_stats(run)
    if stats["msgs"]:
        model = stats["msgs"].most_common(1)[0][0]
    elif run["executor"] == "workflow":
        model = _read_json(run["summary"]).get("defaultModel")
    else:
        model = run["resolved"]
    model = native_model(model) if isinstance(model, str) else ""
    if not re.fullmatch(r"[^/\s]+", model):
        return None
    effort = stats["effort"].most_common(1)[0][0] if stats["effort"] else "inherit"
    return f"{run['executor']}/{model}/{effort}"


def native_task(hp, run):
    """The one task id in tasks.yaml the run's brief — with a Workflow's `args` — names as a
    whole token; zero or several → None."""
    text = "\n".join(t for t in (run["brief"], run["args"]) if isinstance(t, str))
    ids = {t.get("id") for t in tasks_load(hp)["tasks"] if isinstance(t.get("id"), str)}
    hits = [tid for tid in ids if re.search(rf"(?<![\w/-]){re.escape(tid)}(?![\w/-])", text)]
    return hits[0] if len(hits) == 1 else None


def native_record(hp, native, run, kind):
    """The dispatch row for a listed run, `kind` on everything code observed → None when it
    landed or waits, else the reason it did not; the run stays listed until it has a row.

    A Workflow's row waits for the run's end (`native_end`), quietly — nothing went wrong. Its
    exec is its agents' majority model and effort, and a row written at the first Stop read
    whatever lines existed then: measured live, `…/low` one second after the launch where the
    whole run read `…/high`, and before any agent's first reply no model at all, which dumped
    a failure for a run that was simply starting. Until then the run stays listed, so the
    clerk's kind is asked for again in the window where it ends."""
    if run["executor"] == "workflow" and not run["ended"]:
        return None
    exec_ = native_exec(run)
    if exec_ is None:
        return f"ev=dispatch: no model readable for {run['id']} yet — the run stays listed"
    e = {"ev": "dispatch", "id": run["id"], "kind": kind, "exec": exec_, "scope": run["scope"]}
    task = native_task(hp, run)
    if task:
        e["task"] = task
    if run["parent"]:
        e["parent"] = run["parent"]
    err = validate_event(e)
    if err:
        return err
    append_event(hp, e, src="scribe")
    run["ref"] = run["id"]
    native["listed"].pop(run["id"], None)
    native["recorded"].add(run["id"])
    return None


def native_take(hp, e, native, alias):
    """The clerk's event, when it concerns a native run → (True, reason or None); anything
    else → (False, None) and the ordinary rules apply.

    A listed id gets its row from `native_record` — the clerk's kind, nothing else of its:
    exec, scope, task and parent are observed. A fork, subagent or workflow dispatch under any
    other id, in a window that touched a native run, is a restatement and is dumped — on
    Claude Code the Agent and Workflow tools are the only way one starts, and hippo indexed
    those. A restatement still says which run it meant when that is unambiguous: its scope is
    the description of one run — this window's first, then any indexed one — or, naming none,
    the window touched one run and this output did not already record that run under its own
    id (had it, the restatement meant another run: a verdict on an older run must not move onto
    the only one in sight). That run is recorded with the restatement's kind if it has no row
    yet, and an outcome naming the restated id is moved to the run's row — the verdict main
    typed must not be lost to the clerk's choice of id.

    An outcome naming a listed run whose dispatch this output did not record — refused, or
    skipped — gets the run's row from code first when the run has ended, under the kind
    NATIVE_UNREAD_KIND (`native_settle` would write that row at the end of this window anyway),
    and then lands on it. A run that has not ended keeps no verdict: the outcome is dumped with
    that reason, since the verdict was in this window's digest, the next clerk will not see it,
    and the dump is its only record."""
    def record(run, kind):
        if kind not in plan_kinds():
            return (f"ev=dispatch: kind {kind!r} for {run['id']} is not one of "
                    f"{' '.join(sorted(plan_kinds()))} — the run stays listed")
        return native_record(hp, native, run, kind)

    if (native and isinstance(e, dict) and e.get("ev") == "outcome"
            and isinstance(e.get("ref"), str) and e["ref"] in native["listed"]):
        run = native["listed"][e["ref"]]
        err = native_record(hp, native, run, NATIVE_UNREAD_KIND) if run["ended"] else (
            "a Workflow's row waits for its end" if run["executor"] == "workflow"
            else "its dispatch was refused or skipped in this output")
        if run["ref"]:
            return False, None
        return True, (f"ev=outcome: {e['ref']} has no row — {err}, so this dump is the only "
                      "record of the verdict")
    if (not native or not isinstance(e, dict) or e.get("ev") != "dispatch"
            or not isinstance(e.get("id"), str)):
        return False, None
    did = e["id"]
    if did in native["listed"]:
        return True, record(native["listed"][did], e.get("kind"))
    if did.startswith(NATIVE_PREFIX):
        return True, (f"ev=dispatch: {did} is not under `# native runs to record` — "
                      "recorded already, or no run hippo found")
    window = native["window"]
    if not window or str(e.get("exec", "")).split("/")[0] not in ("fork", "subagent", "workflow"):
        return False, None
    key = _scope_key(e.get("scope"))
    top = [r for r in native["runs"].values() if not r["parent"]]
    hits = ([r for r in window if key and _scope_key(r["scope"]) == key]
            or [r for r in top if key and _scope_key(r["scope"]) == key]
            or [r for r in window if len(window) == 1 and r["id"] not in native["recorded"]])
    run = hits[0] if len(hits) == 1 else None
    reason = ("ev=dispatch: hippo lists every Agent, fork and Workflow run under "
              "`# native runs to record` — record it there, under its listed id")
    if run is not None and not run["ref"] and run["id"] in native["listed"]:
        err = record(run, e.get("kind"))
        reason += f"; {run['id']} not recorded from it either: {err}" if err else ""
    if run is not None and run["ref"]:
        alias[did] = run["ref"]
        reason += f"; its run is {run['ref']}, and an outcome naming {did} lands there"
    return True, reason


def native_workflow_result(run):
    """A Workflow run's whole result — the run file holds it; the notification's copy is cut
    at ~8k. A JSON result goes to the judge as the structure it is, not as a string of JSON
    whose every quote and non-ASCII character is escaped, so one that does not fit is trimmed
    by its structure, never cut through the middle (`fit_triage_state`)."""
    res = _read_json(run["summary"]).get("result")
    if isinstance(res, str):
        try:
            res = json.loads(res)
        except ValueError:
            return res.strip() or None
    return res


def worktree_changes(hp, wt):
    """What an isolated agent changed, as git facts from its own worktree, or None when no base
    can be decided honestly — the caller then uses the edit list. A worktree whose HEAD never
    left where it was created holds all of its work uncommitted: the base is HEAD. One that
    moved (commits, a reset) is read against its merge-base with the main checkout's HEAD —
    unless its HEAD is already in main's history, where the fork point is gone."""
    if not wt.is_dir():
        return None

    def git(d, *a):
        try:
            r = subprocess.run(["git", "-C", str(d), *a], capture_output=True, text=True,
                               timeout=TRIAGE_GIT_TIMEOUT)
        except (OSError, subprocess.SubprocessError):
            return None
        return r.stdout.strip() if r.returncode == 0 else None

    head = git(wt, "rev-parse", "HEAD")
    moved = set((git(wt, "reflog", "show", "--format=%H", "HEAD") or "").split())
    if not head or not moved:
        return None
    base = head
    if moved != {head}:
        common = {git(d, "rev-parse", "--path-format=absolute", "--git-common-dir")
                  for d in (wt, hp.parent)}
        main = git(hp.parent, "rev-parse", "HEAD")
        if not main or len(common) != 1 or None in common:
            return None
        if git(wt, "merge-base", "--is-ancestor", head, main) is not None:
            return None
        base = git(wt, "merge-base", head, main)
        if not base:
            return None
    status, diff = git(wt, "status", "--short") or "", git(wt, "diff", "--stat", base) or ""
    return "\n".join([f"git in the agent's worktree {wt}, against {base[:12]}:",
                      *status.splitlines()[:TRIAGE_GIT_LINES],
                      *diff.splitlines()[:TRIAGE_GIT_LINES]])


def native_changes(hp, run):
    """What the run changed, for the judge, agent by agent — an Agent run's one, each of a
    Workflow's but its hippo:lane agents: git facts from the agent's own worktree when it ran
    isolated and a base is honest (`worktree_changes`, a Workflow agent's `worktreePath` in its
    meta.json under subagents/workflows/<runId>/), else the files it edited with its edit tools,
    those in the project only. Measured on wf_cf850115-50b: 5 of the 12 paths its agents
    edited were scratch files under the session's scratchpad, and its fix agent's commit in its
    worktree — three files, no edit-tool call — was visible to no list."""
    stats, facts, edits = native_stats(run), [], []
    root = hp.resolve().parent
    for path, meta in run["agents"]:
        wt = meta.get("worktreePath")
        got = worktree_changes(hp, Path(wt)) if isinstance(wt, str) and wt else None
        if got is not None:
            facts.append(got)
            continue
        edits += [p for p in stats["edits"].get(path, ()) if p not in edits
                  and (not Path(p).is_absolute() or Path(p).resolve().is_relative_to(root))]
    if facts and not edits:
        return "\n\n".join(facts)
    head = NATIVE_RUN_EDITS_HEAD if run["executor"] == "workflow" else NATIVE_EDITS_HEAD
    return "\n\n".join([*facts, f"{head}:\n" + ("\n".join(edits[:TRIAGE_GIT_LINES]) or "(none)")])


def native_triage(hp, run, ref, kind):
    """A run's answer to its brief, read the way the wrapper reads a lane at exit (§3.6) → True
    when the judge was asked. brief = the call's prompt (a Workflow's script), report = the
    answer's <result>s in order — its notifications up to its first final one, or its interim
    ones when no final one came (`native_answer`) — or a Workflow's whole result; rc 0 only
    when it completed, and the changes from the run's own transcript or worktree. A state over
    the judge's budget is fitted like any lane's (`fit_triage_state`). When the judge does not
    answer — it refuses a state no fitting rescued as over budget — its reason goes to
    stderr."""
    answer = run["answer"]
    ex = {"rc": 0 if answer[-1].status == "completed" else 1, "check_rc": None}
    if run["executor"] == "workflow":
        report = native_workflow_result(run)
    else:
        report = "\n\n".join(n.report for n in answer if n.report) or None
    if not run["brief"] or (ex["rc"] == 0 and not report):
        print(f"native: {ref} has no brief or no report to read — no triage", file=sys.stderr)
        return False
    state = triage_state(run["scope"], kind, run["brief"], ex, None, report, None, None, None)
    state["changes"] = native_changes(hp, run)
    t = triage(hp, state, ex, ref, src="scribe")
    if t["route"] is None:
        print(f"native: {ref} no triage — the judge did not answer ({t['jev']['reason']})",
              file=sys.stderr)
    return True


def native_settle(hp, native):
    """Step 3c's second half, after the clerk: the row of each listed run that has ended with
    none, what each recorded run cost, and — with the judge on — what its answer to its brief
    says.

    A listed run that has ended (`native_end`) and still has no row — the clerk skipped it, its
    kind was refused, or no clerk answered this window — gets its row from code under the kind
    NATIVE_UNREAD_KIND, on every path out of the scribe, so every run that ends within its
    listing gets exactly one row. Measured (2026-09-25): the cheap clerk recorded a listed run
    only when the window's digest was about it — hippo's first 1.15 windows listed 4 finished
    Workflow runs and the clerk answered `events: []`; they aged out unrecorded with 284M
    tokens, as did open-webui's 6 Workflow runs and 5 of its 7 Agent runs. Code cannot read a
    brief for its kind, and a guessed tag would sit in a real column of PRIORS: the marker is
    a column that says the kind was never read, and the cost and any verdict are kept.

    Usage is written for every run with a row that ended in this window, or that has ended and
    still has no usage row (its row landed in a later window than its end) — a killed or failed
    run too, whose agents spent what they spent. The rows are cumulative per model; one equal
    to the last row for (ref, model) is not written again, so re-reading a window writes
    nothing twice, and a resumed agent gets a new row at its next completion. Triage reads only
    a run's answer to its brief (`native_answer`) — a run stopped with no notification has
    none — only in the window where that answer became complete, at most once per dispatch and
    NATIVE_TRIAGE_MAX calls per window: a later notification — a resumed agent's, or a final
    one after an answer made of interim ones — is never triage material, even when the first
    reading failed (the gap is the record)."""
    for run in [r for r in native["listed"].values() if r["ended"]]:
        err = native_record(hp, native, run, NATIVE_UNREAD_KIND)
        if err:
            dump_failure(hp, "native", err)
    rows = read_ledger(hp)
    runs = native["runs"]
    native_refs(rows, runs)
    kinds = {e.get("id"): e.get("kind") for e in rows if e.get("ev") == "dispatch"}
    last = {(e.get("ref"), e.get("model")): e for e in rows if e.get("ev") == "usage"}
    costed = {ref for ref, _ in last}
    triaged = {e.get("ref") for e in rows if e.get("ev") == "triage"}
    judge_on, asked = jev_backend(hp) != "off", 0
    now = datetime.now(timezone.utc)
    for run in runs.values():
        ref = run["ref"]
        if not ref or run["skip"] or not run["ended"]:
            continue
        recent = run["t"] is None or now - run["t"] <= timedelta(hours=NATIVE_LIST_H)
        if run["done_now"] or (ref not in costed and recent):
            for model, c in sorted(native_stats(run)["usage"].items()):
                e = {"ev": "usage", "ref": ref, "model": model, "tokens": c["tin"] + c["tout"],
                     "tin": c["tin"], "tcached": c["tcached"], "tout": c["tout"]}
                prev = last.get((ref, model)) or {}
                if all(prev.get(k) == e[k] for k in ("tokens", "tin", "tcached", "tout")):
                    continue
                if not (validate_event(e) or check_ref(hp, e)):
                    last[(ref, model)] = append_event(hp, e, src="scribe")
        if (judge_on and run["first_now"] and ref not in triaged
                and asked < NATIVE_TRIAGE_MAX and native_triage(hp, run, ref, kinds.get(ref))):
            asked += 1
            triaged.add(ref)


def native_guard(hp, fn, *a):
    """Run one piece of step 3c or 3d; a bug in it is dumped to failures/, never raised. The
    step is an addition: a crash here would cost the window its clerk, and a scribe that
    crashes never advances its cursor past the window that broke it. `die` counts — a
    malformed tasks.yaml, read by a record or by 3d, exits through SystemExit."""
    try:
        return fn(*a)
    except (Exception, SystemExit):  # noqa: BLE001 — dumped, never swallowed
        p = dump_failure(hp, "native", traceback.format_exc())
        print(f"native: step failed — dump: {p}", file=sys.stderr)
        return None


# --- worker writes (§3.5.3d) ---------------------------------------------------------------
# A native worker's shell carries exactly main's environment — every agent kind, Workflow
# agents included, measured on Claude Code 2.1.282 — so a hippo write it makes lands as main's
# (src=cli), and nothing at write time can tell. The scribe already reads each run's own
# transcript; it finds the writes there afterwards and records them for main's capsule.

HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
SHELL_OPS = {";", "&&", "||", "|", "&", "(", ")", ";;", "|&"}
SHELL_WORDS = {"{", "}", "then", "do", "else", "elif", "if", "while", "until", "!", "time",
               "fi", "done"}
ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
PARAM_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(%%|%|##|#)?([^}]*)\}"
                      r"|\$([A-Za-z_][A-Za-z0-9_]*|@)")
HIPPO_PROG_RE = re.compile(r"(?:^|/)(?:hippo|hippo_cli\.py)$")
HIPPO_LAUNCHERS = {"env", "command", "exec", "nohup", "uv", "run", "--script", "python",
                   "python3"}


def _strip_heredocs(cmd):
    """The command without its heredoc bodies: a brief that quotes `hippo task done` is text."""
    out, lines, i, tags = [], cmd.split("\n"), 0, []
    while i < len(lines):
        out.append(lines[i])
        tags += [m.group(2) for m in HEREDOC_RE.finditer(lines[i])]
        i += 1
        while tags and i < len(lines):
            while i < len(lines) and lines[i].strip() != tags[0]:
                i += 1
            i, tags = i + 1, tags[1:]
    return "\n".join(out)


def _shell_words(cmd):
    """A shell command's words and operators, quotes resolved and newlines read as `;`, with
    heredoc bodies, comments and redirections dropped; `${…}` stays whole for `_expand`. None
    on an unterminated quote."""
    s, words, cur, has, skip, q, i = _strip_heredocs(cmd), [], "", False, False, None, 0

    def flush():
        nonlocal cur, has, skip
        if cur or has:
            if skip:
                skip = False  # the word was a redirection's target
            else:
                words.append(cur)
        cur, has = "", False

    while i < len(s):
        ch = s[i]
        if q == "'" or (q == '"' and ch != "\\"):
            if ch == q:
                q = None
            else:
                cur += ch
            i += 1
        elif q == '"':
            nxt = s[i + 1:i + 2]
            cur += nxt if nxt in ('"', "\\", "$", "`") else ch
            i += 2 if nxt in ('"', "\\", "$", "`") else 1
        elif ch in "'\"":
            q, has, i = ch, True, i + 1
        elif ch == "\\" and i + 1 < len(s):
            if s[i + 1] != "\n":
                cur, has = cur + s[i + 1], True
            i += 2
        elif ch == "$" and s[i + 1:i + 2] == "{":
            j = s.find("}", i)
            j = len(s) - 1 if j < 0 else j
            cur, i = cur + s[i:j + 1], j + 1
        elif ch == "#" and not cur and not has:
            while i < len(s) and s[i] != "\n":
                i += 1
        elif ch in " \t\n":
            flush()
            if ch == "\n":
                words.append(";")
            i += 1
        elif ch in "<>":
            if cur.isdigit():  # the fd of `2>&1`, `2>/dev/null`
                cur, has = "", False
            else:
                flush()
            while i < len(s) and s[i] in "<>":
                i += 1
            if s[i:i + 1] == "&":
                i += 1
                while i < len(s) and (s[i].isdigit() or s[i] == "-"):
                    i += 1
            else:
                skip = True
        elif ch in ";&|()":
            flush()
            op = s[i:i + 2] if s[i:i + 2] in ("&&", "||", ";;", "|&") else ch
            words.append(op)
            i += len(op)
        else:
            cur += ch
            i += 1
    if q is not None:
        return None
    flush()
    return words


def _expand(word, env):
    """`$v`, `${v}` and `${v%%pat}`, `${v%pat}`, `${v##pat}`, `${v#pat}` — the forms a loop over
    task ids is written in. An unknown variable stays as written."""
    def one(m):
        if m.group(4):
            return env.get(m.group(4), m.group(0))
        name, op, pat = m.groups()[:3]
        if name not in env:
            return m.group(0)
        v = env[name]
        cuts = range(len(v) + 1)
        if op in ("%%", "%"):
            for k in (cuts if op == "%%" else reversed(cuts)):
                if fnmatch.fnmatchcase(v[k:], pat):
                    return v[:k]
        elif op:
            for k in (reversed(cuts) if op == "##" else cuts):
                if fnmatch.fnmatchcase(v[:k], pat):
                    return v[k:]
        return v
    return PARAM_RE.sub(one, word)


def _starts(words, k, lo):
    return k == lo or words[k - 1] in SHELL_OPS or words[k - 1] in ("do", "then", "else")


def _commands(words, env, funcs):
    """Walk a command's words → the argv of every simple command, expanded: an assignment
    (`H=hippo`) sets a variable, a `for v in a b c; do …; done` runs its body once per item,
    and a function whose body is `hippo … "$@"` is an alias for that prefix."""
    out, cur, i = [], [], 0

    def flush():
        nonlocal cur
        while cur and cur[0] in SHELL_WORDS:
            cur = cur[1:]
        if cur and all(ASSIGN_RE.match(a) for a in cur):
            for a in cur:
                k, v = a.split("=", 1)
                env[k] = _expand(v, env)
        elif cur:
            argv = [_expand(a, env) for a in cur]
            out.append(funcs.get(argv[0], argv[:1]) + argv[1:])
        cur = []

    while i < len(words):
        w = words[i]
        if not cur and words[i + 1:i + 4] == ["(", ")", "{"]:  # NAME ( ) { hippo … "$@"; }
            k = i + 4
            while k < len(words) and words[k] != "}":
                k += 1
            body = [_expand(b, env) for b in words[i + 4:k]]
            if body and HIPPO_PROG_RE.search(body[0]) and "$@" in body:
                funcs[w] = body[:body.index("$@")]
            i = k + 1
            continue
        if w == "for" and not cur and words[i + 2:i + 3] == ["in"]:
            var, j = words[i + 1], i + 3
            items = []
            while j < len(words) and words[j] not in (";", "do"):
                items.append(_expand(words[j], env))
                j += 1
            while j < len(words) and words[j] in (";", "do"):
                j += 1
            depth, k = 1, j
            while k < len(words):
                # `for`/`done` are keywords only where a command starts: in `hippo task done $t`
                # the word is an argument.
                if _starts(words, k, j) and words[k] in ("for", "while"):
                    depth += 1
                if _starts(words, k, j) and words[k] == "done":
                    depth -= 1
                    if depth == 0:
                        break
                k += 1
            for it in items:
                env[var] = it
                out += _commands(words[j:k], env, funcs)
            i = k + 1
            continue
        if w in SHELL_OPS:
            flush()
        else:
            cur.append(w)
        i += 1
    flush()
    return out


def hippo_args(argv):
    """The arguments after `hippo` when a simple command runs the hippo CLI — by name, by a
    path to bin/hippo or to hippo_cli.py, behind env assignments, `env [-u NAME]`, `command`,
    `exec`, `nohup` or `uv run --script` — else None."""
    k = 0
    while k < len(argv):
        a = argv[k]
        if HIPPO_PROG_RE.search(a):
            return argv[k + 1:]
        if a == "-u" and k + 1 < len(argv):
            k += 2
            continue
        if not (ASSIGN_RE.match(a) or a in HIPPO_LAUNCHERS):
            return None
        k += 1
    return None


def worker_call(parser, args):
    """One hippo command → the write it asks for, as the state would show it once landed —
    its thing and every value it sets — or None. The set is the writes that are main's (§9.2: a
    worker may not say that a task is done or its work accepted, and may not rule): `task
    add|set|done|drop`, `directive add|withdraw` and `log outcome` of one verdict, plus `log raw`
    of a directive or an outcome. The rest — a dispatch, a review, a usage row — is an
    observation a worker may make, and a read changes nothing. The command is read by hippo's
    own parser, so it means exactly what it meant to the CLI."""
    if not args or args[0] not in ("task", "directive", "log"):
        return None
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            a = parser.parse_args(insert_default_sub(list(args)))
    except SystemExit:  # -h, or a command the CLI refused as well
        return None
    fn = getattr(a, "fn", None)
    if fn in (cmd_task_add, cmd_task_set, cmd_task_done, cmd_task_drop):
        # Every value the call left on the task, as tasks.yaml stores it: a `set` of notes
        # matched on the task alone would claim main's close in the same window.
        if fn is cmd_task_add:
            want = {"title": a.title, "status": a.status,
                    "notes": task_value("notes", a.notes), "deps": task_value("deps", a.deps)}
        elif fn is cmd_task_set:
            want = {a.field: task_value(a.field, a.value)}
        else:
            want = {"status": "done" if fn is cmd_task_done else "dropped"}
        verb = fn.__name__.removeprefix("cmd_task_")
        return {"task": a.id, "want": want,
                "op": f"task {verb} {a.id}" + (f" {a.field}" if fn is cmd_task_set else "")}
    if fn is cmd_directive_withdraw:
        row = {"ev": "directive", "id": a.id, "state": "withdrawn"}
    elif fn is cmd_log and a.ev == "directive":
        row = {"ev": "directive", "id": a.id or directive_id(a.text or ""), "state": a.state,
               "text": a.text or None}
    elif fn is cmd_log and a.ev == "outcome":
        if a.from_batch:
            # Its verdicts are named in a journal whose path is relative to a shell the scribe
            # never sees, so nothing on the line says which rows it wrote (§3.5.3d).
            return None
        row = {"ev": "outcome", "ref": a.ref, "result": a.result}
    elif fn is cmd_log_raw:
        try:
            e = json.loads(a.json)
        except ValueError:
            return None
        if not isinstance(e, dict) or e.get("ev") not in ("directive", "outcome"):
            return None
        row = {k: e[k] for k in ("ev", "id", "state", "text", "ref", "result") if k in e}
    else:
        return None
    row = {k: v for k, v in row.items() if v is not None}
    # With no id or ref the CLI refuses the write (a worker has no HIPPO_DISPATCH to default a
    # ref from); a row that named neither would match any row in the call's window.
    if not row.get("id" if row["ev"] == "directive" else "ref"):
        return None
    return {"row": row}


def worker_calls(path, parser):
    """The hippo writes one agent's own Bash calls asked for → [(call, lo, hi)], each timed from
    its call — to the second, as the CLI stamps — to its result, or, for a call sent to the
    background, to the notification that it ended. Nothing before the first user line: a
    fork's transcript opens with main's own launching message copied in (native_stats)."""
    out, pending, background, started = [], {}, {}, False
    try:
        f = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return out
    with f:
        for raw in f:
            if started and not (('"tool_use"' in raw and "hippo" in raw)
                                or (pending and '"tool_result"' in raw)
                                or (background and "<task-notification>" in raw)):
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            kind = rec.get("type")
            started = started or kind == "user"
            t = _iso_time(rec.get("timestamp"))
            if not started or t is None:
                continue
            for b in _blocks(rec):
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                cmd = inp.get("command")
                if (kind == "assistant" and b.get("type") == "tool_use"
                        and b.get("name") == "Bash" and isinstance(cmd, str) and "hippo" in cmd):
                    calls = [c for argv in _commands(_shell_words(cmd) or [], {}, {})
                             if (c := worker_call(parser, hippo_args(argv)))]
                    if calls:
                        pending[b.get("id")] = (calls, t.replace(microsecond=0))
                if (kind == "user" and b.get("type") == "tool_result"
                        and b.get("tool_use_id") in pending):
                    calls, lo = pending.pop(b["tool_use_id"])
                    tur = rec.get("toolUseResult")
                    bg = tur.get("backgroundTaskId") if isinstance(tur, dict) else None
                    if isinstance(bg, str):
                        background[bg] = (calls, lo)
                    else:
                        out += [(c, lo, t) for c in calls]
            for text in _note_texts(rec) if background else ():
                for n in task_notes(text, 0):
                    if n.task in background:
                        calls, lo = background.pop(n.task)
                        out += [(c, lo, t) for c in calls]
    return out


def _stamp(t):
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def worker_landed(call, lo, hi, tasks, rows, task_of):
    """Where one worker call's write shows in this project's state → [(key, t, op)], `t` the
    state's own stamp. The state is the proof, of the call's success and of its project at once:
    a task whose `updated` stamp falls between the call and its result and whose fields hold the
    values the call set, or a `src=cli` ledger row there whose kind, id and values do. A call
    against another project — a scratch copy, a worktree outside the repo, a remote — or one
    that failed left nothing here to match, whatever its cwd, its `cd`s, HIPPO_DIR or its output
    said; one against this project from inside a worktree of it did."""
    def within(t):
        return t is not None and lo <= t <= hi

    if "task" in call:
        task = tasks.get(call["task"])
        u = _iso_time(task["updated"]) if task and task.get("updated") else None
        if within(u) and all(task.get(k) == v for k, v in call["want"].items()):
            return [(f"task:{call['task']}", _stamp(u), call["op"])]
        return []
    want, out = call["row"], []
    ref = want.get("ref")
    for e in rows:
        if (e.get("ev") != want["ev"] or e.get("src") != "cli" or not within(event_time(e))
                or any(e.get(k) != v for k, v in want.items() if k not in ("ev", "ref"))
                or (ref and e.get("ref") != ref and not (  # `task:<id>` resolved at write time
                    ref.startswith("task:") and task_of.get(e.get("ref")) == ref[5:]))):
            continue
        if e["ev"] == "directive":
            verb = "add" if e.get("state") == "active" else "withdraw"
            out.append((f"directive:{e.get('id')}", e["t"], f"directive {verb} {e.get('id')}"))
        else:
            out.append((f"outcome:{e.get('ref')}", e["t"],
                        f"outcome {e.get('result')} on {e.get('ref')}"))
    return out


def worker_writes(hp, native):
    """Step 3d (§3.5.3d): the task, directive and verdict writes a subagent made in this project,
    recorded for main's capsule (`worker_line`) — never undone, never blocked.

    Read from each run's own transcript(s) — an agent's, or every agent of a Workflow — for the
    runs this window touched or ended (`done_now`: a TaskStop, or a run file saying killed or
    failed, ends one with no notification) and those still running: a write can land any time
    until a run ends, and one that ended in an earlier window was read then. A hippo:lane relay
    is not read, beside main or inside a Workflow (`native_run`): it runs `hippo dispatch` and
    `--watch`, neither a write counted here. Main's transcript is not read, so main's own calls
    never count. A write is recorded only where this project's state shows it (`worker_landed`),
    under the thing it wrote to, the latest write winning; the file keeps what still shows
    (`worker_write_shows`) and is replaced whole under the scribe's lock, like task-flags.json.
    Nothing here needs the judge."""
    parser, now, found = build_parser(), datetime.now(timezone.utc), {}
    tasks = {t["id"]: t for t in tasks_load(hp)["tasks"] if isinstance(t.get("id"), str)}
    rows = read_ledger(hp)
    task_of = {e.get("id"): e.get("task") for e in rows if e.get("ev") == "dispatch"}
    for run in native["runs"].values():
        running = run["answer"] is None and (
            run["t"] is None or now - run["t"] <= timedelta(hours=NATIVE_LIST_H))
        if run["skip"] or not (run["seen"] or run["done_now"] or running):
            continue
        for path in native_files(run):
            for call, lo, hi in worker_calls(path, parser):
                for key, t, op in worker_landed(call, lo, hi, tasks, rows, task_of):
                    if key not in found or found[key]["t"] <= t:
                        found[key] = {"t": t, "run": run["id"], "op": op}
    old = load_json_object(hp, WORKER_WRITES, "worker-writes")
    merged = {**old, **{k: e for k, e in found.items()
                        if not isinstance(old.get(k), dict) or str(old[k].get("t")) <= e["t"]}}
    kept = {k: e for k, e in merged.items() if worker_write_shows(k, e, tasks, rows)}
    if kept or (hp / WORKER_WRITES).exists():
        write_durable(hp / WORKER_WRITES, json.dumps(kept, ensure_ascii=False, indent=2) + "\n")


def task_ends(hp, digest):
    """Step 9 (judge on only): does this window's digest show an open task's work finished or
    abandoned? One request over every open task, then that one task alone beside the digest for
    each answer at or over `recheck_at`; a recheck at or over `flag_at` is a flag, shown by the
    capsule and never applied (§3.5.9, §6). Its own requests, never the gate's: the gate's
    recall was measured on a digest-only state.

    Only the scribe writes the file, and its caller holds scribe.lock: the file is read, merged
    with this window's flags, pruned of every flag that no longer shows, and written whole —
    two sessions' scribes never lose each other's flags. A request that fails is metered, named
    on stderr and flags nothing; the clerk has already run."""
    if jev_backend(hp) == "off":
        return
    tasks = [t for t in tasks_load(hp)["tasks"]
             if t.get("status") in OPEN_STATUSES and isinstance(t.get("id"), str)]
    if not tasks:
        return
    read_at = now_iso()  # a flag is about the tasks as read now: any later write supersedes it
    policy = jev_policy("task-end")
    recheck_at, flag_at = float(policy.get("recheck_at", 1.0)), float(policy.get("flag_at", 1.0))

    def as_state(t):
        return {"id": t["id"], "title": t.get("title") or "", "notes": t.get("notes") or []}

    def ask(state, questions):
        answers, meta = judge(hp, "task-end", state, questions)
        append_event(hp, {"ev": "clerk", "name": "jev-task-end", "ok": meta["ok"],
                          "ms": meta["ms"], "tokens": meta["tokens"]}, src="scribe")
        if answers is None:
            print(f"jev-task-end: {meta['reason']}", file=sys.stderr)
        return answers

    first = ask({"digest": digest, "tasks": [as_state(t) for t in tasks]},
                {f"done_{i}": jev_questions("task-end", i=i)[f"done_{i}"]
                 for i in range(len(tasks))})
    if first is None:
        return
    recheck = {"done": jev_questions("task-end")["done"]}
    flags = {}
    for i, t in enumerate(tasks):
        p1 = jev_noul(first, f"done_{i}")
        if p1 is None or p1 < recheck_at:
            continue
        p2 = jev_noul(ask({"digest": digest, "task": as_state(t)}, recheck), "done")
        if p2 is not None and p2 >= flag_at:
            flags[t["id"]] = {"t": read_at, "p": p2}
    by_id = {t["id"]: t for t in tasks_load(hp)["tasks"] if isinstance(t.get("id"), str)}
    kept = {tid: f for tid, f in {**task_flags(hp), **flags}.items()
            if task_flag_shows(by_id.get(tid), f)}
    if kept or (hp / TASK_FLAGS).exists():
        write_durable(hp / TASK_FLAGS, json.dumps(kept, ensure_ascii=False, indent=2) + "\n")


def cmd_scribe(args):
    hp = args.hp
    lock = (hp / "scribe.lock").open("w")
    deadline = time.monotonic() + LOCK_WAIT
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            # The loser on a session's final turn has no "next run", so it loses that tail
            # forever. Hence: wait briefly before giving up.
            if time.monotonic() >= deadline:
                return
            time.sleep(0.1)

    transcript = Path(args.transcript)
    if not transcript.exists():
        die(f"no such transcript: {transcript}")
    cursors = load_cursors(hp)
    since = int(cursors.get(args.session, 0))
    end = sum(1 for _ in transcript.open("r", encoding="utf-8", errors="replace"))

    digest_py = SCRIPTS / "digest_lite.py"
    if not digest_py.exists():
        die(f"no digest script: {digest_py}")

    def window_digest(budget=None):
        """digest_lite over this window; `budget` bounds it in chars, digest_lite's own when
        None (DESIGN §3.5 step 2)."""
        r = subprocess.run(
            # sys.executable, not "python3": under `uv run --script` there is no
            # guarantee a python3 sits on PATH. digest_lite is stdlib-only.
            # --until-line: the cursor will advance to `end`, so the digest must stop at exactly
            # `end` too. Otherwise a line appended between the line count and the digest gets
            # summarized now and again on the next run (a duplicated window boundary).
            [
                sys.executable,
                str(digest_py),
                str(transcript),
                "--since-line",
                str(since),
                "--until-line",
                str(end),
            ] + ([] if budget is None else ["--budget", str(budget)]),
            capture_output=True,
            text=True,
            timeout=SCRIBE_TIMEOUT,
        )
        if r.returncode != 0:
            die(f"digest failed (rc={r.returncode}): {r.stderr.strip()}")
        return r.stdout

    digest = window_digest()
    jdigest = None

    def judge_digest():
        """The judge's view of this window: the digest itself while it fits the judge's state,
        else the window digested again under JEV_DIGEST_CHARS. Made at most once."""
        nonlocal jdigest
        if jdigest is None:
            fits = len(digest) <= JEV_DIGEST_CHARS or jev_backend(hp) == "off"
            jdigest = digest if fits else window_digest(JEV_DIGEST_CHARS)
        return jdigest

    def save_cursor():
        cursors[args.session] = end
        save_cursors(hp, cursors)

    # 3c. Native runs (DESIGN §3.5.3c), in every mode: indexed before anything can return, so a
    # completion in a window the prefilter skips still gets its cost recorded. The rows need
    # the clerk's kind; usage and triage follow it (settle), on every path out of here, and so
    # do the hippo writes the runs' own transcripts show (3d).
    native = native_guard(hp, native_open, hp, transcript, since, end)

    def settle():
        if native:
            native_guard(hp, native_settle, hp, native)
            native_guard(hp, worker_writes, hp, native)

    # 3. Deterministic prefilter: with no substantive activity, skip the model call entirely
    # (digest line shapes: "[123] TOOL Bash: …" / "[124] USER: …")
    if not any(SUBSTANTIVE.match(ln) for ln in digest.splitlines()):
        settle()
        save_cursor()
        return

    # 3b. The judge gate (DESIGN §3.5.3b): five yes/no judgments over the digest, metered and
    # handed to the clerk as advisory hints. It never decides whether the clerk runs — measured
    # on 90 real windows, a skip rule at any useful floor lost ~14% of real events to save ~1
    # clerk call in 30 (almost every window that passes the prefilter holds substantive work).
    # With the backend off the gate does not exist — no row, no note, no change in behavior.
    hints = ""
    if jev_backend(hp) != "off":
        questions = jev_questions("scribe-gate")
        answers, jmeta = judge(hp, "scribe-gate", {"digest": judge_digest()}, questions)
        append_event(
            hp,
            {"ev": "clerk", "name": "jev-gate", "ok": jmeta["ok"], "ms": jmeta["ms"],
             "tokens": jmeta["tokens"]},
            src="scribe",
        )
        if answers is None:
            print(f"jev-gate: {jmeta['reason']}", file=sys.stderr)
        else:
            probs = {q: float(answers[q]["noul"]) for q in questions
                     if isinstance(answers.get(q), dict)
                     and isinstance(answers[q].get("noul"), (int, float))}
            if probs:
                hints = (
                    "# gate hints\n\nadvisory probabilities from a separate judge over the "
                    "same digest; the digest is the only evidence\n\n"
                    + "\n".join(f"- {q}: {p:.2f}" for q, p in probs.items())
                    + "\n\n"
                )

    held = {}  # the roster's running lines, ref → why (`check_scribe_outcome`)
    payload = (
        f"# live directives\n\n{directive_roster(hp)}\n\n"
        f"# dispatches already recorded\n\n{dispatch_roster(hp, native, held)}\n\n"
        f"{native_section(native)}"
        f"{hints}"
        f"# transcript digest\n\n{digest}"
    )
    out, err, rc, ms, tokens = run_clerk(
        hp, CLERKS / "turn-scribe.md", payload, SCRIBE_TIMEOUT
    )
    meter = {"ev": "clerk", "name": "turn-scribe", "ms": ms, "tokens": tokens}

    def fail(reason):
        p = dump_failure(
            hp,
            "scribe",
            f"{reason}\nrc={rc}\n--- stderr ---\n{err}\n--- stdout ---\n{out}",
        )
        # DESIGN §3.5.6 — the cursor advances even on failure. The record for this window is the
        # dump under failures/ (the dump IS the record); holding the cursor back would re-bill the
        # same input to the model on every turn, forever.
        settle()
        save_cursor()
        append_event(hp, {**meter, "ok": False}, src="scribe")
        auto_distill(hp)
        task_ends(hp, judge_digest())
        die(f"scribe failed: {reason} — dump: {p}")

    if rc != 0:
        # The backend's own first words ride the reason line (clerk_run.sh puts the cause
        # first on stderr): it is the line the capsule quotes once the failures repeat (§6).
        cause = next((ln.strip() for ln in err.splitlines() if ln.strip()), "")
        fail(f"clerk rc={rc}" + (f": {cause}" if cause else ""))
    obj = extract_json(out)
    if obj is None:
        fail("no JSON object found")
    if not isinstance(obj.get("worklog", ""), str) or not isinstance(
        obj.get("events", []), list
    ):
        fail("worklog must be a string and events must be an array")
    # Per-event isolation (§3.5.6): one bad event must not erase the rest of the turn. The
    # clerk's other events and its worklog line are still worth keeping, and the rejected event
    # is preserved in failures/ — which is what "the dump is the record" means.
    # Dispatches first: an outcome in the same output may name one — a listed native run's
    # above all — and its ref has to exist when it is checked. Listed native runs lead, so a
    # restatement (native_take) is read knowing which runs this output recorded under their own
    # ids. The sort is stable.
    listed = native["listed"] if native else {}

    def order(e):
        if not (isinstance(e, dict) and e.get("ev") == "dispatch"):
            return 2
        return 0 if isinstance(e.get("id"), str) and e["id"] in listed else 1

    # Identical events collapse to their first (§3.5.6): measured, a clerk asked to record 7
    # runs emitted the list ~5 times over, and every copy was processed and every rejected
    # copy dumped on its own.
    raw = obj.get("events", [])
    seen, unique = set(), []
    for e in raw:
        key = json.dumps(e, sort_keys=True, ensure_ascii=False)
        if key not in seen:
            seen.add(key)
            unique.append(e)
    events = sorted(unique, key=order)
    # An id an outcome may name a native run by → the row that records the run: its own `ag-`
    # id when main's row is its record (native_refs) — the skills teach main that id, so main
    # judges the run by it — and a restated dispatch id (native_take).
    alias = {r["id"]: r["ref"] for r in native["runs"].values()
             if r["ref"] and r["ref"] != r["id"]} if native else {}
    start = (window_start(transcript, since, end)
             if any(isinstance(e, dict) and e.get("ev") == "directive" for e in events) else None)
    rejected, restated = [], 0
    for e in events:
        # lifetime is retired (§3.2) and the prompt no longer asks for it; a clerk that still
        # says `turn` must not make its directive invisible to the view.
        if isinstance(e, dict) and e.get("ev") == "directive":
            e.pop("lifetime", None)
        if (isinstance(e, dict) and e.get("ev") == "outcome" and isinstance(e.get("ref"), str)
                and e["ref"] in alias):
            e["ref"] = alias[e["ref"]]
        if scribe_restates(hp, e, native):
            restated += 1
            continue
        taken, verr = native_guard(hp, native_take, hp, e, native, alias) or (False, None)
        if not taken:
            verr = (validate_event(e) or validate_scribe_event(e) or check_ref(hp, e)
                    or check_scribe_outcome(hp, e, native, held)
                    or check_scribe_directive(hp, e, start))
            if not verr:
                append_event(hp, e, src="scribe")
        if verr:
            rejected.append(f"{verr}\n\n{json.dumps(e, ensure_ascii=False, indent=2)}\n")
    if rejected:
        # One run, one file: the reasons are per event, the record is per run (17 files from
        # one run were once read by checkup as 17 lost records).
        dupes = len(raw) - len(unique)
        head = (f"{len(rejected)} of {len(unique)} events rejected in this scribe run"
                + (f" ({dupes} identical repeats collapsed first)" if dupes else ""))
        dump_failure(hp, "scribe", head + "\n\n" + "\n---\n\n".join(rejected))
    if obj.get("worklog", "").strip():
        worklog_append(hp, obj["worklog"].strip())
    settle()
    save_cursor()
    append_event(hp, {**meter, "ok": True, **({"restated": restated} if restated else {})},
                 src="scribe")
    auto_distill(hp)
    # 9. Open tasks that look ended (DESIGN §3.5.9) — last, on both paths: it reads nothing
    # the scribe wrote (the clerk never writes tasks.yaml) and nothing waits on it.
    task_ends(hp, judge_digest())


# --- argparse -----------------------------------------------------------------


def build_parser():
    p = argparse.ArgumentParser(
        prog="hippo",
        description=(
            "hippo — a background organ for perception and memory. "
            "Facts go in through one door, `log <event>`; bare `hippo log` reads recent records; "
            "`directive` and `prior` are derived views recomputed from the ledger every time."
        ),
    )
    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("init", help="create .hippo/ (in cwd)").set_defaults(fn=cmd_init)

    s = sub.add_parser("status", help="one-block summary")
    s.add_argument(
        "--inject", action="store_true", help="what the hooks inject (§3.4, §6)"
    )
    s.set_defaults(fn=cmd_status)

    t = sub.add_parser("task", help="work registry").add_subparsers(dest="sub")
    a = t.add_parser("add", help="add a task")
    a.add_argument("id")
    a.add_argument("--title", required=True)
    a.add_argument("--status", default="pending", help="|".join(TASK_STATUSES))
    a.add_argument("--notes")
    a.add_argument("--deps", help="comma separated")
    a.set_defaults(fn=cmd_task_add, writes=True)
    a = t.add_parser("set", help="change a field (title|status|notes|deps)")
    a.add_argument("id")
    a.add_argument("field")
    a.add_argument("value")
    a.set_defaults(fn=cmd_task_set, writes=True)
    a = t.add_parser("note", help="append one timestamped note (set … notes replaces)")
    a.add_argument("id")
    a.add_argument("text")
    a.set_defaults(fn=cmd_task_note, writes=True)
    a = t.add_parser("done", help="mark as done")
    a.add_argument("id")
    a.add_argument("--note", help="append to notes")
    a.set_defaults(fn=cmd_task_done, writes=True)
    a = t.add_parser("list", help="list (default: pending+active)")
    a.add_argument("--status", help="comma separated multi-filter")
    a.add_argument("--all", action="store_true")
    a.add_argument("--json", action="store_true")
    a.set_defaults(fn=cmd_task_list)
    a = t.add_parser("show", help="show one")
    a.add_argument("id")
    a.add_argument("--json", action="store_true")
    a.set_defaults(fn=cmd_task_show)
    a = t.add_parser("drop", help="status=dropped")
    a.add_argument("id")
    a.set_defaults(fn=cmd_task_drop, writes=True)

    lg = sub.add_parser("log", help="record a ledger event (fail-closed validation)")
    lsub = lg.add_subparsers(dest="ev")
    a = lsub.add_parser("dispatch", help="launch a delegation")
    a.add_argument("--id", required=True)
    a.add_argument("--kind", required=True)
    a.add_argument("--exec", required=True, help="executor/model/effort (executor = the agent that did the work)")
    a.add_argument("--scope", required=True)
    a.add_argument("--task")
    a.add_argument("--depth", type=int, help="0 = leaf lane (told not to re-delegate), 1 = may spawn (§9.5)")
    a.add_argument("--parent", help="dispatch id of the lane that launched this one")
    a.set_defaults(fn=cmd_log, writes=True)
    a = lsub.add_parser("outcome", help="verdict on a delegation")
    a.add_argument(
        "--ref",
        help="dispatch id, or task:<task-id> for its dispatch still awaiting an outcome; "
             "inside a dispatched lane, defaults to $HIPPO_DISPATCH (your own dispatch)",
    )
    a.add_argument(
        "--result", choices=sorted(ENUMS[("outcome", "result")]),
        help="required in scalar mode; with --from-batch each stdin row carries its own",
    )
    a.add_argument(
        "--attr",
        choices=sorted(ENUMS[("outcome", "attr")]),
        help="whose problem a non-accepted result was: work=the output itself, "
             "brief=the instructions, harness=infrastructure loss",
    )
    a.add_argument("--rework", type=int, help="repair round-trips before this verdict")
    a.add_argument("--by", help="who judged it, as executor/model (e.g. verify/opus)")
    a.add_argument("--note")
    a.add_argument(
        "--from-batch", metavar="JOURNAL",
        help="bulk mode (§3.6): read verdict rows as JSON-lines on stdin "
             '({"entry": …, "attempt": …, "result": …, "note": …} + optional attr/rework/by), '
             "resolved through this batch journal's latest exited attempts onto still-unjudged "
             "claims — serialization of verdicts already reached individually, never judgment",
    )
    a.add_argument("--dry-run", action="store_true",
                   help="with --from-batch: validate the whole input, write nothing")
    a.set_defaults(fn=cmd_log, writes=True)
    a = lsub.add_parser("review", help="an external review reply")
    a.add_argument("--id", required=True)
    a.add_argument("--base", required=True, help="sha of the reviewed commit")
    a.add_argument("--source", required=True)
    a.add_argument("--findings", required=True, type=int)
    a.set_defaults(fn=cmd_log, writes=True)
    a = lsub.add_parser("review-status", help="how far the findings were addressed")
    a.add_argument("--ref", required=True, help="the review id this closes out")
    a.add_argument(
        "--addressed", required=True, choices=sorted(ENUMS[("review-status", "addressed")])
    )
    a.add_argument("--at", help="sha of the commit that addressed it")
    a.set_defaults(fn=cmd_log, writes=True)
    a = lsub.add_parser("raw", help="validate one JSON line, then append")
    a.add_argument("json")
    a.set_defaults(fn=cmd_log_raw, writes=True)
    a = lsub.add_parser("tail", help="last N lines (the default for bare `hippo log`)")
    a.add_argument("-n", type=int, default=20)
    a.add_argument("--ev", dest="ev_filter", help="filter by ev type")
    a.set_defaults(fn=cmd_log_tail)

    d = sub.add_parser("directive", help="operating directives (a view derived from the ledger)").add_subparsers(
        dest="sub"
    )
    a = d.add_parser("add", help="record a directive (ev=directive)")
    a.add_argument("--id", help="derived from --text when omitted (DESIGN §3.3 auto id)")
    a.add_argument("--text")
    # Retired (§3.2): accepted so old callers keep working, never stored.
    a.add_argument("--lifetime", help=argparse.SUPPRESS)
    a.add_argument(
        "--audience",
        choices=sorted(ENUMS[("directive", "audience")]),
        help="who it binds (default all): main = this session's judgment, "
             "executor = dispatched lanes, all = both",
    )
    a.add_argument(
        "--state", default="active", choices=sorted(ENUMS[("directive", "state")])
    )
    a.set_defaults(fn=cmd_log, ev="directive", writes=True)
    a = d.add_parser("list", help="list (derived from the ledger)")
    a.add_argument("--active", action="store_true")
    a.add_argument("--json", action="store_true")
    a.set_defaults(fn=cmd_directive_list)
    a = d.add_parser("withdraw", help="withdraw a directive the user is done with")
    a.add_argument("id")
    a.set_defaults(fn=cmd_directive_withdraw, writes=True)

    pr = sub.add_parser("prior", help="the distilled surface").add_subparsers(dest="sub")
    pr.add_parser("show", help="print PRIORS.md").set_defaults(fn=cmd_prior_show)
    a = pr.add_parser("distill", help="run the distiller clerk → regenerate PRIORS.md")
    a.add_argument("--days", type=int, default=DISTILL_DAYS)
    a.set_defaults(fn=cmd_distill, writes=True)

    # main() intercepts dispatch before argparse (the remaining arguments are codex's grammar
    # and this parser must not read them). Registering it here is only for listing and --help.
    sub.add_parser(
        "dispatch",
        help="launch codex exec + auto-record ev:dispatch",
        usage=DISPATCH_USAGE.splitlines()[0].removeprefix("usage: "),
        description=DISPATCH_USAGE,
    )

    a = sub.add_parser("scribe", help="internal surface the Stop hook calls detached")
    a.add_argument("--transcript", required=True)
    a.add_argument("--session", required=True)
    a.set_defaults(fn=cmd_scribe)

    tag_parsers(p)
    return p


def tag_parsers(p):
    """Make every subparser carry itself as a default (_parser) so die() can attach the usage of
    the command actually being used (m7)."""
    for act in p._actions:
        if isinstance(act, argparse._SubParsersAction):
            for sp in act.choices.values():
                sp.set_defaults(_parser=sp)
                tag_parsers(sp)


BARE_DEFAULT = {"task": "list", "log": "tail", "directive": "list", "prior": "show"}


def insert_default_sub(argv):
    """Bare-noun default: calling a noun on its own inserts its default read subcommand
    (task→list, log→tail, directive→list, prior→show).

    Inserted when argv[0] is a noun and the next token is absent, or starts with '-' but is not
    -h/--help. `hippo task -h` must print the noun's own help, and arguments that do not start
    with '-' (as in `hippo log raw '{…}'`) are left alone."""
    if argv and argv[0] in BARE_DEFAULT:
        nxt = argv[1] if len(argv) > 1 else None
        if nxt is None or (nxt.startswith("-") and nxt not in ("-h", "--help")):
            return [argv[0], BARE_DEFAULT[argv[0]], *argv[1:]]
    return argv


def parse_args_quietly(parser, argv):
    """Outside a .hippo project not even argparse's usage+rc2 may leak (§3.1, completely silent).
    -h/--help (a normal rc 0 exit) still prints anywhere (§3.3)."""
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            args = parser.parse_args(argv)
    except SystemExit as ex:
        code = ex.code if isinstance(ex.code, int) else 1
        if code != 0 and find_hippo() is None:
            sys.exit(0)
        sys.stdout.write(out.getvalue())
        sys.stderr.write(err.getvalue())
        raise
    sys.stdout.write(out.getvalue())
    sys.stderr.write(err.getvalue())
    return args


def main():
    global ACTIVE_PARSER
    argv = sys.argv[1:]
    # dispatch does not exit silently outside a .hippo project: this surface's real job is
    # launching codex, and swallowing the launch because the record failed would make it a trap
    # rather than a wrapper.
    if argv and argv[0] == "dispatch":
        head = argv[1 : argv.index("--")] if "--" in argv else argv[1:]
        if not ({"-h", "--help"} & set(head)):
            run_dispatch(argv[1:])
            return
    parser = build_parser()
    args = parse_args_quietly(parser, insert_default_sub(sys.argv[1:]))
    ACTIVE_PARSER = getattr(args, "_parser", parser)
    if not hasattr(args, "fn"):
        if find_hippo() is None:
            sys.exit(0)  # outside a .hippo project: a completely silent no-op
        parser.print_help(sys.stderr)
        sys.exit(2)
    if args.fn is not cmd_init:
        hp = find_hippo()
        if hp is None:
            if args.fn is cmd_status and args.inject and (letter_rule := khala_letter_rule()):
                print(letter_rule)
                return
            # Other reads stay silent outside a project (§3.1). A *write* does not: the
            # caller typed it expecting a record, and silence reads as success. (Worktrees are
            # no longer the usual cause — walk_hippo continues in their main worktree, §9.1.) A
            # `cd` into another tree in the same shell call is (measured, 2026-09-26: main's `task
            # set` after one was lost), so the way back leads: `init` first makes a stray one.
            # The cwd is named: a session outside any project once wrote to ~/.hippo for six
            # days without anyone seeing which directory it resolved from.
            if getattr(args, "writes", False):
                print(
                    f"hippo: no .hippo/ found from {Path.cwd()} — nothing was recorded. Run it "
                    "again from the project root (or with HIPPO_DIR=<root>/.hippo); `hippo init` "
                    "only for a new project.",
                    file=sys.stderr,
                )
            sys.exit(0)
        args.hp = hp
    args.fn(args)


if __name__ == "__main__":
    main()
