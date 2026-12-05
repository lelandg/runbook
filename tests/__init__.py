"""Test package setup: every test runs against a throwaway home, never real data.

RUNBOOK_HOME is set before any test module imports rblib, so rblib.STATE and the
config the code reads point here. The config lists one repo kept off the runbook,
which the excluded-repo tests rely on.
"""
import atexit
import json
import os
import shutil
import tempfile
from pathlib import Path

_HOME = Path(tempfile.mkdtemp(prefix="runbook-test-home-"))
(_HOME / "config.json").write_text(json.dumps({"excluded_repos": ["OnHoldRepo"]}), encoding="utf-8")
os.environ["RUNBOOK_HOME"] = str(_HOME)
# The checkout's own config.json (gitignored, the developer's) must not reach the tests.
os.environ["RUNBOOK_CONFIG"] = str(_HOME / "no-code-config.json")
atexit.register(shutil.rmtree, _HOME, True)
