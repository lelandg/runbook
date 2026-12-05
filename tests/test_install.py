import os
import plistlib
import re
import shlex
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

import install
from install import Ctx, Result

ROOT = Path(__file__).resolve().parent.parent
NS = {"t": install.TASK_NS}
HEX64 = re.compile(r"[0-9a-f]{64}")
STEP = re.compile(r"^(exists|created|updated|skipped|removed|absent|kept|would-create|would-update|would-remove): ")
MUTATING = (("schtasks", "/create"), ("schtasks", "/delete"), ("launchctl", "bootstrap"),
            ("launchctl", "bootout"), ("systemctl", "enable"), ("systemctl", "daemon-reload"),
            ("systemctl", "restart"), ("systemctl", "disable"))


class FakeMachine:
    """schtasks, launchctl, systemctl, git and wsl.exe, with just enough state."""

    def __init__(self, systemd=True, wsl=False, excludes=""):
        self.tasks, self.loaded, self.calls, self.wsl_scripts = {}, set(), [], []
        self.enabled = False
        self.systemd, self.wsl, self.excludes = systemd, wsl, excludes

    def run(self, argv):
        self.calls.append(list(argv))
        tool = Path(argv[0]).name.lower().removesuffix(".exe")
        if tool == "schtasks":
            op, tn = argv[1], argv[argv.index("/tn") + 1]
            if op == "/query":
                return Result(0, self.tasks[tn]) if tn in self.tasks else Result(1, "", "ERROR: not found")
            if op == "/create":
                self.tasks[tn] = Path(argv[argv.index("/xml") + 1]).read_bytes().decode("utf-16")
                return Result(0, "SUCCESS")
            if op == "/delete":
                self.tasks.pop(tn, None)
            return Result(0, "")
        if tool == "launchctl":
            if argv[1] == "print":
                return Result(0 if argv[2].rsplit("/", 1)[1] in self.loaded else 113, "")
            if argv[1] == "bootstrap":
                self.loaded.add(Path(argv[3]).stem)
            if argv[1] == "bootout":
                self.loaded.discard(argv[2].rsplit("/", 1)[1])
            return Result(0, "")
        if tool == "systemctl":
            op = argv[2]
            if op == "show-environment":
                return Result(0 if self.systemd else 1, "")
            if op in ("is-enabled", "is-active"):
                return Result(0 if self.enabled else 1, "")
            if op == "enable":
                self.enabled = True
            if op == "disable":
                self.enabled = False
            return Result(0, "")
        if tool == "git":
            return Result(0, self.excludes + "\n") if self.excludes else Result(1, "")
        if tool == "wsl":
            if not self.wsl:
                return Result(1, "", "no wsl")
            if argv[1:3] == ["bash", "-lc"]:
                return Result(0, "")
            if argv[1:3] == ["bash", "-l"]:
                p = argv[3]  # /mnt/c/... back to C:/...
                script = Path(f"{p[5].upper()}:{p[6:]}").read_bytes()
                self.wsl_scripts.append(script)
                return Result(0 if b"set -e" in script else 1, "")  # checks fail, writes succeed
            return Result(1, "")
        return Result(127, "", "not found")

    def mutations(self):
        return [c for c in self.calls if any(Path(c[0]).name.lower().removesuffix(".exe") == t and m in c
                                             for t, m in MUTATING)]


class Base(unittest.TestCase):
    platform = "win32"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.home = self.tmp / "home"
        self.data = self.tmp / "data"
        self.machine = FakeMachine()

    def ctx(self, **kw):
        self.lines = []
        windows = self.platform == "win32"
        args = dict(
            code=Path("C:/Code/run book") if windows else Path("/opt/run book"),
            data=self.data, user=self.home, platform=self.platform,
            python="C:/Py/python.exe" if windows else "/usr/bin/python3",
            pythonw="C:/Py/pythonw.exe" if windows else None,
            uid=501, run=self.machine.run, out=self.lines.append, now=datetime(2026, 12, 5, 9, 30),
            environ={"PATH": "", "APPDATA": str(self.home / "AppData" / "Roaming"),
                     "USERNAME": "u", "USERDOMAIN": "D"},
        )
        args.update(kw)
        return Ctx(**args)

    def files(self):
        return sorted(p for p in self.tmp.rglob("*") if p.is_file())

    def step_tags(self):
        return [m.group(1) for m in (STEP.match(ln) for ln in self.lines) if m]


