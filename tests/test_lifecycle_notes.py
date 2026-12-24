"""Review notes after 0.4.0b2: lifecycle and logging around login and auto-refresh.

Every peer here is synthetic. No real cloud or hub is contacted.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from unittest.mock import AsyncMock

import pytest

from pythermacell import CredentialsRejectedError, ThermacellClient, ThermacellConnectionError, ThermacellDevice
from tests.test_auth_followups import GOOD_LOGIN, _api, _gated_login, _handler, _state, _wait_until


# ---------------------------------------------------------------------------
# (b) a live waiter sees a connection error when the handler closes mid-login
# ---------------------------------------------------------------------------


async def test_waiter_gets_connection_error_when_handler_exits_mid_login(aiohttp_client: Any) -> None:
    client, posts, release = await _gated_login(aiohttp_client, 200, GOOD_LOGIN)
    handler = _handler(client)
    waiter = asyncio.ensure_future(handler.authenticate())
    await _wait_until(lambda: posts)
    try:
        await handler.__aexit__(None, None, None)
        with pytest.raises(ThermacellConnectionError, match="closed"):
            await waiter
        assert not waiter.cancelled()
    finally:
        release.set()


async def test_waiter_that_is_itself_cancelled_still_gets_cancelled_error(aiohttp_client: Any) -> None:
    client, posts, release = await _gated_login(aiohttp_client, 200, GOOD_LOGIN)
    handler = _handler(client)
    waiter = asyncio.ensure_future(handler.authenticate())
    await _wait_until(lambda: posts)
    try:
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
    finally:
        release.set()


async def test_waiter_cancelled_while_handler_exits_stays_cancelled(aiohttp_client: Any) -> None:
    client, posts, release = await _gated_login(aiohttp_client, 200, GOOD_LOGIN)
    handler = _handler(client)
    waiter = asyncio.ensure_future(handler.authenticate())
    await _wait_until(lambda: posts)
    try:
        waiter.cancel()
        await handler.__aexit__(None, None, None)
        with pytest.raises(asyncio.CancelledError):
            await waiter
    finally:
        release.set()


# ---------------------------------------------------------------------------
# (c) a persistent unexpected refresh error logs its traceback once
# ---------------------------------------------------------------------------


async def test_persistent_refresh_error_logs_traceback_once(caplog: pytest.LogCaptureFixture) -> None:
    calls = 0
    done = asyncio.Event()

    async def refresh(*, skip_config: bool = False) -> bool:
        del skip_config
        nonlocal calls
        calls += 1
        if calls <= 4:
            msg = "boom"
            raise ValueError(msg)
        if calls == 5:
            return True
        if calls == 6:
            msg = "boom again"
            raise ValueError(msg)
        done.set()
        await asyncio.sleep(3600)
        return True

    device = ThermacellDevice(api=_api(), state=_state())
    device.refresh = refresh  # type: ignore[method-assign]
    with caplog.at_level(logging.DEBUG, logger="pythermacell.devices"):
        await device.start_auto_refresh(interval=0)
        async with asyncio.timeout(5):
            await done.wait()
        await device.shutdown()

    with_traceback = [r for r in caplog.records if r.exc_info]
    # One traceback for the first failure of each run of failures (calls 1 and 6).
    assert len(with_traceback) == 2
    repeated = [r for r in caplog.records if "still failing" in r.getMessage()]
    assert len(repeated) == 3
    assert all(r.levelno == logging.DEBUG for r in repeated)
    assert any("recovered" in r.getMessage() and r.levelno == logging.INFO for r in caplog.records)


# ---------------------------------------------------------------------------
# (d) listeners hear about auto-refresh stopping on a rejection
# ---------------------------------------------------------------------------


async def test_listeners_notified_when_auto_refresh_stops_on_rejection() -> None:
    api = _api(get_node_params=AsyncMock(side_effect=CredentialsRejectedError("rejected", status=401)))
    device = ThermacellDevice(api=api, state=_state())
    seen: list[CredentialsRejectedError | None] = []
    device.add_listener(lambda d: seen.append(d.auto_refresh_error))
    await device.start_auto_refresh(interval=0)
    try:
        await _wait_until(lambda: seen)
        assert len(seen) == 1
        assert isinstance(seen[0], CredentialsRejectedError)
    finally:
        await device.shutdown()


# ---------------------------------------------------------------------------
# (e) stop_auto_refresh() must not swallow its caller's own cancellation
# ---------------------------------------------------------------------------


def _slow_to_stop_device() -> tuple[ThermacellDevice, asyncio.Event, asyncio.Event]:
    """A device whose refresh takes a while to clean up after cancellation."""
    running = asyncio.Event()
    gate = asyncio.Event()

    async def refresh(*, skip_config: bool = False) -> bool:
        del skip_config
        running.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await gate.wait()
            raise
        return True

    device = ThermacellDevice(api=_api(), state=_state())
    device.refresh = refresh  # type: ignore[method-assign]
    return device, running, gate


async def test_stop_auto_refresh_propagates_callers_cancellation() -> None:
    device, running, gate = _slow_to_stop_device()
    await device.start_auto_refresh(interval=0)
    await running.wait()
    stopping = asyncio.ensure_future(device.stop_auto_refresh())
    for _ in range(5):
        await asyncio.sleep(0)
    assert not stopping.done()
    asyncio.get_running_loop().call_later(0.5, gate.set)
    stopping.cancel()
    try:
        # Before the fix, the caller's cancellation was swallowed and it returned.
        with pytest.raises(asyncio.CancelledError):
            await stopping
    finally:
        gate.set()
        await device.stop_auto_refresh()


async def test_cancelled_client_exit_still_closes_the_api() -> None:
    device, running, gate = _slow_to_stop_device()
    client = ThermacellClient(username="u", password="p")
    client._devices = {"hub": device}
    client._api.__aexit__ = AsyncMock()  # type: ignore[method-assign]
    await device.start_auto_refresh(interval=0)
    await running.wait()
    exiting = asyncio.ensure_future(client.__aexit__(None, None, None))
    for _ in range(5):
        await asyncio.sleep(0)
    asyncio.get_running_loop().call_later(0.5, gate.set)
    exiting.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await exiting
        client._api.__aexit__.assert_awaited_once()
    finally:
        gate.set()
        await device.stop_auto_refresh()


# ---------------------------------------------------------------------------
# Review of #91
# ---------------------------------------------------------------------------


async def test_cancelled_client_exit_stops_every_device() -> None:
    """B1: a cancel while device 1 is stopping must not leave device 2 polling."""
    first, running, gate = _slow_to_stop_device()
    polls = 0

    async def poll(*, skip_config: bool = False) -> bool:
        del skip_config
        nonlocal polls
        polls += 1
        return True

    second = ThermacellDevice(api=_api(), state=_state())
    second.refresh = poll  # type: ignore[method-assign]
    queue = AsyncMock()
    second._command_queue = queue

    client = ThermacellClient(username="u", password="p")
    client._devices = {"one": first, "two": second}
    client._api.__aexit__ = AsyncMock()  # type: ignore[method-assign]
    await first.start_auto_refresh(interval=0)
    await second.start_auto_refresh(interval=0)
    await running.wait()
    await _wait_until(lambda: polls)

    exiting = asyncio.ensure_future(client.__aexit__(None, None, None))
    for _ in range(5):
        await asyncio.sleep(0)
    asyncio.get_running_loop().call_later(0.2, gate.set)
    exiting.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await exiting
        second_task = second._auto_refresh_task
        assert second_task is None or second_task.done()
        queue.shutdown.assert_awaited_once()
        client._api.__aexit__.assert_awaited_once()
        stopped_at = polls
        for _ in range(20):
            await asyncio.sleep(0)
        assert polls == stopped_at
    finally:
        gate.set()
        await first.stop_auto_refresh()
        await second.stop_auto_refresh()


async def test_cancelled_shutdown_still_shuts_down_command_queue() -> None:
    device, running, gate = _slow_to_stop_device()
    queue = AsyncMock()
    device._command_queue = queue
    await device.start_auto_refresh(interval=0)
    await running.wait()
    stopping = asyncio.ensure_future(device.shutdown())
    for _ in range(5):
        await asyncio.sleep(0)
    asyncio.get_running_loop().call_later(0.2, gate.set)
    stopping.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await stopping
        queue.shutdown.assert_awaited_once()
    finally:
        gate.set()
        await device.stop_auto_refresh()


async def test_concurrent_start_auto_refresh_leaves_one_poller() -> None:
    device, running, gate = _slow_to_stop_device()
    await device.start_auto_refresh(interval=0)
    await running.wait()
    starts = [asyncio.ensure_future(device.start_auto_refresh(interval=3600)) for _ in range(2)]
    for _ in range(5):
        await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(*starts)
    pollers = [t for t in asyncio.all_tasks() if t.get_coro().__qualname__.endswith("_auto_refresh_loop")]  # type: ignore[union-attr]
    try:
        assert len(pollers) == 1
        assert pollers[0] is device._auto_refresh_task
    finally:
        for task in pollers:
            task.cancel()
        await device.stop_auto_refresh()


async def test_refresh_returning_false_is_not_logged_as_recovery(caplog: pytest.LogCaptureFixture) -> None:
    results: list[Any] = [ValueError("boom"), False, ValueError("boom"), True]
    done = asyncio.Event()

    async def refresh(*, skip_config: bool = False) -> bool:
        del skip_config
        if not results:
            done.set()
            await asyncio.sleep(3600)
        result = results.pop(0)
        if isinstance(result, Exception):
            raise result
        return bool(result)

    device = ThermacellDevice(api=_api(), state=_state())
    device.refresh = refresh  # type: ignore[method-assign]
    with caplog.at_level(logging.DEBUG, logger="pythermacell.devices"):
        await device.start_auto_refresh(interval=0)
        async with asyncio.timeout(5):
            await done.wait()
        await device.shutdown()
    recovered = [r for r in caplog.records if "recovered" in r.getMessage()]
    assert len(recovered) == 1  # only after the True result
    assert "after 2 consecutive errors" in recovered[0].getMessage()


async def test_new_exception_type_logs_traceback_again(caplog: pytest.LogCaptureFixture) -> None:
    errors: list[Exception] = [ValueError("a"), ValueError("b"), KeyError("c"), KeyError("d")]
    done = asyncio.Event()

    async def refresh(*, skip_config: bool = False) -> bool:
        del skip_config
        if not errors:
            done.set()
            await asyncio.sleep(3600)
        raise errors.pop(0)

    device = ThermacellDevice(api=_api(), state=_state())
    device.refresh = refresh  # type: ignore[method-assign]
    with caplog.at_level(logging.DEBUG, logger="pythermacell.devices"):
        await device.start_auto_refresh(interval=0)
        async with asyncio.timeout(5):
            await done.wait()
        await device.shutdown()
    with_traceback = [r for r in caplog.records if r.exc_info]
    assert [type(r.exc_info[1]).__name__ for r in with_traceback] == ["ValueError", "KeyError"]  # type: ignore[index]


async def test_command_queue_shutdown_propagates_callers_cancellation() -> None:
    from pythermacell.queue import CommandQueue

    gate = asyncio.Event()
    started = asyncio.Event()

    async def processor() -> None:
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await gate.wait()
            raise

    queue = CommandQueue()
    queue._processor_task = asyncio.ensure_future(processor())
    await started.wait()
    stopping = asyncio.ensure_future(queue.shutdown())
    for _ in range(5):
        await asyncio.sleep(0)
    asyncio.get_running_loop().call_later(0.2, gate.set)
    stopping.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await stopping
    finally:
        gate.set()
        await queue.shutdown()
    assert queue._processor_task is None


# ---------------------------------------------------------------------------
# Client exit: every device is shut down; errors and cancellation are kept
# ---------------------------------------------------------------------------


def _queued_device(*, fails: BaseException | None = None) -> tuple[ThermacellDevice, AsyncMock]:
    device = ThermacellDevice(api=_api(), state=_state())
    queue = AsyncMock()
    if fails is not None:
        queue.shutdown.side_effect = fails
    device._command_queue = queue
    return device, queue


async def test_device_shutdown_error_does_not_skip_later_devices() -> None:
    first, _ = _queued_device(fails=RuntimeError("queue broke"))
    second, second_queue = _queued_device()
    client = ThermacellClient(username="u", password="p")
    client._devices = {"one": first, "two": second}
    client._api.__aexit__ = AsyncMock()  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="queue broke"):
        await client.__aexit__(None, None, None)
    second_queue.shutdown.assert_awaited_once()
    client._api.__aexit__.assert_awaited_once()


async def test_first_device_error_wins_and_later_errors_are_logged(caplog: pytest.LogCaptureFixture) -> None:
    first, _ = _queued_device(fails=RuntimeError("first"))
    second, _ = _queued_device(fails=ValueError("second"))
    client = ThermacellClient(username="u", password="p")
    client._devices = {"one": first, "two": second}
    client._api.__aexit__ = AsyncMock(side_effect=OSError("api"))  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR, logger="pythermacell.client"), pytest.raises(RuntimeError, match="first"):
        await client.__aexit__(None, None, None)
    logged = [type(r.exc_info[1]).__name__ for r in caplog.records if r.exc_info]  # type: ignore[index]
    assert logged == ["ValueError", "OSError"]


async def test_cancellation_survives_api_exit_error() -> None:
    """(2): an error from api.__aexit__ must not replace a caught cancellation."""
    device, running, gate = _slow_to_stop_device()
    client = ThermacellClient(username="u", password="p")
    client._devices = {"hub": device}
    client._api.__aexit__ = AsyncMock(side_effect=RuntimeError("api"))  # type: ignore[method-assign]
    await device.start_auto_refresh(interval=0)
    await running.wait()
    exiting = asyncio.ensure_future(client.__aexit__(None, None, None))
    for _ in range(5):
        await asyncio.sleep(0)
    asyncio.get_running_loop().call_later(0.2, gate.set)
    exiting.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await exiting
        client._api.__aexit__.assert_awaited_once()
    finally:
        gate.set()
        await device.stop_auto_refresh()


async def test_cancellation_wins_over_device_error(caplog: pytest.LogCaptureFixture) -> None:
    slow, running, gate = _slow_to_stop_device()
    broken, _ = _queued_device(fails=RuntimeError("queue broke"))
    client = ThermacellClient(username="u", password="p")
    client._devices = {"slow": slow, "broken": broken}
    client._api.__aexit__ = AsyncMock()  # type: ignore[method-assign]
    await slow.start_auto_refresh(interval=0)
    await running.wait()
    exiting = asyncio.ensure_future(client.__aexit__(None, None, None))
    for _ in range(5):
        await asyncio.sleep(0)
    asyncio.get_running_loop().call_later(0.2, gate.set)
    exiting.cancel()
    try:
        with caplog.at_level(logging.ERROR, logger="pythermacell.client"), pytest.raises(asyncio.CancelledError):
            await exiting
        assert any(r.exc_info and isinstance(r.exc_info[1], RuntimeError) for r in caplog.records)
    finally:
        gate.set()
        await slow.stop_auto_refresh()


async def test_body_exception_is_not_replaced_by_shutdown_error(caplog: pytest.LogCaptureFixture) -> None:
    """A failing shutdown must not hide the exception that ended the async-with body."""
    broken, _ = _queued_device(fails=RuntimeError("queue broke"))
    client = ThermacellClient(username="u", password="p")
    client._devices = {"broken": broken}
    client._api.__aexit__ = AsyncMock()  # type: ignore[method-assign]
    body_error = CredentialsRejectedError("rejected", status=401)
    with caplog.at_level(logging.ERROR, logger="pythermacell.client"):
        # Returning normally (falsy) lets the body's exception propagate unchanged.
        assert not await client.__aexit__(type(body_error), body_error, None)
    assert any(r.exc_info and isinstance(r.exc_info[1], RuntimeError) for r in caplog.records)


class _Abort(BaseException):
    """Non-Exception BaseException that asyncio passes through like any error."""


async def test_collected_errors_are_logged_when_a_base_exception_escapes(caplog: pytest.LogCaptureFixture) -> None:
    first, _ = _queued_device(fails=RuntimeError("queue broke"))
    second, _ = _queued_device(fails=_Abort())
    client = ThermacellClient(username="u", password="p")
    client._devices = {"one": first, "two": second}
    client._api.__aexit__ = AsyncMock()  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR, logger="pythermacell.client"), pytest.raises(_Abort):
        await client.__aexit__(None, None, None)
    client._api.__aexit__.assert_awaited_once()
    assert any(r.exc_info and isinstance(r.exc_info[1], RuntimeError) for r in caplog.records)


@pytest.mark.asyncio
async def test_collected_errors_are_logged_when_api_exit_raises_a_base_exception(
    caplog: pytest.LogCaptureFixture,
) -> None:
    device, _ = _queued_device(fails=RuntimeError("queue broke"))
    client = ThermacellClient(username="u", password="p")
    client._devices = {"one": device}
    client._api.__aexit__ = AsyncMock(side_effect=_Abort())  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR, logger="pythermacell.client"), pytest.raises(_Abort):
        await client.__aexit__(None, None, None)
    client._api.__aexit__.assert_awaited_once()
    assert any(r.exc_info and isinstance(r.exc_info[1], RuntimeError) for r in caplog.records)


# ---------------------------------------------------------------------------
# (#100) no poller survives the client's exit
# ---------------------------------------------------------------------------


async def _slow_to_stop(started: asyncio.Event, release: asyncio.Event) -> None:
    """Stand in for a poller that needs time to stop after being cancelled."""
    started.set()
    try:
        await asyncio.Event().wait()
    finally:
        await release.wait()


def _client_with(*devices: ThermacellDevice) -> ThermacellClient:
    client = ThermacellClient("user@example.com", "pw")
    client._api = AsyncMock()
    client._devices = {f"hub-{index}": device for index, device in enumerate(devices)}
    return client


def _poller_is_running(device: ThermacellDevice) -> bool:
    task = device._auto_refresh_task
    return task is not None and not task.done()


@pytest.mark.parametrize("exit_client", [True, False], ids=["client exit", "device shutdown"])
async def test_restart_in_progress_does_not_outlive_shutdown(*, exit_client: bool) -> None:
    device = ThermacellDevice(api=_api(), state=_state())
    started, release = asyncio.Event(), asyncio.Event()
    device._auto_refresh_task = asyncio.create_task(_slow_to_stop(started, release))
    async with asyncio.timeout(5):
        await started.wait()
        restart = asyncio.create_task(device.start_auto_refresh(interval=3600))
        await asyncio.sleep(0)  # restart is now waiting for the old poller to stop
        stop = _client_with(device).__aexit__(None, None, None) if exit_client else device.shutdown()
        stopping = asyncio.create_task(stop)
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(restart, stopping)
        await asyncio.sleep(0)
    assert not _poller_is_running(device)


async def test_poller_started_after_its_device_shut_down_does_not_outlive_client_exit() -> None:
    first, second = (ThermacellDevice(api=_api(), state=_state()) for _ in range(2))
    started, release = asyncio.Event(), asyncio.Event()
    second._auto_refresh_task = asyncio.create_task(_slow_to_stop(started, release))
    async with asyncio.timeout(5):
        await started.wait()
        exiting = asyncio.create_task(_client_with(first, second).__aexit__(None, None, None))
        for _ in range(5):  # first is shut down; the exit now waits for second
            await asyncio.sleep(0)
        assert not exiting.done()
        await first.start_auto_refresh(interval=3600)
        release.set()
        await exiting
        await asyncio.sleep(0)
    assert not _poller_is_running(first)
    assert not _poller_is_running(second)


async def test_auto_refresh_can_be_started_again_after_device_shutdown() -> None:
    device = ThermacellDevice(api=_api(), state=_state())
    await device.start_auto_refresh(interval=3600)
    await device.shutdown()
    await device.start_auto_refresh(interval=3600)
    assert _poller_is_running(device)
    await device.shutdown()
    assert not _poller_is_running(device)
