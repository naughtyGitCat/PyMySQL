"""Helpers for connecting to a set of equivalent MySQL servers.

The selector stores a complete, validated candidate list.  A connection
created with an :class:`EndpointSelector` picks a candidate for every new
physical connection and fails over only when a candidate cannot be reached or
does not produce a valid server greeting.

Two explicit selection strategies are supported: ``"round-robin"`` (the
default) rotates the starting candidate per new connection, while
``"failover"`` always walks the configured priority order.

This module is intentionally free of any endpoint discovery, health checking
or weighting.  Callers decide which servers are equivalent and pass them here.
"""

from __future__ import annotations

import ipaddress
import math
import re
import threading
import time

__all__ = ["EndpointSelector"]


_STRATEGIES = frozenset(("round-robin", "failover"))


def _normalize_strategy(strategy):
    if not isinstance(strategy, str):
        raise TypeError("strategy must be 'round-robin' or 'failover'")
    normalized = strategy.lower()
    # ``RoundRobin`` (and any other casing of it) canonicalizes to
    # ``roundrobin`` before the hyphen is restored.
    if normalized == "roundrobin":
        normalized = "round-robin"
    if normalized not in _STRATEGIES:
        raise ValueError(
            f"unsupported endpoint strategy {strategy!r}: "
            "expected 'round-robin' or 'failover'"
        )
    return normalized


# Hostnames use the usual letters/digits/hyphen/underscore labels.  IP
# literals are validated with the ipaddress module before this expression is
# used, so it only has to handle names.
_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}\.?$)"
    r"[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?"
    r"(?:\.[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?)*\.?$"
)


class _Endpoint(tuple):
    """A canonical ``(host, port)`` pair."""

    __slots__ = ()

    def __new__(cls, host, port):
        return tuple.__new__(cls, (host, port))

    @property
    def host(self):
        return self[0]

    @property
    def port(self):
        return self[1]


def _format_endpoint(endpoint):
    host, port = endpoint
    if ":" in host:
        return f"[{host}]:{port}"
    return f"{host}:{port}"


def _canonical_host(host):
    if not isinstance(host, str):
        raise TypeError("endpoint host must be a string")
    host = host.strip()
    if not host:
        raise ValueError("endpoint host must not be empty")
    if any(char.isspace() for char in host):
        raise ValueError(f"invalid endpoint host {host!r}: whitespace is not allowed")
    if host.startswith("[") or host.endswith("]"):
        raise ValueError(
            "brackets are only supported in string endpoints such as '[::1]:3306'"
        )

    try:
        return ipaddress.ip_address(host).compressed
    except ValueError:
        pass

    if not _HOSTNAME_RE.match(host):
        raise ValueError(f"invalid endpoint host: {host!r}")
    host = host.rstrip(".").lower()
    if not host:
        raise ValueError("endpoint host must not be empty")
    return host


def _parse_port(port):
    if isinstance(port, bool) or not isinstance(port, int):
        raise TypeError("endpoint port must be an integer between 1 and 65535")
    if not 1 <= port <= 65535:
        raise ValueError("endpoint port must be between 1 and 65535")
    return port


def _parse_string_endpoint(value):
    text = value.strip()
    if not text:
        raise ValueError("endpoint must not be empty")

    if text.startswith("["):
        end = text.find("]")
        if end < 0:
            raise ValueError(f"invalid bracketed endpoint: {value!r}")
        host = text[1:end]
        rest = text[end + 1 :]
        if not rest.startswith(":"):
            raise ValueError(
                f"invalid bracketed endpoint {value!r}: expected '[host]:port'"
            )
        port_text = rest[1:]
    else:
        if text.count(":") != 1:
            raise ValueError(
                f"invalid endpoint {value!r}: expected 'host:port' or '[ipv6]:port'"
            )
        host, port_text = text.rsplit(":", 1)

    if not port_text.isascii() or not port_text.isdigit():
        raise ValueError(f"invalid endpoint port in {value!r}")
    return _canonical_host(host), _parse_port(int(port_text))


def _parse_endpoint(value):
    if isinstance(value, str):
        return _parse_string_endpoint(value)

    try:
        host, port = value
    except TypeError as exc:
        raise TypeError(
            "endpoint must be a (host, port) pair or a 'host:port' string"
        ) from exc
    except ValueError as exc:
        raise ValueError("endpoint must contain exactly one host and one port") from exc
    return _canonical_host(host), _parse_port(port)


