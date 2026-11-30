"""The integration must not use Home Assistant names HA has deprecated.

HA logs a warning naming the integration when a deprecated alias or constant
is used. A module-level import does that once, at import time. The suite-wide
guard sees that only for modules that conftest.py or a collected test file
imports, so every module is imported here in a fresh interpreter.
"""

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

_IMPORT_EVERY_MODULE = """
import importlib, json, logging, pkgutil
from tests.ha_deprecation_guard import HaDeprecationReports
guard = HaDeprecationReports()
logging.getLogger().addHandler(guard)
import custom_components.securitas as package
for module in pkgutil.walk_packages(package.__path__, package.__name__ + "."):
    if ".examples" not in module.name:
        importlib.import_module(module.name)
print(json.dumps(guard.drain()))
"""


def test_importing_the_integration_uses_no_deprecated_ha_name():
    result = subprocess.run(
        [sys.executable, "-c", _IMPORT_EVERY_MODULE],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    reports = json.loads(result.stdout.splitlines()[-1])
    assert not reports, "\n".join(reports)
