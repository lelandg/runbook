import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import rblib  # noqa: E402
import runbook  # noqa: E402
import errno  # noqa: E402

from tests.fakes import FAKE_AWS  # noqa: E402


class CliCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.state = self.dir / "runbook.json"
        env = mock.patch.dict(os.environ, {"RUNBOOK_AGENT": "tester"})
        env.start()
        self.addCleanup(env.stop)

    def run_cli(self, *argv, cwd=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = runbook.main(list(argv), self.state, cwd or self.dir)
        return code, out.getvalue(), err.getvalue()

    def add(self, title="T", why="W", *extra):
        return self.run_cli(
            "add", "--repo", "CL", "--title", title, "--why", why,
            "--step", "wsl|echo hi|prints hi", "--verify", "V", *extra,
        )

    def items(self):
        return rblib.load(self.state)["items"]


class TestCli(CliCase):
    def test_add_steps_item(self):
        code, out, _ = self.add()
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "rb-0001")
        item = self.items()[0]
        self.assertEqual(item["id"], "rb-0001")
        self.assertEqual(item["kind"], "steps")
        self.assertEqual(
            item["steps"][0],
            {"shell": "wsl", "cmd": "echo hi", "expect": "prints hi", "prompts": ""},
        )
        self.assertEqual(item["state"], "open")
        self.assertEqual(item["added_by"], "tester")
        self.assertEqual(item["tags"], [])
        self.assertEqual(item["priority"], "normal")

    def test_added_by_defaults_unknown(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("RUNBOOK_AGENT", None)
            self.add()
        self.assertEqual(self.items()[0]["added_by"], "unknown")

    def test_step_cmd_may_contain_pipe(self):
        self.run_cli(
            "add", "--repo", "CL", "--title", "T", "--why", "W",
            "--step", "wsl|ls | wc -l|counts lines", "--verify", "V",
        )
        st = self.items()[0]["steps"][0]
        self.assertEqual((st["cmd"], st["expect"]), ("ls | wc -l", "counts lines"))

    def test_step_empty_expect_ok(self):
        code, _, _ = self.run_cli(
            "add", "--repo", "CL", "--title", "T", "--why", "W",
            "--step", "wsl|ls | wc -l|", "--verify", "V",
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.items()[0]["steps"][0]["cmd"], "ls | wc -l")

    def test_step_expect_with_pipe_refused(self):
        # rb-0076: the expect's " | " split it, and most of it went into the command box.
        # CodeRabbit (PR #9): a cut with the space only before the last '|' too.
        for raw in ("wsl|python3 sync.py check|The last line starts with: 22 in sync | 0 to apply | 0 conflicts",
                    "wsl|python3 sync.py check|22 in sync | 0 to apply |0 conflicts"):
            code, _, err = self.run_cli(
                "add", "--repo", "CL", "--title", "T", "--why", "W", "--step", raw, "--verify", "V")
            self.assertEqual(code, 2, raw)
            self.assertIn("'\\|'", err)
            self.assertNotIn("sync.py", err)   # the raw step is never echoed
            self.assertFalse(self.state.exists())

    def test_step_cmd_may_end_with_a_backslash(self):
        # CodeRabbit (PR #9): with an empty expect the final '|' still delimits.
        self.run_cli("add", "--repo", "CL", "--title", "T", "--why", "W",
                     "--step", "powershell|cd C:\\|", "--verify", "V")
        st = self.items()[0]["steps"][0]
        self.assertEqual((st["cmd"], st["expect"]), ("cd C:\\", ""))

    def test_step_ending_in_escaped_pipe_is_refused_when_ambiguous(self):
        # CodeRabbit (PR #9): `done\|` could be an escaped pipe in the expect or a cmd's '\'.
        code, _, err = self.run_cli("add", "--repo", "CL", "--title", "T", "--why", "W",
                                    "--step", "wsl|echo ok|done\\|", "--verify", "V")
        self.assertEqual(code, 2)
        self.assertIn("could close the cmd or the expect", err)
        self.assertFalse(self.state.exists())

    def test_step_refusals_never_echo_the_step(self):
        # CodeRabbit (PR #9, CWE-209): parsing runs before the secret check.
        for raw in ("wsl|export K=\\|x", "wsl|onlyone", "|cmd|x"):
            code, out, err = self.run_cli(
                "add", "--repo", "CL", "--title", "T", "--why", "W", "--step", raw, "--verify", "V")
            self.assertEqual(code, 2, raw)
            self.assertNotIn(raw, out + err)

    def test_step_expect_may_hold_an_escaped_pipe(self):
        self.run_cli(
            "add", "--repo", "CL", "--title", "T", "--why", "W",
            "--step", r"wsl|sync.py check | tail -1|22 in sync \| 0 to apply \| 0 conflicts", "--verify", "V",
        )
        st = self.items()[0]["steps"][0]
        self.assertEqual((st["cmd"], st["expect"]),
                         ("sync.py check | tail -1", "22 in sync | 0 to apply | 0 conflicts"))

    def add_step(self, raw):
        return self.run_cli("add", "--repo", "CL", "--title", "T", "--why", "W",
                            "--step", raw, "--verify", "V")

    def test_browser_step_holds_the_bare_url_and_the_instructions_in_expect(self):
        # rb-0108: the copy box held the URL and the instructions together.
        code, _, err = self.add_step(
            "browser|https://discord.com/developers/applications|"
            "Open ExampleBot -> Bot -> Reset Token -> Copy the new token")
        self.assertEqual(code, 0, err)
        st = self.items()[0]["steps"][0]
        self.assertEqual((st["shell"], st["cmd"]), ("browser", "https://discord.com/developers/applications"))
        self.assertEqual(st["expect"], "Open ExampleBot -> Bot -> Reset Token -> Copy the new token")

    def test_browser_step_refuses_anything_but_a_bare_url(self):
        for cmd in ("https://discord.com/developers/applications (open ExampleBot, Bot)",
                    "github.com > Settings > Developer settings",
                    "Open https://x.example and click Save",
                    "javascript:alert(1)", "ftp://x.example/a",
                    "https://.", "https:///a", "https://",  # council (neon): no host, no link
                    "https://a@/", "https://[", "https://x.example:99999/"):  # CodeRabbit, PR #4
            code, out, err = self.add_step("browser|" + cmd + "|do it")
            self.assertEqual(code, 2, cmd)
            self.assertIn("bare http(s) URL", err)
            self.assertNotIn(cmd, out + err)  # the step is never echoed
        # Council (neon): an unescaped '|' in the expect moves part of it into the cmd.
        code, _, err = self.add_step("browser|https://x.example/settings/tokens|Settings|Tokens")
        self.assertEqual(code, 2)
        self.assertIn("bare http(s) URL", err)
        self.assertFalse(self.state.exists())

    def test_browser_url_keeps_every_character(self):
        # Council (astra): a query ending in '?' is part of the URL, not sentence punctuation.
        code, _, err = self.add_step("browser|https://x.example/search?q=why?|Read the results")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.items()[0]["steps"][0]["cmd"], "https://x.example/search?q=why?")
        for n, url in enumerate(("https://[::1]:8765/", "https://u@x.example:8080/a#b")):
            code, _, err = self.run_cli("add", "--repo", "CL", "--title", f"U{n}", "--why", "W",
                                        "--step", "browser|" + url + "|Look", "--verify", "V")
            self.assertEqual(code, 0, (url, err))

    def test_unknown_shells_are_refused(self):
        # Old items used shell, editor, manual and "PowerShell (Run as administrator)": the page
        # showed their prose as a command to copy.
        for shell in ("shell", "editor", "manual", "PowerShell (Run as administrator)", "bash-remote:",
                      "bash-remote:dev box", "Browser"):
            code, _, err = self.add_step(shell + "|echo hi|prints hi")
            self.assertEqual(code, 2, shell)
            self.assertIn("powershell, wsl, bash, bash-remote:<host> or browser", err)
        self.assertFalse(self.state.exists())

    def test_known_shells_are_accepted(self):
        for shell in ("powershell", "wsl", "bash", "bash-remote:devbox", "bash-remote:ubuntu@10.0.0.5"):
            code, _, err = self.run_cli("add", "--repo", "CL", "--title", "T " + shell, "--why", "W",
                                        "--step", shell + "|echo hi|prints hi", "--verify", "V")
            self.assertEqual(code, 0, (shell, err))
            self.assertEqual(self.items()[-1]["steps"][0]["shell"], shell)

    def test_reopen_step_is_checked_the_same_way(self):
        self.add()
        code, _, err = self.run_cli("reopen", "rb-0001", "--note", "n",
                                    "--step", "browser|https://x.example (then click Save)|Save")
        self.assertEqual(code, 2)
        self.assertIn("bare http(s) URL", err)
        code, _, err = self.run_cli("reopen", "rb-0001", "--note", "n",
                                    "--step", "browser|https://x.example/settings|Click Save")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.items()[0]["agent_steps"][0]["cmd"], "https://x.example/settings")

    def test_step_without_expect_field_refused(self):
        code, _, err = self.run_cli(
            "add", "--repo", "CL", "--title", "T", "--why", "W",
            "--step", "wsl|echo hi", "--verify", "V",
        )
        self.assertEqual(code, 2)
        self.assertIn("--step", err)
        self.assertFalse(self.state.exists())

    def test_options_tags_due_after(self):
        code, _, _ = self.add(
            "T", "W", "--tag", "found-by-sweep", "--tag", "x", "--due", "2026-12-01",
            "--after", "rb-0009", "--priority", "urgent", "--rollback", "undo", "--source", "S",
        )
        self.assertEqual(code, 0)
        it = self.items()[0]
        self.assertEqual(it["tags"], ["found-by-sweep", "x"])
        self.assertEqual(it["due"], "2026-12-01")
        self.assertEqual(it["after"], ["rb-0009"])
        self.assertEqual(it["priority"], "urgent")
        self.assertEqual((it["rollback"], it["source"]), ("undo", "S"))

    def test_rollback_steps_are_steps(self):
        # The Undo box drew `rollback` prose in a copy box. Prose stays in --rollback; a
        # command to undo it is a --rollback-step, in the same shell|cmd|expect form as --step.
        code, _, err = self.add(
            "T", "W", "--rollback", "Restore the old value, then restart the service",
            "--rollback-step", "powershell|winget uninstall --id Example.Tool --exact|it is gone",
            "--rollback-step", "browser|https://x.example/settings|Set it back to Off")
        self.assertEqual(code, 0, err)
        it = self.items()[0]
        self.assertEqual(it["rollback"], "Restore the old value, then restart the service")
        self.assertEqual(it["rollback_steps"], [
            {"shell": "powershell", "cmd": "winget uninstall --id Example.Tool --exact",
             "expect": "it is gone", "prompts": ""},
            {"shell": "browser", "cmd": "https://x.example/settings",
             "expect": "Set it back to Off", "prompts": ""}])

    def test_new_item_has_no_rollback_steps(self):
        self.assertEqual(self.add()[0], 0)
        self.assertEqual(self.items()[0]["rollback_steps"], [])

    def test_rollback_step_meets_the_step_rules(self):
        cases = {
            "unknown shell": ("manual|Put the old file back|", "unknown shell"),
            "browser not a URL": ("browser|https://x.example (then click Off)|", "bare http(s) URL"),
            "no expect": ("wsl|echo hi", "shell|cmd|expect"),
        }
        for name, (raw, says) in cases.items():
            with self.subTest(name):
                code, _, err = self.add("T", "W", "--rollback-step", raw)
                self.assertEqual(code, 2)
                self.assertIn("--rollback-step", err)  # names the flag that was wrong
                self.assertIn(says, err)
                self.assertFalse(self.state.exists())

    def test_rollback_step_refuses_secret(self):
        code, _, err = self.add("T", "W", "--rollback-step", f"wsl|export K={FAKE_AWS}|")
        self.assertEqual(code, 2)
        self.assertIn("aws-access-key", err)
        self.assertNotIn(FAKE_AWS, err)
        self.assertFalse(self.state.exists())

    def test_bad_due_and_priority_refused(self):
        code, _, err = self.add("T", "W", "--due", "12/01/2026")
        self.assertEqual(code, 2)
        self.assertIn("--due", err)
        code, _, _ = self.add("T", "W", "--priority", "whenever")
        self.assertEqual(code, 2)
        self.assertFalse(self.state.exists())

    def test_add_refuses_secret(self):
        code, _, err = self.run_cli(
            "add", "--repo", "CL", "--title", "T", "--why", "W",
            "--step", f"wsl|export K={FAKE_AWS}|", "--verify", "V",
        )
        self.assertEqual(code, 2)
        self.assertIn("aws-access-key", err)
        self.assertNotIn(FAKE_AWS, err)
        self.assertFalse(self.state.exists())

    def test_add_refuses_placeholder(self):
        code, _, err = self.run_cli(
            "add", "--repo", "CL", "--title", "T", "--why", "W",
            "--step", "wsl|cd <repo>|", "--verify", "V",
        )
        self.assertEqual(code, 2)
        self.assertIn("<repo>", err)
        self.assertFalse(self.state.exists())

    def test_add_refuses_placeholder_in_verify(self):
        code, _, err = self.run_cli(
            "add", "--repo", "CL", "--title", "T", "--why", "W",
            "--step", "wsl|echo|", "--verify", "check <thing>",
        )
        self.assertEqual(code, 2)
        self.assertIn("<thing>", err)

    def test_paste_placeholder_allowed(self):
        code, _, _ = self.run_cli(
            "add", "--repo", "CL", "--title", "T", "--why", "W",
            "--step", "wsl|set K=<PASTE-KEY>|", "--verify", "V",
        )
        self.assertEqual(code, 0)

    def test_add_dedupes(self):
        self.add("Same", "first")
        code, out, _ = self.add("Same", "second")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "rb-0001")
        items = self.items()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["why"], "second")
        self.assertEqual(items[0]["id"], "rb-0001")

    def test_add_decision(self):
        code, out, _ = self.run_cli(
            "add-decision", "--repo", "CL", "--title", "Pick",
            "--option", "A|first", "--option", "B|second*",
        )
        self.assertEqual(code, 0)
        it = self.items()[0]
        self.assertEqual(it["kind"], "decision")
        opts = it["decision"]["options"]
        self.assertEqual([o["label"] for o in opts], ["A", "B"])
        self.assertEqual(opts[1]["detail"], "second")
        self.assertEqual([o["recommended"] for o in opts], [False, True])
        self.assertNotIn("chosen", it["decision"])
        self.assertNotIn("other", it["decision"])
        self.assertIsNone(it["chosen"])

    def test_verified_moves_to_done_log(self):
        self.add()
        code, _, _ = self.run_cli("verified", "rb-0001", "--note", "ok")
        self.assertEqual(code, 0)
        st = rblib.load(self.state)
        self.assertEqual(st["items"], [])
        self.assertEqual(st["done_log"][0]["reason"], "verified: ok")
        self.assertEqual(st["done_log"][0]["by"], "tester")

    def test_unknown_id_refused(self):
        self.add()
        for argv in (
            ("verified", "rb-0099", "--note", "x"),
            ("reopen", "rb-0099", "--note", "x"),
            ("restore", "rb-0099"),
            ("show", "rb-0099"),
            ("reply", "n-9", "--text", "x"),
        ):
            code, _, err = self.run_cli(*argv)
            self.assertEqual(code, 2, argv)
            self.assertTrue(err)

    def test_decision_goes_with_its_commands(self):
        # The owner, 2026-11-22: a decision that is part of a runbook sits with its commands.
        self.add()
        code, out, _ = self.run_cli("add-decision", "--repo", "CL", "--title", "Which?",
                                    "--option", "A|a", "--option", "B|b", "--with", "rb-0001")
        self.assertEqual(code, 0)
        self.assertEqual(self.items()[1]["with"], "rb-0001")
        self.assertEqual(self.run_cli("link", "rb-0002", "--none")[0], 0)
        self.assertIsNone(self.items()[1]["with"])
        self.assertEqual(self.run_cli("link", "rb-0002", "--with", "rb-0001")[0], 0)
        self.assertEqual(self.items()[1]["with"], "rb-0001")
        self.assertEqual(self.run_cli("link", "rb-0002", "--with", "rb-0002")[0], 2)
        self.assertEqual(self.run_cli("link", "rb-0002", "--with", "rb-0099")[0], 2)
        code, _, err = self.add("Other", "W", "--with", "the first one")
        self.assertEqual(code, 2)
        self.assertIn("--with must be an item id", err)

    def test_reopen_carries_commands_as_steps(self):
        # A command in a note is a step with its own Copy button, never a sentence.
        self.add()
        code, _, _ = self.run_cli("reopen", "rb-0001", "--note", "Missing: the df output.",
                                  "--step", "bash-remote:devbox|df -h /|Use% under 100%")
        self.assertEqual(code, 0)
        self.assertEqual(self.items()[0]["agent_steps"], [
            {"shell": "bash-remote:devbox", "cmd": "df -h /", "expect": "Use% under 100%", "prompts": ""}])
        code, _, err = self.run_cli("reopen", "rb-0001", "--note", "n",
                                    "--step", f"wsl|export K={FAKE_AWS}|x")
        self.assertEqual(code, 2)  # a secret in a command is refused, not redacted
        self.assertEqual(len(self.items()[0]["agent_steps"]), 1)
        self.run_cli("reopen", "rb-0001", "--note", "Missing: nothing to run, only a screenshot.")
        self.assertEqual(self.items()[0]["agent_steps"], [])  # old commands do not outlive their note

    def test_handoff_is_refused_when_the_answer_changed(self):
        # CodeRabbit on #4: the owner flips Yes to No between the processor's read and its
        # handoff; the "Approved" note must not reach the agent queue.
        self.add()
        st = rblib.load(self.state)
        st["items"][0].update(kind="decision", chosen="No")   # the processor read "Yes"
        rblib.save(st, self.state)
        code, _, err = self.run_cli("handoff", "rb-0001", "--note", "Approved: do it.",
                                    "--answer", "Yes")
        self.assertEqual(code, 2)
        self.assertIn("not the one you acted on", err)
        it = self.items()[0]
        self.assertIsNone(it["waiting_on"])
        self.assertEqual(it["agent_note"], "")
        # An answered item cannot be handed off blind.
        code, _, err = self.run_cli("handoff", "rb-0001", "--note", "Approved: do it.")
        self.assertEqual(code, 2)
        self.assertIn("--answer", err)
        self.assertIsNone(self.items()[0]["waiting_on"])
        # The answer that is there now goes through; so does chosen plus typed text.
        code, _, _ = self.run_cli("handoff", "rb-0001", "--note", "Declined: close the ticket.",
                                  "--answer", "No")
        self.assertEqual(code, 0)
        self.assertEqual(self.items()[0]["waiting_on"], "agent")
        st = rblib.load(self.state)
        st["items"][0].update(waiting_on=None, other=" but only on staging ")
        rblib.save(st, self.state)
        code, _, _ = self.run_cli("handoff", "rb-0001", "--note", "n", "--answer", "No")
        self.assertEqual(code, 2)
        code, _, _ = self.run_cli("handoff", "rb-0001", "--note", "n", "--answer", "No",
                                  "--answer", "but only on staging")
        self.assertEqual(code, 0)
        # No answer on the item: an --answer the caller believes in is stale too.
        self.add(title="Other")
        code, _, _ = self.run_cli("handoff", "rb-0002", "--note", "n", "--answer", "Yes")
        self.assertEqual(code, 2)

    def test_handoff_moves_item_to_the_agent_queue(self):
        # 2026-11-23: approved admin work bounced back to the owner as "tell that session".
        self.add()
        self.add(title="Other")
        self.run_cli("reopen", "rb-0001", "--note", "n", "--step", "wsl|echo hi|hi")
        code, _, _ = self.run_cli("handoff", "rb-0001", "--note", "Approved: create the DNS records.")
        self.assertEqual(code, 0)
        it = self.items()[0]
        self.assertEqual((it["state"], it["waiting_on"]), ("open", "agent"))
        self.assertEqual(it["agent_note"], "Approved: create the DNS records.")
        self.assertEqual(it["agent_steps"], [])
        _, out, _ = self.run_cli("list", "--waiting")
        self.assertEqual([ln.split()[0] for ln in out.splitlines()], ["rb-0001"])
        self.run_cli("reopen", "rb-0001", "--note", "back to you")
        self.assertIsNone(self.items()[0]["waiting_on"])
        _, out, _ = self.run_cli("list", "--waiting")
        self.assertEqual(out.strip(), "")

    def test_excluded_repo_is_refused(self):
        # OnHoldRepo is on hold in the config beside this state file, which the CLI reads.
        (self.dir / "config.json").write_text(json.dumps({"excluded_repos": ["OnHoldRepo"]}),
                                              encoding="utf-8")
        code, _, err = self.run_cli("add", "--repo", "onholdrepo", "--title", "T", "--why", "W",
                                    "--step", "wsl|echo hi|hi", "--verify", "V")
        self.assertEqual(code, 2)
        self.assertIn("excluded", err)
        self.assertEqual(self.items(), [])

    def test_reopen_sets_note(self):
        self.add()
        code, _, _ = self.run_cli("reopen", "rb-0001", "--note", "still 403")
        self.assertEqual(code, 0)
        it = self.items()[0]
        self.assertEqual(it["state"], "open")
        self.assertEqual(it["agent_note"], "still 403")

    def test_reply_and_asked_back(self):
        def seed(st):
            st["notes_claude"] = [
                {"id": "n-1", "text": "a", "at": "x", "status": "new", "reply": ""},
                {"id": "n-2", "text": "b", "at": "x", "status": "new", "reply": ""},
            ]
        rblib.mutate(seed, self.state)
        self.assertEqual(self.run_cli("reply", "n-1", "--text", "T")[0], 0)
        self.assertEqual(
            self.run_cli("reply", "n-2", "--text", "Q?", "--asked-back")[0], 0
        )
        notes = {n["id"]: n for n in rblib.load(self.state)["notes_claude"]}
        self.assertEqual((notes["n-1"]["status"], notes["n-1"]["reply"]), ("answered", "T"))
        self.assertEqual(notes["n-2"]["status"], "asked-back")

    def test_restore(self):
        self.add()
        self.run_cli("verified", "rb-0001", "--note", "ok")
        code, _, _ = self.run_cli("restore", "rb-0001")
        self.assertEqual(code, 0)
        st = rblib.load(self.state)
        self.assertEqual(st["items"][0]["state"], "open")
        self.assertEqual(st["done_log"], [])

    def test_list_and_show(self):
        self.add("One")
        self.add("Two")
        self.run_cli("verified", "rb-0002", "--note", "ok")
        code, out, _ = self.run_cli("list")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip().splitlines(), ["rb-0001  open  CL  One"])
        code, out, _ = self.run_cli("list", "--state", "done")
        self.assertEqual(out.strip(), "")
        code, out, _ = self.run_cli("show", "rb-0001")
        self.assertEqual(json.loads(out)["title"], "One")

