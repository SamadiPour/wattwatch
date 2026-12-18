"""Fixtures for the Home Assistant integration tests.

These run only where Home Assistant and pytest-homeassistant-custom-component are installed (a separate
virtualenv on Python 3.13+, see docs/development.md); elsewhere the directory is skipped.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

try:
    import pytest_homeassistant_custom_component  # noqa: F401
except ImportError:
    collect_ignore_glob = ["test_*.py"]
else:
    ROOT = Path(__file__).resolve().parents[2]
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))  # makes custom_components importable

    @pytest.fixture(autouse=True)
    def auto_enable_custom_integrations(enable_custom_integrations: None) -> Iterator[None]:
        yield

    @pytest.fixture(autouse=True)
    def local_sockets(socket_enabled: None) -> Iterator[None]:
        """The stick server and the fake stick talk over 127.0.0.1."""
        yield
