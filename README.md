# tool-diet

Zero-dependency deterministic tool-output compressor, Claude Code `PreToolUse` hook, and historical session replay auditor for coding agents.

Coding agents waste millions of input tokens reading verbose `Bash` output (passing test lines, lockfile diffs, repeated linter warnings, ANSI progress bars, and 30 KB command dumps) — which fills the context window early and forces lossy compaction.

`tool-diet` sits in front of noisy shell commands, applies fast category-aware deterministic filters (zero LLM calls), saves the untouched raw log to `~/.cache/tool-diet/logs/` whenever output is compressed, and prints a one-line pointer so the agent can still `grep` or read the full log if it ever needs more detail.

## Real-world replay result

Replaying 114 real local Claude Code sessions (`11,595` Bash calls) through `tool-diet replay ~/.claude/projects` in 6.0s:

```text
tool-diet replay (6.24s) — ~/.claude/projects
  Sessions with Bash : 114
  Bash tool calls    : 11,595 (4,132 compressed, 35.6%)
  Raw output         : 31.13 MB (~7,781,679 tokens)
  Filtered output    : 14.20 MB (~3,549,780 tokens)
  Saved              : 16.93 MB (~4,231,899 tokens, -54.4%)

By command category:
  CATEGORY       CALLS   COMP   RAW MB   OUT MB    SAVED
  generic        4,051  1,665    15.28     5.41    64.6%
  search         5,447  1,909    12.95     7.11    45.1%
  git              611    153     1.26     0.64    49.2%
  http_json        969    185     1.18     0.77    34.1%
  test             320    207     0.37     0.19    47.0%
  build            169     10     0.07     0.05    27.1%
  install           28      3     0.02     0.01    22.6%
```

## 30-second quickstart

Requires Python 3.9+ (stdlib only, zero third-party packages).

### 1. Measure how many tokens your own Claude Code logs burned

```bash
python3 tool_diet.py replay ~/.claude/projects
```

Add `--json` for machine-readable output or adjust thresholds with `--max-chars 2400 --max-lines 60`.

### 2. Run any command through `tool-diet`

```bash
python3 tool_diet.py run -- pytest -v
python3 tool_diet.py run -- git diff HEAD~1
```

Exit codes are preserved verbatim. If the output is under `--max-chars` and `--max-lines`, it passes through untouched (with ANSI codes cleaned). If compressed, the full raw output is written to `~/.cache/tool-diet/logs/<timestamp>-<hash>.log` and appended as a footer:

```text
[collapsed 120 passing test lines]
=== FAILURES ===
FAILED tests/test_mod.py::test_broken
AssertionError: expected 200 got 500
=== 1 failed, 120 passed in 2.34s ===
[tool-diet:test 124->5 lines | 4,612->183 chars (-96.0%) | raw: ~/.cache/tool-diet/logs/...]
```

### 3. Install as a Claude Code `PreToolUse` hook

Preview the exact hook JSON first:

```bash
python3 tool_diet.py install-claude-hook --dry-run
```

Install into `~/.claude/settings.json`:

```bash
python3 tool_diet.py install-claude-hook
```

The hook inspects `Bash` calls and safely wraps non-interactive commands (skipping pipes, redirects, heredocs, subshells, and interactive REPLs/editors).

## What each category filter keeps

| Category | Matched commands | Deterministic rule |
|---|---|---|
| `test` | `pytest`, `jest`, `vitest`, `cargo test`, `go test`, `unittest`, `mocha` | Collapses passing lines; preserves full failure tracebacks, assertions, and summary |
| `git` | `git diff`, `git log`, `git status`, `git show` | Skips lockfile and minified diffs (`package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, `Cargo.lock`, `*.min.js`); keeps code hunks |
| `build` | `tsc`, `mypy`, `ruff`, `eslint`, `cargo build/check/clippy`, `vite`, `webpack`, `make` | Keeps all error lines, deduplicates repeated warnings with `(xN)` counts, keeps final summary |
| `install` | `npm/pnpm/yarn/bun install`, `pip`, `uv`, `brew` | Strips download/progress bar chatter; keeps warnings, errors, and final result |
| `search` / `http_json` / `generic` | `rg`, `grep`, `find`, `curl`, `jq`, other shell commands | Collapses consecutive duplicate lines, keeps head + mid-stream error lines + tail, caps huge single lines |

## Tests

```bash
python3 -m unittest -v test_tool_diet.py
```

## License

MIT