class TestReAdd(CliCase):
    """A re-add (same repo+title) refreshes only what the caller passed."""

    def test_readd_keeps_agent_note(self):
        self.add("Same")
        self.run_cli("reopen", "rb-0001", "--note", "diag")
        self.assertEqual(self.add("Same", "again")[0], 0)
        it = self.items()[0]
        self.assertEqual(it["agent_note"], "diag")
        self.assertEqual(it["why"], "again")

    def test_readd_keeps_tags_priority_due_after(self):
        self.add("Same", "W", "--tag", "found-by-sweep", "--tag", "urgent", "--priority", "urgent",
                 "--due", "2026-12-01", "--after", "rb-0009")
        self.add("Same", "W")
        it = self.items()[0]
        self.assertEqual(it["tags"], ["found-by-sweep", "urgent"])
        self.assertEqual(it["priority"], "urgent")
        self.assertEqual(it["due"], "2026-12-01")
        self.assertEqual(it["after"], ["rb-0009"])

    def test_readd_unions_tags(self):
        self.add("Same", "W", "--tag", "a", "--tag", "b")
        self.add("Same", "W", "--tag", "b", "--tag", "c")
        self.assertEqual(self.items()[0]["tags"], ["a", "b", "c"])

    def test_readd_keeps_added_by(self):
        self.add("Same")
        with mock.patch.dict(os.environ, {"RUNBOOK_AGENT": "other"}):
            self.add("Same")
        self.assertEqual(self.items()[0]["added_by"], "tester")

    def test_readd_explicit_values_replace(self):
        self.add("Same", "W", "--priority", "urgent", "--source", "S1")
        self.add("Same", "W", "--priority", "later", "--source", "S2")
        it = self.items()[0]
        self.assertEqual((it["priority"], it["source"]), ("later", "S2"))

    def test_readd_keeps_or_replaces_rollback_steps(self):
        self.add("Same", "W", "--rollback-step", "wsl|sudo systemctl revert example.service|")
        self.add("Same", "W")  # passed none: the undo commands stay
        self.assertEqual(self.items()[0]["rollback_steps"][0]["cmd"], "sudo systemctl revert example.service")
        self.add("Same", "W", "--rollback-step", "wsl|git -C /srv/example checkout v1|")
        self.assertEqual([s["cmd"] for s in self.items()[0]["rollback_steps"]],
                         ["git -C /srv/example checkout v1"])

    def test_merge_inbox_readd_keeps_note_and_unions_tags(self):
        state = rblib.empty_state()
        runbook.merge_inbox(state, {"repo": "CL", "title": "T", "tags": ["found-by-sweep"],
                                    "priority": "urgent"})
        state["items"][0]["agent_note"] = "diag"
        runbook.merge_inbox(state, {"repo": "CL", "title": "T", "tags": ["x"], "agent_note": ""})
        it = state["items"][0]
        self.assertEqual(it["agent_note"], "diag")
        self.assertEqual(it["tags"], ["found-by-sweep", "x"])
        self.assertEqual(it["priority"], "urgent")


