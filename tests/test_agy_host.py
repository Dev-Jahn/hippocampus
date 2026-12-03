"""Antigravity (agy) host packaging (DESIGN §3.8).

Everything pinned here was measured on agy 1.5.22: the manifest is
`.antigravity-plugin/plugin.json`, the hooks file is the *root* `hooks.json` in agy's own
format, and SessionStart's stdout is `injectSteps`, where a systemMessage step is an object.
"""
import json
import os
import re
import subprocess

from conftest import REPO_ROOT

AGY_MANIFEST = REPO_ROOT / ".antigravity-plugin" / "plugin.json"
AGY_HOOKS = REPO_ROOT / "hooks.json"
SESSION_START = REPO_ROOT / "hooks" / "session_start.sh"
# agy's manifest schema is closed (`additionalProperties: false`): one unknown key fails it.
MANIFEST_KEYS = {
    "$schema", "name", "displayName", "description", "version", "logo", "author",
    "suggestedPrompts", "skills", "homepage", "repository", "license", "keywords", "disabled",
    "extensions",
}
EVENTS = {"SessionStart", "PreInvocation", "PostInvocation", "PreToolUse", "PostToolUse", "Stop"}


def _json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_the_three_manifests_agree_on_identity_and_version():
    """A drifted version is a release the user of one host never sees."""
    a = _json(AGY_MANIFEST)
    assert not set(a) - MANIFEST_KEYS
    assert a["name"] == "hippo" and re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", a["name"])
    for other in (".claude-plugin", ".codex-plugin"):
        o = _json(REPO_ROOT / other / "plugin.json")
        assert (a["name"], a["version"], a["description"]) == (
            o["name"], o["version"], o["description"]), other


def test_agy_s_hooks_file_registers_the_capsule_alone():
    """agy reads plugin hooks only from the root hooks.json — named groups of events, each a
    list of command handlers run from the plugin root. Stop is not there: no scribe reads an
    agy transcript (§5), and a lane wants none."""
    groups = _json(AGY_HOOKS)
    assert [set(g) for g in groups.values()] == [{"SessionStart"}]
    assert not {e for g in groups.values() for e in g} - EVENTS
    (handler,) = next(iter(groups.values()))["SessionStart"]
    assert handler["type"] == "command"
    interpreter, script, host = handler["command"].split()
    assert (interpreter, host) == ("bash", "agy")
    assert script.startswith("./") and (REPO_ROOT / script).samefile(SESSION_START)
    # The same event's registration for the other two hosts stays where codex trusts it.
    assert "hooks" in _json(REPO_ROOT / "hooks" / "hooks.json")


def _capsule(cwd, env=None):
    """What agy's SessionStart gets: the hook run as the root hooks.json runs it."""
    out = subprocess.run(
        ["bash", str(SESSION_START), "agy"],
        input=json.dumps({"cwd": str(cwd), "hookEventName": "SessionStart"}),
        cwd=str(REPO_ROOT), env={**os.environ, "HIPPO_JEV_BACKEND": "off", **(env or {})},
        capture_output=True, text=True, timeout=10)
    assert out.returncode == 0 and out.stderr == ""
    if not out.stdout:
        return None
    (step,) = json.loads(out.stdout)["injectSteps"]
    assert set(step) == {"systemMessage"} and set(step["systemMessage"]) == {"systemMessage"}
    return step["systemMessage"]["systemMessage"]


def test_agy_gets_the_same_capsule_in_its_own_envelope(tmp_project, uninitialized_dir,
                                                        run_hippo):
    """One code path, one content rule: main's capsule in a project, the lane's under the
    wrapper's variables wherever its cwd is, and nothing at all outside both. A systemMessage
    step given as a bare string fails agy's parse and the capsule is dropped (measured)."""
    for text, audience in (("main reads this", "main"), ("lanes read this", "executor")):
        assert run_hippo(["directive", "add", "--text", text, "--audience", audience],
                         cwd=tmp_project).returncode == 0
    main = _capsule(tmp_project)
    assert main.startswith("[hippo] tasks") and "main reads this" in main
    assert "lanes read this" not in main

    lane = _capsule(uninitialized_dir, {"HIPPO_DISPATCH": "d" + "0" * 32, "HIPPO_DEPTH": "0",
                                        "HIPPO_DIR": str(tmp_project / ".hippo")})
    assert "lanes read this" in lane and "main reads this" not in lane
    assert "· report: hippo log outcome" in lane and "· depth 0:" in lane

    assert _capsule(uninitialized_dir) is None


def test_the_lane_agent_stays_out_of_agy():
    """agents/lane.md is Claude Code's relay; agy would give it tool names it does not have.
    agy 1.5.22 skips it twice over: `tools` as a comma string does not parse as its list, and
    `haiku` is not one of its model tiers. Either edit alone would still keep it out; both
    together would make it an agy subagent."""
    front = (REPO_ROOT / "agents" / "lane.md").read_text(encoding="utf-8").split("---")[1]
    fields = dict(line.split(": ", 1) for line in front.strip().splitlines())
    assert "," in fields["tools"] or fields["model"] not in ("inherit", "flash", "pro")
