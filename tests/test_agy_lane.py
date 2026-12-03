"""The agy executor (DESIGN §3.6, "The agy executor"): `hippo dispatch --executor agy`.

Contract under test: an agy lane has the life-cycle a codex lane has — ev:dispatch and ev:usage,
the record, raw log and report in .hippo/lanes/, the compact stream, the kill trap, a `resume:`
line — read off agy's `--output-format stream-json` events. The stub replays streams in the
shapes agy 1.5.22 printed on 2026-12-03 (a command, a file write, a message in small deltas; an
ERROR result with `error: …` on stderr; a run interrupted by SIGTERM). Nothing here reaches the
network: the stub is the only `agy` on PATH.
"""
import json
import os
import shlex
import signal
import subprocess
import sys
import time

import pytest

from conftest import HIPPO_BIN, REPO_ROOT, read_ledger
from test_batch import _journal, _manifest, _outdir
from test_batch_harvest import ACCEPT, _jev, _mock

sys.path.insert(0, str(REPO_ROOT / "cli"))
import hippo_cli  # noqa: E402

CONV = "05a588d0-b3a7-474c-bad9-2463fd2afac8"
RESPONSE = "I ran `ls -la` and created hello.txt containing `hi`. Shall I go on?\n"
BRIEF = "---\nkind: impl\n---\n-m is not a flag here. Run ls -la, then write hello.txt."


def _step(index, state, kind, **more):
    return {"event": "step_update", "step_update": {
        "conversation_id": CONV, "step_index": index, "state": state, "step_type": kind, **more}}


def _usage(tin, out, thinking, cached):
    return {"input_tokens": tin, "output_tokens": out, "thinking_tokens": thinking,
            "cache_read_tokens": cached, "total_tokens": tin + out}


def _result(status="SUCCESS", response=RESPONSE, usage=None, **more):
    return {"event": "result", "result": {
        "conversation_id": CONV, "status": status, "response": response,
        "duration_seconds": 9.7, "num_turns": 1, "usage": usage or _usage(12356, 219, 93, 7841),
        **more}}


def _tool(name, params, output=None):
    info = {"name": name, "parameters": params}
    return {"tool_name": name, "tool_info": info if output is None else {**info, "output": output}}


LS_OUT = ("Created At: 2026-12-03T18:11:37+09:00\nCompleted At: 2026-12-03T18:11:38+09:00\n"
          "Command exited with code 0.\n\nCommand output:\ntotal 0\r\ndrwxr-xr-x  3 u  w  96 .\r\n")
INIT = {"event": "init", "conversation_id": CONV, "init": {
    "model": "gemini-4-hydrogen-low", "cwd": "/work", "tools": ["run_command", "write_to_file"],
    "permission_mode": "always-proceed"}}
HEAD = [
    INIT,
    _step(0, "DONE", "user_input"),
    _step(1, "DONE", "agent_response", duration_seconds=2.5, usage=_usage(9890, 151, 70, 0)),
    _step(2, "ACTIVE", "tool", **_tool("run_command", {"CommandLine": "ls -la"})),
]
STREAM = HEAD + [
    _step(2, "DONE", "tool", duration_seconds=0.444764,
          **_tool("run_command", {"CommandLine": "ls -la"}, LS_OUT)),
    _step(3, "ACTIVE", "tool", **_tool("write_file", {"Path": "/work/hello.txt"})),
    _step(3, "DONE", "tool", duration_seconds=1.16, **_tool("write_file", {"Path": "/work/hello.txt"})),
    *(_step(4, "ACTIVE", "agent_response", text_delta=d)
      for d in ("I ran `ls -l", "a` and created hello.txt contain", "ing `hi`. Shall I go on?")),
    _step(4, "DONE", "agent_response", text_delta="\n", duration_seconds=6.2,
          usage=_usage(2466, 68, 23, 7841)),
    _result(),
]
INTERRUPTED = _result("ERROR", "", _usage(9863, 125, 74, 0), error="interrupted",
                      finished_reason="interrupted")

