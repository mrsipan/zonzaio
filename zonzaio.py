"""
Asyncio / ASGI version of a Bobo-like web framework.

Uses Starlette for request/response objects and runs on any ASGI server (uvicorn, hypercorn, etc.).
Handler functions can be async or sync – the framework will await them appropriately.
"""

import inspect
import json
import re
import sys
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union

from starlette.datastructures import FormData, QueryParams
from starlette.requests import Request
from starlette.responses import (
    HTMLResponse, JSONResponse, PlainTextResponse, Response
    )

# ---------------------------------------------------------------------------
# 1. The Call Plan (Zero-Reflection Runtime)
# ---------------------------------------------------------------------------


class FunctionCallPlan:
    """
    Pre-analyzes function signatures to avoid 'inspect' during request processing.
    Identical to the original, works for both sync and async functions.
    """
    __slots__ = ('names_required', 'values_default', 'attr_source')

    def __init__(self, fn: Callable, attr_source: str = 'params'):
        sig = inspect.signature(fn)
        params = list(sig.parameters.values())

        # First parameter is always the request object (starlette Request)
        self.names_required = [
            param.name for param in params[1:]
            if param.default is inspect.Parameter.empty
            ]
        self.values_default = {
            param.name: param.default
            for param in params[1:]
            if param.default is not inspect.Parameter.empty
            }
        self.attr_source = attr_source


# ---------------------------------------------------------------------------
# 2. Optimized Route & Execution (Async)
# ---------------------------------------------------------------------------


class Route:
    """
    Async route handler that extracts path variables, JSON, query, and form data
    and calls the underlying handler (sync or async).
    """
    __slots__ = (
        'handler_function', 'plan', 'regex', 'methods', 'content_type',
        'path'
        )

    def __init__(self, handler_function: Callable, prefix: str = ""):
        self.handler_function = handler_function
        self.content_type = getattr(
            handler_function, '_bobo_content_type',
            'text/html; charset=UTF-8'
            )
        self.methods = getattr(handler_function, '_bobo_methods', None)

        path_raw = getattr(
            handler_function, '_bobo_route',
            '/' + handler_function.__name__
            )
        self.path = (prefix.rstrip('/') + '/' +
                     path_raw.lstrip('/')).replace('//', '/')

        self.plan = FunctionCallPlan(
            handler_function,
            getattr(handler_function, '_bobo_params', 'params')
            )
        self.regex = self._compile(self.path)

    def _compile(self, path: str) -> re.Pattern:
        """Converts Bobo-style paths (/:id) into regex named groups."""
        regex_string = re.sub(
            r'/:([a-zA-Z]\w*)', r'/(?P<\1>[^/]+)', path
            )
        return re.compile(regex_string + '$')

    async def handle(self, request: Request) -> Optional[Response]:
        """
        Async request handling:
        1. Match path and method
        2. Extract arguments from path, JSON body, query, form
        3. Await handler (if async) or call it directly
        4. Convert return value to a proper Response
        """
        # 1. Method and Path Matching
        if self.methods and request.method not in self.methods:
            return None

        if matcher := self.regex.match(request.url.path) is None:
            return None

        # 2. Build kwargs with path variables
        kwargs: Dict[str, Any] = matcher.groupdict()

        # Parse request body once if needed
        json_data: Dict[str, Any] = {}
        form_data: Optional[FormData] = None

        # Only parse body if we might need it
        need_body = any(
            name not in kwargs for name in self.plan.names_required
            )
        if need_body:
            content_type = request.headers.get("content-type", "")
            if "application/json" in content_type:
                try:
                    json_data = await request.json()
                    if not isinstance(json_data, dict):
                        json_data = {}
                except (ValueError, json.JSONDecodeError):
                    return JSONResponse(
                        {"error": "Malformed JSON body"},
                        status_code=400
                        )
            elif self.plan.attr_source == 'POST' or (
                self.plan.attr_source == 'params' and
                request.method in ("POST", "PUT", "PATCH")
                ):
                # Parse form data for POST bodies
                if (
                    content_type.
                    startswith("application/x-www-form-urlencoded") or
                    content_type.startswith("multipart/form-data")
                    ):
                    form_data = await request.form()

        # Collect query params (for 'params' source)
        query_params = request.query_params if self.plan.attr_source == 'params' else None

        # Fill required arguments
        for name in self.plan.names_required:
            if name in kwargs:
                continue

            # Priority: Path > JSON > Form > Query
            if name in json_data:
                kwargs[name] = json_data[name]
            elif form_data is not None and name in form_data:
                kwargs[name] = form_data[name]
            elif query_params is not None and name in query_params:
                kwargs[name] = query_params[name]
            else:
                return JSONResponse(
                    {"error": f"Missing argument: {name}"},
                    status_code=400
                    )

        # Apply defaults for missing optional parameters
        for name, default in self.plan.values_default.items():
            if name not in kwargs:
                kwargs[name] = default

        # 3. Execute handler (async or sync)
        result = self.handler_function(request, **kwargs)
        if inspect.iscoroutine(result):
            result = await result

        # 4. Convert result to Response
        return self._build_response(result)

    def _build_response(self, rv: Any) -> Response:
        """Convert handler return value into a Starlette Response."""
        if isinstance(rv, Response):
            return rv

        # JSON Response
        if 'application/json' in self.content_type:
            try:
                return JSONResponse(rv, media_type=self.content_type)
            except (TypeError, ValueError) as err:
                raise TypeError(
                    f"Failed to marshal JSON response: {err}"
                    )

        # String or bytes
        if isinstance(rv, (str, bytes)):
            if isinstance(rv, bytes):
                return Response(
                    content=rv, media_type=self.content_type
                    )

            # Extract charset
            charset_match = re.search(
                r'charset=([\w-]+)', self.content_type
                )
            encoding = charset_match.group(
                1
                ) if charset_match else 'utf-8'
            return Response(
                content=rv.encode(encoding),
                media_type=self.content_type
                )

        # Fallback to plain text representation
        return PlainTextResponse(str(rv), media_type=self.content_type)


