"""The scheduling store: a Redis-compatible server shared by every Lumen process.

Later scheduling work keeps its queues, in-flight counts, usage and affinity
here, under the fixed ``lumen:sched:`` prefix (see :func:`key`). Nothing on the
request path uses the store yet.

The store is **fail-open**. Callers run each operation through
:meth:`SchedulingStore.guard`, which turns a store error into a default value,
marks the store down and counts the fallback; the request then goes ahead
unscheduled. While the store is down :meth:`SchedulingStore.available` answers
``False`` for a short back-off, so a dead server does not cost every request the
client timeout.

``scheduling.enabled`` reloads hot: ``apply_hot_config`` calls
:func:`set_enabled`, and every :meth:`~SchedulingStore.available` call and health
check reads that flag. The URL is resolved once, when the singleton is built
(``scheduling.store.url`` is restart-only).

A daemon thread per serving process pings the store every
``HEALTH_INTERVAL`` seconds (:meth:`~SchedulingStore.check_once`). Without it a
store that died after startup would read as up forever, because nothing else
touches it yet.

Nothing here uses ``db.session`` or ``current_app``: the store is built from the
app's config, and everything after that runs context-free.
"""
import logging
import threading
import time

from flask import current_app, has_app_context
from prometheus_client import Counter, Gauge

from lumen.services.scheduling_config import REDIS_SCHEMES

try:  # Redis is optional: without it scheduling is off.
    import redis
    from redis.backoff import NoBackoff
    from redis.retry import Retry
except ImportError:  # pragma: no cover - redis is a transitive dependency of flask-limiter[redis]
    redis = None

logger = logging.getLogger(__name__)

#: Every key lives under this prefix. There is no deployment id: two deployments
#: sharing one Redis database would merge their queues and in-flight counts.
KEY_PREFIX = "lumen:sched:"

#: Seconds between health pings.
HEALTH_INTERVAL = 15.0

#: Seconds :meth:`SchedulingStore.available` answers ``False`` after a failed operation.
BACKOFF = 5.0

#: Client timeouts, the same as live state's: a store that has stopped answering
#: costs a request a quarter second, not the request.
_REDIS_TIMEOUT = 0.25

_STORE_ERRORS = (redis.RedisError, OSError) if redis is not None else (OSError,)

_store_up = Gauge(
    "lumen_scheduling_store_up",
    "1 when at least one live worker can reach the scheduling store; 0 when scheduling "
    "is enabled but no live worker can reach it, or it is disabled or has no store URL.",
    # livemax: one fleet number, and a dead worker's last 1 drops out.
    multiprocess_mode="livemax",
)
_fallbacks = Counter(
    "lumen_scheduling_fallbacks_total",
    "Scheduling store operations that failed, so the request fell back to unscheduled handling.",
    ["op"],
)

# Set by apply_hot_config before anything reads it.
_enabled = False

#: The current monotonic time. A module attribute so tests can move the clock.
_clock = time.monotonic


def key(*parts) -> str:
    """A store key: ``key("queue", "llama")`` is ``"lumen:sched:queue:llama"``."""
    return KEY_PREFIX + ":".join(str(p) for p in parts)


def set_enabled(flag: bool) -> None:
    """Turn scheduling on or off; ``apply_hot_config`` calls this on every load."""
    global _enabled
    _enabled = bool(flag)


def resolve_store_url(config) -> str | None:
    """``scheduling.store.url``, else a ``redis://``/``rediss://`` rate-limit URL, else ``None``.

    The same scheme check as live state, so the two never disagree about whether
    the rate-limit URL is usable.
    """
    own = config["SCHEDULING"].store.url
    if own:
        return own
    fallback = str(config.get("RATELIMIT_STORAGE_URI") or "")
    return fallback if fallback.startswith(REDIS_SCHEMES) else None


