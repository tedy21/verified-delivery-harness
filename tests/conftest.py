"""Every test is labelled with the verification level it can support (plan B.9).

  unit              tests/unit, tests/failure   L0: code in-process, real SQLite, real process kills
  mock_integration  tests/integration           L1: real HTTP + MCP, but against OUR mocks
                                                (mocks/simhours_driver.py, mocks/fake_world.py)
  simhours_contract tests/contract              L2/L3: against the real Sim Hours service. None exist
                                                yet: they need registration, a public https endpoint
                                                and the official contract (BLOCKERS D1, D2, D3, CT-*)

Run one level with e.g. `uv run pytest -m mock_integration`. No L0/L1 result may be cited as evidence
of Sim Hours compatibility.
"""

from pathlib import Path

import pytest

_BY_DIR = {"unit": "unit", "failure": "unit", "integration": "mock_integration", "contract": "simhours_contract"}


def pytest_configure(config: pytest.Config) -> None:
    for name in sorted(set(_BY_DIR.values())):
        config.addinivalue_line("markers", f"{name}: verification level, see tests/conftest.py")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        parts = Path(str(item.fspath)).parts
        for d, marker in _BY_DIR.items():
            if d in parts:
                item.add_marker(getattr(pytest.mark, marker))
