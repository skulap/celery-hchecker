import threading
import time
from unittest.mock import MagicMock

import celery_hchecker.healthchecker as healthchecker_mod
import pytest

# Импорты соответствуют структуре вашего проекта
from celery_hchecker.cache.memory import MemoryCache
from celery_hchecker.cache.redis import RedisCache
from celery_hchecker.checkers.backend import BackendChecker
from celery_hchecker.checkers.broker import BrokerChecker
from celery_hchecker.checkers.workers import WorkersChecker
from celery_hchecker.healthchecker import CeleryHealthChecker


# -------------------------
# Фикстура: очистка singletons перед каждым тестом
# -------------------------
@pytest.fixture(autouse=True)
def reset_singleton():
    """Гарантируем, что CeleryHealthChecker._instance сброшен между тестами."""
    prev = getattr(CeleryHealthChecker, "_instance", None)
    CeleryHealthChecker._instance = None
    yield
    CeleryHealthChecker._instance = None


# -------------------------
# MemoryCache
# -------------------------
def test_memorycache_set_get_basic():
    c = MemoryCache(maxsize=10, ttl=2)
    assert c.get("missing") is None
    c.set("k1", True, 0.123, None)
    got = c.get("k1")
    assert isinstance(got, tuple)
    ok, latency, err = got
    assert ok is True
    assert abs(latency - 0.123) < 1e-3
    assert err is None


# -------------------------
# RedisCache (fakeredis optional)
# -------------------------
def test_rediscache_set_get_roundtrip():
    fakeredis = pytest.importorskip("fakeredis")
    client = fakeredis.FakeStrictRedis()
    rc = RedisCache(client, ttl=5, prefix="test_hc_")
    rc.set("k", True, 0.5, None)
    got = rc.get("k")
    assert got is not None
    ok, latency, err = got
    assert ok is True
    assert abs(latency - 0.5) < 1e-3
    assert err is None


def test_rediscache_handles_client_errors(monkeypatch):
    class BadClient:
        def get(self, k):
            raise RuntimeError("boom-get")

        def set(self, *a, **kw):
            raise RuntimeError("boom-set")

    rc = RedisCache(BadClient(), ttl=1, prefix="p_")
    # get should swallow exception and return None
    assert rc.get("x") is None
    # set should not raise
    rc.set("x", True, 0.1, None)


# -------------------------
# BackendChecker
# -------------------------
def test_backendchecker_success_path():
    backend = MagicMock()
    backend.get_task_meta.return_value = {"result": "OK", "status": "SUCCESS"}
    bc = BackendChecker(backend=backend, cleanup=True, timeout=1.0, wait=0.2)
    ok, latency, err = bc.check()
    assert ok is True
    assert err is None
    assert backend.store_result.called
    backend.get_task_meta.assert_called()


def test_backendchecker_timeout_returns_exception():
    # backend that never returns result -> will timeout
    backend = MagicMock()
    backend.get_task_meta.return_value = {}
    bc = BackendChecker(backend=backend, cleanup=False, timeout=0.01, wait=0.05)
    ok, latency, err = bc.check()
    assert ok is False
    # err should be an exception instance (RuntimeError from timeout)
    assert isinstance(err, Exception)
    assert "Timeout waiting for backend meta" in str(err)


def test_backendchecker_cleanup_called_if_available(monkeypatch):
    backend = MagicMock()
    backend.get_task_meta.return_value = {"result": "OK", "status": "SUCCESS"}
    # Give backend a delete method to be called
    backend.delete = MagicMock()
    bc = BackendChecker(backend=backend, cleanup=True, timeout=1.0, wait=0.2)
    ok, latency, err = bc.check()
    assert ok is True
    backend.delete.assert_called()


# -------------------------
# BrokerChecker
# -------------------------
def test_brokerchecker_success(monkeypatch):
    # Fake Connection that succeeds immediately
    class FakeConn:
        def __init__(self, url, connect_timeout=None):
            self.url = url

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def connect(self):
            pass

        def release(self):
            pass

    monkeypatch.setattr(healthchecker_mod, "BrokerChecker", healthchecker_mod.BrokerChecker)  # no-op, just ensure import
    # Monkeypatch the kombu Connection inside broker module:
    import celery_hchecker.checkers.broker as broker_mod
    monkeypatch.setattr(broker_mod, "Connection", FakeConn)

    bc = BrokerChecker("amqp://ok", timeout=0.1, retries=1, delay=0.01)
    ok, latency, err = bc.check()
    assert ok is True
    assert err is None


def test_brokerchecker_retries_then_success(monkeypatch):
    class FlakyConn:
        calls = 0

        def __init__(self, url, connect_timeout=None):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def connect(self):
            FlakyConn.calls += 1
            if FlakyConn.calls < 3:
                raise RuntimeError("temp failure")

        def release(self):
            pass

    import celery_hchecker.checkers.broker as broker_mod
    monkeypatch.setattr(broker_mod, "Connection", FlakyConn)

    bc = BrokerChecker("amqp://flaky", timeout=0.05, retries=4, delay=0.001)
    ok, latency, err = bc.check()
    assert ok is True
    assert err is None


def test_brokerchecker_all_fail(monkeypatch):
    class AlwaysFailConn:
        def __init__(self, url, connect_timeout=None):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def connect(self):
            raise RuntimeError("permanent failure")

        def release(self):
            pass

    import celery_hchecker.checkers.broker as broker_mod
    monkeypatch.setattr(broker_mod, "Connection", AlwaysFailConn)

    bc = BrokerChecker("amqp://bad", timeout=0.01, retries=2, delay=0.001)
    ok, latency, err = bc.check()
    assert ok is False
    assert isinstance(err, str)


