"""Unit tests for throttle.py - the per-client lockouts and rate limits behind the
admin and visitor sign-ins and the report form (audit finding #S2)."""
import threading

import throttle


def test_ipv4_is_its_own_bucket_and_ipv6_collapses_to_its_64():
    """One connection is routinely handed a whole IPv6 /64; counting per address would
    let it rotate through as many budgets as it likes."""
    assert throttle.client_key("198.51.100.7") == "198.51.100.7"
    assert (throttle.client_key("2001:db8:1:2::1") == throttle.client_key("2001:db8:1:2:ffff::9")
            == "2001:db8:1:2::/64")
    assert throttle.client_key("2001:db8:1:3::1") != throttle.client_key("2001:db8:1:2::1")
    assert throttle.client_key("::ffff:198.51.100.7") == "198.51.100.7"
    assert throttle.client_key("") == "unknown"
    assert throttle.client_key(None) == "unknown"
    assert throttle.client_key("not-an-ip") == "not-an-ip"


def test_lockout_is_per_client():
    limiter = throttle.Limiter(3, 900, lockout_seconds=300)
    for _ in range(3):
        limiter.hit("a", now=1000)
    assert limiter.blocked("a", now=1001) is True
    assert limiter.blocked("b", now=1001) is False


def test_a_lockout_expires_and_the_count_starts_again():
    limiter = throttle.Limiter(3, 900, lockout_seconds=300)
    for _ in range(3):
        limiter.hit("a", now=1000)
    assert limiter.blocked("a", now=1299) is True
    assert limiter.blocked("a", now=1300) is False
    limiter.hit("a", now=1301)
    assert limiter.blocked("a", now=1302) is False


def test_failures_older_than_the_window_do_not_count():
    """The old counter never forgot: four failures last week plus one today locked."""
    limiter = throttle.Limiter(3, 900, lockout_seconds=300)
    limiter.hit("a", now=0)
    limiter.hit("a", now=1)
    limiter.hit("a", now=1000)
    assert limiter.blocked("a", now=1001) is False
    assert limiter.count("a", now=1001) == 1


def test_clear_forgets_the_client_but_not_the_global_budget():
    limiter = throttle.Limiter(3, 900, lockout_seconds=300, global_limit=4)
    for _ in range(2):
        limiter.hit("a", now=10)
    limiter.clear("a")
    assert limiter.count("a", now=11) == 0
    limiter.hit("b", now=12)
    limiter.hit("b", now=13)  # fourth event overall: the global budget locks
    assert limiter.blocked("c", now=14) is True


def test_the_global_budget_locks_everyone():
    limiter = throttle.Limiter(5, 900, lockout_seconds=300, global_limit=6)
    for n in range(6):
        limiter.hit(f"client-{n}", now=100)
    assert limiter.blocked("somebody-new", now=101) is True
    assert limiter.blocked("somebody-new", now=400) is False


def test_rate_limit_mode_readmits_as_the_oldest_event_ages_out():
    limiter = throttle.Limiter(2, 3600, global_limit=10)
    limiter.hit("a", now=0)
    limiter.hit("a", now=100)
    assert limiter.blocked("a", now=200) is True
    assert limiter.blocked("a", now=3600) is False  # the first event has left the window
    assert limiter.blocked("b", now=200) is False


def test_rate_limit_mode_global_budget():
    limiter = throttle.Limiter(5, 3600, global_limit=3)
    for key in ("a", "b", "c"):
        limiter.hit(key, now=0)
    assert limiter.blocked("d", now=1) is True


def test_memory_is_bounded():
    limiter = throttle.Limiter(5, 900, lockout_seconds=300, max_clients=50)
    for n in range(500):
        limiter.hit(f"10.0.{n // 256}.{n % 256}", now=1000)
    assert len(limiter._clients) <= 50


def test_parallel_failures_are_all_counted():
    """Unlocked counters let a burst of parallel guesses all pass the "locked?" check
    before any of them was counted."""
    limiter = throttle.Limiter(10_000, 900, lockout_seconds=300)
    threads = [threading.Thread(target=lambda: [limiter.hit("a") for _ in range(200)])
               for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert limiter.count("a") == 1600


def test_reset_forgets_everything():
    limiter = throttle.Limiter(1, 900, lockout_seconds=300, global_limit=1)
    limiter.hit("a", now=0)
    limiter.reset()
    assert limiter.blocked("a", now=1) is False
    assert limiter.blocked("b", now=1) is False
