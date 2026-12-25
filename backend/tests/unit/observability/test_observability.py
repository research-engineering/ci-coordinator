from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import Counter as Counts
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from functools import partial
from inspect import getsource
from io import StringIO
from pathlib import Path
from threading import Barrier
from typing import Any, Literal, cast, get_args

import pytest
from _pytest.logging import LogCaptureHandler, catching_logs
from prometheus_client import Counter
from prometheus_support import SampleKey, prometheus_samples
from ruamel.yaml import YAML
from starlette.routing import Route
from starlette.types import Message, Receive, Scope, Send

from ci_coordinator.app.capacity_planning import CapacityWithheldReason
from ci_coordinator.app.config_management import ConfigActivationState
from ci_coordinator.integrations.github.contracts import GitHubOperation
from ci_coordinator.observability import (
    BackgroundHealth,
    BackgroundHealthState,
    DependencyReadiness,
    HttpRequestObservationMiddleware,
    RuntimeDiagnosticObserver,
    RuntimeMetrics,
    StructuredEventLogger,
    assess_readiness,
    health,
    redacted_log_event,
    runtime_metrics,
    scope_request_observation,
)
from ci_coordinator.observability import logging as event_logging
from ci_coordinator.observability.readiness import DATABASE_READINESS_REASONS
from ci_coordinator.observability.runtime_metrics import (
    CI_ECONOMICS_COLLECTION_METRIC_OUTCOMES,
    CiEconomicsCollectionItemMetricOutcome,
)
from ci_coordinator.repo_context import dependency_graph, diff_builder, planning_input
from ci_coordinator.runner_capacity.optimizer import CapacityFallbackReason

_REPOSITORY_ROOT = Path(__file__).resolve().parents[4]
_ACTIVATION_STATES = (
    "applied",
    "attestation_invalid",
    "coverage_reducing",
    "coverage_unproven",
    "duplicate",
    "forbidden",
    "legacy_new_operation_unsupported",
    "operation_conflict",
    "revision_conflict",
    "target_unavailable",
    "unavailable",
)
_HISTORY_FAILURE_BASELINES: dict[SampleKey, float] = {
    **{
        ("ci_coordinator_ci_history_items_total", (("lane", lane), ("outcome", outcome))): 0
        for lane in ("backfill", "discovery", "recent", "repair")
        for outcome in ("store_unavailable", "unexpected_error")
    },
    **{
        (
            "ci_coordinator_ci_history_provider_results_total",
            (("lane", lane), ("outcome", outcome)),
        ): 0
        for lane in ("backfill", "discovery", "recent", "repair")
        for outcome in (
            "access_unavailable",
            "timed_out",
            "provider_unavailable",
            "provider_binding_mismatch",
            "provider_malformed",
            "provider_incomplete",
            "provider_unstable",
        )
    },
    **{
        ("ci_coordinator_ci_history_delivery_outcomes_total", (("outcome", outcome),)): 0
        for outcome in ("store_unavailable", "unexpected_error", "timed_out")
    },
}
_HTTP_SAMPLE_NAMES = (
    "ci_coordinator_http_requests_total",
    "ci_coordinator_http_request_duration_seconds_bucket",
    "ci_coordinator_http_request_duration_seconds_count",
    "ci_coordinator_http_request_duration_seconds_sum",
)


def _samples_for(metrics: RuntimeMetrics, *names: str) -> dict[SampleKey, float]:
    return {key: value for key, value in prometheus_samples(metrics).items() if key[0] in names}


@pytest.mark.parametrize("result", ["internal_error", "timed_out", "response_failed", "cancelled"])
def test_new_plan_results_have_real_zero_baselines_and_independent_increments(result: str) -> None:
    metrics = RuntimeMetrics()
    names = ("internal_error", "timed_out", "response_failed", "cancelled")
    assert all(
        prometheus_samples(metrics)[
            (
                "ci_coordinator_plan_requests_total",
                (("result", name),),
            )
        ]
        == 0
        for name in names
    )
    metrics.plan_request(result)
    assert {
        name: prometheus_samples(metrics)[
            (
                "ci_coordinator_plan_requests_total",
                (("result", name),),
            )
        ]
        for name in names
    } == {name: int(name == result) for name in names}


@pytest.mark.parametrize(
    ("result", "authenticated"),
    [("invalid", False), ("unauthenticated", False), ("forbidden", False), ("conflict", True)],
)
@pytest.mark.parametrize(
    ("cancelled", "send_failed", "unexpected_error", "owned_expiry", "eligible_result"),
    [
        (False, False, False, None, "response_failed"),
        (True, False, False, None, "cancelled"),
        (False, True, False, None, "response_failed"),
        (False, False, True, None, "internal_error"),
        (False, False, False, "work_timeout", "timed_out"),
        (False, False, False, "response_timeout", "timed_out"),
    ],
    ids=["incomplete", "cancel", "send", "unexpected", "work-expiry", "response-expiry"],
)
def test_incomplete_plan_exclusions_precede_each_isolated_fault_projection(
    result: Literal["invalid", "unauthenticated", "forbidden", "conflict"],
    authenticated: bool,
    cancelled: bool,
    send_failed: bool,
    unexpected_error: bool,
    owned_expiry: Literal["work_timeout", "response_timeout"] | None,
    eligible_result: str,
) -> None:
    from ci_coordinator.observability.request_observation import RequestObservation

    excluded = RequestObservation(
        plan_authenticated=authenticated,
        plan_route_result=result,
        cancelled=cancelled,
        send_failed=send_failed,
        unexpected_error=unexpected_error,
        owned_expiry=owned_expiry,
    )
    eligible = RequestObservation(
        plan_authenticated=True,
        plan_route_result="issued",
        cancelled=cancelled,
        send_failed=send_failed,
        unexpected_error=unexpected_error,
        owned_expiry=owned_expiry,
    )
    assert excluded.plan_result() == result
    assert eligible.plan_result() == eligible_result


def test_unknown_status_and_absent_duration_do_not_fabricate_status_or_latency() -> None:
    metrics = RuntimeMetrics()
    metrics.bind_http_route_templates(frozenset({"/known"}))
    metrics.http_request(method="GET", route="/known", status_code=None, duration_seconds=None)
    labels = (("method", "GET"), ("route", "/known"), ("status_class", "unknown"))
    samples = prometheus_samples(metrics)
    assert samples[("ci_coordinator_http_requests_total", labels)] == 1
    assert ("ci_coordinator_http_request_duration_seconds_count", labels) not in samples


