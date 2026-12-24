import json
import logging
from collections.abc import Iterable
from io import StringIO
from typing import Any, NamedTuple, cast

import pytest
from ci_economics.archive_analytics_factories import START, analytics_query, analytics_snapshot
from ci_economics.archive_factories import ARCHIVE_TIME, history_dataset
from ci_economics.budget_factories import budget_command
from ci_economics.gap_recovery_factories import gap_command
from ci_economics.observation_factories import observation
from ci_economics.purpose_configuration_factories import purpose_command
from control_plane_http_support import (
    StaticControlPlaneAuthenticator,
    StaticMutationAdmission,
    StaticRoleAdmission,
    human_principal,
)
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ci_coordinator.api.http.app import create_app
from ci_coordinator.api.http.dependencies import (
    CiEconomicsBudgetRouteDependencies,
    CiEconomicsSourceRouteDependencies,
    CiHistoryAnalyticsRouteDependencies,
    CiHistoryReadRouteDependencies,
    CiHistoryRouteDependencies,
    CiObservationRouteDependencies,
    HttpRouteDependencies,
    ObservabilityRouteDependencies,
    PurposeSettingsRouteDependencies,
)
from ci_coordinator.api.http.routers.ci_economics_sources import (
    SOURCE_DISCOVERY_PATH,
    SOURCE_REGISTRATION_PATH,
)
from ci_coordinator.app import ci_history_analytics
from ci_coordinator.app.analytics_configuration import PurposeSettingsService
from ci_coordinator.app.ci_economics import CiEconomicsReadForbidden, CiEconomicsReadUnavailable
from ci_coordinator.app.ci_economics_budgets import CiEconomicsBudgetService
from ci_coordinator.app.ci_economics_sources import (
    CiEconomicsSourceForbidden,
    CiEconomicsSourceUnavailable,
)
from ci_coordinator.app.ci_history_administration import CiHistoryAdministrationService
from ci_coordinator.app.ci_history_analytics import CiHistoryAnalyticsService
from ci_coordinator.app.ci_history_read import CiHistoryReadService
from ci_coordinator.app.ci_observation import CiObservationService
from ci_coordinator.ci_economics.archive_analytics_models import AnalyticsRead
from ci_coordinator.ci_economics.history_read_cursor import HistoryCursorCodec
from ci_coordinator.ci_economics.ports import CiEconomicsStoreUnavailable
from ci_coordinator.observability import (
    RuntimeDiagnosticObserver,
    RuntimeMetrics,
    StructuredEventLogger,
)
from ci_coordinator.operator_controls.auth import RepositoryAccessUnavailable

_SCOPE = {"installationId": 101, "repositoryId": 202}
_REPOSITORY = "/api/v2/economics/repositories/101/202"
_SELECTION = {
    **_SCOPE,
    "generation": 1,
    "configurationRevision": 1,
    "dataRevision": 1,
    "defaultRevision": 1,
    "importedThrough": ARCHIVE_TIME.isoformat(),
    "action": "erase_details",
    "keys": [{"workflowRunId": 303, "runAttempt": 1}],
}


class _Call(NamedTuple):
    method: str
    path: str
    body: object = None


