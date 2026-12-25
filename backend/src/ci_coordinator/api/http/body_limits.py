"""Path-owned raw-body limits applied before FastAPI parsing or authentication."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from anyio.lowlevel import checkpoint
from starlette.routing import compile_path
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ci_coordinator.kernel import (
    GrowingAdmissionLease,
    NoQueueAdmission,
    WeightedNoQueueAdmission,
)

MAX_CONCURRENT_BODY_REQUESTS: Final = 8
DEFAULT_MAXIMUM_RETAINED_BODY_BYTES: Final = 32 * 1_024 * 1_024
_ASCII_ZERO: Final = ord("0")
_INVALID_CONTENT_LENGTH: Final = -1
_BODY_READ_CHECKPOINT_MESSAGES: Final = 64

type RawHeaders = Sequence[tuple[bytes, bytes]]
type HeaderRejection = tuple[int, Mapping[str, object]]


@dataclass(frozen=True, slots=True)
class BodyLimitPolicy:
    path: str
    maximum_body_bytes: int
    invalid_content_length_response: Mapping[str, object]
    too_large_response: Mapping[str, object]
    overload_response: Mapping[str, object]
    timeout_response: Mapping[str, object]
    methods: frozenset[str] = frozenset({"POST"})
    # Rejects a request whose header lines alone prove that its body cannot be admitted.
    reject_headers: Callable[[RawHeaders], HeaderRejection | None] | None = None
    # Shortens the runtime request deadline for this route; it can never extend it.
    timeout_seconds: int | None = None
    # Replaces the common lane width for a route whose admitted requests may wait.
    maximum_concurrent_requests: int | None = None
    # Caps the part of the process budget that this route's bodies may retain together.
    maximum_retained_bytes: int | None = None

    def __post_init__(self) -> None:
        if type(self.path) is not str or not self.path.startswith("/"):
            raise ValueError("body-limit path must be an absolute path")
        if type(self.maximum_body_bytes) is not int or self.maximum_body_bytes < 1:
            raise ValueError("body-limit maximum must be positive")
        if self.maximum_concurrent_requests is not None and (
            type(self.maximum_concurrent_requests) is not int
            or self.maximum_concurrent_requests < 1
        ):
            raise ValueError("body-limit concurrency must be positive")
        if self.maximum_retained_bytes is not None and (
            type(self.maximum_retained_bytes) is not int
            or self.maximum_retained_bytes < self.maximum_body_bytes
        ):
            raise ValueError("body-limit share must admit one body of the route maximum")
        if (
            type(self.methods) is not frozenset
            or not self.methods
            or any(
                type(method) is not str
                or not method
                or not method.isascii()
                or method != method.upper()
                for method in self.methods
            )
        ):
            raise ValueError("body-limit methods must be uppercase ASCII tokens")


class RequestBodyLimitMiddleware:
    """Bound body bytes and process-retained body concurrency."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        policies: tuple[BodyLimitPolicy, ...],
        max_concurrent_requests: int = MAX_CONCURRENT_BODY_REQUESTS,
        maximum_retained_body_bytes: int = DEFAULT_MAXIMUM_RETAINED_BODY_BYTES,
    ) -> None:
        self._app = app
        self._policies = {policy.path: policy for policy in policies}
        if len(self._policies) != len(policies):
            raise ValueError("body-limit policies must not repeat a path")
        self._path_matchers = tuple((compile_path(policy.path)[0], policy) for policy in policies)
        if type(max_concurrent_requests) is not int or max_concurrent_requests < 1:
            raise ValueError("body admission concurrency must be positive")
        if (
            type(maximum_retained_body_bytes) is not int
            or maximum_retained_body_bytes < 1
            or any(policy.maximum_body_bytes > maximum_retained_body_bytes for policy in policies)
        ):
            raise ValueError("retained-body budget must admit every route maximum")
        self._admissions = {
            path: NoQueueAdmission(policy.maximum_concurrent_requests or max_concurrent_requests)
            for path, policy in self._policies.items()
        }
        self._route_budgets = {
            path: WeightedNoQueueAdmission(policy.maximum_retained_bytes)
            for path, policy in self._policies.items()
            if policy.maximum_retained_bytes is not None
        }
        self._retained_body_budget = WeightedNoQueueAdmission(maximum_retained_body_bytes)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        policy = self._policy_for_scope(scope) if scope["type"] == "http" else None
        if policy is None:
            await self._app(scope, receive, send)
            return
        content_length = _bounded_content_length(
            scope.get("headers", ()),
            policy.maximum_body_bytes,
        )
        if content_length == _INVALID_CONTENT_LENGTH:
            await _send_json(send, 400, policy.invalid_content_length_response)
            return
        if content_length is not None and content_length > policy.maximum_body_bytes:
            await _send_json(send, 413, policy.too_large_response)
            return
        rejection = (
            None
            if policy.reject_headers is None
            else policy.reject_headers(scope.get("headers", ()))
        )
        if rejection is not None:
            await _send_json(send, *rejection)
            return
        path_lease = self._admissions[policy.path].try_acquire()
        if path_lease is None:
            await _send_json(send, 503, policy.overload_response)
            return
        body_lease = None
        route_lease = None
        try:
            route_budget = self._route_budgets.get(policy.path)
            if route_budget is not None:
                route_lease = route_budget.try_acquire_growing()
            body_lease = self._retained_body_budget.try_acquire_growing()
            if body_lease is None:
                await _send_json(send, 503, policy.overload_response)
                return
            # All leases remain owned while downstream can retain the replayed
            # body; releasing after reading would not bound retained bytes.
            try:
                body = await _read_bounded_body(
                    receive,
                    policy.maximum_body_bytes,
                    expected_body_bytes=content_length,
                    body_lease=body_lease,
                    route_lease=route_lease,
                )
            except _BodyLengthMismatch:
                await _send_json(send, 400, policy.invalid_content_length_response)
                return
            except _BodyTooLarge:
                await _send_json(send, 413, policy.too_large_response)
                return
            except _BodyBudgetExceeded:
                await _send_json(send, 503, policy.overload_response)
                return
            if body is None:
                return
            await self._app(scope, _replay_body(body, receive), send)
        finally:
            try:
                if body_lease is not None:
                    body_lease.release()
                if route_lease is not None:
                    route_lease.release()
            finally:
                path_lease.release()

    def _policy_for_scope(self, scope: Scope) -> BodyLimitPolicy | None:
        path = scope["path"]
        method = str(scope.get("method", "")).upper()
        matches = tuple(
            policy
            for matcher, policy in self._path_matchers
            if method in policy.methods and matcher.match(path)
        )
        if len(matches) > 1:
            raise RuntimeError("body-limit path policies are ambiguous")
        return matches[0] if matches else None


