"""
app/core/lazy.py
Deferred module loading, so importing a module does not pay for heavy
dependencies that only some of its functions actually use.

Why this exists
---------------
torch is ~635 MB installed and soundfile pulls in libsndfile. Importing them
at module scope meant that any router reaching one of these modules loaded the
whole ML stack, even when the code path never touched audio. That blocks
deployment to size-constrained targets (a Vercel function caps at 250 MB) and
costs ~250 MB of RSS plus seconds of startup even where it is not needed.

Usage
-----
Replace a module-scope import:

    import torch                      ->  torch = lazy_module("torch")

Call sites need no change: `torch.no_grad()`, `torch.nn.Linear` and
`torch.qint8` all work, because attribute access on the proxy triggers the
real import on first use and then delegates. The import happens exactly once;
afterwards the proxy holds a direct reference.

Caveat
------
A plain global lookup cannot be intercepted (PEP 562 module __getattr__ only
fires for attribute access on a module object), which is why this is an object
proxy rather than a module-level hook. `hasattr(proxy, "x")` DOES trigger the
import, so avoid probing the proxy at module scope.
"""
from __future__ import annotations

import importlib
import threading
from typing import Any

__all__ = ["lazy_module", "LazyModule"]


class LazyModule:
    """A stand-in for a module that imports it on first attribute access."""

    # Only these attributes live on the proxy; everything else is delegated.
    __slots__ = ("_lazy_name", "_lazy_module", "_lazy_lock")

    def __init__(self, name: str) -> None:
        object.__setattr__(self, "_lazy_name", name)
        object.__setattr__(self, "_lazy_module", None)
        object.__setattr__(self, "_lazy_lock", threading.Lock())

    def _resolve(self) -> Any:
        mod = object.__getattribute__(self, "_lazy_module")
        if mod is None:
            # Double-checked locking: the import itself is not reentrant-safe
            # across threads, and these loaders are called from thread pools.
            lock = object.__getattribute__(self, "_lazy_lock")
            with lock:
                mod = object.__getattribute__(self, "_lazy_module")
                if mod is None:
                    name = object.__getattribute__(self, "_lazy_name")
                    mod = importlib.import_module(name)
                    object.__setattr__(self, "_lazy_module", mod)
        return mod

    def __getattr__(self, item: str) -> Any:
        return getattr(self._resolve(), item)

    def __setattr__(self, item: str, value: Any) -> None:
        # Needed by compatibility shims that patch attributes onto a module.
        setattr(self._resolve(), item, value)

    def __dir__(self):
        return dir(self._resolve())

    def __repr__(self) -> str:
        name = object.__getattribute__(self, "_lazy_name")
        loaded = object.__getattribute__(self, "_lazy_module") is not None
        return f"<LazyModule {name!r} {'loaded' if loaded else 'not yet imported'}>"

    @property
    def is_loaded(self) -> bool:
        """True once the real module has been imported. Does not trigger it."""
        return object.__getattribute__(self, "_lazy_module") is not None


def lazy_module(name: str) -> LazyModule:
    """Return a proxy that imports `name` on first use."""
    return LazyModule(name)