def test_non_http_observation_is_an_identity_passthrough() -> None:
    async def scenario() -> None:
        metrics = RuntimeMetrics()
        scope: Scope = {"type": "websocket", "path": "/socket"}
        message: Message = {"type": "websocket.close", "code": 1000}

        async def receive() -> Message:
            raise AssertionError("unused")

        async def send(actual: Message) -> None:
            assert actual is message

        async def downstream(actual: Scope, actual_receive: Receive, actual_send: Send) -> None:
            assert actual is scope and actual_receive is receive and actual_send is send
            await actual_send(message)

        await HttpRequestObservationMiddleware(
            downstream,
            metrics=metrics,
            admitted_routes=(),
            plan_metrics=metrics,
        )(scope, receive, send)
        assert "state" not in scope
        assert not any(
            name == "ci_coordinator_http_requests_total" for name, _ in prometheus_samples(metrics)
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["no_start", "partial", "trailers_pending", "trailers_complete"])
def test_response_completion_requires_successful_start_and_terminal_message(case: str) -> None:
    async def scenario() -> None:
        metrics = RuntimeMetrics()
        output = StringIO()
        logger = logging.Logger("completion-boundary")
        logger.addHandler(logging.StreamHandler(output))
        delivered: list[Message] = []

        async def downstream(scope: Scope, _: Receive, send: Send) -> None:
            observation = scope_request_observation(scope)
            assert observation is not None
            observation.plan_authenticated = True
            observation.plan_route_result = "issued"
            if case != "no_start":
                await send(
                    {
                        "type": "http.response.start",
                        "status": 200,
                        "trailers": case.startswith("trailers"),
                        "headers": [],
                    }
                )
            await send(
                {
                    "type": "http.response.body",
                    "body": b"same bytes",
                    "more_body": case == "partial",
                }
            )
            if case == "trailers_complete":
                await send({"type": "http.response.trailers", "headers": [], "more_trailers": True})
                assert observation.completed_duration is None
                await send({"type": "http.response.trailers", "headers": []})

        async def receive() -> Message:
            raise AssertionError("observer must not read")

        async def send(message: Message) -> None:
            delivered.append(message)

        await HttpRequestObservationMiddleware(
            downstream,
            metrics=metrics,
            plan_metrics=metrics,
            admitted_routes=(),
            logger=StructuredEventLogger(logger),
        )({"type": "http", "method": "POST", "path": "/plan"}, receive, send)
        expected = "issued" if case == "trailers_complete" else "response_failed"
        counts = {
            dict(labels)["result"]: value
            for (name, labels), value in prometheus_samples(metrics).items()
            if name == "ci_coordinator_plan_requests_total" and value
        }
        assert counts == {expected: 1}
        record = json.loads(output.getvalue())
        assert record["responseCompleted"] is (case == "trailers_complete")
        assert record["statusCode"] == (None if case == "no_start" else 200)
        assert record["termination"] == (
            "completed" if case == "trailers_complete" else "incomplete"
        )
        assert (
            next(m["body"] for m in delivered if m["type"] == "http.response.body") == b"same bytes"
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("failed_projection", ["plan", "http", "terminal", "send_observation"])
def test_observation_failure_preserves_primary_error_and_independent_sinks(
    monkeypatch: pytest.MonkeyPatch,
    failed_projection: str,
) -> None:
    from ci_coordinator.observability.request_observation import RequestObservation

    async def scenario() -> None:
        plan_metrics, http_metrics = RuntimeMetrics(), RuntimeMetrics()
        sent: list[Message] = []
        primary = LookupError("primary failure after complete response")

        def telemetry_failure(*_: object, **__: object) -> None:
            raise ValueError("instrumentation")

        if failed_projection == "plan":
            monkeypatch.setattr(plan_metrics, "plan_request", telemetry_failure)
        elif failed_projection == "http":
            monkeypatch.setattr(http_metrics, "http_request", telemetry_failure)
        elif failed_projection == "terminal":
            monkeypatch.setattr(HttpRequestObservationMiddleware, "_observe", telemetry_failure)
        else:
            monkeypatch.setattr(RequestObservation, "sent", telemetry_failure)

        async def downstream(scope: Scope, _: Receive, send: Send) -> None:
            observation = scope_request_observation(scope)
            assert observation is not None
            observation.plan_authenticated = True
            observation.plan_route_result = "issued"
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"kept"})
            raise primary

        async def receive() -> Message:
            raise AssertionError("no body read")

        async def send(message: Message) -> None:
            sent.append(message)

        with pytest.raises(LookupError) as caught:
            await HttpRequestObservationMiddleware(
                downstream,
                metrics=http_metrics,
                plan_metrics=plan_metrics,
                admitted_routes=(),
            )({"type": "http", "method": "POST", "path": "/plan"}, receive, send)
        assert caught.value is primary
        assert [m["type"] for m in sent] == ["http.response.start", "http.response.body"]
        if failed_projection == "send_observation":
            assert not any(
                value
                for (name, _), value in prometheus_samples(plan_metrics).items()
                if name == "ci_coordinator_plan_requests_total"
            )
        if failed_projection == "http":
            assert (
                prometheus_samples(plan_metrics)[
                    (
                        "ci_coordinator_plan_requests_total",
                        (("result", "issued"),),
                    )
                ]
                == 1
            )
        if failed_projection == "plan":
            assert (
                prometheus_samples(http_metrics)[
                    (
                        "ci_coordinator_http_requests_total",
                        (("method", "POST"), ("route", "unmatched"), ("status_class", "2xx")),
                    )
                ]
                == 1
            )

    asyncio.run(scenario())


def test_plan_latency_ends_at_send_completion_not_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    import ci_coordinator.observability.request_observation as observation_module

    ticks = iter((100.0, 101.0, 104.0, 110.0))
    monkeypatch.setattr(observation_module, "monotonic", lambda: next(ticks))
    metrics = RuntimeMetrics()

    async def downstream(scope: Scope, _: Receive, send: Send) -> None:
        observation = scope_request_observation(scope)
        assert observation is not None
        observation.plan_authenticated = True
        observation.plan_route_result = "issued"
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})
        raise RuntimeError("cleanup")

    async def receive() -> Message:
        raise AssertionError("no read")

    async def send(_: Message) -> None:
        pass

    with pytest.raises(RuntimeError, match="cleanup"):
        asyncio.run(
            HttpRequestObservationMiddleware(
                downstream,
                metrics=metrics,
                plan_metrics=metrics,
                admitted_routes=(Route("/api/v1/dynamic-ci/plan", downstream, methods=["POST"]),),
            )({"type": "http", "method": "POST", "path": "/api/v1/dynamic-ci/plan"}, receive, send)
        )
    labels = (("method", "POST"), ("route", "/api/v1/dynamic-ci/plan"), ("status_class", "2xx"))
    assert (
        prometheus_samples(metrics)[("ci_coordinator_http_request_duration_seconds_sum", labels)]
        == 4
    )
    assert (
        prometheus_samples(metrics)[("ci_coordinator_http_request_duration_seconds_count", labels)]
        == 1
    )


class _ExplodingMapping(Mapping[str, object]):
    def __getitem__(self, key: str) -> object:
        del key
        raise RuntimeError("secret mapping failure")

    def __iter__(self) -> Iterator[str]:
        raise RuntimeError("secret mapping failure")

    def __len__(self) -> int:
        return 1


def test_health_is_liveness_only() -> None:
    assert health().state == "alive"


def test_readiness_fails_closed_for_unavailable_required_dependency() -> None:
    status = assess_readiness(
        (
            DependencyReadiness("database", False, True),
            DependencyReadiness("github", False, False),
        )
    )

    assert status.ready is False
    assert status.unavailable_dependencies == ("database",)


@pytest.mark.parametrize("prior", [False, True])
def test_unresolved_readiness_removes_only_its_named_sample(prior: bool) -> None:
    metrics = RuntimeMetrics()
    metrics.dependency_ready("oidc_jwks")
    metrics.plan_request("issued")
    if prior:
        metrics.dependency_ready("database")
    else:
        metrics.readiness(ready=False, unavailable_dependencies=("database",))
    before = prometheus_samples(metrics)
    metrics.dependency_unresolved("database")
    metrics.dependency_unresolved("database")
    after = prometheus_samples(metrics)
    removed = ("ci_coordinator_dependency_ready", (("dependency", "database"),))
    assert removed not in after
    assert {
        key: value
        for key, value in before.items()
        if key != removed and key[0].startswith("ci_coordinator_")
    } == {key: value for key, value in after.items() if key[0].startswith("ci_coordinator_")}


