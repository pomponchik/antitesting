import os
from pathlib import Path

import pytest

pytest_plugins = ('pytester',)


@pytest.fixture
def project(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> pytest.Pytester:
    monkeypatch.setenv('PYTHONPATH', str(Path(__file__).resolve().parents[1]), prepend=os.pathsep)
    monkeypatch.setenv('PYTEST_DISABLE_PLUGIN_AUTOLOAD', '1')
    monkeypatch.delenv('PYTEST_PLUGINS', raising=False)
    pytester.plugins.append('antitesting.plugin')
    pytester.makeini('[pytest]')
    return pytester