_OPERATIONS = {
    "analytics": _Call(
        "GET",
        _REPOSITORY
        + "/history/analytics?generation=1&createdFrom=2026-01-01T00:00:00Z"
        + "&createdUntil=2026-01-31T00:00:00Z",
    ),
    "settings read": _Call("GET", _REPOSITORY + "/history/analytics/settings?generation=1"),
    "settings write": _Call(
        "PUT",
        _REPOSITORY + "/history/analytics/settings",
        purpose_command().model_dump(mode="json", exclude={"actor"}),
    ),
    "history status": _Call("GET", _REPOSITORY + "/history"),
    "history configuration": _Call(
        "POST",
        "/api/v2/economics/history",
        {
            **_SCOPE,
            "expectedRevision": 0,
            "configuration": history_dataset().configuration.model_dump(mode="json"),
            "initialCreatedFrom": ARCHIVE_TIME.isoformat(),
            "rescan": False,
            "operationId": "operation-1",
        },
    ),
    "gap repair": _Call(
        "POST",
        "/api/v2/economics/history/gaps/retry",
        gap_command().request.model_dump(mode="json"),
    ),
    "archive read": _Call("GET", _REPOSITORY + "/history/archive/records?generation=1"),
    "attempt detail": _Call("GET", _REPOSITORY + "/history/attempts/303/1/detail?generation=1"),
    "retention preview": _Call("POST", "/api/v2/economics/history/retention/preview", _SELECTION),
    "retention apply": _Call(
        "POST",
        "/api/v2/economics/history/retention/apply",
        {"selection": _SELECTION, "reviewedDigest": "a" * 64, "operationId": "apply-retention"},
    ),
    "observation status": _Call("GET", _REPOSITORY + "/observation"),
    "observation gaps": _Call("GET", _REPOSITORY + "/observation/gaps"),
    "observation workflows": _Call("GET", _REPOSITORY + "/observation/workflows"),
    "observation configuration": _Call(
        "POST",
        "/api/v2/economics/observation",
        {
            **_SCOPE,
            "expectedRevision": 2,
            "configuration": observation().configuration.canonical_mapping(),
            "operationId": "operation-1",
        },
    ),
    "budget policies": _Call("GET", _REPOSITORY + "/budget-policies"),
    "budget signals": _Call("GET", _REPOSITORY + "/budget-signals"),
    "budget configuration": _Call(
        "POST",
        "/api/v2/economics/budget-policies",
        {
            **_SCOPE,
            "policyKey": budget_command().policy_key,
            "expectedRevision": 0,
            "configuration": budget_command().configuration.canonical_mapping(),
            "operationId": budget_command().operation_id,
        },
    ),
}
_SOURCES = {
    "source discovery": _Call(
        "POST",
        SOURCE_DISCOVERY_PATH,
        {
            **_SCOPE,
            "createdFrom": "2026-09-04T10:00:00Z",
            "createdThrough": "2026-09-05T10:00:00Z",
            "pageNumber": 1,
        },
    ),
    "source registration": _Call(
        "POST",
        SOURCE_REGISTRATION_PATH,
        {**_SCOPE, "workflowRunId": 303, "runAttempt": 2},
    ),
}


class _Boundary:
    """Answer every asynchronous call with one outcome."""

    def __init__(self, outcome: object = None) -> None:
        self.outcome = outcome

    async def _answer(self, *_args: object, **_kwargs: object) -> object:
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome

    def __getattr__(self, _name: str) -> Any:
        return self._answer


def _app(diagnostics: StringIO, **use_cases: object) -> FastAPI:
    logger = logging.Logger("ci-economics-outcomes")
    logger.addHandler(logging.StreamHandler(diagnostics))
    admission = {
        "authenticator": StaticControlPlaneAuthenticator(human_principal()),
        "role_admission": StaticRoleAdmission(),
    }
    mutation = {**admission, "mutation_admission": StaticMutationAdmission(True)}
    routes: dict[str, Any] = {
        "ci_history_analytics": (CiHistoryAnalyticsRouteDependencies, admission),
        "purpose_settings": (PurposeSettingsRouteDependencies, mutation),
        "ci_history": (CiHistoryRouteDependencies, mutation),
        "ci_history_read": (CiHistoryReadRouteDependencies, mutation),
        "ci_observation": (CiObservationRouteDependencies, mutation),
        "ci_economics_budgets": (CiEconomicsBudgetRouteDependencies, mutation),
        "ci_economics_sources": (CiEconomicsSourceRouteDependencies, mutation),
    }
    dependencies = {
        name: routes[name][0](**routes[name][1], use_case=use_case)
        for name, use_case in use_cases.items()
    }
    return create_app(
        HttpRouteDependencies(
            **dependencies,
            observability=ObservabilityRouteDependencies(
                readiness=cast(Any, _Boundary()),
                metrics=RuntimeMetrics(),
                diagnostics=RuntimeDiagnosticObserver(StructuredEventLogger(logger)),
            ),
        ),
        include_operator_ui=False,
        request_timeout_seconds=30,
    )


def _stub_app(diagnostics: StringIO, boundary: _Boundary) -> FastAPI:
    return _app(
        diagnostics,
        **dict.fromkeys(
            (
                "ci_history_analytics",
                "purpose_settings",
                "ci_history",
                "ci_history_read",
                "ci_observation",
                "ci_economics_budgets",
                "ci_economics_sources",
            ),
            boundary,
        ),
    )


def _service_app(diagnostics: StringIO, authorizer: _Boundary, store: _Boundary) -> FastAPI:
    boundaries: dict[str, Any] = {"authorizer": authorizer, "store": store}
    return _app(
        diagnostics,
        ci_history_analytics=CiHistoryAnalyticsService(**boundaries),
        purpose_settings=PurposeSettingsService(**boundaries),
        ci_history=CiHistoryAdministrationService(**boundaries),
        ci_history_read=CiHistoryReadService(
            **boundaries, cursors=HistoryCursorCodec(b"test-only-archive-cursor-key-value")
        ),
        ci_observation=CiObservationService(
            authorizer=cast(Any, authorizer),
            configuration_store=cast(Any, store),
            query=cast(Any, store),
            workflow_catalog=cast(Any, store),
        ),
        ci_economics_budgets=CiEconomicsBudgetService(**boundaries),
    )