def test_unresolved_metric_failure_is_contained(monkeypatch: pytest.MonkeyPatch) -> None:
    metrics = RuntimeMetrics()

    def fail_remove(*_: str) -> None:
        raise RuntimeError("private metric canary")

    monkeypatch.setattr(metrics._dependency_ready, "remove", fail_remove)
    metrics.dependency_unresolved("database")
    assert (
        prometheus_samples(metrics)[
            (
                "ci_coordinator_instrumentation_failures_total",
                (("surface", "dependency_readiness"),),
            )
        ]
        == 1
    )


@pytest.mark.parametrize(
    "reason",
    (
        "deterministic_plan_mismatch",
        "global_risk_changed",
        "omission_proof_mismatch",
        "path_match_limit_exceeded",
    ),
)
def test_deterministic_verifier_reasons_keep_their_bounded_metric_identity(reason: str) -> None:
    metrics = RuntimeMetrics()
    metrics.full_ci_fallback(reason)
    metrics.verifier_rejection(reason)
    samples = prometheus_samples(metrics)

    for metric in (
        "ci_coordinator_full_ci_fallbacks_total",
        "ci_coordinator_verifier_rejections_total",
    ):
        assert samples[(metric, (("reason", reason),))] == 1
        assert samples[(metric, (("reason", "other"),))] == 0


def test_every_planning_input_reason_keeps_its_fallback_metric_identity() -> None:
    source = "".join(map(getsource, (dependency_graph, diff_builder, planning_input)))
    reasons = set(re.findall(r'(?:reasons\.add\(|_sentinel\(input\.path, )"([a-z_]+)"', source))
    assert {"graph_invalidated_by_diff", "missing_file_path", "graph_diff_mismatch"} <= reasons
    reasons.add("unknown_changed_path")
    metrics = RuntimeMetrics()

    for reason in reasons:
        metrics.full_ci_fallback(reason)

    samples = prometheus_samples(metrics)
    name = "ci_coordinator_full_ci_fallbacks_total"
    assert reasons == {
        reason for reason in reasons if samples.get((name, (("reason", reason),))) == 1
    }
    assert samples[(name, (("reason", "other"),))] == 0


def test_every_capacity_reason_and_github_surface_keeps_its_metric_identity() -> None:
    capacity_reasons = {
        *get_args(CapacityWithheldReason.__value__),
        *get_args(CapacityFallbackReason.__value__),
    }
    github_operations = get_args(GitHubOperation.__value__)
    metrics = RuntimeMetrics()

    for reason in capacity_reasons:
        metrics.capacity_decision("conservative", reason)
    for operation in github_operations:
        metrics.github_unavailable(operation, "timeout")

    capacity = "ci_coordinator_capacity_decisions_total"
    github = "ci_coordinator_github_api_unavailable_total"
    surfaces = Counts(operation.partition(".")[0] for operation in github_operations)
    assert _samples_for(metrics, capacity, github) == {
        **{
            (capacity, (("mode", "conservative"), ("reason", reason))): 1
            for reason in capacity_reasons
        },
        **{
            (github, (("reason", "timeout"), ("surface", surface))): count
            for surface, count in surfaces.items()
        },
    }
    assert capacity_reasons == runtime_metrics._CAPACITY_REASONS
    assert surfaces.keys() == runtime_metrics._GITHUB_SURFACES


def test_unknown_capacity_reason_and_github_surface_stay_bounded() -> None:
    metrics = RuntimeMetrics()
    metrics.capacity_decision("conservative", "capacity_exception")
    metrics.github_unavailable("caller/path.get", "caller text")
    names = (
        "ci_coordinator_capacity_decisions_total",
        "ci_coordinator_github_api_unavailable_total",
    )
    assert _samples_for(metrics, *names) == {
        (names[0], (("mode", "conservative"), ("reason", "other"))): 1,
        (names[1], (("reason", "other"), ("surface", "other"))): 1,
    }


def test_every_alert_has_one_rule_and_selects_only_series_that_the_runtime_exports() -> None:
    metrics = RuntimeMetrics()
    metrics.production_admission_expiry(datetime(2026, 12, 25, tzinfo=UTC))
    for lane in runtime_metrics._HISTORY_LANES:
        metrics.ci_history_worker_running(lane, True)
    routes = ("/api/v1/dynamic-ci/plan", "/webhooks/github")
    metrics.bind_http_route_templates(frozenset(routes))
    for route in routes:
        for status_code in (200, 503):
            metrics.http_request(
                method="POST", route=route, status_code=status_code, duration_seconds=0.1
            )
    exported: dict[str, list[dict[str, str]]] = {}
    for name, labels in prometheus_samples(metrics):
        exported.setdefault(name, []).append(dict(labels))
    rules_path = _REPOSITORY_ROOT / "deploy/observability/ci-coordinator.rules.yml"
    groups = YAML(typ="safe", pure=True).load(rules_path.read_text("utf-8"))["groups"]
    rules = [rule for group in groups for rule in group["rules"]]
    names = [rule["alert"] for rule in rules]
    assert len(names) == len(set(names))

    selected: set[str] = set()
    unknown: list[tuple[str, str]] = []
    for rule in rules:
        assert (_REPOSITORY_ROOT / rule["annotations"]["runbook"]).is_file()
        for metric, selector in re.findall(r"\b(ci_coordinator_\w+)(\{[^}]*\})?", rule["expr"]):
            selected.add(metric)
            series = exported.get(metric, [])
            wanted = [
                (label, value)
                for label, values in re.findall(r'(\w+)=~?"([^"]*)"', selector)
                if label != "job"
                for value in values.split("|")
            ]
            if not series or any(
                all(labels.get(label) != value for labels in series) for label, value in wanted
            ):
                unknown.append((rule["alert"], metric + selector))
    assert unknown == []
    assert len(selected) >= 15


