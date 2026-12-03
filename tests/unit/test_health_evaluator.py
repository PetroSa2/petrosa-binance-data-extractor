"""Unit tests for DataExtractorHealthEvaluator (#259, P2.7 AC2)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from petrosa_otel.evaluators import ConsecutiveSamplesHysteresis
from petrosa_otel.evaluators.publisher import (
    EVALUATOR_SUBJECT_TEMPLATE,
    NatsVerdictPublisher,
)

from evaluators import (
    DataExtractorHealthEvaluator,
    build_data_extractor_health_evaluator,
)
from evaluators.health_evaluator import (
    NATS_LATENCY_BUCKETS,
    NATS_MESSAGE_SIZE_BUCKETS,
)


class FakeClock:
    def __init__(self, start: datetime) -> None:
        self._t = start

    def __call__(self) -> datetime:
        return self._t

    def advance(self, seconds: float) -> None:
        self._t = self._t + timedelta(seconds=seconds)


class FakeNats:
    def __init__(self) -> None:
        self.messages: list[tuple[str, bytes]] = []

    async def publish(self, subject: str, payload: bytes) -> None:
        self.messages.append((subject, payload))


def test_nats_metric_contract_exports_real_metrics(monkeypatch):
    reader = InMemoryMetricReader()
    monkeypatch.setattr(
        "evaluators.health_evaluator.get_meter",
        lambda _: MeterProvider(metric_readers=[reader]).get_meter("test"),
    )
    ev = DataExtractorHealthEvaluator()

    async def exercise():
        await ev._on_nats_message(
            type(
                "Msg",
                (),
                {
                    "subject": "qa.extraction",
                    "data": b'{"event_type":"extraction_completed","success":true}',
                },
            )()
        )
        await ev._on_nats_message(
            type("Msg", (), {"subject": "binance.extraction", "data": b"not-json"})()
        )

    import asyncio

    asyncio.run(exercise())
    data = reader.get_metrics_data()
    points = {
        m.name: m for s in data.resource_metrics for m in s.scope_metrics[0].metrics
    }
    assert set(points) >= {
        "petrosa_nats_message_size_bytes",
        "petrosa_nats_consumer_latency_seconds",
    }
    for metric in points.values():
        assert metric.data.data_points
        assert set(metric.data.data_points[0].attributes) == {
            "environment",
            "service",
            "nats_subject_family",
        }
    assert tuple(
        points["petrosa_nats_message_size_bytes"].data.data_points[0].explicit_bounds
    ) == (256, 1024, 4096, 16384, 65536, 262144, 1048576)
    assert tuple(
        points["petrosa_nats_consumer_latency_seconds"]
        .data.data_points[0]
        .explicit_bounds
    ) == (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5)
    size_attrs = [
        p.attributes for p in points["petrosa_nats_message_size_bytes"].data.data_points
    ]
    assert {a["nats_subject_family"] for a in size_attrs} == {"qa", "production"}
    assert {a["environment"] for a in size_attrs} == {"production"}
    assert {a["service"] for a in size_attrs} == {"petrosa-data-extractor-api"}


@pytest.mark.asyncio
async def test_processing_error_propagates_and_latency_is_recorded(monkeypatch):
    reader = InMemoryMetricReader()
    monkeypatch.setattr(
        "evaluators.health_evaluator.get_meter",
        lambda _: MeterProvider(metric_readers=[reader]).get_meter("test"),
    )
    ev = DataExtractorHealthEvaluator()
    ev.record_completion = lambda _: (_ for _ in ()).throw(AttributeError("bug"))
    msg = type(
        "Msg",
        (),
        {"subject": "qa.extraction", "data": b'{"event_type":"extraction_completed"}'},
    )()
    with pytest.raises(AttributeError) as err:
        await ev._on_nats_message(msg)
    assert "bug" in str(err.value)
    data = reader.get_metrics_data()
    metric = next(
        m
        for s in data.resource_metrics
        for m in s.scope_metrics[0].metrics
        if m.name == "petrosa_nats_consumer_latency_seconds"
    )
    assert metric.data.data_points


@pytest.mark.asyncio
async def test_latency_includes_record_completion_time(monkeypatch):
    reader = InMemoryMetricReader()
    monkeypatch.setattr(
        "evaluators.health_evaluator.get_meter",
        lambda _: MeterProvider(metric_readers=[reader]).get_meter("test"),
    )
    clock = [10.0]
    monkeypatch.setattr(
        "evaluators.health_evaluator.time.perf_counter", lambda: clock[0]
    )
    ev = DataExtractorHealthEvaluator()
    ev.record_completion = lambda _: clock.__setitem__(0, clock[0] + 0.25)
    msg = type(
        "Msg",
        (),
        {"subject": "qa.extraction", "data": b'{"event_type":"extraction_completed"}'},
    )()
    await ev._on_nats_message(msg)
    data = reader.get_metrics_data()
    metric = next(
        m
        for s in data.resource_metrics
        for m in s.scope_metrics[0].metrics
        if m.name == "petrosa_nats_consumer_latency_seconds"
    )
    assert metric.data.data_points[0].sum == pytest.approx(0.25)


def test_invalid_deployment_tier_fails_startup(monkeypatch):
    monkeypatch.setattr("evaluators.health_evaluator.DEPLOYMENT_TIER", "staging")
    with pytest.raises(ValueError) as err:
        DataExtractorHealthEvaluator()
    assert "DEPLOYMENT_TIER" in str(err.value)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(datetime(2026, 5, 28, 0, 0, 0, tzinfo=UTC))


def _make(
    clock, *, publisher=None, n: int = 1, **kwargs
) -> DataExtractorHealthEvaluator:
    return DataExtractorHealthEvaluator(
        publisher=publisher,
        hysteresis=ConsecutiveSamplesHysteresis(n=n),
        time_source=clock,
        **kwargs,
    )


def _completion(*, success: bool = True, errors: list | None = None) -> dict:
    return {
        "event_type": "extraction_completed",
        "extraction_type": "klines",
        "symbol": "BTCUSDT",
        "period": "15m",
        "success": success,
        "errors": errors or [],
    }


@pytest.mark.asyncio
async def test_no_completions_observed_is_unknown(clock):
    ev = _make(clock)
    verdict, reason = await ev.evaluate()
    assert verdict == "unknown"
    assert "no extraction completions" in reason.lower()


@pytest.mark.asyncio
async def test_healthy_when_recent_successful_completions(clock):
    ev = _make(clock)
    for _ in range(5):
        ev.record_completion(_completion(success=True))
        clock.advance(30)
    verdict, reason = await ev.evaluate()
    assert verdict == "healthy"
    assert "5 completions" in reason


@pytest.mark.asyncio
async def test_unhealthy_when_all_completions_failed(clock):
    ev = _make(clock)
    for _ in range(3):
        ev.record_completion(_completion(success=False, errors=["http 500"]))
        clock.advance(60)
    verdict, reason = await ev.evaluate()
    assert verdict == "unhealthy"
    assert "no successful extraction" in reason


@pytest.mark.asyncio
async def test_unhealthy_when_last_success_exceeds_silence_threshold(clock):
    ev = _make(clock, silence_threshold_s=300)
    ev.record_completion(_completion(success=True))
    clock.advance(400)  # > 5 min silence threshold
    verdict, reason = await ev.evaluate()
    assert verdict == "unhealthy"
    assert "last successful extraction" in reason


@pytest.mark.asyncio
async def test_unhealthy_on_429_pressure_above_threshold(clock):
    ev = _make(
        clock,
        rate_limit_ratio_threshold=0.5,
        min_completions_for_rate_check=4,
    )
    # Establish a recent success first so the silence check stays healthy.
    ev.record_completion(_completion(success=True))
    clock.advance(10)
    # Then five rate-limited failures.
    for _ in range(5):
        ev.record_completion(
            _completion(success=False, errors=["binance: 429 too many requests"])
        )
        clock.advance(10)
    verdict, reason = await ev.evaluate()
    assert verdict == "unhealthy"
    assert "429 pressure" in reason


@pytest.mark.asyncio
async def test_low_volume_429_does_not_trip_rate_check(clock):
    ev = _make(
        clock,
        rate_limit_ratio_threshold=0.5,
        min_completions_for_rate_check=4,
    )
    ev.record_completion(_completion(success=True))
    clock.advance(10)
    # Two rate-limited failures — below the min-volume guard (4).
    ev.record_completion(_completion(success=False, errors=["429"]))
    ev.record_completion(_completion(success=False, errors=["429"]))
    verdict, _ = await ev.evaluate()
    assert verdict == "healthy"


@pytest.mark.asyncio
async def test_window_prunes_old_completions(clock):
    ev = _make(clock, window=timedelta(seconds=60))
    ev.record_completion(_completion(success=True))
    clock.advance(120)  # past the 60s window
    # Inside-window event keeps the window non-empty.
    ev.record_completion(_completion(success=True))
    verdict, reason = await ev.evaluate()
    assert verdict == "healthy"
    # Only the recent completion should be counted.
    assert "1 completions" in reason


@pytest.mark.asyncio
async def test_on_nats_message_records_completion(clock):
    ev = _make(clock)

    class _Msg:
        def __init__(self, payload: dict) -> None:
            self.data = json.dumps(payload).encode()

    await ev._on_nats_message(_Msg(_completion(success=True)))
    await ev._on_nats_message(
        _Msg({"event_type": "something_else", "success": True})
    )  # ignored

    verdict, reason = await ev.evaluate()
    assert verdict == "healthy"
    assert "1 completions" in reason


@pytest.mark.asyncio
async def test_on_nats_message_ignores_malformed(clock):
    ev = _make(clock)

    class _BadMsg:
        data = b"not-json"

    await ev._on_nats_message(_BadMsg())  # must not raise
    verdict, _ = await ev.evaluate()
    assert verdict == "unknown"  # no completions recorded


@pytest.mark.asyncio
async def test_publishes_on_data_extractor_subject(clock):
    nats = FakeNats()
    ev = _make(clock, publisher=NatsVerdictPublisher(nats_client=nats), n=1)

    # First tick: no completions yet → unknown.
    await ev.tick()
    # Second tick: one successful completion → healthy.
    ev.record_completion(_completion(success=True))
    await ev.tick()

    assert nats.messages, "evaluator did not publish"
    subject, payload = nats.messages[-1]
    assert subject == "evaluator.data-extractor.verdict"
    assert subject == EVALUATOR_SUBJECT_TEMPLATE.format(subsystem="data-extractor")
    body = json.loads(payload.decode())
    assert body["subsystem"] == "data-extractor"
    assert body["verdict"] == "healthy"


@pytest.mark.asyncio
async def test_hysteresis_suppresses_single_flap(clock):
    ev = _make(clock, n=3, silence_threshold_s=120)
    # Commit healthy with 3 consecutive samples.
    for _ in range(3):
        ev.record_completion(_completion(success=True))
        v = await ev.tick()
    assert v.verdict == "healthy"

    # One silent tick (advance past silence threshold) — n=3 must keep healthy.
    clock.advance(200)
    v = await ev.tick()
    assert v.verdict == "healthy"


def test_build_returns_none_when_nats_disabled():
    assert build_data_extractor_health_evaluator(nats_servers=None) is None
    assert build_data_extractor_health_evaluator(nats_servers="") is None


@pytest.mark.asyncio
async def test_start_stop_emit_loop_publishes(clock):
    """The emit loop runs, publishes at least once, and stop() cancels it."""
    nats = FakeNats()
    ev = _make(
        clock,
        publisher=NatsVerdictPublisher(nats_client=nats),
        n=1,
    )
    # Tighter cadence so the test runs quickly.
    ev._emit_interval_s = 0.01
    await ev.start_emit_loop()
    await ev.start_emit_loop()  # idempotent

    import asyncio

    await asyncio.sleep(0.05)
    await ev.stop_emit_loop()
    await ev.stop_emit_loop()  # idempotent

    assert nats.messages, "emit loop did not publish"
    subject, _ = nats.messages[-1]
    assert subject == "evaluator.data-extractor.verdict"


@pytest.mark.asyncio
async def test_build_factory_handles_nats_connect_failure(monkeypatch):
    """A failing `nats.connect` must degrade the evaluator gracefully."""
    import evaluators.health_evaluator as he

    class _FailingNats:
        async def connect(self, *args, **kwargs):
            raise RuntimeError("connection refused")

    monkeypatch.setattr(he, "nats", _FailingNats())

    ev = build_data_extractor_health_evaluator(nats_servers="nats://nowhere:4222")
    assert ev is not None
    # start() must NOT raise even though connect failed.
    await ev.start()
    # The publisher should remain unset and no emit task should be running
    # since the wrapper only starts the loop on successful connect — but if
    # the wrapper started a loop, stop() still cleans up.
    await ev.stop()


@pytest.mark.asyncio
async def test_build_factory_subscribes_and_publishes_through_owned_client(monkeypatch):
    """The full happy path: build → start → ingest → stop, all via the factory."""
    import evaluators.health_evaluator as he

    published: list[tuple[str, bytes]] = []
    captured: dict[str, Any] = {}

    class _FakeSub:
        async def unsubscribe(self):
            captured["unsubscribed"] = True

    class _FakeClient:
        is_connected = True

        async def publish(self, subject: str, payload: bytes) -> None:
            published.append((subject, payload))

        async def subscribe(self, subject: str, cb):
            captured["subject"] = subject
            captured["cb"] = cb
            return _FakeSub()

        async def close(self) -> None:
            captured["closed"] = True

    class _FakeNatsModule:
        async def connect(self, *args, **kwargs):
            return _FakeClient()

    monkeypatch.setattr(he, "nats", _FakeNatsModule())

    ev = build_data_extractor_health_evaluator(nats_servers="nats://stub:4222")
    assert ev is not None
    ev._emit_interval_s = 0.01

    await ev.start()
    # Subscription was registered on the right subject and a publisher attached.
    assert captured["subject"] == he.COMPLETION_SUBJECT_DEFAULT
    assert ev._publisher is not None

    # Deliver one completion message through the actual subscription callback.
    class _Msg:
        data = json.dumps(_completion(success=True)).encode()

    await captured["cb"](_Msg())

    import asyncio

    await asyncio.sleep(0.05)
    await ev.stop()

    assert published, "evaluator did not publish through the owned NATS client"
    assert published[-1][0] == "evaluator.data-extractor.verdict"
    assert captured.get("unsubscribed") is True
    assert captured.get("closed") is True