# An agy that records where and how it was run, replays $AGY_STUB/stream on stdout and
# $AGY_STUB/stderr on stderr, and exits $AGY_STUB/rc — or, with $AGY_STUB/hang, waits for the
# SIGTERM agy answers with an ERROR result, `error: interrupted` and rc 1 (measured).
STUB = """\
#!/bin/sh
{ printf '%s\\0' "$PWD"; for a in "$@"; do printf '%s\\0' "$a"; done; } > "$AGY_STUB/argv"
cat "$AGY_STUB/stream"
[ -f "$AGY_STUB/stderr" ] && cat "$AGY_STUB/stderr" >&2
if [ -f "$AGY_STUB/hang" ]; then
  trap 'cat "$AGY_STUB/hang"; echo "error: interrupted" >&2; exit 1' TERM
  sleep 30 & wait
fi
exit "$(cat "$AGY_STUB/rc" 2>/dev/null || echo 0)"
"""


def _ndjson(events):
    return "".join(json.dumps(e) + "\n" for e in events)


@pytest.fixture
def agy(tmp_path):
    """→ (the environment that puts the stub first on PATH, the stub's directory)."""
    d = tmp_path / "agy-stub"
    (d / "bin").mkdir(parents=True)
    (d / "bin" / "agy").write_text(STUB, encoding="utf-8")
    (d / "bin" / "agy").chmod(0o755)
    # A codex on PATH that fails the test's assertions if an agy lane ever ran it.
    (d / "bin" / "codex").write_text("#!/bin/sh\necho 'codex ran' >&2\nexit 99\n")
    (d / "bin" / "codex").chmod(0o755)
    (d / "stream").write_text(_ndjson(STREAM), encoding="utf-8")
    env = {**os.environ, "PATH": f"{d / 'bin'}:{os.environ['PATH']}", "AGY_STUB": str(d),
           "HIPPO_DISPATCH": ""}
    return env, d


def _dispatch(project, env, *agy_args, head=("--kind", "impl", "--scope", "agy lane"),
              timeout=60):
    return subprocess.run([str(HIPPO_BIN), "dispatch", "--executor", "agy", *head, "--",
                           *agy_args], cwd=project, env=env, capture_output=True, text=True,
                          timeout=timeout)


def _ran(stub):
    """(cwd, argv) the stub was run with, or None when it never ran."""
    p = stub / "argv"
    if not p.exists():
        return None
    cwd, *argv = p.read_text(encoding="utf-8").split("\0")[:-1]
    return cwd, argv


def _did(proc):
    first = proc.stdout.splitlines()[0]
    assert first.startswith("dispatch:d"), proc.stdout + proc.stderr
    return first.removeprefix("dispatch:")


def _record(project, did):
    return json.loads((project / ".hippo" / "lanes" / f"{did}.json").read_text(encoding="utf-8"))


def _rows(project, ev):
    return [e for e in read_ledger(project) if e.get("ev") == ev]


