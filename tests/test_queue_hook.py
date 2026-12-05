import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import queue_hook  # noqa: E402
import rblib  # noqa: E402

NOW = datetime(2026, 12, 1, 16, 0, tzinfo=timezone.utc)


def ago(**delta):
    return (NOW - timedelta(**delta)).isoformat(timespec="seconds")


def item(iid, repo, title="t", waiting=True, **kw):
    d = {"id": iid, "repo": repo, "title": title, "state": "open",
         "waiting_on": "agent" if waiting else None}
    d.update(kw)
    return d


class Render(unittest.TestCase):
    # The owner, 2026-12-01: six finished items sat "with Claude" for a week; no session read the queue.
    def render(self, items, repo, cfg=None):
        # No patch of runbook._now: render must format with the clock it is given.
        return queue_hook.render({"items": items}, repo, NOW, {} if cfg is None else cfg)

    def test_nothing_waiting_prints_nothing(self):
        self.assertEqual(self.render([item("rb-0001", "CL", waiting=False)], "CL"), "")
        self.assertEqual(self.render([], "CL"), "")

    def test_this_repos_items_oldest_first_with_their_wait(self):
        out = self.render([
            item("rb-0071", "acme-site", "Block more statuses", handed_at=ago(hours=21)),
            item("rb-0037", "acme-site", "SES MAIL FROM", handed_at=ago(days=7, hours=17)),
            item("rb-0030", "acme-site", "not handed off", waiting=False),
            item("rb-0045", "example-app", "Local tests", handed_at=ago(days=2, hours=3)),
        ], "acme-site")
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("Runbook: 2 items waiting on the admin agent (an interactive "
                                            "Claude Code session) for acme-site."))
        self.assertEqual(lines[1].split()[:2], ["rb-0037", "7d"])
        self.assertEqual(lines[2].split()[:2], ["rb-0071", "21h"])
        self.assertIn("runbook verified", lines[3])
        self.assertIn("runbook reopen", lines[3])
        self.assertIn("An unattended run", lines[3])
        self.assertEqual(lines[4], "Other repos: 1 item waiting on an agent (oldest 2d); "
                                   "`runbook list --waiting` shows them.")
        self.assertIn("The owner's page says they are with Claude", lines[0])
        self.assertNotIn("Rules:", out)
        self.assertNotIn("rb-0030", out)
        self.assertNotIn("rb-0045", out)

    def test_owner_and_rules_come_from_config(self):
        cfg = {"owner": "Alex", "agent_rules": "docs/rules.md"}
        out = self.render([item("rb-0001", "CL", handed_at=ago(hours=1))], "CL", cfg)
        self.assertIn("Alex's page says they are with Claude", out)
        self.assertIn("Rules: docs/rules.md.", out)
        blank = self.render([item("rb-0001", "CL", handed_at=ago(hours=1))], "CL", {"agent_rules": "  "})
        self.assertNotIn("Rules:", blank)

    def test_only_other_repos_is_one_line(self):
        out = self.render([item("rb-0045", "example-app", handed_at=ago(hours=5)),
                           item("rb-0073", "_security-sweep", handed_at=ago(days=3))], "acme-site")
        self.assertEqual(out, "Runbook: nothing is waiting on the agent for this repo. Other repos: 2 items "
                              "waiting on an agent (oldest 3d); `runbook list --waiting` shows them.")
        # No repo at all (not a git folder): every item is someone else's.
        self.assertEqual(self.render([item("rb-0045", "example-app", handed_at=ago(hours=5))], None).count("\n"), 0)

    def test_an_item_with_no_date_counts_as_the_oldest(self):
        out = self.render([item("rb-0002", "CL", handed_at=ago(days=9)), item("rb-0001", "CL")], "CL")
        self.assertEqual([ln.split()[0] for ln in out.splitlines()[1:3]], ["rb-0001", "rb-0002"])
        self.assertIn("age unknown", out.splitlines()[1])

    def test_titles_are_one_line_and_capped(self):
        out = self.render([item("rb-0001", "CL", "a\nb   c " + "x" * 300, handed_at=ago(hours=1))], "CL")
        row = out.splitlines()[1]
        self.assertIn("a b c x", row)
        self.assertEqual(len(row.split("  ", 3)[-1].strip().split("  ")[-1]), queue_hook.TITLE_MAX)

    def test_private_notes_never_appear(self):
        state = {"items": [item("rb-0001", "CL", handed_at=ago(hours=1), output="pasted output",
                                agent_note="note for the agent")],
                 "notes_self": "PRIVATE-SCRATCH", "notes_claude": [{"id": "n-1", "text": "NOTE-TEXT"}]}
        out = queue_hook.render(state, "CL", NOW)
        for hidden in ("PRIVATE-SCRATCH", "NOTE-TEXT", "pasted output", "note for the agent"):
            self.assertNotIn(hidden, out)


