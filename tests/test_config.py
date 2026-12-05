"""Home resolution, config merging, cross-OS paths and the state-key migration."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import rblib  # noqa: E402


class Home(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.code = Path(self._tmp.name) / "code"
        self.data = Path(self._tmp.name) / "data"
        self.code.mkdir()
        self.data.mkdir()

    def write(self, d: Path, cfg: dict) -> None:
        (d / "config.json").write_text(json.dumps(cfg), encoding="utf-8")

    def test_env_wins_then_config_then_code_dir(self):
        self.assertEqual(rblib.home(self.code, environ={}), self.code)
        self.write(self.code, {"home": str(self.data)})
        self.assertEqual(rblib.home(self.code, environ={}), self.data)
        other = Path(self._tmp.name) / "env"
        self.assertEqual(rblib.home(self.code, environ={"RUNBOOK_HOME": str(other)}), other)

    def test_blank_or_bad_config_falls_back_to_the_code_dir(self):
        self.write(self.code, {"home": "  "})
        self.assertEqual(rblib.home(self.code, environ={}), self.code)
        (self.code / "config.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(rblib.home(self.code, environ={}), self.code)

    def test_home_config_overrides_code_config(self):
        self.write(self.code, {"home": str(self.data), "model": "a", "owner": "Code"})
        self.write(self.data, {"model": "b"})
        cfg = rblib.config(self.data, root=self.code)
        self.assertEqual((cfg["model"], cfg["owner"]), ("b", "Code"))

    def test_code_roots_and_owner(self):
        self.assertEqual(rblib.code_roots({}), [])
        self.assertEqual(rblib.code_roots({"code_roots": "~/x"}), [Path("~/x").expanduser()])
        self.assertEqual(rblib.code_roots({"code_roots": ["", 3, "/a"]}), [Path("/a")])
        self.assertEqual(rblib.owner({}), "the owner")
        self.assertEqual(rblib.owner({"owner": " Sam "}), "Sam")


class NativePath(unittest.TestCase):
    def test_windows_path_maps_to_mnt_off_windows(self):
        self.assertEqual(rblib.wsl_path("D:/Code/x"), "/mnt/d/Code/x")
        self.assertEqual(rblib.wsl_path("C:\\Users\\a b"), "/mnt/c/Users/a b")
        self.assertIsNone(rblib.wsl_path("/home/a"))
        with mock.patch.object(rblib, "_WINDOWS", False):
            self.assertEqual(rblib.native_path("D:/Code/x").as_posix(), "/mnt/d/Code/x")
        with mock.patch.object(rblib, "_WINDOWS", True):
            self.assertEqual(rblib.native_path("D:/Code/x"), Path("D:/Code/x"))

    @unittest.skipUnless(os.name == "nt", "Windows keeps drive paths")
    def test_windows_keeps_drive_paths(self):
        self.assertEqual(rblib.native_path("D:/Code"), Path("D:/Code"))


class ReviewFixes(unittest.TestCase):
    """Council review of the open-source PR (2026-12-05)."""

    def test_tool_rules_must_be_strings_and_never_any_command(self):
        import process
        base = {"model": "m", "effort": "e"}
        for bad in ("Bash(gh:*)", ["Read", 3], {"x": 1}):
            with self.assertRaises(ValueError):
                process.build_command({**base, "allowed_tools": bad})
        for wide in ("Bash(*)", "Bash(:*)", "Bash( * :*)", "Bash(*rm:*)"):
            with self.assertRaises(ValueError, msg=wide):
                process.build_command({**base, "extra_allowed_tools": [wide]})
        process.build_command({**base, "extra_allowed_tools": None})  # null means none

    def test_a_checkout_that_ignores_the_state_is_never_committed_or_pushed(self):
        import subprocess
        import process
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            git = lambda *a: subprocess.run(["git", "-C", str(d), *a], capture_output=True, text=True)
            git("init", "-q")
            (d / ".gitignore").write_text("/runbook.json\n", encoding="utf-8")
            (d / "runbook.json").write_text("{}", encoding="utf-8")
            self.assertFalse(process._tracks_state(d, "runbook.json"))
            git("add", "-f", "runbook.json")
            self.assertTrue(process._tracks_state(d, "runbook.json"))

    def test_prune_accepts_naive_and_unreadable_times(self):
        from datetime import datetime, timedelta, timezone
        now = datetime(2026, 12, 5, tzinfo=timezone.utc)
        s = rblib.empty_state()
        s["done_log"] = [{"id": "rb-0001", "removed_at": "2026-10-01T00:00:00"},
                         {"id": "rb-0002", "removed_at": "2026-12-04T00:00:00"},
                         {"id": "rb-0003", "removed_at": "yesterday"}]
        rblib.prune_done_log(s, now)
        self.assertEqual([e["id"] for e in s["done_log"]], ["rb-0002", "rb-0003"])


class AdversarialFixes(unittest.TestCase):
    """Adversarial council pass on the open-source PR (2026-12-05)."""

    def test_default_tools_cannot_edit_or_reach_a_shell(self):
        import process
        tools = process.default_tools()
        for t in ("Edit", "Write", "Bash(git -C:*)", "Bash(gh:*)"):
            self.assertNotIn(t, tools)
        self.assertIn(f"Bash({process.runbook_command()}:*)", tools)

    def test_edit_tools_are_refused_unless_granted(self):
        # Astra: acceptEdits approves edits by itself, so it must not be the mode.
        import process
        cmd = process.build_command({"model": "m", "effort": "e"})
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "default")
        denied = cmd[cmd.index("--disallowedTools") + 1:cmd.index("--output-format")]
        self.assertTrue({"Edit", "Write"} <= set(denied))
        granted = process.build_command({"model": "m", "effort": "e", "extra_allowed_tools": ["Edit"]})
        i = granted.index("--disallowedTools")
        self.assertNotIn("Edit", granted[i + 1:granted.index("--output-format")])

    def test_a_secret_in_the_step_shell_is_refused(self):
        import io
        import runbook
        with tempfile.TemporaryDirectory() as d:
            state = Path(d) / "runbook.json"
            shell = "bash-remote:" + "pass" + "word=" + "x7Hq2mPz9w"
            with mock.patch("sys.stderr", io.StringIO()):
                code = runbook.main(["add", "--repo", "r", "--title", "t", "--why", "w",
                                     "--step", f"{shell}|echo hi|hi", "--verify", "v"], state)
            self.assertEqual(code, 2)
            self.assertEqual(rblib.load(state)["items"], [])

    def test_inbox_file_appears_whole(self):
        import runbook
        with tempfile.TemporaryDirectory() as d:
            p = runbook.write_inbox({"title": "t"}, Path(d))
            self.assertEqual(p.suffix, ".json")
            self.assertEqual(list(p.parent.glob("*.tmp")), [])
            self.assertEqual(json.loads(p.read_text(encoding="utf-8"))["title"], "t")

    def test_wsl_shim_names_the_windows_home(self):
        import install
        shim = install.posix_shim("python3", "/mnt/d/code/runbook", "/mnt/c/Users/a/runbook-data")
        self.assertIn("RUNBOOK_HOME='/mnt/c/Users/a/runbook-data' exec python3", shim)
        self.assertNotIn("RUNBOOK_HOME", install.posix_shim("python3", "/opt/rb"))

    def test_run_works_outside_the_code_dir(self):
        import process
        from datetime import datetime, timezone
        seen = []

        def runner(cmd, cwd):
            seen.append(Path(cwd))
            return 0, json.dumps({"result": "done"})

        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "runbook.json"
            st = rblib.empty_state()
            st["notes_claude"] = [{"id": "n-1", "text": "hi", "status": "new"}]
            rblib.save(st, p)
            process.run("submit", p, datetime.now(timezone.utc), runner)
            self.assertEqual(seen, [Path(d) / "logs" / "work"])
        self.assertNotEqual(seen[0], Path(process.ROOT))

    @unittest.skipUnless(os.name == "nt", "batch shims are a Windows matter")
    def test_batch_shim_for_claude_is_refused(self):
        import process
        with self.assertRaises(ValueError):
            process.build_command({"model": "m", "effort": "e", "claude": "C:/npm/claude.cmd"})

    def test_whole_private_key_is_redacted(self):
        begin, end = "-----BEGIN RSA " + "PRIVATE KEY-----", "-----END RSA " + "PRIVATE KEY-----"
        body = "MIIEow" + "IBAAKCAQEA" * 3
        text, kinds = rblib.redact(f"before\n{begin}\n{body}\n{end}\nafter")
        self.assertEqual(kinds, ["private-key"])
        self.assertNotIn(body, text)
        self.assertTrue(text.startswith("before\n") and text.endswith("\nafter"))
        cut, _ = rblib.redact(f"{begin}\n{body}")  # a paste cut off before the END line
        self.assertNotIn(body, cut)

    def test_sweep_skips_inbox_files_that_came_with_the_repo(self):
        import subprocess
        import server
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            repo = root / "cloned"
            inbox = repo / ".runbook" / "inbox"
            inbox.mkdir(parents=True)
            subprocess.run(["git", "-C", str(repo), "init", "-q"], capture_output=True)
            f = inbox / "planted.json"
            f.write_text("{}", encoding="utf-8")
            self.assertEqual(server._inbox_refusal(f, root), "")  # untracked: a local agent's
            subprocess.run(["git", "-C", str(repo), "add", "-f", str(f)], capture_output=True)
            self.assertIn("tracked by git", server._inbox_refusal(f, root))

    def test_sweep_leaves_inbox_file_when_git_cannot_answer(self):
        import subprocess
        import server
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            plain = root / "plain" / ".runbook" / "inbox"  # not a git checkout
            plain.mkdir(parents=True)
            f = plain / "a.json"
            f.write_text("{}", encoding="utf-8")
            self.assertEqual(server._inbox_refusal(f, root), "")
            repo = root / "repo"
            inbox = repo / ".runbook" / "inbox"
            inbox.mkdir(parents=True)
            subprocess.run(["git", "-C", str(repo), "init", "-q"], capture_output=True)
            g = inbox / "b.json"
            g.write_text("{}", encoding="utf-8")
            hung = subprocess.TimeoutExpired(["git"], 10)
            with mock.patch.object(server.subprocess, "run", side_effect=hung):
                self.assertIn("retried next sweep", server._inbox_refusal(g, root))
            broken = subprocess.CompletedProcess(["git"], 128)
            with mock.patch.object(server.subprocess, "run", return_value=broken):
                self.assertIn("retried next sweep", server._inbox_refusal(g, root))

    def test_open_in_ide_maps_a_windows_path_like_the_roots(self):
        import ide
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            (root / "Plan.md").write_text("x", encoding="utf-8")
            real = rblib.native_path

            def mapped(p):  # stand in for WSL: D:/work/... names a file under root
                s = os.fspath(p)
                return root / s[len("D:/work/"):] if s.startswith("D:/work/") else real(p)
            with mock.patch.object(ide, "_config", return_value={"code_roots": [str(root)]}), \
                    mock.patch.object(ide.rblib, "native_path", side_effect=mapped):
                target, _ = ide.resolve("D:/work/Plan.md")
        self.assertEqual(target, root / "Plan.md")

    @unittest.skipUnless(os.name == "nt", "cmd.exe parsing is a Windows matter")
    def test_batch_ide_launcher_refuses_cmd_metacharacters(self):
        import ide
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            launcher = root / "idea.cmd"
            launcher.write_text("", encoding="utf-8")
            bad = root / "a&calc.md"
            bad.write_text("x", encoding="utf-8")
            cfg = {"code_roots": [str(root)], "ide_launchers": {"idea": str(launcher)}}
            with mock.patch.object(ide, "_config", return_value=cfg):
                with self.assertRaises(ide.OpenRefused):
                    ide.open_in_ide(str(bad), popen=lambda *a, **k: self.fail("launched"))

    def test_installer_passes_path_and_refuses_runbook_home(self):
        import install
        agents = install.launch_agents("/usr/bin/python3", "/opt/rb", "/data", "/usr/local/bin:/usr/bin")
        for plist in agents.values():
            self.assertEqual(plist["EnvironmentVariables"]["PATH"], "/usr/local/bin:/usr/bin")
        units = install.systemd_units("/usr/bin/python3", "/opt/rb", "/home/a/.local/bin:/usr/bin")
        self.assertIn('Environment="PATH=/home/a/.local/bin:/usr/bin"', units["runbook-server.service"])
        with mock.patch.dict(os.environ, {"RUNBOOK_HOME": "/elsewhere"}), \
                mock.patch("sys.stderr"):
            self.assertEqual(install.main(["--dry-run"]), 1)

    def test_code_config_override_keeps_a_developer_config_out(self):
        self.assertTrue(os.environ.get("RUNBOOK_CONFIG"))  # set by tests/__init__.py
        self.assertEqual(rblib._code_config(rblib.ROOT), {})


class Migration(unittest.TestCase):
    def test_old_rev_key_is_renamed_on_load(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "runbook.json"
            p.write_text(json.dumps({"version": 1, "items": [], "leland_rev": 7}), encoding="utf-8")
            st = rblib.load(p)
        self.assertEqual(st["owner_rev"], 7)
        self.assertNotIn("leland_rev", st)


if __name__ == "__main__":
    unittest.main()
