"""Work out a heavy report once per request: a report page asks for the same month's «Оборот», «Дт-Кт» or stock
several times over (the P&L, the balance sheet under it, the previous month…). Inside ``request_memo()`` a
``@memoized`` function returns what it worked out for the same arguments; outside it, it works as before — so a
save and the page after it never see a stale figure.

Callers must not change what a memoized function returns: it is shared for the rest of the request.
"""

import contextvars
import datetime
import functools
from contextlib import contextmanager
from decimal import Decimal

_store: contextvars.ContextVar[dict | None] = contextvars.ContextVar("report_memo", default=None)
_SIMPLE = (type(None), bool, int, str, Decimal, datetime.date)


@contextmanager
def request_memo():
    """Remember the memoized reports until the block ends (nested blocks share the outer one's)."""
    if _store.get() is not None:
        yield
        return
    token = _store.set({})
    try:
        yield
    finally:
        _store.reset(token)


def _key(value):
    """A hashable stand-in for an argument, or raise TypeError for one that can't be keyed safely (an object)."""
    if isinstance(value, _SIMPLE):
        return value
    if isinstance(value, (list, tuple)):
        return tuple(_key(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_key(item) for item in value)
    raise TypeError(type(value).__name__)


def memoized(func):
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        store = _store.get()
        if store is None:
            return func(*args, **kwargs)
        try:
            key = (func.__module__, func.__qualname__, _key(args), _key(sorted(kwargs.items())))
        except TypeError:  # an object argument (prices worked out by the caller…): not remembered
            return func(*args, **kwargs)
        if key not in store:
            store[key] = func(*args, **kwargs)
        return store[key]

    return wrapper


def memo_on_get(view):
    """A report view whose GET works out each memoized report once (a POST saves, and works as before)."""

    @functools.wraps(view)
    def wrapper(request, *args, **kwargs):
        if request.method != "GET":
            return view(request, *args, **kwargs)
        with request_memo():
            response = view(request, *args, **kwargs)
            if hasattr(response, "render") and not getattr(response, "is_rendered", True):
                response.render()
            return response

    return wrapper
