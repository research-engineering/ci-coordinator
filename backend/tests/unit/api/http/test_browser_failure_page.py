from __future__ import annotations

import pytest
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient

from ci_coordinator.api.http.browser_failure_page import BrowserFailurePageMiddleware

_HEADERS = {"Cache-Control": "no-store", "X-Frame-Options": "DENY"}


def _client() -> TestClient:
    app = FastAPI()
    app.add_middleware(
        BrowserFailurePageMiddleware,
        paths=frozenset({"/page"}),
        headers=_HEADERS,
        console_path="/console?a=1&b=2",
        sign_in_path="/sign-in",
    )

    @app.api_route("/page", methods=["GET", "HEAD", "POST"])
    @app.api_route("/data", methods=["GET"])
    async def respond(request: Request) -> Response:
        kind = request.query_params["kind"]
        if kind == "empty":
            return Response(status_code=int(request.query_params["status"]))
        if kind == "chunks":

            async def chunks() -> object:
                yield b'{"error":'
                yield b'"unauthenticated"}'

            return StreamingResponse(chunks(), status_code=401)  # type: ignore[arg-type]
        if kind == "text":
            return Response("not json", status_code=502)
        return JSONResponse(
            {"error": kind},
            status_code=int(request.query_params.get("status", "409")),
            headers={"Cache-Control": "public", "Retry-After": "7"},
        )

    return TestClient(app)


@pytest.mark.parametrize(
    ("accept", "page"),
    [
        ("text/html", True),
        ("application/xhtml+xml, Text/HTML;q=0.9, */*;q=0.1", True),
        ("application/json", False),
        ("*/*", False),
        ("text/*", False),
        ("", False),
    ],
)
def test_only_an_explicit_html_preference_receives_a_page(accept: str, page: bool) -> None:
    response = _client().get("/page?kind=stale", headers={"Accept": accept})

    assert response.status_code == 409
    assert response.headers["retry-after"] == "7"
    assert ("<h1>The proposal has changed</h1>" in response.text) is page
    if page:
        assert response.headers.get_list("content-type") == ["text/html; charset=utf-8"]
        assert response.headers.get_list("cache-control") == ["no-store"]
        assert response.headers["x-frame-options"] == "DENY"
        assert '<a href="/console?a=1&amp;b=2">Open the console</a>' in response.text
    else:
        assert response.json() == {"error": "stale"}
        assert response.headers["cache-control"] == "public"


@pytest.mark.parametrize(
    ("method", "target"),
    [
        ("POST", "/page?kind=stale"),
        ("HEAD", "/page?kind=stale"),
        ("GET", "/data?kind=stale"),
        ("GET", "/page?kind=stale&status=302"),
        ("GET", "/page?kind=stale&status=200"),
    ],
)
def test_other_routes_methods_and_successes_are_untouched(method: str, target: str) -> None:
    response = _client().request(
        method, target, headers={"Accept": "text/html"}, follow_redirects=False
    )

    assert response.headers["content-type"] == "application/json"
    assert response.headers["cache-control"] == "public"
    assert "<h1>" not in response.text


@pytest.mark.parametrize(
    ("query", "title"),
    [
        ("kind=chunks", "Your console session has ended"),
        ("kind=empty&status=403", "Access is not permitted"),
        ("kind=empty&status=503", "The service is temporarily unavailable"),
        ("kind=empty&status=500", "Something went wrong"),
        ("kind=text", "Something went wrong"),
        ("kind=%3Cscript%3E", "Something went wrong"),
    ],
)
def test_reason_is_taken_only_from_the_closed_list(query: str, title: str) -> None:
    response = _client().get(f"/page?{query}", headers={"Accept": "text/html"})

    assert f"<h1>{title}</h1>" in response.text
    assert "script" not in response.text
    assert "not json" not in response.text
    assert int(response.headers["content-length"]) == len(response.content)
