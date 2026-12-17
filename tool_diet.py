#!/usr/bin/env python3
"""
tool-diet: Zero-dependency deterministic tool-output compressor, Claude Code hook,
and historical session replay auditor for coding agents.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

__version__ = "0.1.0"

DEFAULT_MAX_CHARS = 2400
DEFAULT_MAX_LINES = 60
DEFAULT_HEAD_LINES = 25
DEFAULT_TAIL_LINES = 25
DEFAULT_LOG_DIR = Path.home() / ".cache" / "tool-diet" / "logs"

ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\x1b[@-Z\\-_]")
ERROR_LINE_RE = re.compile(
    r"(^|\b)(error|err!|failed|fail:|exception|traceback|assertionerror|panic:|fatal:|syntaxerror|typeerror|referenceerror|moduleNotFoundError|cannot find|exit code [1-9]|errno)\b",
    re.I,
)
WARN_LINE_RE = re.compile(r"(^|\b)(warn|warning|deprecated)\b", re.I)
LOCKFILE_DIFF_RE = re.compile(
    r"^diff --git a/(.*?(?:package-lock\.json|pnpm-lock\.yaml|yarn\.lock|Cargo\.lock|poetry\.lock|uv\.lock|\.min\.(?:js|css))) b/",
    re.I,
)
SKIP_WRAP_TOKENS = ("<<", "||", ";", "|", ">", "<", "$(", "`", "\n")
INTERACTIVE_PREFIXES = (
    "vim", "vi", "nano", "less", "more", "man", "top", "htop", "ssh", "tmux",
    "screen", "python", "python3", "node", "irb", "psql", "sqlite3",
    "export ", "alias ", "source ", "tool-diet",
)


@dataclass
class FilterResult:
    category: str
    raw_chars: int
    filtered_chars: int
    raw_lines: int
    filtered_lines: int
    compressed: bool
    text: str
    log_path: Optional[str] = None

    @property
    def saved_chars(self) -> int:
        return max(0, self.raw_chars - self.filtered_chars)

    @property
    def saved_pct(self) -> float:
        if self.raw_chars <= 0:
            return 0.0
        return 100.0 * self.saved_chars / self.raw_chars


def strip_ansi_and_cr(text: str) -> str:
    """Remove ANSI escape codes and collapse carriage-return spinner updates."""
    text = ANSI_RE.sub("", text)
    text = text.replace("\r\n", "\n")
    cleaned_lines: List[str] = []
    for raw_line in text.split("\n"):
        if "\r" in raw_line:
            parts = [p for p in raw_line.split("\r") if p]
            cleaned_lines.append(parts[-1] if parts else "")
        else:
            cleaned_lines.append(raw_line)
    return "\n".join(cleaned_lines)


def classify_command(cmd: str) -> str:
    c = (cmd or "").strip().lower()
    if re.search(r"\b(pytest|py\.test|unittest|jest|vitest|mocha|cargo\s+test|go\s+test|rspec|phpunit|dotnet\s+test|npm\s+test|pnpm\s+test|bun\s+test)\b", c):
        return "test"
    if re.search(r"\b(git\s+(diff|log|status|show|blame))\b", c):
        return "git"
    if re.search(r"\b(tsc|mypy|pyright|ruff|eslint|flake8|pylint|cargo\s+(build|check|clippy)|next\s+build|vite\s+build|webpack|make|cmake|gradle|mvn)\b", c):
        return "build"
    if re.search(r"\b((npm|pnpm|yarn|bun)\s+(i|install|add|ci)|pip3?\s+install|uv\s+(pip|sync|add)|brew\s+(install|upgrade)|cargo\s+install|apt-get\s+install)\b", c):
        return "install"
    if re.search(r"\b(curl|wget|http|gh\s+api|jq)\b", c):
        return "http_json"
    if re.search(r"\b(rg|ripgrep|grep|ag|find|fd|ls|tree|du)\b", c):
        return "search"
    return "generic"


def collapse_repeated_lines(lines: List[str]) -> List[str]:
    """Collapse consecutive duplicate lines and noisy blank runs."""
    out: List[str] = []
    prev: Optional[str] = None
    repeat_count = 0
    blank_run = 0

    def flush_repeat() -> None:
        nonlocal repeat_count
        if repeat_count > 1:
            out.append(f"... [repeated {repeat_count} more times]")
        elif repeat_count == 1 and prev is not None:
            out.append(prev)
        repeat_count = 0

    for line in lines:
        s = line.rstrip()
        if not s:
            flush_repeat()
            prev = None
            blank_run += 1
            if blank_run <= 1:
                out.append("")
            continue
        blank_run = 0
        if s == prev:
            repeat_count += 1
        else:
            flush_repeat()
            out.append(s)
            prev = s
    flush_repeat()
    return out


def _filter_test(lines: List[str], max_lines: int) -> List[str]:
    """Keep failures, tracebacks, assertion lines, and summary; drop passing noise."""
    pass_re = re.compile(
        r"^\s*(PASSED|✓|✔|PASS\b|ok\s+\S+|test\s+\S+\s+\.\.\.\s+ok|--- PASS:|\.\s*$)",
        re.I,
    )
    summary_re = re.compile(
        r"(===+.*(passed|failed|error|skipped|warnings).*===+|Test Suites:|Tests:|test result:|Ran \d+ tests|^FAIL\b|^OK\b|Summary:)",
        re.I,
    )
    kept: List[str] = []
    dropped_pass = 0
    in_failure = False

    for line in lines:
        if summary_re.search(line):
            in_failure = False
            kept.append(line)
            continue
        if re.search(r"(^=+ FAILURES =+|^=+ ERRORS =+|FAIL\s+\S+|FAILED\s+\S+|Traceback \(most recent|AssertionError|--- FAIL:|panicked at)", line):
            in_failure = True
            kept.append(line)
            continue
        if in_failure:
            kept.append(line)
            continue
        if pass_re.search(line) and not ERROR_LINE_RE.search(line):
            dropped_pass += 1
            continue
        if ERROR_LINE_RE.search(line) or WARN_LINE_RE.search(line):
            kept.append(line)

    if dropped_pass > 0:
        kept.insert(0, f"[collapsed {dropped_pass} passing test lines]")
    if not kept:
        return _head_tail(lines, max_lines)
    if len(kept) > max_lines:
        return _head_tail(kept, max_lines)
    return kept


def _filter_git(lines: List[str], max_lines: int) -> List[str]:
    """Skip lockfile / minified diffs while preserving code hunks and stats."""
    out: List[str] = []
    skipping_file: Optional[str] = None
    skipped_lines = 0

    for line in lines:
        if line.startswith("diff --git "):
            if skipping_file is not None:
                out.append(f"[skipped {skipped_lines} lines of lockfile/minified diff: {skipping_file}]")
                skipping_file = None
                skipped_lines = 0
            m = LOCKFILE_DIFF_RE.match(line)
            if m:
                skipping_file = m.group(1)
                continue
        if skipping_file is not None:
            skipped_lines += 1
            continue
        out.append(line)

    if skipping_file is not None:
        out.append(f"[skipped {skipped_lines} lines of lockfile/minified diff: {skipping_file}]")

    if len(out) > max_lines:
        return _head_tail(out, max_lines)
    return out


def _filter_build(lines: List[str], max_lines: int) -> List[str]:
    """Keep all errors, deduplicate repeated warnings, preserve final summary lines."""
    errors: List[str] = []
    warn_counts: Counter[str] = Counter()
    warn_order: List[str] = []

    for line in lines:
        if ERROR_LINE_RE.search(line):
            errors.append(line)
        elif WARN_LINE_RE.search(line):
            norm = re.sub(r"^\S+:\d+(?::\d+)?:", "FILE:L:C:", line.strip())
            norm = re.sub(r":\d+(?::\d+)?", ":L:C", norm)
            if warn_counts[norm] == 0:
                warn_order.append((norm, line))
            warn_counts[norm] += 1

    out: List[str] = []
    if errors:
        out.extend(errors[: max_lines - 15])
        if len(errors) > max_lines - 15:
            out.append(f"... [{len(errors) - (max_lines - 15)} more error lines in raw log]")
    for norm, sample in warn_order[:8]:
        cnt = warn_counts[norm]
        suffix = f" (x{cnt})" if cnt > 1 else ""
        out.append(f"{sample}{suffix}")
    if len(warn_order) > 8:
        out.append(f"... [{len(warn_order) - 8} more warning groups omitted]")

    tail = lines[-8:]
    for t in tail:
        if t and t not in out[-8:]:
            out.append(t)

    if not out:
        return _head_tail(lines, max_lines)
    if len(out) > max_lines:
        return _head_tail(out, max_lines)
    return out


def _filter_install(lines: List[str], max_lines: int) -> List[str]:
    """Strip progress bars and download chatter; keep warnings, errors, and tail."""
    noise_re = re.compile(
        r"^\s*(Downloading|Fetching|Using cached|Collecting|Requirement already satisfied|Preparing metadata|Building wheel|added \d+ packages|http fetch|\s*[━─█▓▒░⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]+|\s*\d+%\|)",
        re.I,
    )
    kept: List[str] = []
    dropped = 0
    for line in lines:
        if ERROR_LINE_RE.search(line) or WARN_LINE_RE.search(line):
            kept.append(line)
        elif noise_re.search(line):
            dropped += 1
        elif len(line.strip()) > 0:
            kept.append(line)
    if dropped > 0:
        kept.insert(0, f"[stripped {dropped} download/progress lines]")
    if len(kept) > max_lines:
        return _head_tail(kept, max_lines)
    return kept


def _head_tail(
    lines: List[str],
    max_lines: int,
    head_lines: int = DEFAULT_HEAD_LINES,
    tail_lines: int = DEFAULT_TAIL_LINES,
) -> List[str]:
    if len(lines) <= max_lines:
        return lines
    h = min(head_lines, max(5, max_lines // 2 - 2))
    t = min(tail_lines, max(5, max_lines - h - 5))
    mid = lines[h : len(lines) - t]
    mid_errors = [ln for ln in mid if ERROR_LINE_RE.search(ln)][:6]
    omitted = len(mid) - len(mid_errors)
    out = list(lines[:h])
    if mid_errors:
        out.append(f"... [{omitted} middle lines omitted; {len(mid_errors)} error lines preserved] ...")
        out.extend(mid_errors)
    else:
        out.append(f"... [{omitted} lines omitted] ...")
    out.extend(lines[-t:])
    return out


def _cap_chars(lines: List[str], max_chars: int) -> str:
    joined = "\n".join(lines)
    if len(joined) <= max_chars:
        return joined
    # Cap individual huge lines (e.g. minified JSON/HTML single lines) first
    capped_lines = [
        (ln[:240] + f" ... [+{len(ln) - 240} chars]") if len(ln) > 260 else ln
        for ln in lines
    ]
    joined = "\n".join(capped_lines)
    if len(joined) <= max_chars:
        return joined
    half = max(200, (max_chars - 80) // 2)
    omitted = len(joined) - (half * 2)
    return joined[:half] + f"\n... [{omitted:,} chars omitted] ...\n" + joined[-half:]


def filter_output(
    raw_text: str,
    cmd: str = "",
    max_chars: int = DEFAULT_MAX_CHARS,
    max_lines: int = DEFAULT_MAX_LINES,
    save_log: bool = False,
    log_dir: Path = DEFAULT_LOG_DIR,
) -> FilterResult:
    raw_chars = len(raw_text)
    raw_lines = raw_text.count("\n") + (1 if raw_text else 0)
    category = classify_command(cmd)

    cleaned = strip_ansi_and_cr(raw_text)
    lines = collapse_repeated_lines(cleaned.splitlines())

    if len(cleaned) <= max_chars and len(lines) <= max_lines:
        return FilterResult(
            category=category,
            raw_chars=raw_chars,
            filtered_chars=len(cleaned),
            raw_lines=raw_lines,
            filtered_lines=len(lines),
            compressed=(len(cleaned) < raw_chars),
            text=cleaned,
            log_path=None,
        )

    if category == "test":
        filtered_lines = _filter_test(lines, max_lines)
    elif category == "git":
        filtered_lines = _filter_git(lines, max_lines)
    elif category == "build":
        filtered_lines = _filter_build(lines, max_lines)
    elif category == "install":
        filtered_lines = _filter_install(lines, max_lines)
    else:
        filtered_lines = _head_tail(lines, max_lines)

    body = _cap_chars(filtered_lines, max_chars)

    log_path_str: Optional[str] = None
    if save_log:
        log_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha1((cmd + raw_text[:256]).encode("utf-8", errors="ignore")).hexdigest()[:10]
        ts = time.strftime("%Y%m%d-%H%M%S")
        lp = log_dir / f"{ts}-{digest}.log"
        lp.write_text(raw_text, encoding="utf-8", errors="replace")
        log_path_str = str(lp)

    f_lines = body.count("\n") + (1 if body else 0)
    saved_pct = 100.0 * max(0, raw_chars - len(body)) / raw_chars if raw_chars else 0.0
    footer = f"\n[tool-diet:{category} {raw_lines}->{f_lines} lines | {raw_chars:,}->{len(body):,} chars (-{saved_pct:.1f}%)"
    if log_path_str:
        footer += f" | raw: {log_path_str}"
    footer += "]"
    final_text = body + footer

    # Never make output larger than raw
    if len(final_text) >= raw_chars:
        return FilterResult(
            category=category,
            raw_chars=raw_chars,
            filtered_chars=len(cleaned),
            raw_lines=raw_lines,
            filtered_lines=len(lines),
            compressed=(len(cleaned) < raw_chars),
            text=cleaned,
            log_path=log_path_str,
        )

    return FilterResult(
        category=category,
        raw_chars=raw_chars,
        filtered_chars=len(final_text),
        raw_lines=raw_lines,
        filtered_lines=final_text.count("\n") + 1,
        compressed=True,
        text=final_text,
        log_path=log_path_str,
    )


def should_wrap_command(cmd: str) -> bool:
    """Conservatively decide whether a Bash command is safe to wrap via Claude hook."""
    s = (cmd or "").strip()
    if not s or len(s) > 4000:
        return False
    for tok in SKIP_WRAP_TOKENS:
        if tok in s:
            return False
    parts = [p.strip() for p in s.split("&&")]
    if all(p.lower().startswith("cd ") or p.lower() == "cd" for p in parts):
        return False
    for part in parts:
        low = part.lower()
        if low.startswith("cd ") or low == "cd":
            continue
        # Allow python/node when running a script/module (-m, .py, -c), block bare REPLs
        if low in ("python", "python3", "node", "irb", "psql", "sqlite3"):
            return False
        for pref in INTERACTIVE_PREFIXES:
            if pref in ("python", "python3", "node", "irb", "psql", "sqlite3"):
                continue
            if low == pref.strip() or low.startswith(pref):
                return False
    return True


def cmd_run(args: argparse.Namespace) -> int:
    command = args.command
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        print("tool-diet: missing command after --", file=sys.stderr)
        return 2

    if len(command) == 1 and args.shell:
        cmd_str = command[0]
        proc = subprocess.run(cmd_str, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    else:
        cmd_str = " ".join(shlex.quote(c) for c in command)
        proc = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")

    res = filter_output(
        proc.stdout or "",
        cmd=cmd_str,
        max_chars=args.max_chars,
        max_lines=args.max_lines,
        save_log=not args.no_save,
        log_dir=Path(args.log_dir),
    )
    if res.text:
        sys.stdout.write(res.text)
        if not res.text.endswith("\n"):
            sys.stdout.write("\n")
    return proc.returncode


def cmd_filter(args: argparse.Namespace) -> int:
    raw = sys.stdin.read()
    res = filter_output(
        raw,
        cmd=args.cmd or "",
        max_chars=args.max_chars,
        max_lines=args.max_lines,
        save_log=not args.no_save,
        log_dir=Path(args.log_dir),
    )
    sys.stdout.write(res.text)
    if res.text and not res.text.endswith("\n"):
        sys.stdout.write("\n")
    return 0


def cmd_claude_hook(args: argparse.Namespace) -> int:
    """Claude Code PreToolUse hook for Bash that transparently wraps noisy commands."""
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except Exception:
        return 0
    if payload.get("tool_name") != "Bash":
        return 0
    tool_input = payload.get("tool_input") or {}
    orig_cmd = tool_input.get("command", "")
    if not should_wrap_command(orig_cmd):
        return 0

    script_path = str(Path(__file__).resolve())
    wrapped = f"{shlex.quote(sys.executable)} {shlex.quote(script_path)} run --shell -- {shlex.quote(orig_cmd)}"
    new_input = dict(tool_input)
    new_input["command"] = wrapped
    response = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "updatedInput": new_input,
        }
    }
    sys.stdout.write(json.dumps(response))
    return 0


def iter_claude_bash_results(root: Path) -> Iterable[Tuple[str, str, str]]:
    """Yield (session_file, command, tool_result_text) from Claude Code JSONL logs."""
    for path in sorted(root.rglob("*.jsonl")):
        tool_uses: Dict[str, Tuple[str, str]] = {}
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if '"tool_use"' not in line and '"tool_result"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    msg = obj.get("message")
                    if not isinstance(msg, dict):
                        continue
                    content = msg.get("content")
                    if not isinstance(content, list):
                        continue
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        btype = block.get("type")
                        if btype == "tool_use":
                            name = block.get("name", "")
                            inp = block.get("input") or {}
                            cmd = inp.get("command", "") if isinstance(inp, dict) else ""
                            tool_uses[str(block.get("id", ""))] = (name, str(cmd))
                        elif btype == "tool_result":
                            tid = str(block.get("tool_use_id", ""))
                            name, cmd = tool_uses.get(tid, ("", ""))
                            if name != "Bash":
                                continue
                            c = block.get("content", "")
                            if isinstance(c, list):
                                txt = "\n".join(x.get("text", "") for x in c if isinstance(x, dict))
                            else:
                                txt = str(c)
                            yield (str(path), cmd, txt)
        except OSError:
            continue


def cmd_replay(args: argparse.Namespace) -> int:
    root = Path(args.path).expanduser()
    if not root.exists():
        print(f"tool-diet: path not found: {root}", file=sys.stderr)
        return 1

    sessions = set()
    total_calls = 0
    over_thresh_calls = 0
    total_raw_chars = 0
    total_filtered_chars = 0
    by_cat: Dict[str, Dict[str, int]] = defaultdict(lambda: {"calls": 0, "compressed": 0, "raw": 0, "filtered": 0})
    biggest: List[Tuple[int, int, str, str]] = []

    t0 = time.perf_counter()
    for sess, cmd, txt in iter_claude_bash_results(root):
        sessions.add(sess)
        total_calls += 1
        res = filter_output(
            txt,
            cmd=cmd,
            max_chars=args.max_chars,
            max_lines=args.max_lines,
            save_log=False,
        )
        total_raw_chars += res.raw_chars
        total_filtered_chars += res.filtered_chars
        cat = by_cat[res.category]
        cat["calls"] += 1
        cat["raw"] += res.raw_chars
        cat["filtered"] += res.filtered_chars
        if res.compressed and res.saved_chars > 0:
            over_thresh_calls += 1
            cat["compressed"] += 1
            biggest.append((res.saved_chars, res.raw_chars, res.category, cmd.strip().replace("\n", " ")[:72]))

    elapsed = time.perf_counter() - t0
    saved_chars = max(0, total_raw_chars - total_filtered_chars)
    saved_pct = (100.0 * saved_chars / total_raw_chars) if total_raw_chars else 0.0
    est_raw_tok = total_raw_chars // 4
    est_filt_tok = total_filtered_chars // 4
    est_saved_tok = saved_chars // 4

    biggest.sort(reverse=True)
    summary = {
        "root": str(root),
        "sessions_with_bash": len(sessions),
        "bash_calls": total_calls,
        "compressed_calls": over_thresh_calls,
        "compressed_call_pct": round(100.0 * over_thresh_calls / total_calls, 2) if total_calls else 0.0,
        "raw_chars": total_raw_chars,
        "filtered_chars": total_filtered_chars,
        "saved_chars": saved_chars,
        "saved_pct": round(saved_pct, 2),
        "est_raw_tokens": est_raw_tok,
        "est_filtered_tokens": est_filt_tok,
        "est_saved_tokens": est_saved_tok,
        "elapsed_sec": round(elapsed, 3),
        "categories": {
            k: {
                **v,
                "saved_chars": max(0, v["raw"] - v["filtered"]),
                "saved_pct": round(100.0 * max(0, v["raw"] - v["filtered"]) / v["raw"], 2) if v["raw"] else 0.0,
            }
            for k, v in sorted(by_cat.items(), key=lambda kv: kv[1]["raw"], reverse=True)
        },
        "top_saved_calls": [
            {"saved_chars": s, "raw_chars": r, "category": c, "cmd": cm}
            for s, r, c, cm in biggest[:10]
        ],
    }

    if args.json:
        print(json.dumps(summary, indent=2))
        return 0

    print(f"tool-diet replay ({elapsed:.2f}s) — {root}")
    print(f"  Sessions with Bash : {len(sessions):,}")
    print(f"  Bash tool calls    : {total_calls:,} ({over_thresh_calls:,} compressed, {summary['compressed_call_pct']:.1f}%)")
    print(f"  Raw output         : {total_raw_chars / 1_000_000:.2f} MB (~{est_raw_tok:,} tokens)")
    print(f"  Filtered output    : {total_filtered_chars / 1_000_000:.2f} MB (~{est_filt_tok:,} tokens)")
    print(f"  Saved              : {saved_chars / 1_000_000:.2f} MB (~{est_saved_tok:,} tokens, -{saved_pct:.1f}%)")
    print("\nBy command category:")
    print(f"  {'CATEGORY':<12} {'CALLS':>7} {'COMP':>6} {'RAW MB':>8} {'OUT MB':>8} {'SAVED':>8}")
    for cat_name, d in summary["categories"].items():
        print(
            f"  {cat_name:<12} {d['calls']:>7,} {d['compressed']:>6,} "
            f"{d['raw']/1_000_000:>8.2f} {d['filtered']/1_000_000:>8.2f} {d['saved_pct']:>7.1f}%"
        )
    if biggest:
        print("\nTop 5 single-call token spills prevented:")
        for s, r, c, cm in biggest[:5]:
            print(f"  -{s//4:>6,} tok ({r:>7,} -> {r-s:>5,} chars) [{c}] {cm}")
    return 0


def cmd_install_hook(args: argparse.Namespace) -> int:
    settings_path = Path(args.settings).expanduser()
    script_path = str(Path(__file__).resolve())
    hook_cmd = f"{sys.executable} {script_path} claude-hook"
    hook_entry = {
        "matcher": "Bash",
        "hooks": [{"type": "command", "command": hook_cmd}],
    }
    if args.dry_run:
        print(json.dumps({"hooks": {"PreToolUse": [hook_entry]}}, indent=2))
        return 0

    data: dict = {}
    if settings_path.exists():
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    hooks = data.setdefault("hooks", {})
    pre = hooks.setdefault("PreToolUse", [])
    if not any("tool_diet.py claude-hook" in json.dumps(h) for h in pre):
        pre.append(hook_entry)
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print(f"Installed tool-diet PreToolUse hook into {settings_path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="tool-diet",
        description="Zero-dependency deterministic tool-output compressor & Claude Code session replay auditor.",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="subcmd", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS)
    common.add_argument("--max-lines", type=int, default=DEFAULT_MAX_LINES)
    common.add_argument("--log-dir", default=str(DEFAULT_LOG_DIR))
    common.add_argument("--no-save", action="store_true", help="Do not save raw spillover logs to disk")

    pr = sub.add_parser("run", parents=[common], help="Run a command and compress noisy output")
    pr.add_argument("--shell", action="store_true", help="Execute command through shell")
    pr.add_argument("command", nargs=argparse.REMAINDER)
    pr.set_defaults(func=cmd_run)

    pf = sub.add_parser("filter", parents=[common], help="Filter stdin deterministically")
    pf.add_argument("--cmd", default="", help="Optional command string for category detection")
    pf.set_defaults(func=cmd_filter)

    ph = sub.add_parser("claude-hook", help="Claude Code PreToolUse Bash hook handler")
    ph.set_defaults(func=cmd_claude_hook)

    prep = sub.add_parser("replay", help="Replay local Claude Code JSONL logs to measure real token savings")
    prep.add_argument("path", nargs="?", default="~/.claude/projects")
    prep.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS)
    prep.add_argument("--max-lines", type=int, default=DEFAULT_MAX_LINES)
    prep.add_argument("--json", action="store_true")
    prep.set_defaults(func=cmd_replay)

    pi = sub.add_parser("install-claude-hook", help="Install PreToolUse Bash hook into ~/.claude/settings.json")
    pi.add_argument("--settings", default="~/.claude/settings.json")
    pi.add_argument("--dry-run", action="store_true")
    pi.set_defaults(func=cmd_install_hook)

    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