class RepoName(unittest.TestCase):
    def name(self, *outs):
        runs = iter(outs)

        def fake(cmd, **kw):
            code, out = next(runs)
            return subprocess.CompletedProcess(cmd, code, out, "")
        with mock.patch.object(queue_hook.subprocess, "run", side_effect=fake):
            return queue_hook.repo_name("D:/x")

    def test_remote_forms(self):
        self.assertEqual(self.name((0, "https://github.com/example-org/acme-site.git\n")), "acme-site")
        self.assertEqual(self.name((0, "git@github.com:alex/widget-api.git\n")), "widget-api")
        self.assertEqual(self.name((0, "https://github.com/alex/example-app\n")), "example-app")

    def test_no_remote_falls_back_to_the_folder(self):
        self.assertEqual(self.name((2, ""), (0, "C:/Code/widget-api\n")), "widget-api")

    def test_not_a_repo_or_no_git(self):
        self.assertIsNone(self.name((128, ""), (128, "")))
        self.assertIsNone(queue_hook.repo_name(None))
        with mock.patch.object(queue_hook.subprocess, "run", side_effect=OSError("no git")):
            self.assertIsNone(queue_hook.repo_name("D:/x"))


class Main(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = Path(self._tmp.name) / "runbook.json"

    def run_main(self, stdin_text, env=None):
        out = io.BytesIO()
        clean = {k: v for k, v in os.environ.items() if k not in queue_hook.PROCESSOR_ENV}
        clean.update(env or {})
        with mock.patch.dict(os.environ, clean, clear=True), \
                mock.patch.object(queue_hook, "repo_name", return_value="CL"):
            code = queue_hook.main(stdin_text, self.state, out)
        return code, out.getvalue().decode("utf-8")

    def seed(self, title="Do the DNS work"):
        s = rblib.empty_state()
        s["items"] = [item("rb-0001", "CL", title, handed_at=ago(hours=2))]
        rblib.save(s, self.state)

    def test_prints_the_queue_and_leaves_the_state_alone(self):
        self.seed()
        before = self.state.read_bytes()
        code, out = self.run_main(json.dumps({"cwd": "D:/x", "hook_event_name": "SessionStart"}))
        self.assertEqual(code, 0)
        self.assertIn("rb-0001", out)
        self.assertIn("Do the DNS work", out)
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual([p.name for p in Path(self._tmp.name).iterdir()], ["runbook.json"])

    def test_never_fails_a_session_start(self):
        self.assertEqual(self.run_main("not json"), (0, ""))          # no state file, bad stdin
        self.state.write_text("{ broken", encoding="utf-8")
        self.assertEqual(self.run_main("{}"), (0, ""))                # corrupt state
        self.state.write_text("[]", encoding="utf-8")
        self.assertEqual(self.run_main(""), (0, ""))                  # wrong shape

    def test_silent_inside_the_processors_own_run(self):
        # Council (neon): the hook also fires for the processor's `claude -p`, whose
        # procedure is to skip waiting items. Telling it to work them would contradict that.
        self.seed()
        self.assertIn("rb-0001", self.run_main("{}")[1])
        self.assertEqual(self.run_main("{}", {"RUNBOOK_PROCESSOR": "1"}), (0, ""))
        self.assertEqual(self.run_main("{}", {"RUNBOOK_STATE": str(self.state)}), (0, ""))

    def test_the_processor_marks_its_run(self):
        import process
        with mock.patch.object(process.subprocess, "Popen") as popen:
            popen.return_value.wait.return_value = 0
            process._subprocess_runner("hourly", NOW, Path(self._tmp.name))(["x"], Path(self._tmp.name))
            self.assertEqual(popen.call_args.kwargs["env"]["RUNBOOK_PROCESSOR"], "1")
            process._subprocess_runner("hourly", NOW, Path(self._tmp.name), state_path=self.state)(
                ["x"], Path(self._tmp.name))
            env = popen.call_args.kwargs["env"]
            self.assertEqual((env["RUNBOOK_PROCESSOR"], env["RUNBOOK_STATE"]), ("1", str(self.state.resolve())))

    def test_runs_as_a_script_through_a_real_pipe(self):
        # Council (neon): a piped stdout on Windows is cp1252; one arrow in a title raised
        # inside print() and the whole queue was silently dropped.
        self.seed("Move A \u2192 B \u2014 \u65e5\u672c")
        env = {k: v for k, v in os.environ.items()
               if k not in queue_hook.PROCESSOR_ENV and k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
        repo = Path(self._tmp.name) / "CL"   # a real checkout with no remote: named by its folder
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True, timeout=60)
        r = subprocess.run([sys.executable, str(Path(queue_hook.__file__)), "--state", str(self.state)],
                           input=json.dumps({"cwd": str(repo)}).encode("utf-8"),
                           capture_output=True, timeout=60, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout.decode("utf-8")
        self.assertIn("rb-0001", out)
        self.assertIn("Move A \u2192 B \u2014 \u65e5\u672c", out)
        self.assertEqual(r.stderr, b"")


if __name__ == "__main__":
    unittest.main()
