import importlib
import sys

import pytest


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    """Fresh APPLYPILOT_DIR with all applypilot modules reloaded against it."""
    monkeypatch.setenv("APPLYPILOT_DIR", str(tmp_path))
    for name in [m for m in sys.modules if m.startswith("applypilot")]:
        del sys.modules[name]
    importlib.import_module("applypilot.config")
    yield tmp_path