def test_an_agy_lane_has_a_codex_lanes_life_cycle(tmp_project, agy):
    env, stub = agy
    work = tmp_project / "wt"
    work.mkdir()
    proc = _dispatch(tmp_project, env, "-C", "wt", "--model", "gemini-4-hydrogen-low",
                     "--dangerously-skip-permissions", "-p", BRIEF)
    assert proc.returncode == 0, proc.stderr
    did = _did(proc)

    # agy ran in the -C directory, with the stream format the wrapper reads and the prompt in
    # the one form a brief opening with `---` survives; -C itself never reaches agy.
    cwd, argv = _ran(stub)
    assert os.path.realpath(cwd) == os.path.realpath(work)
    assert argv == ["--model", "gemini-4-hydrogen-low", "--dangerously-skip-permissions",
                    "--output-format", "stream-json", f"--print={BRIEF}"]

    # The report is extracted: the result's response on stdout after the id, and in <id>.out.
    lanes = tmp_project / ".hippo" / "lanes"
    assert proc.stdout == f"dispatch:{did}\n{RESPONSE}"
    assert (lanes / f"{did}.out").read_text(encoding="utf-8") == RESPONSE
    assert (lanes / f"{did}.log").read_text(encoding="utf-8") == _ndjson(STREAM)

    # The ledger: the effort comes off the slug, and the usage row is this run's model calls —
    # cache reads inside `tin`, thinking inside `tout` once — priced off the sheet's base slug.
    (d,) = _rows(tmp_project, "dispatch")
    assert (d["id"], d["exec"], d["src"]) == (did, "agy/gemini-4-hydrogen/low", "wrapper")
    (u,) = _rows(tmp_project, "usage")
    assert (u["ref"], u["model"]) == (did, "gemini-4-hydrogen")
    assert (u["tokens"], u["tin"], u["tcached"], u["tout"]) == (20416, 20197, 7841, 219)
    row = hippo_cli.load_prices()["models"]["gemini-4-hydrogen"]
    assert hippo_cli.price_usd(u, hippo_cli.load_prices()) == pytest.approx(
        (12356 * row["input"] + 7841 * row["cached"] + 219 * row["output"]) / 1e6)

    rec = _record(tmp_project, did)
    assert (rec["status"], rec["rc"], rec["cmds"], rec["codex_session"]) == ("exited", 0, 1, CONV)
    assert rec["exec"] == "agy/gemini-4-hydrogen/low" and rec["ended"]
    assert rec["codex_args"] == ["-C", str(work), "--model", "gemini-4-hydrogen-low",
                                 "--dangerously-skip-permissions"]
    assert not (work / ".khala-codex-session").exists()

    # The compact stream: one line a command, a tool and a whole message — never one per delta —
    # and no line shaped like a prompt.
    lines = [ln.split(" · ", 2)[2] for ln in proc.stderr.splitlines() if ln.startswith("lane ")]
    assert f"started: gemini-4-hydrogen · session {CONV}" in lines
    assert [ln for ln in lines if ln.startswith(("said:", "exited"))][0] == \
        "said: I ran `ls -la` and created hello.txt containing `hi`."
    assert sum(ln.startswith("said:") for ln in lines) == 1
    assert lines[-1].startswith("exited rc=0 · 1 cmds · 20,416 tokens · raw log ")
    assert "resume:" not in proc.stderr and "?" not in "".join(lines)

    # The rows hooks/lane.ts draws, in LaneItems' shape.
    items = [json.loads(ln) for ln in
             (lanes / f"{did}.events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(i["k"], i.get("n")) for i in items] == [
        ("exec", 1), ("done", 1), ("exec", 2), ("done", 2), ("said", None), ("end", None)]
    assert (items[0]["cmd"], items[2]["cmd"]) == ("ls -la", "write_file /work/hello.txt")
    assert (items[1]["rc"], items[1]["ms"], items[1]["lines"]) == (0, 444, 2)
    assert items[1]["out"] == "total 0\ndrwxr-xr-x  3 u  w  96 ."
    assert items[3]["rc"] is None and items[4]["text"] == RESPONSE.strip()
    assert items[5]["status"] == "exited" and items[5]["rc"] == 0

    watch = subprocess.run([str(HIPPO_BIN), "dispatch", "--watch", did], cwd=tmp_project,
                           env=env, capture_output=True, text=True, timeout=30)
    assert watch.returncode == 0 and watch.stdout.splitlines()[0].startswith(
        f"lane {did} exited rc=0 after "), watch.stdout + watch.stderr
    assert f"report: {lanes / f'{did}.out'}" in watch.stdout


def test_an_error_result_is_an_error_not_a_report(tmp_project, agy):
    env, stub = agy
    err = 'invalid model selection (--model "nope" --effort ""): model nope is not recognized'
    (stub / "stream").write_text(_ndjson([_result(
        "ERROR", "", _usage(0, 0, 0, 0), error=err + "\nAvailable models:\n  Gemini 4 Neon (High)",
        num_turns=0, finished_reason="error")]), encoding="utf-8")
    (stub / "stderr").write_text(f"error: {err}\nAvailable models:\n  Gemini 4 Neon (High)\n")
    (stub / "rc").write_text("1")
    proc = _dispatch(tmp_project, env, "--model", "nope", "-p", "go")
    assert proc.returncode == 1
    did = _did(proc)
    assert proc.stdout == f"dispatch:{did}\n", "no report on stdout"
    assert (tmp_project / ".hippo" / "lanes" / f"{did}.out").read_text() == ""
    assert f"error: {err}" in proc.stderr
    rec = _record(tmp_project, did)
    assert (rec["status"], rec["rc"], rec["exec"]) == ("exited", 1, "agy/nope/unset")
    assert _rows(tmp_project, "usage") == [], "nothing was spent, so nothing is recorded"
    watch = subprocess.run([str(HIPPO_BIN), "dispatch", "--watch", did], cwd=tmp_project,
                           env=env, capture_output=True, text=True, timeout=30)
    assert "report: none" in watch.stdout


def test_a_run_that_dies_before_any_event_says_agys_own_word(tmp_project, agy):
    env, stub = agy
    (stub / "stream").write_text("")
    (stub / "stderr").write_text("flag provided but not defined: -zz\nUsage of antigravity:\n")
    (stub / "rc").write_text("2")
    proc = _dispatch(tmp_project, env, "--zz", "-p", "go")
    assert proc.returncode == 2 and "error: flag provided but not defined: -zz" in proc.stderr
    assert _record(tmp_project, _did(proc))["codex_session"] is None


def _start(project, env, *agy_args):
    return subprocess.Popen([str(HIPPO_BIN), "dispatch", "--executor", "agy", "--kind", "impl",
                             "--scope", "agy lane", "--task", "feat/agy", "--depth", "1", "--",
                             *agy_args], cwd=project, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)


def test_a_killed_lane_is_recorded_and_its_resume_line_inherits_its_labels(tmp_project, agy):
    env, stub = agy
    (stub / "stream").write_text(_ndjson(HEAD), encoding="utf-8")
    (stub / "hang").write_text(_ndjson([INTERRUPTED]), encoding="utf-8")
    proc = _start(tmp_project, env, "--model", "gemini-4-hydrogen", "--effort", "low",
                  "--dangerously-skip-permissions", "-p", BRIEF)
    did = proc.stdout.readline().strip().removeprefix("dispatch:")
    record = tmp_project / ".hippo" / "lanes" / f"{did}.json"
    deadline = time.monotonic() + 30
    while not (rec := hippo_cli.read_record(record)) or rec["cmds"] != 1:  # written each 3s
        assert time.monotonic() < deadline, "the record never showed the command"
        time.sleep(0.05)
    proc.send_signal(signal.SIGTERM)
    out, err = proc.communicate(timeout=30)
    assert proc.returncode == 128 + signal.SIGTERM, err
    assert out == "", "an interrupted run has no report"

    rec = _record(tmp_project, did)
    assert (rec["status"], rec["signal"], rec["rc"], rec["cmds"]) == ("killed", "SIGTERM", 1, 1)
    (u,) = _rows(tmp_project, "usage")
    assert (u["ref"], u["tin"], u["tout"], u["model"]) == (did, 9890, 151, "gemini-4-hydrogen"), \
        "what the finished model call spent — the killed run's steps, not a guess"
    assert "error: interrupted" in err

    args = ["-C", str(tmp_project), "--model", "gemini-4-hydrogen", "--effort", "low",
            "--dangerously-skip-permissions"]
    assert rec["codex_args"] == args
    line = err.splitlines()[-1]
    assert line == "resume: " + shlex.join([
        "hippo", "dispatch", "--executor", "agy", "--kind", "impl", "--scope",
        "agy lane (resumed)", "--task", "feat/agy", "--depth", "1", "--", *args,
        "--conversation", CONV, "-p"]) + f' "{hippo_cli.RESUME_CONTINUE}"'

    # The line, run as printed: the stub is resumed in the lane's directory with its options.
    (stub / "hang").unlink()
    resumed = [INIT | {"init": {"cwd": "/work"}},  # a resume's init names no model (measured)
               _step(5, "DONE", "agent_response", text_delta="done\n",
                     usage=_usage(9591, 33, 31, 0)),
               _result(response="done\n", usage=_usage(19454, 158, 105, 0), num_turns=2)]
    (stub / "stream").write_text(_ndjson(resumed), encoding="utf-8")
    argv = shlex.split(line.removeprefix("resume: "))
    again = subprocess.run([str(HIPPO_BIN), *argv[1:]], cwd=tmp_project.parent, capture_output=True,
                           env={**env, "HIPPO_DIR": str(tmp_project / ".hippo")}, text=True,
                           timeout=60)
    assert again.returncode == 0, again.stderr
    cwd, ran = _ran(stub)
    assert os.path.realpath(cwd) == os.path.realpath(tmp_project)
    assert ran == [*args[2:], "--conversation", CONV, "--output-format", "stream-json",
                   f"--print={hippo_cli.RESUME_CONTINUE}"]
    usage = _rows(tmp_project, "usage")[-1]
    assert (usage["tin"], usage["tout"]) == (9591, 33), \
        "the result's usage counts the whole conversation; the row is this run's"


def test_a_bare_resume_takes_its_labels_and_exec_from_the_lane_record(tmp_project, agy):
    env, stub = agy
    first = _dispatch(tmp_project, env, "--model", "gemini-4-hydrogen-low", "-p", BRIEF,
                      head=("--kind", "research", "--scope", "read the parser", "--task",
                            "feat/agy"))
    assert first.returncode == 0, first.stderr
    (stub / "stream").write_text(_ndjson([
        INIT | {"init": {"cwd": "/work"}},
        _step(5, "DONE", "agent_response", text_delta="ok\n", usage=_usage(100, 5, 3, 0)),
        _result(response="ok\n")]), encoding="utf-8")
    proc = _dispatch(tmp_project, env, "--conversation", CONV, "-p", "go on", head=())
    assert proc.returncode == 0, proc.stderr
    d = _rows(tmp_project, "dispatch")[-1]
    assert (d["kind"], d["scope"], d["task"], d["exec"]) == (
        "research", "read the parser (resumed)", "feat/agy", "agy/gemini-4-hydrogen/low")
    assert f"resume of session {CONV}" in proc.stderr
    assert _rows(tmp_project, "usage")[-1]["model"] == "gemini-4-hydrogen", \
        "a resume's init names no model: the row takes the label's"
    # A conversation no agy lane record names is not labelled from thin air.
    lost = _dispatch(tmp_project, env, "-r", "00000000-0000-0000-0000-000000000000", "-p", "go",
                     head=())
    assert lost.returncode == 2 and "--kind and --scope are required" in lost.stderr


@pytest.mark.parametrize("agy_args, said", [
    (["--output-format", "json", "-p", "go"], "--output-format is not the caller's"),
    (["--output-format=text", "-p", "go"], "--output-format=text is not the caller's"),
    (["--input-format", "stream-json", "-p", "go"], "--input-format is not the caller's"),
    (["-i", "go"], "-i is not the caller's"),
    (["--prompt-interactive", "go"], "--prompt-interactive is not the caller's"),
    (["--model", "m", "go do it"], "unexpected argument 'go do it'"),
    (["--model", "m"], "an agy lane takes one prompt"),
    (["-p", "a", "--print", "b"], "an agy lane takes one prompt"),
    (["--model", "m", "-C", "/tmp", "-p", "go"], "-C must come first"),
    (["--model", "gemini-4-hydrogen-low", "--effort", "high", "-p", "go"],
     "--model …-low conflicts with --effort high"),
    (["--model"], "--model has no value"),
])
def test_arguments_the_wrapper_cannot_run_are_refused_before_anything_starts(
        tmp_project, agy, agy_args, said):
    env, stub = agy
    proc = _dispatch(tmp_project, env, *agy_args)
    assert proc.returncode == 2 and f"dispatch: {said}" in proc.stderr, proc.stderr
    assert _ran(stub) is None and read_ledger(tmp_project) == [] and proc.stdout == ""


def test_the_executor_flag_names_one_of_the_two(tmp_project, agy):
    env, stub = agy
    proc = subprocess.run([str(HIPPO_BIN), "dispatch", "--executor", "gemini", "--kind", "impl",
                           "--scope", "s", "--", "-p", "go"], cwd=tmp_project, env=env,
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 2 and "--executor must be codex|agy: 'gemini'" in proc.stderr
    fast = _dispatch(tmp_project, env, "-p", "go", head=("--kind", "impl", "--scope", "s",
                                                           "--fast"))
    assert fast.returncode == 2 and "--fast is codex's service tier" in fast.stderr
    assert _ran(stub) is None
    # After `--` the flag is the executor's own argument, as every wrapper-shaped flag is.
    assert hippo_cli.split_dispatch_argv(
        ["--kind", "k", "--scope", "s", "--", "--executor", "agy"])[5:] == (
        ["--executor", "agy"], hippo_cli.CodexExec)


def test_agy_grammar_is_read_as_agy_reads_it():
    label = hippo_cli.agy_label
    assert label(["--model", "gemini-4-hydrogen", "--effort", "low", "-p", "x"]) == \
        "agy/gemini-4-hydrogen/low"
    assert label(["-model=gemini-4-neon-xhigh", "-p", "x"]) == "agy/gemini-4-neon/xhigh"
    assert label(["--model", "gemini-pro-orchestrator", "-p", "x"]) == \
        "agy/gemini-pro-orchestrator/unset", "no effort stated and none in the slug: not guessed"
    assert label(["--model", "claude-opus-5-5-high", "--effort", "high", "-p", "x"]) == \
        "agy/claude-opus-5-5/high"
    assert label(["-p", "--model x"]) == "agy/unset/unset", "a prompt is never read for flags"
    assert hippo_cli.agy_argv(["-C", "d", "--sandbox", "--prompt=--- a\n-m b"]) == [
        "agy", "--sandbox", "--output-format", "stream-json", "--print=--- a\n-m b"]
    assert hippo_cli.AgyExec.session(["-r", "abc", "-p", "x"]) == "abc"
    assert hippo_cli.AgyExec.resuming(["-c", "-p", "x"]) and hippo_cli.AgyExec.session(
        ["-c", "-p", "x"]) is None
    assert hippo_cli.agy_resume_args(["-C", "/w", "--resume", "abc", "--sandbox", "-p", "x"],
                                     "/elsewhere") == ["-C", "/w", "--sandbox"]


def test_triage_reads_errors_and_tool_ends_not_json(tmp_path):
    text = _ndjson(STREAM[:-1] + [INTERRUPTED]) + "error: interrupted\n"
    got = hippo_cli.agy_excerpt(text)
    assert got.splitlines()[0] == "run_command: ls -la" and "Command exited with code 0." in got
    assert "write_file: /work/hello.txt" in got and got.endswith("error: interrupted")
    assert got.count("error: interrupted") == 1 and '{"event"' not in got
    assert len(hippo_cli.agy_excerpt(text, 40)) == 40


def test_the_judge_reads_the_extracted_report_and_no_json(tmp_project, agy, tmp_path):
    env, stub = agy
    capture = tmp_path / "sent.json"
    default = {"noul": 0.5, "choice": "none", "score": 1.0}
    proc = _dispatch(tmp_project, {**env, **_jev(_mock(tmp_path, {
        "answers": ACCEPT, "default": default}), capture)},
        "--model", "gemini-4-hydrogen", "--effort", "low", "-p", BRIEF)
    assert proc.returncode == 0, proc.stderr
    assert "dispatch: triage accept-candidate" in proc.stderr
    assert proc.stdout.endswith(RESPONSE), "the judge on leaves the report where it was"
    state = json.loads(capture.read_text(encoding="utf-8"))["state"]
    assert (state["report"], state["brief"]) == (RESPONSE, BRIEF)
    assert state["stderr_tail"].startswith("run_command: ls -la") and \
        '"event"' not in state["stderr_tail"]
    assert _ran(stub)[1][:4] == ["--model", "gemini-4-hydrogen", "--effort", "low"], \
        "nothing of codex's (--output-last-message) is added to agy's arguments"
    # The tier reading is about codex's ladder: an agy launch asks only for the triage.
    assert [e["name"] for e in _rows(tmp_project, "clerk")] == ["jev-harvest"]


def test_the_scribe_does_not_record_agy_launches():
    e = {"ev": "dispatch", "id": "d1", "kind": "impl", "exec": "agy/gemini-4-hydrogen/low",
         "scope": "s"}
    assert "does not record agy launches" in hippo_cli.validate_scribe_event(e)
    assert hippo_cli.validate_event(e) is None, "the wrapper's own row is valid"


BATCH = """\
defaults:
  kind: impl
  executor: agy
  model: gemini-4-hydrogen
  effort: low
  args: ["--dangerously-skip-permissions"]
entries:
  - id: one
    scope: an agy entry
    prompt: "--- a brief that opens like a flag"
"""


def test_a_batch_entry_runs_on_agy(tmp_project, agy, run_hippo):
    env, stub = agy
    manifest = _manifest(tmp_project, "wave.yaml", BATCH)
    proc = run_hippo(["dispatch", "--batch", str(manifest)], cwd=tmp_project, env=env, timeout=60)
    assert proc.returncode == 0, proc.stderr
    cwd, argv = _ran(stub)
    assert os.path.realpath(cwd) == os.path.realpath(tmp_project)
    assert argv == ["--model", "gemini-4-hydrogen", "--effort", "low",
                    "--dangerously-skip-permissions", "--output-format", "stream-json",
                    "--print=--- a brief that opens like a flag"]
    out = _outdir(manifest)
    assert (out / "one.out").read_text(encoding="utf-8") == RESPONSE
    assert (out / "one.err").read_text(encoding="utf-8") == _ndjson(STREAM)
    (d,) = _rows(tmp_project, "dispatch")
    (u,) = _rows(tmp_project, "usage")
    assert d["exec"] == "agy/gemini-4-hydrogen/low" and u["ref"] == d["id"]
    (exit_,) = [r for r in _journal(manifest) if r.get("event") == "exit"]
    assert (exit_["rc"], exit_["tokens"]) == (0, 20416)
    rec = _record(tmp_project, d["id"])
    assert rec["codex_session"] == CONV and rec["codex_args"][:2] == ["-C", str(tmp_project)]

    # The plan is codex's ladder: an agy entry gets no suggestion and breaks nothing.
    dry = run_hippo(["dispatch", "--batch", str(manifest), "--dry-run"], cwd=tmp_project,
                    env=env, timeout=60)
    assert dry.returncode == 0, dry.stderr
    (row,) = [ln.split() for ln in dry.stdout.splitlines() if ln.startswith("one ")]
    assert row[5:7] == ["agy/gemini-4-hydrogen/low", "-"]


def test_a_manifest_says_what_an_agy_entry_cannot_be(tmp_project, agy, run_hippo):
    env, stub = agy
    no_model = _manifest(tmp_project, "a.yaml", BATCH.replace("  model: gemini-4-hydrogen\n", ""))
    owned = _manifest(tmp_project, "b.yaml", BATCH.replace(
        '["--dangerously-skip-permissions"]', '["--output-format", "json"]'))
    for manifest, said in ((no_model, "model is required"),
                           (owned, "--output-format is not the caller's")):
        for flags in ((), ("--dry-run",)):
            proc = run_hippo(["dispatch", "--batch", str(manifest), *flags], cwd=tmp_project,
                             env=env, timeout=60)
            assert proc.returncode == 2 and said in proc.stderr, proc.stderr
    assert _ran(stub) is None
