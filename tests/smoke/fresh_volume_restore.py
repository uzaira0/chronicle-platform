"""Run the existing fresh-volume proof with labels owned by the smoke driver."""
import importlib
import runpy
import sys
from pathlib import Path
from unittest.mock import patch

# Select the shipped package before the test module can prepend the checkout to sys.path.
importlib.import_module('chronicle_ops')
import test_restore_schemas

suites = (test_restore_schemas.FreshVolumeRestoreTests, test_restore_schemas.FreshSensorRestoreTests)
for suite in suites:
    suite.network_options += ('--label', 'com.docker.compose.project=' + sys.argv[1])
with patch.object(test_restore_schemas, 'postgres_image', return_value=sys.argv[2]):
    sys.argv = [str(Path(__file__).resolve().parents[1] / 'selfhost-py/run_suite.py'),
                *(f'test_restore_schemas.{suite.__name__}' for suite in suites)]
    runpy.run_path(sys.argv[0], run_name='__main__')