class TestTextScanning(CliCase):
    def refused(self, *argv):
        code, _, err = self.run_cli(*argv)
        self.assertEqual(code, 2, (argv, err))
        self.assertNotIn(FAKE_AWS, err)
        self.assertFalse(self.state.exists())
        return err

    def test_add_refuses_secret_in_every_text_field(self):
        base = {"--repo": "CL", "--title": "T", "--why": "W", "--source": "S"}
        for flag in ("--repo", "--title", "--why", "--source", "--tag"):
            argv = ["add"]
            for k, v in base.items():
                argv += [k, f"x {FAKE_AWS}" if k == flag else v]
            if flag == "--tag":
                argv += ["--tag", FAKE_AWS]
            argv += ["--step", "wsl|echo hi|ok", "--verify", "V"]
            with self.subTest(flag=flag):
                self.assertIn("aws-access-key", self.refused(*argv))

    def test_add_refuses_placeholder_in_title_and_tag(self):
        self.assertIn("<x>", self.refused(
            "add", "--repo", "CL", "--title", "do <x>", "--why", "W",
            "--step", "wsl|echo|", "--verify", "V"))
        self.assertIn("YOUR_TAG", self.refused(
            "add", "--repo", "CL", "--title", "T", "--why", "W", "--tag", "YOUR_TAG",
            "--step", "wsl|echo|", "--verify", "V"))

    def test_add_decision_refuses_secret(self):
        opts = ["--option", "A|a", "--option", "B|b"]
        for argv in (
            ["--title", f"T {FAKE_AWS}"],
            ["--title", "T", "--why", FAKE_AWS],
            ["--title", "T", "--source", FAKE_AWS],
            ["--title", "T", "--option", f"{FAKE_AWS}|c"],
            ["--title", "T", "--option", f"C|{FAKE_AWS}"],
        ):
            with self.subTest(argv=argv):
                self.refused("add-decision", "--repo", "CL", *argv, *opts)

    def test_reopen_note_redacted(self):
        self.add()
        code, _, err = self.run_cli("reopen", "rb-0001", "--note", f"saw {FAKE_AWS}")
        self.assertEqual(code, 0)
        self.assertIn("aws-access-key", err)
        self.assertNotIn(FAKE_AWS, err)
        self.assertNotIn(FAKE_AWS, self.state.read_text(encoding="utf-8"))
        self.assertIn("[REDACTED:aws-access-key]", self.items()[0]["agent_note"])

    def test_verified_note_redacted(self):
        self.add()
        code, _, err = self.run_cli("verified", "rb-0001", "--note", f"key {FAKE_AWS}")
        self.assertEqual(code, 0)
        self.assertIn("aws-access-key", err)
        self.assertNotIn(FAKE_AWS, self.state.read_text(encoding="utf-8"))

    def test_reply_text_redacted(self):
        rblib.mutate(lambda st: st["notes_claude"].append(
            {"id": "n-1", "text": "a", "at": "x", "status": "new", "reply": ""}), self.state)
        code, _, err = self.run_cli("reply", "n-1", "--text", f"it is {FAKE_AWS}")
        self.assertEqual(code, 0)
        self.assertIn("aws-access-key", err)
        self.assertNotIn(FAKE_AWS, self.state.read_text(encoding="utf-8"))

    def test_clean_note_prints_nothing(self):
        self.add()
        code, _, err = self.run_cli("reopen", "rb-0001", "--note", "fine")
        self.assertEqual((code, err), (0, ""))


