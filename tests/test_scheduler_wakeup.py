"""Exercise the wait boundary without a running Ray cluster."""

import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from maze.core.scheduler import scheduler


def _scheduler():
    obj = scheduler.Scheduler.__new__(scheduler.Scheduler)
    obj.lock = threading.Lock()
    obj._shutdown_event = threading.Event()
    obj._dispatch_ready = threading.Event()
    return obj


def test_dispatch_wakes_an_idle_supervisor_only_after_successful_publication():
    obj = _scheduler()
    task = SimpleNamespace(dispatch_published=False)
    events = []
    obj._send_or_defer_scheduler_event(
        None, {"type": "start_task"}, events, lambda: obj._mark_dispatch_published(task)
    )
    obj._send_scheduler_event = Mock(side_effect=OSError("send failed"))
    with pytest.raises(OSError):
        obj._flush_scheduler_events(None, events)
    assert not task.dispatch_published and not obj._dispatch_ready.is_set()
    obj._send_scheduler_event.side_effect = None
    obj._flush_scheduler_events(None, events)
    assert task.dispatch_published and obj._dispatch_ready.is_set()


def test_wait_on_old_refs_stops_for_new_dispatch_or_completion(monkeypatch):
    obj = _scheduler()
    long = object()
    short = SimpleNamespace(dispatch_published=False)

    def new_dispatch(refs, *, num_returns, timeout):
        assert refs == [long] and num_returns == 1
        assert 0 < timeout < 0.05
        obj._mark_dispatch_published(short)
        return [], refs

    wait = Mock(side_effect=new_dispatch)
    monkeypatch.setattr(scheduler.ray, "wait", wait)
    obj._wait_for_activity([long], 0.05)
    assert wait.call_count == 1
    obj._dispatch_ready.clear()
    wait.side_effect = None
    wait.return_value = ([long], [])
    obj._wait_for_activity([long], 0.05)
    assert wait.call_count == 2


def test_wait_still_runs_periodic_maintenance(monkeypatch):
    obj = _scheduler()
    now = [0.]

    def no_result(refs, *, num_returns, timeout):
        assert timeout > 0
        now[0] += timeout
        return [], refs

    monkeypatch.setattr(scheduler, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(scheduler.ray, "wait", no_result)
    obj._wait_for_activity([object()], 0.05)
    assert now[0] == pytest.approx(0.05)


def test_recheck_after_unlocked_wait_ignores_cancelled_ref(monkeypatch):
    obj = _scheduler()
    obj._thread_scheduler_event_socket = Mock()
    obj.resource_manager = Mock()
    obj.workflow_manager = Mock()
    obj._drain_resource_recoveries = Mock()
    obj._manage_standby_workers = Mock()
    obj._manage_llm_instance_scaling = Mock()
    obj._fail_timed_out_tasks = Mock()
    pending = SimpleNamespace(object_ref=object(), dispatch_published=False)
    running = SimpleNamespace(object_ref=object(), dispatch_published=True)
    tasks = [pending, running]
    obj.workflow_manager.get_running_tasks.side_effect = lambda: tasks

    def wait(refs, *, num_returns, timeout):
        assert refs == [running.object_ref]
        if timeout == 0:
            assert obj.lock.locked()
            return [], refs
        assert not obj.lock.locked()
        tasks.remove(running)
        return refs, []

    def idle(timeout):
        assert not obj.lock.locked()
        obj._request_shutdown()

    get = Mock()
    monkeypatch.setattr(scheduler.ray, "wait", wait)
    monkeypatch.setattr(scheduler.ray, "get", get)
    monkeypatch.setattr(obj._dispatch_ready, "wait", idle)
    obj._supervisor_thread(1)
    get.assert_not_called()
    assert obj._fail_timed_out_tasks.call_count == 2
    assert obj._dispatch_ready.is_set()
