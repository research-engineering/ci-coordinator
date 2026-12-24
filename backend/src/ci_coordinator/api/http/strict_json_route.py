import json
import re
from collections.abc import Callable, Coroutine
from typing import Final

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import Response
from fastapi.routing import APIRoute

from ci_coordinator.kernel import StrictJsonError, load_strict_json
from ci_coordinator.kernel.canonical_json import JsonResourceLimits

# One lexical element: a string, an opening bracket, a comma or any other run.
# Possessive repeats keep the scan linear. Group 1 is a quote that never closes.
_JSON_ELEMENT: Final = re.compile(
    r'[ \t\n\r]*+(?:"[^"\\]*+(?:\\.[^"\\]*+)*+"|(")|[{\[,]|[^ \t\n\r{\[,"]++)',
    re.DOTALL,
)


def strict_json_route(
    *,
    methods: frozenset[str] | None,
    maximum_bytes: int,
    resource_limits: JsonResourceLimits,
    invalid_response: Callable[[], Response],
) -> type[APIRoute]:
    class StrictJsonRoute(APIRoute):
        def get_route_handler(self) -> Callable[[Request], Coroutine[object, object, Response]]:
            native = super().get_route_handler()

            async def admitted(request: Request) -> Response:
                if methods is None or request.method in methods:
                    headers = request.scope["headers"]
                    if tuple(
                        value for name, value in headers if name.lower() == b"content-type"
                    ) != (b"application/json",) or any(
                        name.lower() == b"content-encoding" for name, _ in headers
                    ):
                        return invalid_response()
                    try:
                        load_strict_json(
                            await request.body(),
                            max_bytes=maximum_bytes,
                            resource_limits=resource_limits,
                        )
                    except StrictJsonError:
                        return invalid_response()
                return await native(request)

            return admitted

    return StrictJsonRoute


def bounded_json_route(*, maximum_elements: int) -> type[APIRoute]:
    """Bound the lexical size of a JSON body before the framework parses it.

    Native validation allocates one error for every unknown member and runs on
    the event loop, where the request deadline cannot interrupt it. A byte limit
    alone therefore does not bound that work.
    """

    class BoundedJsonRoute(APIRoute):
        def get_route_handler(self) -> Callable[[Request], Coroutine[object, object, Response]]:
            native = super().get_route_handler()
            if self.body_field is None:
                return native

            async def admitted(request: Request) -> Response:
                if not _has_bounded_elements(await request.body(), maximum_elements):
                    raise RequestValidationError(())
                return await native(request)

            return admitted

    return BoundedJsonRoute


def _has_bounded_elements(body: bytes, maximum_elements: int) -> bool:
    try:
        # The exact decoding of json.loads: the scan and the parser must read one text.
        text = body.decode(json.detect_encoding(body), "surrogatepass")
    except UnicodeDecodeError:
        return False
    position = 0
    for _ in range(maximum_elements + 1):
        element = _JSON_ELEMENT.match(text, position)
        if element is None:
            return True
        if element[1] is not None:
            return False
        position = element.end()
    return False
