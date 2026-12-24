"""tests/integration/conftest.py must not replace importable modules in sys.modules.

Its pytest_configure runs for the whole session whenever tests/ is collected, so a
MagicMock it leaves in sys.modules is what every other test file imports. A shared
mock JarvisLogger broke ~70 wake/voice-listener tests in the full run only.
"""

import importlib
from unittest.mock import MagicMock

import pytest


@pytest.mark.parametrize(
    "name",
    ["db", "services.secret_service", "jarvis_log_client", "repositories.command_data_repository"],
)
def test_importable_module_is_not_stubbed(name):
    assert not isinstance(importlib.import_module(name), MagicMock)
