"""Canonical data-manager service identity (petrosa-data-manager#895)."""

import importlib
from collections.abc import Callable, Iterator
from types import ModuleType

import pytest

import constants


@pytest.fixture
def reload_constants(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[..., ModuleType]]:
    def _reload(**env: str) -> ModuleType:
        for key in ("DM_SERVICE_NAME", "DM_SERVICE_TOKEN"):
            monkeypatch.delenv(key, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        return importlib.reload(constants)

    yield _reload
    monkeypatch.undo()
    importlib.reload(constants)


def test_unset_env_uses_canonical_name(
    reload_constants: Callable[..., ModuleType],
) -> None:
    module = reload_constants()
    assert module.DATA_MANAGER_SERVICE_NAME == "binance-data-extractor"
    assert module.get_data_manager_headers() == {
        "X-Petrosa-Service": "binance-data-extractor"
    }


def test_explicit_env_wins(reload_constants: Callable[..., ModuleType]) -> None:
    module = reload_constants(DM_SERVICE_NAME="custom-name")
    assert module.DATA_MANAGER_SERVICE_NAME == "custom-name"
    assert module.get_data_manager_headers()["X-Petrosa-Service"] == "custom-name"


def test_authorization_only_when_token_set(
    reload_constants: Callable[..., ModuleType],
) -> None:
    module = reload_constants()
    assert "Authorization" not in module.get_data_manager_headers()
    module = reload_constants(DM_SERVICE_TOKEN="t")
    assert module.get_data_manager_headers()["Authorization"] == "Bearer t"