def _unexpected(diagnostics: StringIO) -> list[tuple[str, str, str]]:
    records = [json.loads(line) for line in diagnostics.getvalue().splitlines()]
    diagnostics.seek(0)
    diagnostics.truncate()
    return [
        (record["stage"], record["exceptionType"], record["correlationId"])
        for record in records
        if record["event"] == "unexpected_failure"
    ]


def _assert_one_redacted_defect(
    client: TestClient, call: _Call, diagnostics: StringIO, exception_types: Iterable[str]
) -> None:
    response = client.request(call.method, call.path, json=call.body)
    assert (response.status_code, response.json()) == (500, {"code": "internal_error"})
    assert response.headers["cache-control"] == "no-store"
    failures = _unexpected(diagnostics)
    assert len(failures) == 1
    stage, exception_type, correlation_id = failures[0]
    assert stage == "http_request" and exception_type in exception_types
    assert correlation_id == response.headers["x-correlation-id"]


def _assert_declared(
    client: TestClient, call: _Call, diagnostics: StringIO, expected: tuple[int, str]
) -> None:
    response = client.request(call.method, call.path, json=call.body)
    assert (response.status_code, response.json()) == (
        expected[0],
        {"ok": False, "error": expected[1]},
    )
    assert _unexpected(diagnostics) == []


@pytest.mark.parametrize("operation", [*_OPERATIONS, *_SOURCES])
def test_only_a_declared_use_case_refusal_is_unavailability(operation: str) -> None:
    call = {**_OPERATIONS, **_SOURCES}[operation]
    forbidden, unavailable = (
        (CiEconomicsSourceForbidden(), CiEconomicsSourceUnavailable())
        if operation in _SOURCES
        else (CiEconomicsReadForbidden(), CiEconomicsReadUnavailable())
    )
    diagnostics, use_case = StringIO(), _Boundary()
    with TestClient(_stub_app(diagnostics, use_case), raise_server_exceptions=False) as client:
        use_case.outcome = object()
        _assert_one_redacted_defect(client, call, diagnostics, {"RuntimeError"})
        use_case.outcome = forbidden
        _assert_declared(client, call, diagnostics, (403, "forbidden"))
        use_case.outcome = unavailable
        _assert_declared(client, call, diagnostics, (503, "unavailable"))


@pytest.mark.parametrize("operation", _OPERATIONS)
def test_only_a_declared_dependency_failure_is_unavailability(operation: str) -> None:
    call = _OPERATIONS[operation]
    diagnostics, authorizer, store = StringIO(), _Boundary(True), _Boundary()
    app = _service_app(diagnostics, authorizer, store)
    with TestClient(app, raise_server_exceptions=False) as client:
        store.outcome = object()
        _assert_one_redacted_defect(client, call, diagnostics, {"RuntimeError", "ValidationError"})
        for defect in (TypeError("private"), ValueError("private"), TimeoutError("private")):
            store.outcome = defect
            _assert_one_redacted_defect(client, call, diagnostics, {type(defect).__name__})
        store.outcome = CiEconomicsStoreUnavailable("private")
        if operation != "observation workflows":
            _assert_declared(client, call, diagnostics, (503, "unavailable"))
        authorizer.outcome = RepositoryAccessUnavailable()
        _assert_declared(client, call, diagnostics, (503, "unavailable"))


@pytest.mark.parametrize("defect", [TypeError, ValueError, OverflowError])
def test_failed_archive_calculation_is_a_defect_after_a_successful_read(
    monkeypatch: pytest.MonkeyPatch, defect: type[Exception]
) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise defect("private")

    query = analytics_query(created_from=START, workflow_id=None, job_name=None, horizon_days=7)
    store = _Boundary(AnalyticsRead(analytics_snapshot(query=query), False))
    diagnostics = StringIO()
    app = _service_app(diagnostics, _Boundary(True), store)
    with TestClient(app, raise_server_exceptions=False) as client:
        call = _OPERATIONS["analytics"]
        assert client.request(call.method, call.path).json()["outcome"] == "available"
        monkeypatch.setattr(ci_history_analytics, "summarize_archive", fail)
        _assert_one_redacted_defect(client, call, diagnostics, {defect.__name__})
