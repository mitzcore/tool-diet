import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import tool_diet


class TestToolDiet(unittest.TestCase):
    def test_strip_ansi_and_cr(self):
        raw = "\x1b[32mDownloading\x1b[0m\r10%\r50%\r100% done\nnext line"
        self.assertEqual(tool_diet.strip_ansi_and_cr(raw), "100% done\nnext line")

    def test_classify_command(self):
        self.assertEqual(tool_diet.classify_command("pytest -v tests/"), "test")
        self.assertEqual(tool_diet.classify_command("cd app && cargo test"), "test")
        self.assertEqual(tool_diet.classify_command("git diff HEAD~1"), "git")
        self.assertEqual(tool_diet.classify_command("npx tsc --noEmit"), "build")
        self.assertEqual(tool_diet.classify_command("npm install"), "install")
        self.assertEqual(tool_diet.classify_command("rg TODO src/"), "search")
        self.assertEqual(tool_diet.classify_command("curl -s https://api.example.com"), "http_json")
        self.assertEqual(tool_diet.classify_command("cat README.md"), "generic")

    def test_filter_test_preserves_failure_and_drops_passes(self):
        lines = [f"PASSED tests/test_mod.py::test_case_{i}" for i in range(120)]
        lines += [
            "=== FAILURES ===",
            "FAILED tests/test_mod.py::test_broken",
            "AssertionError: expected 200 got 500",
            "=== 1 failed, 120 passed in 2.34s ===",
        ]
        raw = "\n".join(lines)
        res = tool_diet.filter_output(raw, cmd="pytest -v", max_chars=2400, max_lines=60)
        self.assertTrue(res.compressed)
        self.assertIn("collapsed 120 passing test lines", res.text)
        self.assertIn("AssertionError: expected 200 got 500", res.text)
        self.assertIn("1 failed, 120 passed", res.text)
        self.assertLess(res.filtered_chars, res.raw_chars)

    def test_filter_git_skips_lockfile(self):
        lines = [
            "diff --git a/package-lock.json b/package-lock.json",
            *[f'+  "pkg-{i}": "1.0.{i}",' for i in range(150)],
            "diff --git a/src/app.ts b/src/app.ts",
            "@@ -1,2 +1,2 @@",
            "-const x = 1;",
            "+const x = 2;",
        ]
        raw = "\n".join(lines)
        res = tool_diet.filter_output(raw, cmd="git diff", max_chars=2400, max_lines=60)
        self.assertTrue(res.compressed)
        self.assertIn("skipped 150 lines of lockfile/minified diff: package-lock.json", res.text)
        self.assertIn("+const x = 2;", res.text)

    def test_filter_build_dedupes_warnings_keeps_errors(self):
        lines = [f"src/file{i}.ts:{i}:5: warning: unused variable 'foo'" for i in range(90)]
        lines.append("src/core.ts:42:10: error TS2322: Type 'string' is not assignable to type 'number'")
        lines.append("Found 1 error.")
        raw = "\n".join(lines)
        res = tool_diet.filter_output(raw, cmd="tsc --noEmit", max_chars=2400, max_lines=60)
        self.assertTrue(res.compressed)
        self.assertIn("error TS2322", res.text)
        self.assertIn("(x90)", res.text)

    def test_raw_log_spillover_saved(self):
        raw = "\n".join(f"log line {i}: " + ("x" * 60) for i in range(100))
        with tempfile.TemporaryDirectory() as td:
            res = tool_diet.filter_output(raw, cmd="cat big.log", save_log=True, log_dir=Path(td))
            self.assertTrue(res.compressed)
            self.assertIsNotNone(res.log_path)
            saved = Path(res.log_path).read_text(encoding="utf-8")
            self.assertEqual(saved, raw)
            self.assertIn(res.log_path, res.text)

    def test_run_preserves_exit_code(self):
        script = Path(tool_diet.__file__).resolve()
        proc = subprocess.run(
            [sys.executable, str(script), "run", "--no-save", "--", sys.executable, "-c", "print('boom'); raise SystemExit(7)"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 7)
        self.assertIn("boom", proc.stdout)

    def test_should_wrap_command(self):
        self.assertTrue(tool_diet.should_wrap_command("pytest -v"))
        self.assertTrue(tool_diet.should_wrap_command("cd /tmp/repo && pytest -q"))
        self.assertTrue(tool_diet.should_wrap_command("python3 -m unittest"))
        self.assertFalse(tool_diet.should_wrap_command("python3"))
        self.assertFalse(tool_diet.should_wrap_command("cd /tmp/repo"))
        self.assertFalse(tool_diet.should_wrap_command("cat foo | grep bar"))
        self.assertFalse(tool_diet.should_wrap_command("echo hi > out.txt"))
        self.assertFalse(tool_diet.should_wrap_command("vim notes.md"))
        self.assertFalse(tool_diet.should_wrap_command("tool-diet run -- pytest"))

    def test_claude_hook_rewrites_bash(self):
        script = Path(tool_diet.__file__).resolve()
        payload = json.dumps({
            "tool_name": "Bash",
            "tool_input": {"command": "pytest -v tests/"},
        })
        proc = subprocess.run(
            [sys.executable, str(script), "claude-hook"],
            input=payload,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0)
        out = json.loads(proc.stdout)
        updated_cmd = out["hookSpecificOutput"]["updatedInput"]["command"]
        self.assertIn("tool_diet.py", updated_cmd)
        self.assertIn("pytest -v tests/", updated_cmd)

    def test_replay_jsonl(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "sess1.jsonl"
            big_out = "\n".join(f"PASSED tests/test_a.py::test_{i}" for i in range(150)) + "\n=== 150 passed ==="
            lines = [
                json.dumps({"message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest -v"}}]}}),
                json.dumps({"message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": big_out}]}}),
            ]
            p.write_text("\n".join(lines) + "\n", encoding="utf-8")
            script = Path(tool_diet.__file__).resolve()
            proc = subprocess.run(
                [sys.executable, str(script), "replay", td, "--json"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0)
            data = json.loads(proc.stdout)
            self.assertEqual(data["bash_calls"], 1)
            self.assertEqual(data["compressed_calls"], 1)
            self.assertGreater(data["saved_pct"], 80.0)


if __name__ == "__main__":
    unittest.main()
