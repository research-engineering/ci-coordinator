"""Readable failures for routes that a browser reaches only by navigation."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from html import escape
from typing import Final

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send


@dataclass(frozen=True, slots=True)
class _Failure:
    title: str
    explanation: str
    sign_in: bool = False


_FAILURES: Final[Mapping[str, _Failure]] = {
    "invalid_login": _Failure(
        "Sign-in was not completed",
        "It was cancelled, declined, already used, or left open for more than five minutes. If "
        "it happens again, ask an administrator to check your account roles.",
        sign_in=True,
    ),
    "unauthenticated": _Failure(
        "Your console session has ended",
        "Sign in again, then repeat the action in the console.",
        sign_in=True,
    ),
    "forbidden": _Failure(
        "Access is not permitted",
        "Your console account does not have the role or repository access that this step needs. "
        "After an administrator grants it, sign in again.",
        sign_in=True,
    ),
    "invalid_callback": _Failure(
        "GitHub verification was not completed",
        "It was cancelled, left open for more than five minutes, or started in another console "
        "session. Select Verify authority in the console to start again.",
    ),
    "reviewer_forbidden": _Failure(
        "GitHub did not confirm repository permission",
        "The selected GitHub account needs the maintain or admin role in this repository. Check "
        "the selected account, the GitHub App installation and the repository role, then select "
        "Verify authority again.",
    ),
    "replayed": _Failure(
        "This verification can no longer be used",
        "It expired or was already used. Select Verify authority in the console to start again.",
    ),
    "stale": _Failure(
        "The proposal has changed",
        "The default branch no longer produces the proposal that you verified. Refresh discovery "
        "and review the new proposal.",
    ),
    "blocked": _Failure(
        "The proposal can no longer be reviewed",
        "Refresh discovery in the console and resolve the reported blockers.",
    ),
    "baseline_conflict": _Failure(
        "The active configuration has changed",
        "Refresh the console and review the proposal against the current configuration.",
    ),
    "epoch_conflict": _Failure(
        "The proposed configuration conflicts with a retained one",
        "Another verification of the same proposal ends the same way. Refresh discovery in the "
        "console and continue only if it shows a different proposal.",
    ),
    "operation_conflict": _Failure(
        "This verification conflicts with a retained review",
        "Refresh the console and start a new verification.",
    ),
    "diff_limit": _Failure(
        "The configuration change is too large to review",
        "Reduce the difference from the active configuration, then review the new proposal.",
    ),
    "rate_limited": _Failure(
        "Too many requests",
        "Wait a few seconds, then try again.",
    ),
    "overloaded": _Failure(
        "The service is busy",
        "Wait a few seconds, then try again.",
    ),
    "unavailable": _Failure(
        "The service is temporarily unavailable",
        "A required service, such as the identity provider, GitHub or the database, did not "
        "respond. Try again in a few minutes.",
    ),
}
_UNKNOWN: Final = _Failure(
    "Something went wrong",
    "The request could not be completed. Return to the console and try again.",
)
# The workbench rejects without a body, so its two failures are named by status.
_UNNAMED: Final[Mapping[int, str]] = {403: "forbidden", 503: "unavailable"}


class BrowserFailurePageMiddleware:
    """Answer a failed page navigation with a static page instead of an API payload.

    Status and unrelated headers are preserved. Only an explicit ``text/html`` preference
    selects the page, so API clients keep the JSON contract.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        paths: frozenset[str],
        headers: Mapping[str, str],
        console_path: str,
        sign_in_path: str,
    ) -> None:
        self._app = app
        self._paths = paths
        page_headers = {**headers, "Content-Type": "text/html; charset=utf-8"}
        self._headers = tuple(
            (name.lower().encode("ascii"), value.encode("ascii"))
            for name, value in page_headers.items()
        )
        self._replaced = frozenset({b"content-length", *(name for name, _ in self._headers)})
        self._pages = {
            code: _render(failure, console_path=console_path, sign_in_path=sign_in_path)
            for code, failure in _FAILURES.items()
        }
        self._unknown = _render(_UNKNOWN, console_path=console_path, sign_in_path=sign_in_path)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] != "GET"
            or scope["path"] not in self._paths
            or not _requests_page(Headers(scope=scope))
        ):
            await self._app(scope, receive, send)
            return
        failure: Message | None = None
        payload = bytearray()

        async def project(message: Message) -> None:
            nonlocal failure
            if message["type"] == "http.response.start" and message["status"] >= 400:
                failure = message
                return
            if failure is None:
                await send(message)
                return
            payload.extend(message.get("body", b""))
            if message.get("more_body", False):
                return
            page = self._page(failure["status"], bytes(payload))
            retained = [
                (name, value)
                for name, value in failure.get("headers", ())
                if name.lower() not in self._replaced
            ]
            length = (b"content-length", str(len(page)).encode("ascii"))
            await send({**failure, "headers": [*retained, *self._headers, length]})
            await send({"type": "http.response.body", "body": page})

        await self._app(scope, receive, project)

    def _page(self, status: int, payload: bytes) -> bytes:
        try:
            value = json.loads(payload) if payload else {"error": _UNNAMED.get(status)}
        except ValueError:
            return self._unknown
        code = value.get("error") if isinstance(value, dict) else None
        return self._pages.get(code, self._unknown) if isinstance(code, str) else self._unknown


def _requests_page(headers: Headers) -> bool:
    return any(
        media_range.partition(";")[0].strip().lower() == "text/html"
        for line in headers.getlist("accept")
        for media_range in line.split(",")
    )


def _render(failure: _Failure, *, console_path: str, sign_in_path: str) -> bytes:
    path, label = (
        (sign_in_path, "Sign in again") if failure.sign_in else (console_path, "Open the console")
    )
    return (
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta name="color-scheme" content="light dark">\n'
        f"<title>{escape(failure.title)} - CI Coordinator</title>\n</head>\n<body>\n<main>\n"
        f"<h1>{escape(failure.title)}</h1>\n<p>{escape(failure.explanation)}</p>\n"
        f'<p><a href="{escape(path)}">{label}</a></p>\n</main>\n</body>\n</html>\n'
    ).encode()