def test_runtime_metrics_project_bounded_operational_signals() -> None:
    metrics = RuntimeMetrics()

    metrics.plan_request("issued")
    metrics.full_ci_fallback("planner_rejected:unsafe diff")
    metrics.verifier_rejection("unbounded-provider-message")
    metrics.signed_envelope(duplicate=False)
    metrics.invalid_oidc("oidc_jwks_fetch_timeout")
    metrics.config_activation("revision_conflict")
    metrics.config_activation("coverage_reducing")
    metrics.config_activation("coverage_unproven")
    metrics.shadow_comparison("unsafe")
    metrics.shadow_comparison("replay_mismatch")
    metrics.shadow_comparison("unattributed_failure")
    metrics.runner_snapshot("fresh")
    metrics.capacity_decision("conservative", "runner_capacity_stale")
    metrics.planning_unavailable("candidate", "candidate_exception")
    metrics.github_unavailable("diff.compare", "timeout")

    samples = prometheus_samples(metrics)
    assert samples[("ci_coordinator_plan_requests_total", (("result", "issued"),))] == 1
    assert (
        samples[("ci_coordinator_full_ci_fallbacks_total", (("reason", "planner_rejected"),))] == 1
    )
    assert samples[("ci_coordinator_verifier_rejections_total", (("reason", "other"),))] == 1
    assert samples[("ci_coordinator_signed_envelopes_total", (("result", "created"),))] == 1
    assert samples[("ci_coordinator_invalid_oidc_total", (("reason", "jwks_fetch_timeout"),))] == 1
    assert (
        samples[("ci_coordinator_config_activations_total", (("result", "revision_conflict"),))]
        == 1
    )
    assert samples[("ci_coordinator_config_activation_cas_conflicts_total", ())] == 1
    assert samples[("ci_coordinator_shadow_unsafe_omissions_total", ())] == 1
    assert (
        samples[("ci_coordinator_shadow_comparisons_total", (("result", "replay_mismatch"),))] == 1
    )
    assert (
        samples[("ci_coordinator_shadow_comparisons_total", (("result", "unattributed_failure"),))]
        == 1
    )
    assert samples[("ci_coordinator_runner_snapshots_total", (("state", "fresh"),))] == 1
    assert (
        samples[
            (
                "ci_coordinator_capacity_decisions_total",
                (("mode", "conservative"), ("reason", "runner_capacity_stale")),
            )
        ]
        == 1
    )
    assert (
        samples[
            (
                "ci_coordinator_planning_unavailable_total",
                (("reason", "candidate_exception"), ("stage", "candidate")),
            )
        ]
        == 1
    )
    assert (
        samples[
            (
                "ci_coordinator_github_api_unavailable_total",
                (("reason", "timeout"), ("surface", "diff")),
            )
        ]
        == 1
    )


def test_activation_metric_literals_cover_the_application_contract() -> None:
    assert set(_ACTIVATION_STATES) == set(get_args(ConfigActivationState.__value__))


@pytest.mark.parametrize("result", (*_ACTIVATION_STATES, "other", "not-admitted"))
def test_activation_exports_zero_before_each_exact_outcome(result: str) -> None:
    metrics = RuntimeMetrics()
    name = "ci_coordinator_config_activations_total"
    expected = {(name, (("result", state),)): 0 for state in (*_ACTIVATION_STATES, "other")}
    assert _samples_for(metrics, name) == expected

    metrics.config_activation(result)

    expected[(name, (("result", result if result in _ACTIVATION_STATES else "other"),))] = 1
    assert _samples_for(metrics, name) == expected
    assert prometheus_samples(metrics)[
        ("ci_coordinator_config_activation_cas_conflicts_total", ())
    ] == int(result == "revision_conflict")


@pytest.mark.parametrize(("name", "labels"), _HISTORY_FAILURE_BASELINES)
def test_history_failure_exports_zero_before_first_and_third_events(
    name: str, labels: tuple[tuple[str, str], ...]
) -> None:
    metrics = RuntimeMetrics()
    names = {key[0] for key in _HISTORY_FAILURE_BASELINES}
    expected = _HISTORY_FAILURE_BASELINES.copy()
    assert len(expected) == 39
    assert _samples_for(metrics, *names) == expected
    assert not any(
        key[0] == "ci_coordinator_ci_history_worker_running" for key in prometheus_samples(metrics)
    )
    values = dict(labels)
    if name == "ci_coordinator_ci_history_items_total":
        record = partial(metrics.ci_history_item, values["lane"], values["outcome"])
    elif name == "ci_coordinator_ci_history_provider_results_total":
        record = partial(metrics.ci_history_provider_result, values["lane"], values["outcome"])
    else:
        record = partial(metrics.ci_history_delivery, values["outcome"])

    for count in (1, 2, 3):
        record()
        expected[(name, labels)] = count
        assert _samples_for(metrics, *names) == expected


