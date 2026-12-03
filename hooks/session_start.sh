#!/usr/bin/env bash
# hippo SessionStart hook: the capsule (§6), at startup, resume, clear and after a compaction.
# With no .hippo/, only a lane with a hippo-assigned khala parent receives context.
# Antigravity's registration (the root hooks.json) passes `agy` as $1: the same rules and the
# same capsule, in that host's envelope (§3.8).
set -u
host="${1:-}"
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

cwd="$(json_get cwd)"
moment="$(json_get source)"
if ! project_root "$cwd" >/dev/null &&
  { [ -z "${HIPPO_DISPATCH:-}" ] || [ -z "${HIPPO_KHALA_PARENT:-}" ]; }; then
  # An isolation:"worktree" agent compacts in <project>/.claude/worktrees/agent-<id>, past the
  # .git file the walk stops at. For a compaction only, walk `through` it as SubagentStart does,
  # and the CLI prints that agent's slice or nothing: a main session run inside a worktree has
  # no capsule at startup, and gets none after its own compaction either.
  [ "$moment" = compact ] && project_root "$cwd" through >/dev/null || exit 0
  moment=worktree-compact
fi

# The source rides along (the transcript path too, lib.sh) so that after a compaction main's
# capsule can point at the summary's `## hippo deltas` section (PreCompact asked for it, §3.4),
# and an agent's own compaction, which fires this hook as main's, gets its SubagentStart slice.
capsule="$(inject "$moment" "$cwd")"
[ -n "$capsule" ] || exit 0
context_json SessionStart "$capsule" "$host"
