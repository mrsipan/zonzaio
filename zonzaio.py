import inspect
import json
import re
from typing import Any, Callable, Dict, List, Optional

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

__all__ = ["Application", "query", "post"]


class FunctionCallPlan:
    __slots__ = ("names_required", "values_default", "attr_source")

    def __init__(self, fn: Callable, attr_source: str = "params"):
        sig = inspect.signature(fn)
        params = list(sig.parameters.values())
        self.names_required = [
            p.name
            for p in params[1:] if p.default is inspect.Parameter.empty
            ]
        self.values_default = {
            p.name: p.default
            for p in params[1:]
            if p.default is not inspect.Parameter.empty
            }
        self.attr_source = attr_source


class Route:
    __slots__ = (
        "handler_function", "plan", "regex", "methods", "content_type",
        "path"
        )

    def __init__(self, handler_function: Callable, prefix: str = ""):
        self.handler_function = handler_function
        self.content_type = getattr(
            handler_function, "_bobo_content_type",
            "text/html; charset=UTF-8"
            )
        self.methods = getattr(handler_function, "_bobo_methods", None)

        path_raw = getattr(
            handler_function, "_bobo_route",
            "/" + handler_function.__name__
            )
        self.path = (prefix.rstrip("/") + "/" +
                     path_raw.lstrip("/")).replace("//", "/")

        self.plan = FunctionCallPlan(
            handler_function,
            getattr(handler_function, "_bobo_params", "params"),
            )
        self.regex = self._compile(self.path)

    def _compile(self, path: str) -> re.Pattern:
        regex_string = re.sub(
            r"/:([a-zA-Z]\w*)", r"/(?P<\1>[^/]+)", path
            )
        return re.compile(regex_string + "$")

    async def handle(self, request: Request) -> Optional[Response]:
        if self.methods and request.method not in self.methods:
            return None

        matcher = self.regex.match(request.url.path)
        if not matcher:
            return None

        kwargs = matcher.groupdict()
        json_data = {}
        form_data = None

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
                        {"error": "Malformed JSON"}, status_code=400
                        )
            elif self.plan.attr_source == "POST" or (
                self.plan.attr_source == "params" and
                request.method in ("POST", "PUT", "PATCH")
                ):
                form_data = await request.form()

        for name in self.plan.names_required:
            if name in kwargs:
                continue
            if name in json_data:
                kwargs[name] = json_data[name]
            elif form_data and name in form_data:
                kwargs[name] = form_data[name]
            elif name in request.query_params:
                kwargs[name] = request.query_params[name]
            else:
                return JSONResponse(
                    {"error": f"Missing argument: {name}"},
                    status_code=400
                    )

        for name, default in self.plan.values_default.items():
            if name not in kwargs:
                kwargs[name] = default

        result = self.handler_function(request, **kwargs)
        if inspect.iscoroutine(result):
            result = await result

        return self._build_response(result)

    def _build_response(self, rv: Any) -> Response:
        if isinstance(rv, Response):
            return rv
        if "application/json" in self.content_type:
            return JSONResponse(rv, media_type=self.content_type)
        if isinstance(rv, (str, bytes)):
            return Response(rv, media_type=self.content_type)
        return Response(str(rv), media_type=self.content_type)


class Application:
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
        route = Route(fn, prefix=self.prefix)
        seg = route.path.lstrip("/").split("/")[0]
        if seg and not seg.startswith(":"):
            self.buckets.setdefault(seg, []).append(route)
        else:
            self.dynamics.append(route)

    async def __call__(
        self, scope: Dict, receive: Callable, send: Callable
        ) -> None:
        if scope["type"] != "http":
            return
        request = Request(scope, receive)
        seg = request.url.path.lstrip("/").split("/")[0]
        routes = self.buckets.get(seg, []) + self.dynamics
        for route in routes:
            response = await route.handle(request)
            if response is not None:
                await response(scope, receive, send)
                return
        response = JSONResponse({"error": "Not found"}, status_code=404)
        await response(scope, receive, send)


def _tag(fn, route, methods, content_type, source):
    fn._bobo_route = route
    fn._bobo_methods = methods
    fn._bobo_content_type = content_type
    fn._bobo_params = source
    return fn


def query(route: str, content_type: str = "text/html; charset=UTF-8"):
    def decorator(fn):
        return _tag(
            fn, route, ("GET", "POST", "HEAD"), content_type, "params"
            )

    return decorator


def post(route: str, content_type: str = "application/json"):
    def decorator(fn):
        return _tag(fn, route, ("POST", ), content_type, "POST")

    return decorator
