# hippo

Tests: `tests/run.sh` (wraps `uv run pytest`).

Before adding any runtime surface (hook, script, CLI subcommand), check the
NOT-list in `DESIGN.md` §4 — it names what was tried and removed, and why.

`hooks/hooks.json` never moves — codex keys hook trust by that path. A new hook
needs a measured reason in `DESIGN.md` §3.4 first; one that fires per tool call or
prompt also needs its cost on the calls it passes measured (§3.4, §4).

The root `hooks.json` is Antigravity's (`agy` reads plugin hooks from nowhere else, §3.8). Its
format is not the other hosts' — never merge it with `hooks/hooks.json` or move either.

Clerk output contract (strict JSON, validated like `hippo log`) is defined
in `clerks/turn-scribe.md` and `clerks/distiller.md`.

Jev (`clerks/jev/*.yaml`, `DESIGN.md` §3.9) is opt-in by `TYPESAFE_API_KEY` alone —
never add a config key, flag or prompt for it; without the key hippo behaves exactly as
before. Tests run with `HIPPO_JEV_BACKEND=off` by default (conftest) and must never
reach the network.

Full design, ledger schema, and rationale: `DESIGN.md`.
