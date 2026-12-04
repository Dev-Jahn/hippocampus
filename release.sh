#!/usr/bin/env bash
# hippo release: projects only the ship allowlist of the current HEAD (dev branch) onto main.
# Pushing main triggers .github/workflows/sync-marketplace.yml, which refreshes the marketplace
# pin (sha, version, description). main is effectively a dist branch — never commit to it directly.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

[ -z "$(git status --porcelain)" ] || { echo "working tree dirty — commit before releasing" >&2; exit 1; }
src=$(git rev-parse HEAD)
ver=$(jq -r .version .claude-plugin/plugin.json)
# One number for the three hosts: each reads its own manifest, so a manifest left behind is a
# host whose users never see this release.
for m in .codex-plugin .antigravity-plugin; do
  [ "$(jq -r .version "$m/plugin.json")" = "$ver" ] ||
    { echo "version drift: $m/plugin.json is not $ver" >&2; exit 1; }
done

echo "== gate: tests =="
tests/run.sh

# Not a gate (record, never enforce): the price sheet is refreshed by hand each release,
# and the one moment to notice it went stale is right here.
echo "== prices.yaml: $(grep '^as_of:' prices.yaml) — refresh from the vendor pages if stale =="

# Only what an installed plugin needs (dev-only excluded: tests/ DESIGN.md CLAUDE.md .claude/ ci.yml).
# The README logos live in .github/assets/ — absent here, so they never reach the distribution.
SHIP=(
  .antigravity-plugin
  .claude-plugin
  .codex-plugin
  .github/workflows/sync-marketplace.yml
  .github/workflows/sync-codex-marketplace.yml
  .gitignore
  LICENSE
  README.md
  agents
  bin
  cli
  clerks
  hooks
  hooks.json
  prices.yaml
  scripts
  skills
  types
)

idx=$(mktemp -u)
export GIT_INDEX_FILE="$idx"
git read-tree --empty
git add -- "${SHIP[@]}"
tree=$(git write-tree)
unset GIT_INDEX_FILE
rm -f "$idx"

parent=$(git rev-parse -q --verify origin/main || git rev-parse -q --verify main || true)
msg="release v${ver} (from ${src:0:9})"
if [ -n "$parent" ]; then
  commit=$(git commit-tree "$tree" -p "$parent" -m "$msg")
else
  commit=$(git commit-tree "$tree" -m "$msg")
fi

git push origin "${commit}:refs/heads/main"
git tag -f "v${ver}" "$commit"
git push -f origin "v${ver}"
# The local main follows what was just pushed; git refuses if main is checked out somewhere.
git branch -f main "$commit"
echo "released v${ver}: main=${commit:0:9} (src ${src:0:9}) — CI refreshes the marketplace pin"
