"""Residential proxy fallback — see docs/adr/05_ANTI_BOT_PROXY.md §2-4.

Deliberately a stub: no cooldown, no health-state-machine (that's the anti-bot state machine,
a separate later issue). `IPRoyalProxyProvider` just moves to a new sticky session on failure so a
blocked source at least gets a different exit IP on the next attempt.
"""

import secrets
import string
from dataclasses import dataclass
from functools import lru_cache
from typing import Protocol

from app.config import get_settings
from app.scraping.fetch_outcome import FetchOutcome

# IPRoyal's sticky-session syntax: session parameters are appended to the *password*, never the
# username — `<password>_session-<8 alphanumeric chars>_lifetime-<duration>` (see
# https://docs.iproyal.com/proxies/residential/proxy/rotation). Anything appended to the username
# makes IPRoyal reject the login outright with `407 Proxy Authentication Required`.
_SESSION_ID_LENGTH = 8
_SESSION_ALPHABET = string.ascii_lowercase + string.digits
_SESSION_LIFETIME = "10m"


@dataclass
class ProxyEndpoint:
    url: str  # e.g. "http://user:pass_session-ab12cd34_lifetime-10m@geo.iproyal.com:12321"


@dataclass
class FetchMetrics:
    status_code: int | None = None
    elapsed_ms: float | None = None


@dataclass
class FetchError:
    outcome: FetchOutcome
    detail: str | None = None


class ProxyProvider(Protocol):
    async def acquire(self, source: str) -> ProxyEndpoint | None: ...

    async def report_success(self, proxy: ProxyEndpoint, metrics: FetchMetrics) -> None: ...

    async def report_failure(self, proxy: ProxyEndpoint, error: FetchError) -> None: ...


class NullProxyProvider:
    """Default when no proxy is configured — direct-fetch-only, so local dev/CI never need real
    credentials. Mirrors app/auth/email.py's LoggingEmailSender fallback pattern.
    """

    async def acquire(self, source: str) -> ProxyEndpoint | None:
        return None

    async def report_success(self, proxy: ProxyEndpoint, metrics: FetchMetrics) -> None:
        return None

    async def report_failure(self, proxy: ProxyEndpoint, error: FetchError) -> None:
        return None


class IPRoyalProxyProvider:
    """Single residential proxy endpoint that moves to a fresh sticky session after a failure.

    With no session parameters IPRoyal picks an exit IP per request. After a failed proxied fetch
    the provider switches to a new random sticky session (a different exit IP that is then kept
    for `_SESSION_LIFETIME`), and a success goes back to the plain credentials. The session
    parameters go in the password, as IPRoyal requires — the username is always sent unchanged.

    An earlier version put `_session-N` on the username. IPRoyal answered every such request with
    407, and since only a proxied success reset the rotation, one failure left the long-lived
    provider rejecting every later proxied request until the worker restarted (production,
    2026-12-16 to 2026-12-18).
    """

    def __init__(self, host: str, port: int, username: str, password: str):
        self._host = host
        self._port = port
        self._username = username
        self._password = password
        self._session_id: str | None = None

    @staticmethod
    def _new_session_id() -> str:
        return "".join(secrets.choice(_SESSION_ALPHABET) for _ in range(_SESSION_ID_LENGTH))

    def _build_password(self) -> str:
        if self._session_id is None:
            return self._password
        return f"{self._password}_session-{self._session_id}_lifetime-{_SESSION_LIFETIME}"

    async def acquire(self, source: str) -> ProxyEndpoint | None:
        url = f"http://{self._username}:{self._build_password()}@{self._host}:{self._port}"
        return ProxyEndpoint(url=url)

    async def report_success(self, proxy: ProxyEndpoint, metrics: FetchMetrics) -> None:
        self._session_id = None

    async def report_failure(self, proxy: ProxyEndpoint, error: FetchError) -> None:
        self._session_id = self._new_session_id()


@lru_cache
def get_proxy_provider() -> ProxyProvider:
    settings = get_settings()
    if not settings.proxy_host or not settings.proxy_port:
        return NullProxyProvider()
    return IPRoyalProxyProvider(
        host=settings.proxy_host,
        port=settings.proxy_port,
        username=settings.proxy_username or "",
        password=settings.proxy_password or "",
    )