# ---------------------------------------------------------------------------
# 3. Decorators (Unchanged API)
# ---------------------------------------------------------------------------


def _tag(
    fn: Callable, route: str, methods: List[str], content_type: str,
    source: str
    ) -> Callable:
    """Attach metadata for the Route class."""
    fn._bobo_route = route
    fn._bobo_methods = methods
    fn._bobo_content_type = content_type
    fn._bobo_params = source
    return fn


def query(
    route: str,
    content_type: str = 'text/html; charset=UTF-8'
    ) -> Callable:
    """Decorator for endpoints accepting GET/POST/HEAD, using 'params' (query + form)."""
    def decorator(fn: Callable) -> Callable:
        return _tag(
            fn, route, ('GET', 'POST', 'HEAD'), content_type, 'params'
            )

    return decorator


def post(
    route: str, content_type: str = 'application/json'
    ) -> Callable:
    """Decorator for POST-only endpoints, using 'POST' body (form or JSON)."""
    def decorator(fn: Callable) -> Callable:
        return _tag(fn, route, ('POST', ), content_type, 'POST')

    return decorator


# ---------------------------------------------------------------------------
# 4. ASGI Application (Bucket Routing)
# ---------------------------------------------------------------------------


class Application:
    """
    ASGI application that routes requests using a bucket-of-first-segment strategy.
    Handles both sync and async handler functions.
    """
    def __init__(
        self,
        resources: Optional[List[Callable]] = None,
        prefix: str = ""
        ):
        self.prefix = prefix
        self.buckets: Dict[str, List[Route]] = {}
        self.dynamics: List[Route] = []
        for rz in resources or []:
            self.register(rz)

    def register(self, fn: Callable) -> None:
        """Register a handler function, building its Route."""
        route = Route(fn, prefix=self.prefix)
        seg = route.path.lstrip('/').split('/')[0]
        if seg and not seg.startswith(':'):
            self.buckets.setdefault(seg, []).append(route)
        else:
            self.dynamics.append(route)

    async def __call__(
        self, scope: Dict, receive: Callable, send: Callable
        ) -> None:
        """ASGI entry point."""
        if scope['type'] != 'http':
            # Not handling websockets/lifespan here
            return

        request = Request(scope, receive)
        seg = request.url.path.lstrip('/').split('/')[0]

        # Try bucket first, then dynamics
        routes_to_check = self.buckets.get(seg, []) + self.dynamics
        for route in routes_to_check:
            response = await route.handle(request)
            if response is not None:
                await response(scope, receive, send)
                return

        # 404 Not Found
        response = JSONResponse({"error": "Not found"}, status_code=404)
        await response(scope, receive, send)

    @classmethod
    def from_module(cls, name: str, prefix: str = "") -> "Application":
        """Build an app from all decorated functions in a module."""
        module = sys.modules[name]
        handlers = [
            value for value in vars(module).values()
            if hasattr(value, '_bobo_route')
            ]
        return cls(handlers, prefix=prefix)


# ---------------------------------------------------------------------------
# Example Usage (for reference)
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    # Example handler
    @query('/hello/:name')
    async def hello(
        request: Request, name: str, greeting: str = "Hello"
        ):
        return f"{greeting}, {name}!"

    app = Application([hello])

    # Run with: uvicorn example:app
