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


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [None, "secret-t"])
async def test_conflict_check_sends_identity_to_data_manager(
    monkeypatch: pytest.MonkeyPatch, token: str | None
) -> None:
    from api.routes import config as config_routes

    monkeypatch.delenv("DM_SERVICE_NAME", raising=False)
    if token:
        monkeypatch.setenv("DM_SERVICE_TOKEN", token)
    else:
        monkeypatch.delenv("DM_SERVICE_TOKEN", raising=False)
    seen: list[tuple[str, dict]] = []

    class FakeResponse:
        status_code = 404

    class FakeClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> "FakeClient":
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

        async def get(
            self, url: str, headers: dict[str, str] | None = None, **kwargs: object
        ) -> FakeResponse:
            seen.append((url, headers or {}))
            return FakeResponse()

    monkeypatch.setattr(config_routes.httpx, "AsyncClient", FakeClient)
    await config_routes.detect_cross_service_conflicts(
        "symbols", {"symbols": ["BTCUSDT"]}
    )

    dm_calls = [h for url, h in seen if "/api/v1/config/application" in url]
    assert len(dm_calls) == 1
    headers = dm_calls[0]
    # identity must not leak to other services
    assert all(not h for url, h in seen if "tradeengine" in url)
    assert headers["X-Petrosa-Service"] == "binance-data-extractor"
    assert headers.get("Authorization") == (f"Bearer {token}" if token else None)
