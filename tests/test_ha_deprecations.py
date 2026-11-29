"""The integration must not use Home Assistant names HA has deprecated.

HA logs a warning naming the integration when a deprecated alias or constant
is used. A module-level import does that once, at import time, before any
test runs, so each module is imported here in a fresh interpreter.
"""

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

_IMPORT_EVERY_MODULE = """
import importlib, logging, pkgutil, sys
logging.basicConfig(level=logging.WARNING, stream=sys.stdout, format="%(message)s")
import custom_components.securitas as package
for module in pkgutil.walk_packages(package.__path__, package.__name__ + "."):
    if ".examples" not in module.name:
        importlib.import_module(module.name)
"""


def test_importing_the_integration_uses_no_deprecated_ha_name():
    result = subprocess.run(
        [sys.executable, "-c", _IMPORT_EVERY_MODULE],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    reports = [line for line in result.stdout.splitlines() if "deprecated" in line]
    assert not reports, "\n".join(reports)
