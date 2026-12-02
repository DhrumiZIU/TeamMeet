"""
app/core/security/routes.py
Version-agnostic route introspection (FastAPI <=0.115 flat APIRoute lists and
FastAPI >=0.16x lazily-included routers). Used by the RBAC matrix and route coverage checks.
"""
from __future__ import annotations

from typing import Iterator

from fastapi.routing import APIRoute, APIWebSocketRoute


def iter_http_routes(routes) -> Iterator:
    """Yield objects with .path, .methods, .dependant for every HTTP route."""
    for r in routes:
        if isinstance(r, APIRoute):
            yield r
        elif hasattr(r, "effective_candidates"):
            for c in r.effective_candidates():
                if getattr(c, "methods", None) and getattr(c, "dependant", None) is not None:
                    yield c
        elif hasattr(r, "routes") and not isinstance(r, APIWebSocketRoute):
            yield from iter_http_routes(r.routes)


def iter_ws_paths(routes) -> Iterator[str]:
    for r in routes:
        if isinstance(r, APIWebSocketRoute):
            yield r.path
        elif hasattr(r, "effective_candidates"):
            for c in r.effective_candidates():
                if not getattr(c, "methods", None) and getattr(c, "path", None):
                    yield c.path
        elif hasattr(r, "original_router"):
            yield from iter_ws_paths(r.original_router.routes)
