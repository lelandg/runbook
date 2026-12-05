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