# --- artifacts ---------------------------------------------------------------


class TaskXml(unittest.TestCase):
    def parse(self, kind):
        xml = install.task_xml(kind, r"C:\Py 3\pythonw.exe", r"C:\Code\run book", r"D\u", "2026-12-05T00:00:00")
        self.assertTrue(xml.startswith('<?xml version="1.0" encoding="UTF-16"?>'))
        return ET.fromstring(xml.split("?>", 1)[1])

    def text(self, root, tag):
        return root.find(f".//t:{tag}", NS).text

    def test_server_task_is_its_own_watchdog(self):
        r = self.parse("server")
        self.assertEqual(self.text(r, "MultipleInstancesPolicy"), "IgnoreNew")  # the repeat is a no-op while it runs
        self.assertEqual(self.text(r, "ExecutionTimeLimit"), "PT0S")            # the default stops it after 72 h
        self.assertEqual(self.text(r, "Interval"), "PT5M")                      # the watchdog
        self.assertIsNone(r.find(".//t:Repetition/t:Duration", NS))             # repeats indefinitely
        self.assertEqual(self.text(r, "DisallowStartIfOnBatteries"), "false")
        self.assertEqual(self.text(r, "StopIfGoingOnBatteries"), "false")
        self.assertEqual(self.text(r, "StartWhenAvailable"), "true")
        self.assertEqual(self.text(r, "Command"), r'"C:\Py 3\pythonw.exe"')
        self.assertEqual(self.text(r, "Arguments"), r'"C:\Code\run book\server.py"')
        self.assertEqual(self.text(r, "WorkingDirectory"), r"C:\Code\run book")

    def test_tasks_run_as_the_user_without_a_password_or_elevation(self):
        for kind in ("server", "processor"):
            r = self.parse(kind)
            self.assertEqual(self.text(r, "LogonType"), "InteractiveToken")
            self.assertEqual(self.text(r, "RunLevel"), "LeastPrivilege")
            self.assertEqual(self.text(r, "UserId"), r"D\u")

    def test_processor_runs_hourly(self):
        r = self.parse("processor")
        self.assertEqual(self.text(r, "Interval"), "PT1H")
        self.assertEqual(self.text(r, "Arguments"), r'"C:\Code\run book\process.py" --reason hourly')

    def test_an_exported_task_compares_equal_to_the_generated_one(self):
        want = install.task_xml("server", r"C:\Py\pythonw.exe", r"C:\Code\rb", r"D\u", "2026-12-05T00:00:00")
        exported = f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.3" xmlns="{install.TASK_NS}">
  <Principals><Principal id="Author"><UserId>S-1-5-21-1</UserId><LogonType>InteractiveToken</LogonType></Principal></Principals>
  <Settings><DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries><StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <StartWhenAvailable>true</StartWhenAvailable></Settings>
  <Triggers><TimeTrigger><StartBoundary>2026-11-21T00:00:00-06:00</StartBoundary>
    <Repetition><Interval>PT5M</Interval></Repetition></TimeTrigger></Triggers>
  <Actions Context="Author"><Exec><Command>"c:\\py\\pythonw.exe"</Command>
    <Arguments>"C:\\Code\\rb\\server.py"</Arguments><WorkingDirectory>C:\\Code\\rb\\</WorkingDirectory></Exec></Actions>