class SchedulingStore:
    """The runtime store: a lazily built client plus its up/down state.

    The state is one of ``up``, ``down``, ``disabled``, ``no_url`` or
    ``no_client``. Every change of state sets the gauge and logs exactly once.
    """

    def __init__(self, url: str | None):
        self.url = url
        self._client = None
        self._client_error = None
        self._lock = threading.Lock()
        self._state = None
        self._down_until = 0.0

    @property
    def reason(self) -> str | None:
        """Why the store is off (``disabled``, ``no_url`` or ``no_client``), or ``None`` when it is on."""
        if not _enabled:
            return "disabled"
        if self.url is None:
            return "no_url"
        if self._ensure_client() is None:
            return "no_client"
        return None

    @property
    def client(self):
        """The Redis client, or ``None`` when the store is off. Use it inside :meth:`guard`."""
        return None if self.reason else self._client

    def available(self) -> bool:
        """True when the store is on and not inside the back-off after a failure."""
        return self.reason is None and _clock() >= self._down_until

    def guard(self, op: str, fn, default=None):
        """Run ``fn(client)`` and return its result, or ``default`` when the store is
        unavailable or the operation fails. A failure marks the store down and
        increments ``lumen_scheduling_fallbacks_total{op}``; it never raises."""
        if not self.available():
            return default
        try:
            result = fn(self._client)
        except _STORE_ERRORS as exc:
            _fallbacks.labels(op=op).inc()
            self._mark_down(exc)
            return default
        self._report("up")
        return result

    def check_once(self) -> None:
        """One health-check pass: ping the store and report its state.

        Ignores the back-off, since this is what ends it. A failed ping moves the
        gauge but is not a fallback, so the counter is left alone.
        """
        reason = self.reason
        if reason:
            self._report(reason)
            return
        try:
            self._client.ping()
        except _STORE_ERRORS as exc:
            self._mark_down(exc)
            return
        self._down_until = 0.0
        self._report("up")

    def _ensure_client(self):
        if self._client is None and self._client_error is None:
            with self._lock:
                if self._client is None and self._client_error is None:
                    self._client = self._build_client()
        return self._client

    def _build_client(self):
        if redis is None:  # pragma: no cover - redis is always installed with flask-limiter[redis]
            self._client_error = "the redis package is not installed"
            return None
        try:
            return redis.Redis.from_url(
                self.url,
                decode_responses=True,
                socket_timeout=_REDIS_TIMEOUT,
                socket_connect_timeout=_REDIS_TIMEOUT,
                # redis-py retries three times with backoff by default, which
                # would multiply the 0.25s bound.
                retry=Retry(NoBackoff(), 0),
            )
        except Exception as exc:  # a malformed URL, nothing else
            # The type only: the message can contain the URL, and the URL a password.
            self._client_error = type(exc).__name__
            return None

    def _mark_down(self, exc: BaseException) -> None:
        self._down_until = _clock() + BACKOFF
        self._report("down", exc)

    def _report(self, state: str, detail=None) -> None:
        with self._lock:
            previous, self._state = self._state, state
        if state == previous:
            return
        _store_up.set(1 if state == "up" else 0)
        if state == "up":
            if previous == "down":
                logger.info("Scheduling store recovered; scheduling is back on.")
            else:
                logger.info("Scheduling store connected (keys under %s).", KEY_PREFIX)
        elif state == "down":
            logger.error(
                "Scheduling store unreachable; requests run unscheduled until it recovers: %s",
                detail,
            )
        elif state == "disabled":
            logger.info("Scheduling is disabled (scheduling.enabled is false).")
        elif state == "no_url":
            logger.error(
                "scheduling enabled but no store configured; scheduling is off. Set "
                "scheduling.store.url or a redis:// rate_limiting.storage_url, or set "
                "scheduling.enabled: false."
            )
        else:
            logger.error(
                "Scheduling store client could not be built; scheduling is off: %s",
                self._client_error,
            )


_store: SchedulingStore | None = None
_store_lock = threading.Lock()


def get_scheduling_store(app=None) -> SchedulingStore:
    """The process's store, built on first use from ``app``'s config (or ``current_app``'s).

    With no app and no app context there is no URL to read, so an off store is
    returned without being kept.
    """
    global _store
    if _store is None:
        if app is None:
            if not has_app_context():
                return SchedulingStore(None)
            app = current_app
        with _store_lock:
            if _store is None:
                _store = SchedulingStore(resolve_store_url(app.config))
    return _store


_health_threads: list[tuple[threading.Event, threading.Thread]] = []


def start_health_thread(app) -> threading.Thread:
    """Start the daemon thread that runs :meth:`SchedulingStore.check_once` every
    ``HEALTH_INTERVAL`` seconds. The first check runs at once on the thread, so
    boot never waits on the store."""
    store = get_scheduling_store(app)
    stop = threading.Event()

    def run():
        while not stop.is_set():
            try:
                store.check_once()
            except Exception:
                logger.exception("scheduling store health check error")
            stop.wait(HEALTH_INTERVAL)

    t = threading.Thread(target=run, daemon=True, name="scheduling-store-health")
    _health_threads.append((stop, t))
    t.start()
    return t


def stop_health_threads(timeout: float = 5.0) -> None:
    """Stop every health thread this process started (tests)."""
    while _health_threads:
        stop, t = _health_threads.pop()
        stop.set()
        t.join(timeout)
