"""Run the executable examples with the normal unittest discovery command."""
import doctest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from constellation_installer import common, installation, removal, utils
from constellation_installer.actions import base, configuration, local, managed, verification


def load_tests(loader, tests, pattern):
    for module in (base, local, managed, configuration, verification,
                   common, installation, removal, utils):
        tests.addTests(doctest.DocTestSuite(module))
    return tests
