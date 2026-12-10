import pytest

from retrying.backoff import delays
from retrying.policy import RetryPolicy
from retrying.runner import run


def failing(exc, calls, then=None, times=None):
    def fn():
        calls.append(1)
        if times is None or len(calls) <= times:
            raise exc
        return then
    return fn


def test_a_call_runs_retries_plus_one_times():
    calls, sleeps = [], []
    with pytest.raises(TimeoutError):
        run(failing(TimeoutError("slow"), calls), RetryPolicy(retries=3), sleep=sleeps.append)
    assert len(calls) == 4
    assert sleeps == pytest.approx([0.1, 0.2, 0.4])


def test_zero_retries_calls_once():
    assert run(lambda: 5, RetryPolicy(retries=0), sleep=pytest.fail) == 5


def test_the_first_delay_is_the_base():
    assert delays(RetryPolicy(retries=4, base_s=1.0, factor=3.0, cap_s=5.0)) == [1.0, 3.0, 5.0, 5.0]
    assert delays(RetryPolicy(retries=0)) == []


def test_allow_changes_only_its_own_policy():
    payments = RetryPolicy()
    payments.allow(KeyError)
    other = RetryPolicy()
    assert KeyError in payments.retry_on and KeyError not in other.retry_on
    calls = []
    with pytest.raises(KeyError):
        run(failing(KeyError("k"), calls), other, sleep=pytest.fail)
    assert len(calls) == 1


def test_other_exceptions_propagate_at_once():
    calls = []
    with pytest.raises(ValueError):
        run(failing(ValueError("bad"), calls), RetryPolicy(), sleep=pytest.fail)
    assert len(calls) == 1


def test_success_after_transient_failures():
    calls, sleeps = [], []
    fn = failing(ConnectionError("reset"), calls, then="ok", times=2)
    assert run(fn, RetryPolicy(retries=3), sleep=sleeps.append) == "ok"
    assert len(calls) == 3 and sleeps == pytest.approx([0.1, 0.2])
