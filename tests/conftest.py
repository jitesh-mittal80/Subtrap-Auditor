"""Shared pytest fixtures for the API test modules."""
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import helpers  # noqa: E402


@pytest.fixture
def client(tmp_path):
    with TestClient(helpers.build_app(tmp_path)) as c:
        c.headers.update(helpers.auth_headers(c))
        yield c