class TestDecisionSource(CliCase):
    def test_add_decision_source(self):
        code, _, _ = self.run_cli(
            "add-decision", "--repo", "CL", "--title", "Pick", "--source", "CL/Plans/x.md",
            "--option", "A|a", "--option", "B|b",
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.items()[0]["source"], "CL/Plans/x.md")


class TestInbox(CliCase):
    def make_repo(self):
        repo = self.dir / "repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        return repo

    def test_unwritable_state_falls_back_to_inbox(self):
        repo = self.make_repo()
        with mock.patch.object(rblib, "mutate", side_effect=PermissionError("ro")):
            code, out, _ = self.run_cli(
                "add", "--repo", "CL", "--title", "T", "--why", "W",
                "--step", "wsl|echo hi|ok", "--verify", "V", cwd=repo,
            )
        self.assertEqual(code, 3)
        files = list((repo / ".runbook" / "inbox").glob("*.json"))
        self.assertEqual(len(files), 1)
        item = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual(item["title"], "T")
        self.assertIn(files[0].name, out)

    def test_no_git_repo_no_fallback(self):
        bare = self.dir / "nogit"
        bare.mkdir()
        with mock.patch.object(rblib, "mutate", side_effect=PermissionError("ro")):
            code, _, err = self.run_cli(
                "add", "--repo", "CL", "--title", "T", "--why", "W",
                "--step", "wsl|echo hi|ok", "--verify", "V", cwd=bare,
            )
        self.assertEqual(code, 1)
        self.assertTrue(err)
        self.assertFalse((bare / ".runbook").exists())

    def test_missing_state_dir_is_error_not_inbox(self):
        repo = self.make_repo()
        state = self.dir / "no" / "such" / "dir" / "runbook.json"
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = runbook.main(["add", "--repo", "CL", "--title", "T", "--why", "W",
                                 "--step", "wsl|echo hi|ok", "--verify", "V"], state, repo)
        self.assertEqual(code, 1)
        self.assertTrue(err.getvalue())
        self.assertFalse((repo / ".runbook").exists())

    def test_readonly_errno_falls_back(self):
        repo = self.make_repo()
        for no in (errno.EACCES, errno.EROFS, errno.EPERM):
            with self.subTest(errno=no), mock.patch.object(
                    rblib, "mutate", side_effect=OSError(no, "ro")):
                code, _, _ = self.run_cli(
                    "add", "--repo", "CL", "--title", "T", "--why", "W",
                    "--step", "wsl|echo hi|ok", "--verify", "V", cwd=repo,
                )
                self.assertEqual(code, 3)

    def test_other_oserror_no_fallback(self):
        repo = self.make_repo()
        with mock.patch.object(rblib, "mutate", side_effect=OSError(errno.ENOSPC, "full")):
            code, _, _ = self.run_cli(
                "add", "--repo", "CL", "--title", "T", "--why", "W",
                "--step", "wsl|echo hi|ok", "--verify", "V", cwd=repo,
            )
        self.assertEqual(code, 1)
        self.assertFalse((repo / ".runbook").exists())

    def test_inbox_payload_is_only_what_was_passed(self):
        repo = self.make_repo()
        with mock.patch.object(rblib, "mutate", side_effect=PermissionError("ro")):
            self.run_cli("add", "--repo", "CL", "--title", "T", "--why", "W",
                         "--step", "wsl|echo hi|ok", "--verify", "V", cwd=repo)
        f = next((repo / ".runbook" / "inbox").glob("*.json"))
        item = json.loads(f.read_text(encoding="utf-8"))
        for k in ("agent_note", "priority", "due", "tags", "chosen", "state"):
            self.assertNotIn(k, item)
        self.assertEqual(item["added_by"], "tester")

    def test_write_inbox_path(self):
        repo = self.make_repo()
        p = runbook.write_inbox({"title": "x"}, repo)
        self.assertEqual(p.parent, repo / ".runbook" / "inbox")
        self.assertEqual(json.loads(p.read_text(encoding="utf-8")), {"title": "x"})

    def test_merge_inbox_assigns_id(self):
        state = rblib.empty_state()
        item = {"repo": "CL", "title": "T", "why": "w1", "kind": "steps", "state": "open"}
        self.assertEqual(runbook.merge_inbox(state, dict(item)), "rb-0001")
        self.assertEqual(state["items"][0]["id"], "rb-0001")
        state["items"][0]["state"] = "problem"
        again = dict(item, why="w2")
        self.assertIsNone(runbook.merge_inbox(state, again))
        self.assertEqual(len(state["items"]), 1)
        self.assertEqual(state["items"][0]["why"], "w2")
        self.assertEqual(state["items"][0]["state"], "problem")
        self.assertEqual(state["items"][0]["id"], "rb-0001")