def _bounded_content_length(
    headers: RawHeaders,
    maximum_body_bytes: int,
) -> int | None:
    """Return absent, invalid, admitted, or one bounded oversized sentinel."""
    values = [value for name, value in headers if name.lower() == b"content-length"]
    if not values:
        return None
    if len(values) != 1 or not values[0].isdigit():
        return _INVALID_CONTENT_LENGTH
    declared = 0
    for digit in values[0]:
        declared = declared * 10 + digit - _ASCII_ZERO
        if declared > maximum_body_bytes:
            return maximum_body_bytes + 1
    return declared


async def _read_bounded_body(
    receive: Receive,
    maximum_body_bytes: int,
    *,
    expected_body_bytes: int | None,
    body_lease: GrowingAdmissionLease,
    route_lease: GrowingAdmissionLease | None = None,
) -> bytes | None:
    body: bytes | bytearray = b""
    body_bytes = 0
    messages_since_checkpoint = 0
    while True:
        if messages_since_checkpoint == _BODY_READ_CHECKPOINT_MESSAGES:
            await checkpoint()
            messages_since_checkpoint = 0
        message = await receive()
        messages_since_checkpoint += 1
        if message["type"] == "http.disconnect":
            return None
        if message["type"] != "http.request":
            del message
            continue
        chunk = message.get("body", b"")
        if type(chunk) is not bytes:
            raise _BodyLengthMismatch
        chunk_bytes = len(chunk)
        candidate_bytes = body_bytes + chunk_bytes
        if candidate_bytes > maximum_body_bytes:
            raise _BodyTooLarge
        if expected_body_bytes is not None and candidate_bytes > expected_body_bytes:
            raise _BodyLengthMismatch
        complete = not message.get("more_body", False)
        if complete and expected_body_bytes is not None and candidate_bytes != expected_body_bytes:
            raise _BodyLengthMismatch
        if chunk_bytes:
            if route_lease is not None and not route_lease.try_grow(chunk_bytes):
                raise _BodyBudgetExceeded
            if not body_lease.try_grow(chunk_bytes):
                raise _BodyBudgetExceeded
            if body_bytes == 0:
                body = chunk
            else:
                if isinstance(body, bytes):
                    body = bytearray(body)
                body.extend(chunk)
            body_bytes = candidate_bytes
        del chunk, message
        if complete:
            if isinstance(body, bytes):
                return body
            result = bytes(body)
            del body
            return result


def _replay_body(body: bytes, receive_after_body: Receive) -> Receive:
    sent = False

    async def receive() -> Message:
        nonlocal sent
        if sent:
            return await receive_after_body()
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return receive


class _BodyTooLarge(Exception):
    pass


class _BodyLengthMismatch(Exception):
    pass


class _BodyBudgetExceeded(Exception):
    pass


async def _send_json(send: Send, status_code: int, payload: Mapping[str, object]) -> None:
    body = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")
    start: Message = {
        "type": "http.response.start",
        "status": status_code,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
            (b"cache-control", b"no-store"),
        ],
    }
    await send(start)
    await send({"type": "http.response.body", "body": body})
