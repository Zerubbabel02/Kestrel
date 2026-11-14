"""Shared test setup."""

import asyncio
import inspect
from pathlib import Path

import pytest

SAMPLES = Path(__file__).parent / "samples"


def pytest_pyfunc_call(pyfuncitem):
    """Let a test be written as `async def test_...`: run it inside an event loop.

    This is the small part of the pytest-asyncio plugin that these tests need,
    which saves installing the plugin.
    """
    if not inspect.iscoroutinefunction(pyfuncitem.obj):
        return None
    arguments = {name: pyfuncitem.funcargs[name] for name in pyfuncitem._fixtureinfo.argnames}
    asyncio.run(pyfuncitem.obj(**arguments))
    return True


@pytest.fixture
def sample():
    """Load a real channel post from tests/samples/ by file name."""
    def load(name: str) -> str:
        return (SAMPLES / name).read_text(encoding="utf-8")
    return load
