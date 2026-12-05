import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ide  # noqa: E402
import rblib  # noqa: E402


class IdeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.repo = self.root / "Web" / "Site"
        (self.repo / ".git").mkdir(parents=True)
        (self.repo / "Notes").mkdir()
        self.file = self.repo / "Notes" / "Plan.md"
        self.file.write_text("x", encoding="utf-8")

    def test_web_repo_opens_webstorm_with_the_project_first(self):
        (self.repo / "package.json").write_text("{}", encoding="utf-8")
        args, which = ide.command(str(self.file), code_root=str(self.root))
        self.assertEqual(which, "webstorm")
        self.assertEqual(Path(args[0]).stem.lower(), "webstorm")  # command name on PATH by default
        self.assertEqual(args[1:], [str(self.repo), str(self.file)])

    def test_python_and_plain_repos(self):
        (self.repo / "pyproject.toml").write_text("", encoding="utf-8")
        self.assertEqual(ide.command(str(self.file), code_root=str(self.root))[1], "pycharm")
        (self.repo / "pyproject.toml").unlink()
        self.assertEqual(ide.command(str(self.file), code_root=str(self.root))[1], "idea")

    def test_refuses_paths_outside_the_code_root_or_missing(self):
        with self.assertRaises(ide.OpenRefused):
            ide.command(str(Path(tempfile.gettempdir())), code_root=str(self.root))
        with self.assertRaises(ide.OpenRefused):
            ide.command(str(self.repo / "nope.md"), code_root=str(self.root))
        with self.assertRaises(ide.OpenRefused):
            ide.command("Notes/Plan.md", code_root=str(self.root))
        with self.assertRaises(ide.OpenRefused):
            ide.command(str(self.repo / ".." / ".." / ".." / "x"), code_root=str(self.root))

    def test_open_runs_the_launcher_without_a_shell(self):
        calls = []
        exe = self.root / "idea64.exe"
        exe.write_text("", encoding="utf-8")
        with mock.patch.object(ide, "_config", return_value={
                "code_roots": [str(self.root)], "ide_launchers": {"idea": str(exe)}}):
            which = ide.open_in_ide(str(self.file), popen=lambda args, **kw: calls.append((args, kw)))
        self.assertEqual(which, "idea")
        self.assertEqual(calls[0][0], [str(exe), str(self.repo), str(self.file)])
        self.assertNotIn("shell", calls[0][1])


class ExcludedRepoTests(unittest.TestCase):
    def test_config_lists_the_on_hold_repo(self):
        self.assertTrue(rblib.is_excluded("OnHoldRepo"))
        self.assertTrue(rblib.is_excluded(" onholdrepo "))
        self.assertFalse(rblib.is_excluded("SomeOtherRepo"))

    def test_bad_config_excludes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "config.json").write_text("not json", encoding="utf-8")
            self.assertEqual(rblib.excluded_repos(Path(d)), set())
            Path(d, "config.json").write_text(json.dumps({"excluded_repos": "x"}), encoding="utf-8")
            self.assertEqual(rblib.excluded_repos(Path(d)), set())


if __name__ == "__main__":
    unittest.main()
