"""Run the existing fresh-volume proof with labels owned by the smoke driver."""
import importlib
from pathlib import Path
import runpy
import sys
from unittest.mock import patch

# Select the shipped package before the test module can prepend the checkout to sys.path.
importlib.import_module('chronicle_ops')
import test_restore_schemas

FreshVolumeRestoreTests = test_restore_schemas.FreshVolumeRestoreTests
FreshVolumeRestoreTests.network_options += ('--label', 'com.docker.compose.project=' + sys.argv[1])
with patch.object(test_restore_schemas, 'postgres_image', return_value=sys.argv[2]):
    sys.argv = [str(Path(__file__).resolve().parents[1] / 'selfhost-py/run_suite.py'),
                'test_restore_schemas.FreshVolumeRestoreTests']
    runpy.run_path(sys.argv[0], run_name='__main__')