# -------------------------
# WorkersChecker
# -------------------------
def test_workerschecker_success():
    app = MagicMock()
    inspect = MagicMock()
    inspect.ping.return_value = {"w1": {"ok": "pong"}}
    inspect.active.return_value = {"w1": [{"task": "t"}]}
    app.control.inspect.return_value = inspect

    wc = WorkersChecker(app=app, timeout=0.1, retries=1, delay=0.01)
    ok, latency, err = wc.check()
    assert ok is True
    assert err is None


def test_workerschecker_no_workers():
    app = MagicMock()
    inspect = MagicMock()
    inspect.ping.return_value = {}
    inspect.active.return_value = {}
    app.control.inspect.return_value = inspect

    wc = WorkersChecker(app=app, timeout=0.05, retries=2, delay=0.001)
    ok, latency, err = wc.check()
    assert ok is False
    assert isinstance(err, str)


# -------------------------
# CeleryHealthChecker: behaviour & coverage
# -------------------------
def make_dummy_checker(name, result_tuple):
    chk = MagicMock()
    chk.name.return_value = name
    chk.check.return_value = result_tuple
    return chk


def test_get_instance_and_singleton_behavior():
    # create real instance via __init__
    app = MagicMock()
    app.conf = MagicMock(broker_url=None, result_backend=None)
    ch = CeleryHealthChecker(app=app, cache=MemoryCache(ttl=5), interval=1)
    inst = CeleryHealthChecker.get_instance()
    assert inst is ch
    assert ch.is_initialized is True

    # attempting to create another instance returns same object (due to __new__ singleton)
    ch2 = CeleryHealthChecker(app=app, cache=MemoryCache(ttl=5), interval=1)
    assert ch2 is ch


def test_force_check_with_mocked_checkers_and_cache():
    # build instance without calling __init__ to control internals
    ch = CeleryHealthChecker.__new__(CeleryHealthChecker)
    # assign needed fields manually
    ch._logger = MagicMock()
    ch._lock = threading.RLock()
    ch._stop = threading.Event()
    ch._thread = None
    ch._stats = {"total": 0, "success": 0, "last_errors": {}}

    # Provide a cache via attribute 'cache' (force_check uses self.cache)
    ch._cache = MemoryCache(ttl=10)

    # two checkers: one ok, one fail
    chk_ok = make_dummy_checker("okchk", (True, 0.01, None))
    chk_bad = make_dummy_checker("badchk", (False, 0.2, "boom"))
    ch._checkers = [chk_ok, chk_bad]

    # call force_check
    overall = ch.force_check()
    assert overall is False

    # stats updated
    stats = ch.get_stats()
    assert stats["total"] == 1
    assert stats["success"] == 0
    assert "badchk" in stats["last_errors"]

    # cache contains per-checker and aggregate
    assert ch._cache.get("health:okchk")[0] is True
    assert ch._cache.get("health:badchk")[0] is False
    agg = ch._cache.get("health")
    assert isinstance(agg, tuple)


def test_is_healthy_reads_cache_without_forcing_check(monkeypatch):
    ch = CeleryHealthChecker.__new__(CeleryHealthChecker)
    ch._logger = MagicMock()
    ch._lock = threading.RLock()
    ch._stop = threading.Event()
    ch._thread = None
    ch._stats = {"total": 0, "success": 0, "last_errors": {}}
    ch._cache = MemoryCache(ttl=5)

    # set cached health True
    ch._cache.set("health", True, 0.01, None)
    # monkeypatch force_check to fail if called (so test ensures is_healthy does not call it)
    ch.force_check = MagicMock(side_effect=RuntimeError("should not be called"))

    assert ch.is_healthy is True


def test_start_and_stop_monitor_thread_runs_and_updates_stats():
    # Build checker with one checker that always returns True
    ch = CeleryHealthChecker.__new__(CeleryHealthChecker)
    ch._logger = MagicMock()
    ch._lock = threading.RLock()
    ch._stop = threading.Event()
    ch._thread = None
    ch._stats = {"total": 0, "success": 0, "last_errors": {}}
    ch._cache = MemoryCache(ttl=5)
    chk = make_dummy_checker("loopchk", (True, 0.001, None))
    ch._checkers = [chk]
    ch.metrics_cb = None
    ch._interval = 0.05

    # start monitoring, wait a bit, then stop
    ch.start()
    time.sleep(0.18)  # allow a few iterations
    ch.stop(join_timeout=1.0)

    st = ch.get_stats()
    assert st["total"] >= 1
    # since checker always returns True, success >= 1
    assert st["success"] >= 1


def test_force_check_handles_metrics_cb_exceptions():
    # prepare instance
    ch = CeleryHealthChecker.__new__(CeleryHealthChecker)
    ch._logger = MagicMock()
    ch._lock = threading.RLock()
    ch._stop = threading.Event()
    ch._thread = None
    ch._stats = {"total": 0, "success": 0, "last_errors": {}}
    ch._cache = MemoryCache(ttl=5)
    ch._checkers = [make_dummy_checker("a", (True, 0.01, None))]

    # metrics callback that raises
    def bad_metrics(payload):
        raise RuntimeError("metrics oops")

    ch.metrics_cb = bad_metrics

    # Should not raise, force_check should swallow metrics_cb exceptions
    ok = ch.force_check()
    assert ok is True
    # stats updated
    st = ch.get_stats()
    assert st["total"] == 1
