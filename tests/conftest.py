import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import pytest


@pytest.fixture(autouse=True)
def _short_request_gap(monkeypatch):
    """The real pause between requests to the stick is seconds; tests that are not about it run without it."""
    try:
        from wattwatch.transports import link
    except ImportError:  # the Home Assistant tests run without the package
        return
    monkeypatch.setattr(link, "REQUEST_GAP", 0.0)