class EndpointSelector:
    """A reusable, thread-safe selector for equivalent MySQL endpoints.

    :param endpoints: A non-empty sequence of ``(host, port)`` pairs or
        ``"host:port"`` / ``"[ipv6]:port"`` strings.  Each endpoint must
        contain an explicit port in the range 1..65535.  The sequence is the
        complete candidate set; it is never extended by discovery.
    :param cooldown: Seconds an endpoint is skipped after a verified transport
        failure.  The default is one second.  It must be a finite number greater
        than or equal to zero.  Cooling endpoints are skipped without any
        network I/O and become eligible again automatically.
    :param strategy: How a new physical connection chooses its first candidate.
        ``"round-robin"`` (the default) rotates the starting position for each
        new connection.  ``"failover"`` always tries the configured list in
        priority order: the first non-cooling endpoint wins on every new
        connection, and there is no rotating cursor.  Values are matched
        case-insensitively, and ``"RoundRobin"`` is accepted as
        ``"roundrobin"``; no other aliases are recognized.
    :param clock: Callable returning a monotonic time value.  It exists so
        tests can control cooldown expiry deterministically; applications
        should leave it at the default.

    A selector may be shared by any number of connections.  Its rotation
    cursor (round-robin only) and per-endpoint cooldown state live in the
    selector object, not in global state.  Selection happens only when a new
    physical connection is opened; statements on an established connection
    never move to another endpoint.
    """

    def __init__(self, endpoints, *, cooldown=1.0, strategy="round-robin", clock=None):
        if isinstance(endpoints, (str, bytes, bytearray)):
            raise TypeError(
                "endpoints must be a sequence of (host, port) pairs, not a string"
            )
        try:
            iterator = iter(endpoints)
        except TypeError as exc:
            raise TypeError(
                "endpoints must be a sequence of (host, port) pairs"
            ) from exc

        parsed = []
        seen = set()
        for value in iterator:
            endpoint = _Endpoint(*_parse_endpoint(value))
            if endpoint in seen:
                raise ValueError(f"duplicate endpoint: {_format_endpoint(endpoint)}")
            seen.add(endpoint)
            parsed.append(endpoint)
        if not parsed:
            raise ValueError("endpoints must contain at least one (host, port) pair")

        if isinstance(cooldown, bool) or not isinstance(cooldown, (int, float)):
            raise TypeError("cooldown must be a number")
        try:
            cooldown = float(cooldown)
        except OverflowError as exc:
            raise ValueError("cooldown must be a finite number") from exc
        if not math.isfinite(cooldown):
            raise ValueError("cooldown must be a finite number")
        if cooldown < 0:
            raise ValueError("cooldown must be greater than or equal to zero")
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable")

        self._strategy = _normalize_strategy(strategy)
        self._endpoints = tuple(parsed)
        self._cooldown = cooldown
        self._clock = time.monotonic if clock is None else clock
        self._lock = threading.Lock()
        self._cooldowns = {}
        self._cursor = 0

    @property
    def endpoints(self):
        """Return the canonical endpoint list as ``(host, port)`` tuples."""
        return tuple((endpoint.host, endpoint.port) for endpoint in self._endpoints)

    @property
    def strategy(self):
        """Return the normalized strategy: ``'round-robin'`` or ``'failover'``."""
        return self._strategy

    def __len__(self):
        return len(self._endpoints)

    def __iter__(self):
        return iter(self.endpoints)

    def __repr__(self):
        return f"EndpointSelector({list(self.endpoints)!r})"

    def _begin_connection(self):
        """Return the candidates to try, in order, for a new connection.

        With ``failover`` the configured priority order is returned on every
        call and the round-robin cursor is left untouched.  With
        ``round-robin`` the rotation starts at the cursor, which then advances
        for the next new connection.
        """
        if self._strategy == "failover":
            return self._endpoints
        with self._lock:
            start = self._cursor
            self._cursor = (start + 1) % len(self._endpoints)
            return self._endpoints[start:] + self._endpoints[:start]

    def _is_cooling(self, endpoint, now=None):
        if now is None:
            now = self._clock()
        with self._lock:
            until = self._cooldowns.get(endpoint)
            if until is None:
                return False
            if until <= now:
                del self._cooldowns[endpoint]
                return False
            return True

    def _mark_failed(self, endpoint):
        now = self._clock()
        with self._lock:
            self._cooldowns[endpoint] = now + self._cooldown
