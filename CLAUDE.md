# otaman-plugin — developer guide

Otaman's Claude Code plugin: slash commands, skills, agent definitions, hook
scripts, two stdio MCP servers (bus + estimation), and the multi-platform
launcher scripts. Part of the **[Otaman platform](https://github.com/inprimex/otaman-core)**
(core · cli · plugin · bridge · runner · adapters).

## Layout

| Path | Contents |
|---|---|
| `src/otaman_plugin/` | Python package — MCP servers (`servers/`), repo discovery, project scaffolding, doctor checks, the CLAUDE.md/marker generator |
| `scripts/` | Hook scripts (`*.sh`, `*.py`) + the multi-platform launchers (`launch-agents.sh`, `launch-agents.ps1`) |
| `servers/` | `run-server.sh` shim that resolves a Python interpreter and execs an MCP server |
| `commands/`, `skills/`, `agents/`, `hooks/` | Plugin assets loaded by Claude Code (slash commands, skills, agent personas, hook wiring) |
| `references/` | User-facing walkthroughs (source of truth for docs.otaman.ai) |
| `tests/` | pytest suite |

## Development

Requires Python 3.11+ and [`uv`](https://docs.astral.sh/uv/). The package
depends on `otaman-core` as a **sibling checkout** — `pyproject.toml` declares
no `[tool.uv.sources]` for it, so nothing resolves `otaman-core` from a registry.
There is deliberately **no workspace-root `pyproject.toml`**: CI generates an
ephemeral one (`.github/workflows/test.yml`, "Generate workspace pyproject"),
and the commands below wire the sibling up per-invocation instead. Do not
create one to make an older command work — it would become a second, unversioned
home for the member list.

```bash
# Run the test suite (wires the sibling path-dep for this invocation):
uv run --isolated --no-project \
  --with-editable ../otaman-core --with-editable '.[test]' \
  pytest tests/ -q

# Lint + format — ruff is the single linter/formatter, pinned ONCE in
# `[dependency-groups] dev` and derived from there by CI. Install that exact
# version rather than naming a number here, so this guide cannot drift from
# the pin the way the previous one did:
RUFF="$(grep -oE 'ruff==[0-9]+\.[0-9]+\.[0-9]+' pyproject.toml | head -1)"
uv tool install "$RUFF" && ruff check . && ruff format --check .
```

`pytest.ini_options.pythonpath` also puts `../otaman-cli/src` on the path (MCP
tools and their tests import `otaman_cli.*`), so that checkout must exist too —
it is not installed, only imported.

The lint baseline lives in `pyproject.toml` under `[tool.ruff]`. CI runs
`ruff check` + `ruff format --check` as required steps; keep both green.

## Changelog fragments

Every PR touching shipped code carries one `changelog.d/<pr>.<category>.md`
fragment; CI blocks the merge otherwise. Docs/CI/test-only PRs put
`changelog: exempt` in the PR body instead. After a release cut, the
`fragments-consumed` bus signal names the consumed files — clear them with
`otaman release clear-fragments <manifest>`, never by glob. See
`changelog.d/README.md`.

## Testing notes

- The suite must never touch a live bus. `tests/conftest.py` strips
  `OTAMAN_ROOT` / `MAESTRO_ROOT` / `OTAMAN_AGENT` for every test so
  bus-write code lands in a tmp sandbox, never a real workspace root.
- MCP tools are exposed via FastMCP; call the underlying function in tests
  with `tool.fn(...)`.
- Some launcher tests execute real PowerShell via `pwsh` and skip when it
  is not on `PATH`.

## Installing the plugin

Marketplace-installable, or from source into a Claude Code session:

```bash
claude mcp add otaman-plugin --transport stdio -- python -m otaman_plugin.servers.bus_server
```

Hooks are wired by adding the entries from `hooks/hooks.json` to your
project's `.claude/settings.json`, with `CLAUDE_PLUGIN_ROOT` pointing at
this checkout.

## Contributing

Contributions are accepted under the project's Contributor License
Agreement — see `CONTRIBUTING.md`. This repository is licensed
`AGPL-3.0-only`; see `LICENSE`.

---

> **Note for platform operators:** running `otaman init` writes the private
> orchestration rules (fleet layout, bus internals) to a **gitignored
> `CLAUDE.local.md`** in your working tree, which Claude Code auto-loads
> after this file. That file is never committed; this committed guide is
> the public-safe entry point. Re-run `otaman init` to refresh the local
> rules.