class HandoffAge(CliCase):
    # 2026-12-01: rb-0037 sat in the agent queue for a week and nothing showed how long.
    T0 = __import__("datetime").datetime(2026, 11, 23, 22, 0, tzinfo=__import__("datetime").timezone.utc)

    def at(self, **delta):
        return mock.patch.object(runbook, "_now",
                                 return_value=self.T0 + __import__("datetime").timedelta(**delta))

    def test_handoff_records_when_and_a_second_handoff_keeps_it(self):
        self.add()
        with self.at():
            self.run_cli("handoff", "rb-0001", "--note", "do the DNS work")
        self.assertEqual(self.items()[0]["handed_at"], "2026-11-23T22:00:00+00:00")
        with self.at(days=3):
            self.run_cli("handoff", "rb-0001", "--note", "a clearer note")
            _, out, _ = self.run_cli("list", "--waiting")
        it = self.items()[0]
        self.assertEqual(it["handed_at"], "2026-11-23T22:00:00+00:00")
        self.assertEqual(it["agent_note"], "a clearer note")
        self.assertTrue(out.strip().endswith("[waiting on agent: 3d]"), out)

    def test_reopen_clears_the_date_and_stamps_what_it_answered(self):
        self.add()
        self.run_cli("handoff", "rb-0001", "--note", "n")
        self.assertTrue(self.items()[0]["handed_at"])
        self.run_cli("reopen", "rb-0001", "--note", "Missing: the output.")
        it = self.items()[0]
        self.assertIsNone(it["handed_at"])
        self.assertEqual(it["seen_fp"], rblib.item_fingerprint(it))
        # Handed off again later: a new date, not the old one.
        with self.at(days=9):
            self.run_cli("handoff", "rb-0001", "--note", "n2")
        self.assertEqual(self.items()[0]["handed_at"], "2026-12-02T22:00:00+00:00")

    def test_list_shows_the_wait_and_filters_by_repo(self):
        self.add()
        self.run_cli("add", "--repo", "Other", "--title", "T2", "--why", "W",
                     "--step", "wsl|echo hi|prints hi", "--verify", "V")
        with self.at():
            self.run_cli("handoff", "rb-0001", "--note", "n")
        with self.at(hours=5):
            _, out, _ = self.run_cli("list")
            _, mine, _ = self.run_cli("list", "--repo", "cl")
            _, theirs, _ = self.run_cli("list", "--waiting", "--repo", "Other")
        lines = out.splitlines()
        self.assertEqual([ln.split()[:3] for ln in lines],
                         [["rb-0001", "open", "CL"], ["rb-0002", "open", "Other"]])
        self.assertTrue(lines[0].endswith("[waiting on agent: 5h]"), lines[0])
        self.assertNotIn("[", lines[1])
        self.assertEqual([ln.split()[0] for ln in mine.splitlines()], ["rb-0001"])
        self.assertEqual(theirs.strip(), "")

    def test_an_item_handed_off_before_dates_were_kept_says_so(self):
        self.add()
        self.run_cli("handoff", "rb-0001", "--note", "n")
        st = rblib.load(self.state)
        st["items"][0].pop("handed_at")
        rblib.save(st, self.state)
        _, out, _ = self.run_cli("list", "--waiting")
        self.assertTrue(out.strip().endswith("[waiting on agent: age unknown]"), out)


if __name__ == "__main__":
    unittest.main()


class StateFromEnv(unittest.TestCase):
    def test_script_honours_the_state_env(self):
        # process.py points the model's CLI calls at a non-default state this way.
        with tempfile.TemporaryDirectory() as d:
            st = Path(d) / "alt.json"
            s = rblib.empty_state()
            s["items"] = [{"id": "rb-0042", "repo": "CL", "title": "only-in-alt", "state": "open"}]
            rblib.save(s, st)
            r = subprocess.run(
                [sys.executable, str(Path(runbook.__file__)), "list"],
                capture_output=True, text=True, timeout=60,
                env=dict(os.environ, RUNBOOK_STATE=str(st), RUNBOOK_AGENT="tester"),
            )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("rb-0042", r.stdout)
