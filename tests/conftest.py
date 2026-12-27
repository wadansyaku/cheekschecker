import sys
from pathlib import Path

import pytest
import requests


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def block_live_requests(monkeypatch):
    """Automated tests must never contact a calendar, webhook or other HTTP service."""

    def unexpected_request(*args, **kwargs):
        pytest.fail("Unexpected network request. Stub the transport in this test.")

    monkeypatch.setattr(requests.sessions.Session, "request", unexpected_request)
