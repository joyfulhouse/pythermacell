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