@pytest.mark.parametrize(
    ("name", "labels"),
    (
        ("ci_coordinator_config_activations_total", (("result", "attestation_invalid"),)),
        (
            "ci_coordinator_ci_history_items_total",
            (("lane", "backfill"), ("outcome", "store_unavailable")),
        ),
        (
            "ci_coordinator_ci_history_provider_results_total",
            (("lane", "backfill"), ("outcome", "access_unavailable")),
        ),
        ("ci_coordinator_ci_history_delivery_outcomes_total", (("outcome", "store_unavailable"),)),
    ),
)
def test_failed_counter_seed_does_not_suppress_remaining_children_or_real_events(
    name: str, labels: tuple[tuple[str, str], ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    original_labels = Counter.labels

    def failing_labels(counter: Counter, *values: str, **named: str) -> Counter:
        if counter._name == name.removesuffix("_total") and values == tuple(
            value for _, value in labels
        ):
            raise RuntimeError("private exporter failure")
        return original_labels(counter, *values, **named)

    with monkeypatch.context() as patch:
        patch.setattr(Counter, "labels", failing_labels)
        metrics = RuntimeMetrics()

    expected: dict[SampleKey, float] = {
        **_HISTORY_FAILURE_BASELINES,
        **{
            ("ci_coordinator_config_activations_total", (("result", state),)): 0
            for state in (*_ACTIVATION_STATES, "other")
        },
    }
    del expected[(name, labels)]
    assert _samples_for(metrics, *(key[0] for key in expected)) == expected
    assert metrics.instrumentation_failure_count == 1
    assert (
        prometheus_samples(metrics)[
            ("ci_coordinator_instrumentation_failures_total", (("surface", "counter"),))
        ]
        == 1
    )
    metrics.config_activation("attestation_invalid")
    metrics.ci_history_item("backfill", "store_unavailable")
    metrics.ci_history_provider_result("backfill", "access_unavailable")
    metrics.ci_history_delivery("store_unavailable")
    assert prometheus_samples(metrics)[(name, labels)] == 1
    assert b"private exporter failure" not in metrics.snapshot().content


@pytest.mark.parametrize(
    "templates",
    (
        frozenset(),
        frozenset({"/unrelated"}),
        frozenset({"/webhooks/github"}),
        frozenset({"/api/v1/dynamic-ci/plan"}),
        frozenset({"/webhooks/github", "/api/v1/dynamic-ci/plan"}),
    ),
)
def test_bound_http_alert_series_export_zero_and_preserve_events_on_rebind(
    templates: frozenset[str],
) -> None:
    metrics = RuntimeMetrics()
    assert _samples_for(metrics, *_HTTP_SAMPLE_NAMES) == {}
    metrics.bind_http_route_templates(templates)
    webhook_labels = (("method", "POST"), ("route", "/webhooks/github"), ("status_class", "5xx"))
    plan_labels = (
        ("method", "POST"),
        ("route", "/api/v1/dynamic-ci/plan"),
        ("status_class", "2xx"),
    )
    expected: dict[SampleKey, float] = {}
    if "/webhooks/github" in templates:
        expected[(_HTTP_SAMPLE_NAMES[0], webhook_labels)] = 0
    if "/api/v1/dynamic-ci/plan" in templates:
        for le in (
            "0.005",
            "0.01",
            "0.025",
            "0.05",
            "0.1",
            "0.25",
            "0.5",
            "1.0",
            "2.5",
            "5.0",
            "10.0",
            "15.0",
            "30.0",
            "60.0",
            "+Inf",
        ):
            expected[(_HTTP_SAMPLE_NAMES[1], (("le", le), *plan_labels))] = 0
        expected[(_HTTP_SAMPLE_NAMES[2], plan_labels)] = 0
        expected[(_HTTP_SAMPLE_NAMES[3], plan_labels)] = 0
    assert _samples_for(metrics, *_HTTP_SAMPLE_NAMES) == expected

    if "/webhooks/github" in templates:
        metrics.http_request(
            method="POST", route="/webhooks/github", status_code=503, duration_seconds=0.5
        )
        expected[(_HTTP_SAMPLE_NAMES[0], webhook_labels)] = 1
    if "/api/v1/dynamic-ci/plan" in templates:
        metrics.http_request(
            method="POST", route="/api/v1/dynamic-ci/plan", status_code=200, duration_seconds=12
        )
        for key in expected:
            if key[0] == _HTTP_SAMPLE_NAMES[1]:
                expected[key] = int(float(dict(key[1])["le"]) >= 12)
        expected[(_HTTP_SAMPLE_NAMES[2], plan_labels)] = 1
        expected[(_HTTP_SAMPLE_NAMES[3], plan_labels)] = 12
    after = _samples_for(metrics, *_HTTP_SAMPLE_NAMES)
    for key, value in expected.items():
        assert after[key] == value
    metrics.bind_http_route_templates(templates)
    assert _samples_for(metrics, *_HTTP_SAMPLE_NAMES) == after


def test_rejected_http_catalog_cannot_seed_alert_children() -> None:
    metrics = RuntimeMetrics()
    metrics.bind_http_route_templates(frozenset())
    with pytest.raises(ValueError):
        metrics.bind_http_route_templates(
            frozenset({"/webhooks/github", "/api/v1/dynamic-ci/plan"})
        )
    assert _samples_for(metrics, *_HTTP_SAMPLE_NAMES) == {}


@pytest.mark.parametrize("failed_parent", ("_http_requests", "_http_duration"))
@pytest.mark.parametrize("failed_recorder", (False, True))
def test_http_seed_failure_is_per_child_and_non_recursive(
    failed_parent: str, failed_recorder: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    metrics = RuntimeMetrics()

    def fail(*_: str) -> None:
        raise RuntimeError("private exporter failure")

    with monkeypatch.context() as patch:
        patch.setattr(getattr(metrics, failed_parent), "labels", fail)
        if failed_recorder:
            patch.setattr(metrics._instrumentation_failures, "labels", fail)
        metrics.bind_http_route_templates(
            frozenset({"/webhooks/github", "/api/v1/dynamic-ci/plan"})
        )
    samples = prometheus_samples(metrics)
    webhook_key = (
        _HTTP_SAMPLE_NAMES[0],
        (("method", "POST"), ("route", "/webhooks/github"), ("status_class", "5xx")),
    )
    plan_key = (
        _HTTP_SAMPLE_NAMES[2],
        (("method", "POST"), ("route", "/api/v1/dynamic-ci/plan"), ("status_class", "2xx")),
    )
    failed_key, healthy_key = (
        (webhook_key, plan_key) if failed_parent == "_http_requests" else (plan_key, webhook_key)
    )
    assert failed_key not in samples
    assert samples[healthy_key] == 0
    assert metrics.instrumentation_failure_count == 1
    assert samples[
        ("ci_coordinator_instrumentation_failures_total", (("surface", "http"),))
    ] == int(not failed_recorder)
    metrics.http_request(
        method="POST", route="/webhooks/github", status_code=503, duration_seconds=0.5
    )
    metrics.http_request(
        method="POST", route="/api/v1/dynamic-ci/plan", status_code=200, duration_seconds=12
    )
    samples = prometheus_samples(metrics)
    assert samples[webhook_key] == samples[plan_key] == 1


def test_http_metrics_use_route_templates_and_bound_unknown_dimensions() -> None:
    metrics = RuntimeMetrics()
    metrics.bind_http_route_templates(
        frozenset({"/api/v1/workbench/repositories/{installation_id}/{repository_id}"})
    )

    metrics.http_request(
        method="GET",
        route="/api/v1/workbench/repositories/{installation_id}/{repository_id}",
        status_code=200,
        duration_seconds=0.25,
    )
    metrics.http_request(
        method="TRACE",
        route="caller-controlled",
        status_code=999,
        duration_seconds=-1,
    )

    samples = prometheus_samples(metrics)
    assert (
        samples[
            (
                "ci_coordinator_http_requests_total",
                (
                    ("method", "GET"),
                    (
                        "route",
                        "/api/v1/workbench/repositories/{installation_id}/{repository_id}",
                    ),
                    ("status_class", "2xx"),
                ),
            )
        ]
        == 1
    )
    assert (
        samples[
            (
                "ci_coordinator_http_requests_total",
                (("method", "OTHER"), ("route", "unmatched"), ("status_class", "unknown")),
            )
        ]
        == 1
    )


@pytest.mark.parametrize("templates", [frozenset(), frozenset({"/known/{id}"})])
def test_http_template_binding_is_idempotent_and_cannot_be_changed(
    templates: frozenset[str],
) -> None:
    metrics = RuntimeMetrics()
    metrics.bind_http_route_templates(templates)
    metrics.bind_http_route_templates(templates)
    with pytest.raises(ValueError):
        metrics.bind_http_route_templates(frozenset({"/other"}))
    for route in ("/known/{id}", "/other"):
        metrics.http_request(method="GET", route=route, status_code=200, duration_seconds=0)
    assert _http_routes(metrics) == templates | {"unmatched"}


@pytest.mark.parametrize("templates", [None, {"/known"}, ["/known"], frozenset({1})])
def test_http_template_binding_rejects_malformed_catalogs_without_binding(
    templates: object,
) -> None:
    metrics = RuntimeMetrics()
    with pytest.raises(TypeError):
        metrics.bind_http_route_templates(cast(frozenset[str], templates))
    metrics.http_request(method="GET", route="/known", status_code=200, duration_seconds=0)
    assert _http_routes(metrics) == {"unmatched"}
    metrics.bind_http_route_templates(frozenset({"/known"}))
    metrics.http_request(method="GET", route="/known", status_code=200, duration_seconds=0)
    assert _http_routes(metrics) == {"/known", "unmatched"}


def test_competing_http_catalog_bindings_admit_exactly_one_catalog() -> None:
    metrics = RuntimeMetrics()
    barrier = Barrier(2, timeout=5)

    def bind(route: str) -> str | None:
        barrier.wait()
        try:
            metrics.bind_http_route_templates(frozenset({route}))
        except ValueError:
            return None
        return route

    with ThreadPoolExecutor(max_workers=2) as pool:
        admitted = set(pool.map(bind, ("/first", "/second")))
    assert None in admitted
    assert len(admitted) == 2
    for route in ("/first", "/second"):
        metrics.http_request(method="GET", route=route, status_code=200, duration_seconds=0)
    assert _http_routes(metrics) == (admitted - {None}) | {"unmatched"}


def _http_routes(metrics: RuntimeMetrics) -> set[str]:
    return {
        dict(labels)["route"]
        for name, labels in prometheus_samples(metrics)
        if name == "ci_coordinator_http_requests_total"
    }


def test_background_metrics_are_label_free_and_count_one_terminal_transition() -> None:
    metrics = RuntimeMetrics()

    metrics.background_health(BackgroundHealth(BackgroundHealthState.HEALTHY))
    metrics.background_health(BackgroundHealth(BackgroundHealthState.TERMINAL_FAILURE))
    metrics.background_health(BackgroundHealth(BackgroundHealthState.UNOBSERVABLE))
    metrics.background_health(BackgroundHealth(BackgroundHealthState.TERMINAL_FAILURE))

    samples = prometheus_samples(metrics)
    assert samples[("ci_coordinator_reconciliation_background_healthy", ())] == 0
    assert samples[("ci_coordinator_reconciliation_background_health_observable", ())] == 1
    assert samples[("ci_coordinator_reconciliation_background_terminal_failure", ())] == 1
    assert samples[("ci_coordinator_reconciliation_background_terminal_failures_total", ())] == 1


def test_failed_background_health_source_does_not_prevent_exposition() -> None:
    def source() -> BackgroundHealth:
        raise RuntimeError("background owner is unavailable")

    metrics = RuntimeMetrics()
    metrics.bind_background_health(source)

    samples = prometheus_samples(metrics)

    assert samples[("ci_coordinator_reconciliation_background_healthy", ())] == 0
    assert metrics.instrumentation_failure_count == 1


def test_ci_economics_metrics_bound_outcomes_and_reject_invalid_rounds() -> None:
    metrics = RuntimeMetrics()
    admitted_outcomes = cast(
        tuple[CiEconomicsCollectionItemMetricOutcome, ...],
        CI_ECONOMICS_COLLECTION_METRIC_OUTCOMES[:-1],
    )

    metrics.ci_economics_collection_round(
        registered=2,
        outcomes=cast(
            tuple[CiEconomicsCollectionItemMetricOutcome, ...],
            (*admitted_outcomes, "unrecognized"),
        ),
    )
    metrics.ci_economics_collection_round(registered=-1, outcomes=())
    metrics.ci_economics_collection_round(
        registered=0,
        outcomes=cast(tuple[CiEconomicsCollectionItemMetricOutcome, ...], []),
    )

    samples = prometheus_samples(metrics)
    assert samples[("ci_coordinator_ci_economics_registered_subjects_total", ())] == 2
    for outcome in admitted_outcomes:
        assert (
            samples[
                (
                    "ci_coordinator_ci_economics_collection_item_outcomes_total",
                    (("outcome", outcome),),
                )
            ]
            == 1
        )
    assert (
        samples[
            (
                "ci_coordinator_ci_economics_collection_item_outcomes_total",
                (("outcome", "other"),),
            )
        ]
        == 1
    )
    assert metrics.instrumentation_failure_count == 2


def test_ci_economics_metric_failure_is_contained() -> None:
    metrics = RuntimeMetrics()

    class _FailingMetric:
        def labels(self, *_: object) -> None:
            raise RuntimeError("instrumentation backend failed")

    metrics._ci_economics_collection_item_outcomes = cast(Any, _FailingMetric())
    metrics.ci_economics_collection_round(registered=1, outcomes=("deferred",))

    assert metrics.instrumentation_failure_count == 1


def test_metrics_failure_is_bounded_observable_and_non_recursive() -> None:
    metrics = RuntimeMetrics()

    class _FailingMetric:
        def labels(self, *_: object) -> None:
            raise RuntimeError("instrumentation backend failed")

    metrics._http_requests = cast(Any, _FailingMetric())
    metrics.http_request(method="GET", route="/healthz", status_code=200, duration_seconds=0.1)

    samples = prometheus_samples(metrics)
    assert metrics.instrumentation_failure_count == 1
    assert samples[("ci_coordinator_instrumentation_failures_total", (("surface", "http"),))] == 1


def test_structured_logs_are_canonical_correlated_and_recursively_redacted() -> None:
    output = StringIO()
    logger = logging.Logger("observability-test")
    logger.addHandler(logging.StreamHandler(output))
    structured = StructuredEventLogger(logger)

    structured.emit(
        {
            "event": "http_request_completed",
            "authorization": "Bearer raw-token",
            "provider": {"privateKey": "raw-private-key", "reason": "timeout"},
        },
        correlation_id="a" * 32,
    )

    record = json.loads(output.getvalue())
    assert record["event"] == "http_request_completed"
    assert record["correlationId"] == "a" * 32
    assert record["authorization"] == "[REDACTED]"
    assert record["provider"] == {"privateKey": "[REDACTED]", "reason": "timeout"}
    assert record["service"] == "ci-coordinator"
    assert "raw-token" not in output.getvalue()
    assert "raw-private-key" not in output.getvalue()


def test_structured_log_redaction_preserves_supported_sequences() -> None:
    event = redacted_log_event({"requestId": "request-1", "attempts": [1, 2]})

    assert event == {"requestId": "request-1", "attempts": (1, 2)}


@pytest.mark.parametrize(
    "key",
    [
        "apikey",
        "apiKey",
        "api_key",
        "api-key",
        "clientsecret",
        "clientSecret",
        "client_secret",
        "client-secret",
        "privatekey",
        "privateKey",
        "private_key",
        "private-key",
        "refreshtoken",
        "sessioncookie",
        "signingkey",
    ],
)
def test_structured_log_redaction_admits_closed_compound_credential_aliases(
    key: str,
) -> None:
    assert redacted_log_event({key: "raw-credential"}) == {key: "[REDACTED]"}


@pytest.mark.parametrize(
    "key",
    [
        "authorizationHeader",
        "browserCookie",
        "clientSecret",
        "databaseDsn",
        "databasePassword",
        "keyfilePassphrase",
        "oauthCode",
        "pkceVerifier",
        "providerCredential",
        "refreshToken",
        "reviewerSession",
        "webhookSignature",
        "wrappingKey",
    ],
)
def test_structured_log_redaction_covers_each_secret_class_in_a_compound_name(key: str) -> None:
    assert redacted_log_event({key: "raw-credential"}) == {key: "[REDACTED]"}


@pytest.mark.parametrize(
    "key",
    [
        "authorizations",
        "bearer",
        "bearerToken",
        "bearertoken",
        "browserCookies",
        "clientSecrets",
        "clientsecrets",
        "connectionString",
        "cookies",
        "credentials",
        "database_url",
        "DATABASE_URL",
        "dsns",
        "idToken",
        "idtoken",
        "jwt",
        "JWTs",
        "keys",
        "oauthCodes",
        "passphrases",
        "passwd",
        "passwords",
        "pem",
        "providerCredentials",
        "pwd",
        "secrets",
        "sessionid",
        "sessionids",
        "sessions",
        "signatures",
        "tokens",
        "verifiers",
    ],
)
def test_structured_log_redaction_covers_plurals_and_common_aliases(key: str) -> None:
    assert redacted_log_event({"provider": {key: ["raw-credential"]}}) == {
        "provider": {key: "[REDACTED]"}
    }


@pytest.mark.parametrize(
    "key",
    [
        "address",
        "clientid",
        "databaseName",
        "exceptionType",
        "hockey",
        "hockeys",
        "issuedPlanRecordId",
        "monkey",
        "monkeys",
        "publickey",
        "requestUrl",
        "responseCompleted",
        "s",
        "status",
        "statusCode",
        "statusCodes",
    ],
)
def test_structured_log_redaction_preserves_noncredential_compound_names(key: str) -> None:
    assert redacted_log_event({key: "benign"}) == {key: "benign"}


def test_structured_logs_bound_hostile_values_without_false_positive_redaction() -> None:
    output = StringIO()
    logger = logging.Logger("hostile-observability-test")
    logger.addHandler(logging.StreamHandler(output))
    structured = StructuredEventLogger(logger)
    cycle: dict[str, object] = {}
    cycle["self"] = cycle

    structured.emit(
        {
            "event": "hostile_event",
            "level": "CALLER_CONTROLLED",
            "service": "caller-controlled",
            "sessionCookie": "raw-cookie",
            "code": "raw-oauth-code",
            "passPhrase": "raw-passphrase",
            "xOAuthCode": "raw-prefixed-oauth-code",
            "monkey": "benign",
            "statusCode": 503,
            "nonFinite": float("nan"),
            "largeInteger": 2**63,
            "cycle": cycle,
            "values": list(range(100)),
            "largeText": "x" * 10_000,
        },
        correlation_id="b" * 32,
    )

    raw = output.getvalue()
    record = json.loads(raw)
    assert record["correlationId"] == "b" * 32
    assert record["level"] == "INFO"
    assert record["service"] == "ci-coordinator"
    assert record["sessionCookie"] == "[REDACTED]"
    assert record["code"] == "[REDACTED]"
    assert record["passPhrase"] == "[REDACTED]"
    assert record["xOAuthCode"] == "[REDACTED]"
    assert record["monkey"] == "benign"
    assert record["statusCode"] == 503
    assert record["nonFinite"] == "[NON_FINITE_NUMBER]"
    assert record["largeInteger"] == "[INTEGER_OUT_OF_RANGE]"
    assert record["cycle"] == {"self": "[CYCLE]"}
    assert len(record["values"]) == 64
    assert record["largeText"].endswith("[TRUNCATED]")
    assert len(raw.encode("utf-8")) <= 65_536
    assert "raw-cookie" not in raw
    assert "raw-oauth-code" not in raw
    assert "raw-passphrase" not in raw
    assert "raw-prefixed-oauth-code" not in raw


@pytest.mark.parametrize(
    ("event_value", "expected_event"),
    [
        ("record_budget_event", "record_budget_event"),
        ({f"nested{index:02d}": "y" * 4_096 for index in range(64)}, "[RECORD_LIMIT]"),
    ],
)
def test_structured_logs_project_record_budget_without_fallback(
    event_value: object,
    expected_event: str,
) -> None:
    output = StringIO()
    logger = logging.Logger("record-budget-observability-test")
    logger.addHandler(logging.StreamHandler(output))
    structured = StructuredEventLogger(logger)
    event: dict[str, object] = {f"field{index:02d}": "x" * 4_096 for index in range(63)}
    event["event"] = event_value

    structured.emit(event, correlation_id="e" * 32)

    raw = output.getvalue()
    record = json.loads(raw)
    assert len(raw.encode("utf-8")) <= 65_536
    assert record["event"] == expected_event
    assert "record_limit" in record["logSanitization"]
    assert "[RECORD_LIMIT]" in record.values()
    assert structured.failure_count == 0


def test_unencodable_text_keeps_the_rest_of_the_event() -> None:
    output = StringIO()
    logger = logging.Logger("surrogate-observability-test")
    logger.addHandler(logging.StreamHandler(output))
    structured = StructuredEventLogger(logger)

    structured.emit(
        {
            "event": "sample",
            "malformed": "private\ud800",
            "nested": {"private\udfff": "dropped", "items": ["\ud800", "kept"]},
            "paired": "\U0001f600",
        },
        correlation_id="f" * 32,
    )

    record = json.loads(output.getvalue())
    assert structured.failure_count == 0
    assert record["event"] == "sample"
    assert record["correlationId"] == "f" * 32
    assert record["malformed"] == "[UNSUPPORTED]"
    assert record["nested"] == {"items": ["[UNSUPPORTED]", "kept"]}
    assert record["paired"] == "\U0001f600"
    assert record["logSanitization"] == ["unsupported_key", "unsupported_value"]
    assert "private" not in output.getvalue()


def test_structured_logger_emits_fixed_fallback_for_instrumentation_failure() -> None:
    output = StringIO()
    logger = logging.Logger("failing-observability-test")
    logger.addHandler(logging.StreamHandler(output))
    structured = StructuredEventLogger(logger)

    structured.emit(_ExplodingMapping(), correlation_id="c" * 32)

    assert structured.failure_count == 1
    assert json.loads(output.getvalue()) == {
        "correlationId": "c" * 32,
        "event": "structured_log_failure",
        "level": "ERROR",
        "observedAt": json.loads(output.getvalue())["observedAt"],
        "reason": "instrumentation_failure",
        "service": "ci-coordinator",
        "sourceCommit": None,
        "releaseIdentity": None,
    }
    assert "secret mapping failure" not in output.getvalue()


def test_runtime_diagnostics_exclude_exception_messages_and_arguments() -> None:
    output = StringIO()
    logger = logging.Logger("runtime-diagnostic-test")
    logger.addHandler(logging.StreamHandler(output))
    diagnostics = RuntimeDiagnosticObserver(StructuredEventLogger(logger))

    diagnostics.unexpected_failure(
        "candidate_context",
        RuntimeError("provider response contains a secret"),
        correlation_id="d" * 32,
    )

    record = json.loads(output.getvalue())
    assert record["event"] == "unexpected_failure"
    assert record["stage"] == "candidate_context"
    assert record["exceptionType"] == "RuntimeError"
    assert record["level"] == "ERROR"
    assert record["correlationId"] == "d" * 32
    assert "provider response contains a secret" not in output.getvalue()


@pytest.mark.parametrize(
    ("current", "explicit", "expected"),
    [("a" * 32, None, "a" * 32), ("a" * 32, "b" * 32, "b" * 32), (None, None, None)],
    ids=["request", "explicit", "no-request"],
)
def test_diagnostic_identity_prefers_the_explicit_then_the_current_request(
    current: str | None, explicit: str | None, expected: str | None
) -> None:
    output = StringIO()
    logger = logging.Logger("diagnostic-identity-test")
    logger.addHandler(logging.StreamHandler(output))
    diagnostics = RuntimeDiagnosticObserver(
        StructuredEventLogger(logger), current_correlation_id=lambda: current
    )

    for _ in range(2):
        diagnostics.unexpected_failure("runner_snapshot", KeyError(), correlation_id=explicit)

    identities = [json.loads(line)["correlationId"] for line in output.getvalue().splitlines()]
    if expected is None:
        assert len(set(identities)) == 2 and all(len(value) == 32 for value in identities)
    else:
        assert identities == [expected, expected]


@pytest.mark.parametrize(
    ("reason", "level"),
    [
        ("audit_chain_invalid", "ERROR"),
        ("audit_head_invalid", "ERROR"),
        ("audit_verification_in_progress", "INFO"),
        ("ready", "INFO"),
        ("database_capability_unavailable", "WARNING"),
        ("postgresql://operator:secret@example.invalid/database", "WARNING"),
    ],
)
def test_database_readiness_reason_is_a_closed_private_signal(reason: str, level: str) -> None:
    output = StringIO()
    logger = logging.Logger("database-readiness-test")
    logger.addHandler(logging.StreamHandler(output))
    RuntimeDiagnosticObserver(StructuredEventLogger(logger)).database_readiness_changed(reason)
    metrics = RuntimeMetrics()
    before = prometheus_samples(metrics)
    metrics.database_readiness_result(reason)
    after = prometheus_samples(metrics)

    known = reason in DATABASE_READINESS_REASONS
    record = json.loads(output.getvalue())
    assert record["event"] == "database_readiness_changed"
    assert record["reason"] == (reason if known else "diagnostic_contract")
    assert (record["level"], record["stage"]) == (level, "readiness_database")
    sample = (
        "ci_coordinator_database_readiness_results_total",
        (("reason", reason if known else "other"),),
    )
    assert (before[sample], after[sample]) == (0, 1)
    assert "secret" not in output.getvalue() and before.keys() == after.keys()


@pytest.mark.parametrize("severity,level", [("INFO", 20), ("WARNING", 30), ("ERROR", 40)])
def test_native_and_json_severity_agree_without_event_field_authority(
    severity: Literal["INFO", "WARNING", "ERROR"], level: int
) -> None:
    records: list[logging.LogRecord] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger = logging.Logger("severity-witness", level=logging.INFO)
    logger.addHandler(Capture())
    structured = StructuredEventLogger(logger)
    structured.emit({"event": "sample", "level": "forged"}, severity=severity)
    structured.emit({"event": "ordinary"})
    RuntimeDiagnosticObserver(structured).unexpected_failure(
        "reconciliation_loop", KeyError("private")
    )
    assert [record.levelno for record in records] == [level, 20, 40]
    assert [json.loads(record.getMessage())["level"] for record in records] == [
        severity,
        "INFO",
        "ERROR",
    ]
    assert json.loads(records[2].getMessage())["stage"] == "reconciliation_loop"


@pytest.mark.parametrize("severity", ["DEBUG", "private-level", 1, None, []])
def test_invalid_severity_becomes_fixed_instrumentation_failure(severity: object) -> None:
    output = StringIO()
    logger = logging.Logger("invalid-level")
    logger.addHandler(logging.StreamHandler(output))
    structured = StructuredEventLogger(logger)
    structured.emit({"event": "discarded"}, severity=cast(Any, severity))
    assert structured.failure_count == 1
    row = json.loads(output.getvalue())
    assert (row["event"], row["level"]) == ("structured_log_failure", "ERROR")
    assert "private-level" not in output.getvalue()


@pytest.mark.parametrize("fault", ["once", "always", "flush", "formatter"])
def test_owned_handler_failure_is_contained_without_raw_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fault: str
) -> None:
    class Stream(StringIO):
        writes = 0
        flushes = 0

        def write(self, text: str) -> int:
            self.writes += 1
            if fault == "always" or (fault == "once" and self.writes == 1):
                raise OSError("private sink diagnostic")
            return super().write(text)

        def flush(self) -> None:
            self.flushes += 1
            if fault == "flush":
                raise OSError("private flush diagnostic")

    class BrokenFormatter(logging.Formatter):
        def format(self, record: logging.LogRecord) -> str:
            raise ValueError("private formatter diagnostic")

    logger = logging.Logger("isolated-runtime-events")
    original_get_logger = logging.getLogger
    monkeypatch.setattr(
        logging,
        "getLogger",
        lambda name=None: logger if name == "ci_coordinator.events" else original_get_logger(name),
    )
    structured = event_logging.default_structured_event_logger()
    handler = cast(logging.StreamHandler[Any], logger.handlers[0])
    stream = Stream()
    handler.setStream(stream)
    if fault == "formatter":
        handler.setFormatter(BrokenFormatter())
    structured.emit({"event": "ordinary"})
    assert structured.failure_count == 1
    assert stream.writes == (0 if fault == "formatter" else 2)
    assert capsys.readouterr().err == ""
    rows = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [row["event"] for row in rows] == (
        ["structured_log_failure"]
        if fault == "once"
        else ["ordinary", "structured_log_failure"]
        if fault == "flush"
        else []
    )


def test_failed_loss_observer_changes_neither_the_caller_nor_the_fallback() -> None:
    output = StringIO()
    logger = logging.Logger("failing-loss-observer")
    logger.addHandler(logging.StreamHandler(output))

    def fail() -> None:
        raise RuntimeError("private observer diagnostic")

    structured = StructuredEventLogger(logger, observe_failure=fail)
    structured.emit(_ExplodingMapping())

    assert structured.failure_count == 1
    assert json.loads(output.getvalue())["event"] == "structured_log_failure"
    assert "private" not in output.getvalue()


def test_fallback_metadata_failure_does_not_escape(monkeypatch: pytest.MonkeyPatch) -> None:
    class BrokenClock:
        @staticmethod
        def now(_zone: object) -> object:
            raise ValueError("private clock diagnostic")

    monkeypatch.setattr(event_logging, "datetime", BrokenClock)
    structured = StructuredEventLogger(logging.Logger("broken-clock"))
    structured.emit({"event": "ordinary"})
    assert structured.failure_count == 1


@pytest.mark.parametrize("foreign_state", ["handler", "filter", "disabled", "level", "propagation"])
def test_default_logger_refuses_foreign_configuration(
    monkeypatch: pytest.MonkeyPatch, foreign_state: str
) -> None:
    logger = logging.Logger("foreign-events")
    if foreign_state == "handler":
        logger.addHandler(logging.NullHandler())
    elif foreign_state == "filter":
        logger.addFilter(logging.Filter())
    elif foreign_state == "disabled":
        logger.disabled = True
    elif foreign_state == "level":
        logger.setLevel(logging.ERROR)
    else:
        logger.propagate = False
    before = (
        list(logger.handlers),
        list(logger.filters),
        logger.disabled,
        logger.level,
        logger.propagate,
    )
    original_get_logger = logging.getLogger
    monkeypatch.setattr(
        logging,
        "getLogger",
        lambda name=None: logger if name == "ci_coordinator.events" else original_get_logger(name),
    )
    with pytest.raises(RuntimeError, match="dedicated runtime logger"):
        event_logging.default_structured_event_logger()
    assert (
        logger.handlers,
        logger.filters,
        logger.disabled,
        logger.level,
        logger.propagate,
    ) == before


def test_dedicated_test_logger_isolated_from_real_pytest_capture(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    isolated = logging.getLogger("ci_coordinator.events")
    assert logging.Logger.manager.loggerDict.get(isolated.name) is not isolated
    first = event_logging.default_structured_event_logger()
    owned_handlers = tuple(isolated.handlers)
    assert len(owned_handlers) == 1
    registered = logging.Logger("dedicated-logger-capture-probe")
    get_logger = logging.getLogger

    def probe_logger(name: str | None = None) -> logging.Logger:
        return registered if name == isolated.name else get_logger(name)

    monkeypatch.setitem(logging.Logger.manager.loggerDict, registered.name, registered)
    with monkeypatch.context() as patch:
        patch.setattr(logging, "getLogger", probe_logger)
        event_logging.default_structured_event_logger()
    probe_handlers = tuple(registered.handlers)
    assert len(probe_handlers) == 1
    assert registered.propagate is False
    capture = LogCaptureHandler()

    with catching_logs(capture, logging.INFO):
        assert capture in registered.handlers
        assert capture not in isolated.handlers
        second = event_logging.default_structured_event_logger()
        assert tuple(isolated.handlers) == owned_handlers
        first.emit({"event": "first"})
        second.emit({"event": "second"})
        assert capture.records == []
        with monkeypatch.context() as patch:
            patch.setattr(logging, "getLogger", probe_logger)
            with pytest.raises(RuntimeError, match="dedicated runtime logger"):
                event_logging.default_structured_event_logger()
        assert capture in registered.handlers

    assert tuple(registered.handlers) == probe_handlers
    assert tuple(isolated.handlers) == owned_handlers
    assert [json.loads(line)["event"] for line in capsys.readouterr().err.splitlines()] == [
        "first",
        "second",
    ]
