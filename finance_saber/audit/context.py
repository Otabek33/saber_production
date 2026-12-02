"""Who is acting right now: the current request, for the recorder's signal handlers.

A context variable, not a thread-local: each request (thread or async task) sees
only its own. Outside a request (manage.py commands, the Telegram bot's jobs)
there is none, and events are recorded without a user.
"""

from contextvars import ContextVar
from dataclasses import dataclass, field

_current: ContextVar["Actor | None"] = ContextVar("audit_actor", default=None)


@dataclass
class Actor:
    request: object
    ip: str | None = None
    user_agent: str = ""
    path: str = ""
    # Within one request, one user's role change is one event (groups: removed, then added).
    group_events: dict = field(default_factory=dict)

    @property
    def user(self):
        user = getattr(self.request, "user", None)
        return user if user is not None and user.is_authenticated else None


def current() -> Actor | None:
    return _current.get()


def _networks(values) -> list:
    import ipaddress

    found = []
    for value in values:
        try:
            found.append(ipaddress.ip_network(str(value).strip(), strict=False))
        except ValueError:
            continue
    return found


def _address(value):
    import ipaddress

    try:
        return ipaddress.ip_address(value.strip().strip("[]"))
    except ValueError:
        return None


def client_ip(request) -> str | None:
    """The client's address, for the audit log and the sign-in throttle.

    Behind nginx (deploy/nginx) every request comes from 127.0.0.1 and the client is in X-Forwarded-For, which nginx
    appends to. That header is believed only when the request comes from a trusted proxy (AUDIT_TRUSTED_PROXIES:
    addresses or networks, the machine itself by default) — anyone else could send it to pass as another address —
    and the address taken is the right-most one that isn't a trusted proxy: what our own proxy saw. Addresses on the
    left of it were written by the client and may be forged.
    """
    from django.conf import settings

    remote = request.META.get("REMOTE_ADDR") or None
    header = getattr(settings, "AUDIT_TRUSTED_PROXY_HEADER", "HTTP_X_FORWARDED_FOR")
    trusted = _networks(getattr(settings, "AUDIT_TRUSTED_PROXIES", ("127.0.0.1", "::1")))
    remote_address = _address(remote) if remote else None

    def is_trusted(address) -> bool:
        return any(address in network for network in trusted)

    if remote_address is None or not header or not is_trusted(remote_address):
        return str(remote_address) if remote_address else None
    for value in reversed((request.META.get(header) or "").split(",")):
        address = _address(value)
        if address is not None and not is_trusted(address):
            return str(address)
    return str(remote_address)


class AuditMiddleware:
    """Makes the request known to the recorder for as long as it is being handled."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        actor = Actor(
            request=request,
            ip=client_ip(request),
            user_agent=request.META.get("HTTP_USER_AGENT", "")[:255],
            path=request.get_full_path()[:255],
        )
        token = _current.set(actor)
        try:
            return self.get_response(request)
        finally:
            _current.reset(token)
