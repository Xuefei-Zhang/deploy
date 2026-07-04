"""pytest fixtures shared across all test files."""
import os
import sys
import tempfile
import json

import pytest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SCRIPT_DIR)


@pytest.fixture()
def tmp_dir():
    """Temporary directory that gets cleaned up after the test."""
    with tempfile.TemporaryDirectory() as d:
        yield d


@pytest.fixture()
def write_json(tmp_dir):
    """Write a JSON file and return its absolute path."""
    def _write(name, data):
        path = os.path.join(tmp_dir, name)
        with open(path, "w") as f:
            json.dump(data, f)
        return path
    return _write


@pytest.fixture()
def write_text(tmp_dir):
    """Write a text file and return its absolute path."""
    def _write(name, content):
        path = os.path.join(tmp_dir, name)
        with open(path, "w") as f:
            f.write(content)
        return path
    return _write


@pytest.fixture()
def add_core_to_path():
    """Ensure core/ is on sys.path when importing from backend_detect etc."""
    core_dir = os.path.join(PROJECT_DIR, "core")
    if core_dir not in sys.path:
        sys.path.insert(0, core_dir)
    yield
    # cleanup: remove if we added it
    try:
        sys.path.remove(core_dir)
    except ValueError:
        pass


@pytest.fixture()
def add_proxy_dir_to_path():
    """Ensure proxy-switch/ is on sys.path for cc-switch-proxy imports."""
    if PROJECT_DIR not in sys.path:
        sys.path.insert(0, PROJECT_DIR)
    yield
    try:
        sys.path.remove(PROJECT_DIR)
    except ValueError:
        pass
