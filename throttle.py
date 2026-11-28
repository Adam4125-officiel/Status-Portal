"""
throttle.py - Failure lockouts and rate limits, per client, with a global backstop.

Why per client: the login lockouts and the report-form limit used to be single,
process-wide counters. That made them trivially abusable by anyone who could reach the
page - five wrong passwords from a stranger locked the admin out for five minutes, over
and over, and ten anonymous reports an hour silenced the report form for everybody
(docs/HISTORY.md -> "Anyone could lock the admin out"). Each client now gets its own
budget, and a much larger global budget remains as the backstop against a guessing
attempt spread over many addresses.

"Client" is the request's remote address, which is only the real visitor when
PORTAL_BEHIND_PROXY is set behind a proxy or tunnel (ProxyFix rewrites it). Without it,
every visitor arriving through a tunnel on the same machine shares 127.0.0.1 - which
degrades to exactly the old global counter, never to something weaker. The Security
page already says to set it when proxy headers arrive.

No Flask import: app.py passes the key in, so this stays unit-testable on its own.
"""
import ipaddress
import threading
import time
from collections import deque


def client_key(remote_addr):
    """The bucket a request counts against: the IPv4 address, or an IPv6 address's /64.

    A single home connection or VPS is routinely handed a whole IPv6 /64, so counting
    per address would let one client rotate through as many budgets as it likes.
    IPv4-mapped IPv6 addresses count as their IPv4 address. Anything unparseable (or
    missing) is its own bucket under its literal text."""
    raw = remote_addr or ""
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return raw or "unknown"
    if ip.version == 6:
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


class Limiter:
    """Counts events (failed sign-ins, report submissions) in a sliding window.

    Two modes, chosen by `lockout_seconds`:

    * **lockout** (a number): reaching `per_client` events inside `window_seconds` locks
      that client for `lockout_seconds` and starts its count again - the login shape.
    * **rate limit** (None): a client is refused while it has `per_client` events inside
      the window, and admitted again as the oldest one ages out - the report-form shape.

    `global_limit` applies the same rule to every client's events together (None = no
    global budget). Thread-safe: waitress serves requests on several threads, and an
    unlocked counter let a burst of parallel guesses all pass the "locked?" check before
    any of them was counted.

    Memory is bounded: at most `max_clients` clients are tracked, the stale ones are
    dropped first and, if that isn't enough, the longest-tracked ones."""

    def __init__(self, per_client, window_seconds, lockout_seconds=None, global_limit=None,
                 max_clients=4096):
        self.per_client = per_client
        self.window_seconds = window_seconds
        self.lockout_seconds = lockout_seconds
        self.global_limit = global_limit
        self.max_clients = max_clients
        self._lock = threading.Lock()
        self._clients = {}   # key -> {"hits": deque[float], "locked_until": float}
        self._global = {"hits": deque(), "locked_until": 0.0}

    # -- internals (callers hold self._lock) -------------------------------------
    def _prune(self, entry, now):
        hits = entry["hits"]
        while hits and now - hits[0] >= self.window_seconds:
            hits.popleft()

    def _is_blocked(self, entry, limit, now):
        if entry["locked_until"] > now:
            return True
        if self.lockout_seconds is None and limit is not None:
            self._prune(entry, now)
            return len(entry["hits"]) >= limit
        return False

    def _record(self, entry, limit, now):
        self._prune(entry, now)
        entry["hits"].append(now)
        if self.lockout_seconds is not None and limit is not None and len(entry["hits"]) >= limit:
            entry["locked_until"] = now + self.lockout_seconds
            entry["hits"].clear()

    def _evict(self, now):
        if len(self._clients) <= self.max_clients:
            return
        for key in list(self._clients):
            entry = self._clients[key]
            self._prune(entry, now)
            if not entry["hits"] and entry["locked_until"] <= now:
                del self._clients[key]
        while len(self._clients) > self.max_clients:
            del self._clients[next(iter(self._clients))]

    # -- public API ---------------------------------------------------------------
    def blocked(self, key, now=None):
        """True while this client (or everyone, via the global budget) is refused."""
        now = time.time() if now is None else now
        with self._lock:
            if self.global_limit is not None and self._is_blocked(self._global, self.global_limit, now):
                return True
            entry = self._clients.get(key)
            return bool(entry) and self._is_blocked(entry, self.per_client, now)

    def hit(self, key, now=None):
        """Counts one event for this client (and towards the global budget)."""
        now = time.time() if now is None else now
        with self._lock:
            entry = self._clients.setdefault(key, {"hits": deque(), "locked_until": 0.0})
            self._record(entry, self.per_client, now)
            if self.global_limit is not None:
                self._record(self._global, self.global_limit, now)
            self._evict(now)

    def clear(self, key):
        """Forgets this client's count and lock (a successful sign-in). The global
        budget keeps the events: one success elsewhere must not wipe evidence of a
        guessing run spread over other addresses."""
        with self._lock:
            self._clients.pop(key, None)

    def count(self, key, now=None):
        """Events this client has inside the window - for tests and diagnostics."""
        now = time.time() if now is None else now
        with self._lock:
            entry = self._clients.get(key)
            if not entry:
                return 0
            self._prune(entry, now)
            return len(entry["hits"])

    def reset(self):
        """Forgets everything (tests)."""
        with self._lock:
            self._clients.clear()
            self._global = {"hits": deque(), "locked_until": 0.0}