</Task>"""
        self.assertEqual(install.task_fingerprint(exported), install.task_fingerprint(want))
        # an old task without the time limit (default 72 h) is out of date
        stale = exported.replace("<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>", "")
        self.assertNotEqual(install.task_fingerprint(stale), install.task_fingerprint(want))


class OtherArtifacts(unittest.TestCase):
    def test_launch_agents(self):
        agents = install.launch_agents("/usr/bin/python3", "/opt/rb", "/Users/u/rbdata")
        srv = agents["io.github.runbook.server"]
        self.assertIs(srv["KeepAlive"], True)
        self.assertIs(srv["RunAtLoad"], True)
        self.assertEqual(srv["ProgramArguments"], ["/usr/bin/python3", "/opt/rb/server.py"])
        self.assertEqual(srv["WorkingDirectory"], "/opt/rb")
        self.assertTrue(srv["StandardOutPath"].startswith("/Users/u/rbdata/logs/"))
        self.assertTrue(srv["StandardErrorPath"].startswith("/Users/u/rbdata/logs/"))
        proc = agents["io.github.runbook.processor"]
        self.assertEqual(proc["StartInterval"], 3600)
        self.assertEqual(proc["ProgramArguments"][1:], ["/opt/rb/process.py", "--reason", "hourly"])
        self.assertNotIn("KeepAlive", proc)
        self.assertEqual(plistlib.loads(plistlib.dumps(srv)), srv)

    def test_systemd_units(self):
        units = install.systemd_units("/usr/bin/python3", "/opt/run book")
        srv = units["runbook-server.service"]
        self.assertIn("Restart=always\n", srv)
        self.assertIn("RestartSec=5\n", srv)
        self.assertIn('ExecStart="/usr/bin/python3" "/opt/run book/server.py"\n', srv)
        self.assertIn("WorkingDirectory=/opt/run book\n", srv)
        self.assertIn("WantedBy=default.target", srv)
        self.assertIn("Type=oneshot\n", units["runbook-processor.service"])
        self.assertIn('"/opt/run book/process.py" --reason hourly', units["runbook-processor.service"])
        timer = units["runbook-processor.timer"]
        self.assertIn("OnCalendar=hourly\n", timer)
        self.assertIn("Persistent=true\n", timer)
        self.assertIn("WantedBy=timers.target", timer)

    def test_systemd_escapes_specifiers(self):
        units = install.systemd_units("/usr/bin/python3", "/opt/100%")
        self.assertIn('"/opt/100%%/server.py"', units["runbook-server.service"])

    def test_crontab_fallback(self):
        lines = install.crontab_lines("/usr/bin/python3", "/opt/rb", 9999)
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].startswith("@reboot ") and "server.py" in lines[0])
        self.assertTrue(lines[1].startswith("0 * * * * ") and "process.py' --reason hourly" in lines[1])
        self.assertTrue(lines[2].startswith("*/5 * * * * "))
        self.assertIn("('127.0.0.1',9999)", lines[2])       # starts the server only when the port is dead
        self.assertIn("|| (", lines[2])

    def test_posix_shim_quotes_spaces_and_single_quotes(self):
        shim = install.posix_shim("/usr/bin/python3", "/opt/run book's")
        self.assertTrue(shim.startswith("#!/bin/sh\n"))
        exec_line = shim.splitlines()[1]
        self.assertIn("'/opt/run book'\\''s/runbook.py'", exec_line)
        self.assertEqual(shlex.split(exec_line), ["exec", "/usr/bin/python3", "/opt/run book's/runbook.py", "$@"])
        self.assertTrue(exec_line.endswith(' "$@"'))

    def test_windows_shim(self):
        self.assertEqual(install.windows_shim(r"C:\Py 3\python.exe", r"D:\run book"),
                         '@"C:\\Py 3\\python.exe" "D:\\run book\\runbook.py" %*\r\n')

    def test_startup_launcher_only_runs_the_task(self):
        text = install.startup_launcher()
        self.assertIn('schtasks.exe /run /tn "Runbook\\Server"', text)
        self.assertNotIn("pythonw", text)
        self.assertNotIn("server.py", text)

    def test_hook_entry(self):
        e = install.hook_entry("/usr/bin/python3", "/opt/run book", windows=False)
        cmd = e["hooks"]["SessionStart"][0]["hooks"][0]
        self.assertEqual(cmd["type"], "command")
        self.assertEqual(shlex.split(cmd["command"]), ["/usr/bin/python3", "/opt/run book/queue_hook.py"])
        w = install.hook_entry(r"C:\Py\python.exe", r"D:\rb", windows=True)
        self.assertEqual(w["hooks"]["SessionStart"][0]["hooks"][0]["command"], '"C:/Py/python.exe" "D:/rb/queue_hook.py"')

    def test_wsl_path(self):
        self.assertEqual(install.to_wsl_path(r"D:\Documents\run book"), "/mnt/d/Documents/run book")
        self.assertEqual(install.to_wsl_path(r"\\wsl.localhost\Ubuntu\home\u\rb"), "/home/u/rb")


# --- runs --------------------------------------------------------------------


class RunMixin:
    def test_dry_run_changes_nothing(self):
        ctx = self.ctx(dry_run=True)
        install.install(ctx)
        self.assertEqual(self.files(), [])
        self.assertEqual(self.machine.mutations(), [])
        self.assertTrue(any(t.startswith("would-create") for t in self.step_tags()), self.lines)
        self.assertNotIn("created", self.step_tags())
        self.assertTrue(any("dry run: nothing changed" in ln for ln in self.lines))

    def test_second_run_reports_exists_for_everything(self):
        install.install(self.ctx())
        self.assertIn("created", self.step_tags())
        install.install(self.ctx())
        tags = set(self.step_tags())
        self.assertEqual(tags, {"exists"}, "\n".join(self.lines))
        self.assertTrue(any(ln.startswith("Summary: 0 created, 0 updated") for ln in self.lines))

    def test_token_is_64_hex_and_never_printed(self):
        install.install(self.ctx())
        out = "\n".join(self.lines)
        token = (self.data / ".token").read_text(encoding="utf-8")
        self.assertRegex(token, r"^[0-9a-f]{64}$")
        self.assertNotIn(token, out)
        self.assertIsNone(HEX64.search(out))
        if os.name == "posix":
            self.assertEqual((self.data / ".token").stat().st_mode & 0o777, 0o600)
        install.install(self.ctx())  # never rewritten
        self.assertEqual((self.data / ".token").read_text(encoding="utf-8"), token)

    def test_hook_is_printed_not_applied(self):
        install.install(self.ctx())
        out = "\n".join(self.lines)
        self.assertIn("SessionStart", out)
        self.assertIn("queue_hook.py", out)
        self.assertFalse((self.home / ".claude").exists())

    def test_uninstall_removes_what_it_created_but_not_the_token(self):
        install.install(self.ctx())
        token = (self.data / ".token").read_bytes()
        install.uninstall(self.ctx())
        self.assertIn("removed", self.step_tags())
        self.assertEqual((self.data / ".token").read_bytes(), token)
        left = [p for p in self.files() if p != self.data / ".token" and p.name != "ignore"]
        self.assertEqual(left, [])
        install.uninstall(self.ctx())
        self.assertNotIn("removed", self.step_tags())


class WindowsRun(RunMixin, Base):
    platform = "win32"

    def test_tasks_and_launcher(self):
        install.install(self.ctx())
        self.assertEqual(set(self.machine.tasks), {"Runbook\\Server", "Runbook\\Processor"})
        fp = install.task_fingerprint(self.machine.tasks["Runbook\\Server"])
        self.assertEqual(fp["Interval"], "PT5M")
        launcher = self.home / "AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup/runbook-server.cmd"
        self.assertEqual(launcher.read_bytes(), install.startup_launcher().encode())
        self.assertTrue((self.home / ".local/bin/runbook.cmd").exists())
        self.assertTrue(any("is not on your PATH" in ln for ln in self.lines))
        self.assertTrue(any('schtasks /run /tn "Runbook\\Server"' in ln for ln in self.lines))

    def test_a_changed_task_is_updated(self):
        install.install(self.ctx())
        install.install(self.ctx(pythonw="C:/Other/pythonw.exe"))
        self.assertIn("scheduled task Runbook\\Server", next(ln for ln in self.lines if ln.startswith("updated:")))

    def test_missing_pythonw_is_an_error(self):
        with self.assertRaises(install.InstallError):
            install.install(self.ctx(pythonw=None))

    def test_wsl_skipped_when_unavailable(self):
        install.install(self.ctx(wsl=True))
        self.assertTrue(any(ln.startswith("skipped: wsl (not available)") for ln in self.lines))

    @unittest.skipUnless(os.name == "nt", "WSL temp-script paths are Windows paths")
    def test_wsl_scripts_are_lf_only_files_and_write_safely(self):
        self.machine.wsl = True
        install.install(self.ctx(wsl=True))
        scripts = self.machine.wsl_scripts
        self.assertTrue(scripts)
        for s in scripts:
            self.assertNotIn(b"\r", s)
        write = next(s.decode() for s in scripts if b"mv -f" in s)
        # a failed write never reaches mv, and the temp file is per run
        self.assertTrue(write.startswith("set -e\nmkdir -p ~/.local/bin\ntmp=$(mktemp ~/.local/bin/.runbook.XXXXXX)\n"))
        self.assertIn("trap 'rm -f \"$tmp\"' EXIT", write)
        self.assertIn("exec python3 '/mnt/c/Code/run book/runbook.py' \"$@\"", write)


class MacRun(RunMixin, Base):
    platform = "darwin"

    def test_agents_written_and_loaded(self):
        install.install(self.ctx())
        d = self.home / "Library/LaunchAgents"
        srv = plistlib.loads((d / "io.github.runbook.server.plist").read_bytes())
        self.assertIs(srv["KeepAlive"], True)
        self.assertEqual(self.machine.loaded, {"io.github.runbook.server", "io.github.runbook.processor"})
        self.assertIn(["launchctl", "bootstrap", "gui/501", str(d / "io.github.runbook.server.plist")],
                      self.machine.calls)
        shim = (self.home / ".local/bin/runbook").read_text()
        self.assertIn("'/opt/run book/runbook.py'", shim)

    def test_an_unloaded_agent_is_loaded_again(self):
        install.install(self.ctx())
        self.machine.loaded.clear()
        install.install(self.ctx())
        self.assertEqual(sum(1 for t in self.step_tags() if t == "updated"), 2)


class LinuxRun(RunMixin, Base):
    platform = "linux"

    def test_units_enabled(self):
        install.install(self.ctx())
        d = self.home / ".config/systemd/user"
        self.assertEqual(sorted(p.name for p in d.iterdir()),
                         ["runbook-processor.service", "runbook-processor.timer", "runbook-server.service"])
        self.assertIn(["systemctl", "--user", "enable", "--now", "runbook-server.service", "runbook-processor.timer"],
                      self.machine.calls)

    def test_without_systemd_prints_crontab_lines(self):
        self.machine.systemd = False
        install.install(self.ctx())
        self.assertTrue(any(ln.startswith("skipped: systemd user manager not available") for ln in self.lines))
        self.assertTrue(any(ln.strip().startswith("@reboot ") for ln in self.lines))
        self.assertTrue(any(ln.strip().startswith("*/5 ") for ln in self.lines))
        self.assertFalse((self.home / ".config/systemd").exists())
        self.assertFalse(any(c[0] == "crontab" for c in self.machine.calls))

    def test_git_ignore_uses_core_excludes_file_and_keeps_content(self):
        self.machine.excludes = "~/.gitignore_global"
        f = self.home / ".gitignore_global"
        f.parent.mkdir(parents=True)
        f.write_text("*.log", encoding="utf-8")
        install.install(self.ctx())
        self.assertEqual(f.read_text(encoding="utf-8"), "*.log\n.runbook/\n")
        install.install(self.ctx())
        self.assertEqual(f.read_text(encoding="utf-8"), "*.log\n.runbook/\n")


class ScriptText(unittest.TestCase):
    def test_the_service_is_started_by_the_scheduler_only(self):
        # A server started from a shell is closed with that shell's app (the page went
        # down on 2026-11-18 and 2026-11-20 that way). Nothing here may start it directly.
        for name in ("install.py", "README.md"):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"(?im)^\s*(print\(\s*['\"]\s*)?start-process\b.*server", text), name)
        text = (ROOT / "install.py").read_text(encoding="utf-8")
        self.assertNotIn("Popen", text)
        self.assertNotIn("alias runbook=", text)
        self.assertFalse((ROOT / "install.ps1").exists())


if __name__ == "__main__":
    unittest.main()
