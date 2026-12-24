"""Follow-ups to the login classification (#89): rejection must not be lost or repeated.

Every peer here is synthetic. No real cloud or hub is contacted.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web

from pythermacell import (
    CircuitBreaker,
    CircuitState,
    CredentialsRejectedError,
    ExponentialBackoff,
    ThermacellClient,
    ThermacellDevice,
    TransientAuthenticationError,
)
from pythermacell.api import ThermacellAPI
from pythermacell.auth import AuthenticationHandler
from pythermacell.models import DeviceInfo, DeviceParams, DeviceState, DeviceStatus


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from aiohttp.test_utils import TestClient


def _id_token(payload: object) -> str:
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"header.{body}.sig"


GOOD_LOGIN = {"accesstoken": "access-1", "idtoken": _id_token({"custom:user_id": "user-1"})}


async def _wait_until(predicate: Any) -> None:
    async with asyncio.timeout(5):
        while not predicate():  # noqa: ASYNC110 - polls state owned by the code under test
            await asyncio.sleep(0)


class FakeClock:
    """Deterministic clock for CircuitBreaker."""

    def __init__(self) -> None:
        self.now = datetime(2026, 1, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def _state() -> DeviceState:
    return DeviceState(
        info=DeviceInfo(node_id="hub", name="Hub", model="LIV Hub", firmware_version="5.4.7", serial_number="SN"),
        status=DeviceStatus(node_id="hub", connected=True),
        params=DeviceParams(power=True),
    )


def _api(**overrides: Any) -> MagicMock:
    api = MagicMock()
    api.local_transports = {}
    api.get_node_params = AsyncMock(return_value=(HTTPStatus.OK, {"LIV Hub": {"Power": True}}))
    api.get_node_status = AsyncMock(return_value=(HTTPStatus.OK, {"connectivity": {"connected": True}}))
    api.get_node_config = AsyncMock(return_value=(HTTPStatus.OK, {"info": {"name": "Hub"}}))
    for name, value in overrides.items():
        setattr(api, name, value)
    return api


# ---------------------------------------------------------------------------
# (1) refresh(), refresh_all() and auto-refresh keep a rejection visible
# ---------------------------------------------------------------------------


class TestRefreshSurfacesRejection:
    @pytest.mark.parametrize("skip_config", [False, True])
    async def test_refresh_raises_rejection(self, skip_config: bool) -> None:
        api = _api(get_node_status=AsyncMock(side_effect=CredentialsRejectedError("rejected", status=401)))
        device = ThermacellDevice(api=api, state=_state())
        with pytest.raises(CredentialsRejectedError):
            await device.refresh(skip_config=skip_config)

    async def test_refresh_still_returns_false_for_transient_failure(self) -> None:
        api = _api(get_node_params=AsyncMock(side_effect=TransientAuthenticationError("503", status=503)))
        device = ThermacellDevice(api=api, state=_state())
        assert await device.refresh() is False

    async def test_refresh_all_raises_rejection(self) -> None:
        client = ThermacellClient(username="u", password="p")
        rejected = ThermacellDevice(
            api=_api(get_node_params=AsyncMock(side_effect=CredentialsRejectedError("rejected", status=401))),
            state=_state(),
        )
        healthy = ThermacellDevice(api=_api(), state=_state())
        client._devices = {"a": healthy, "b": rejected}
        with pytest.raises(CredentialsRejectedError):
            await client.refresh_all()

    async def test_refresh_all_swallows_transient_failures(self) -> None:
        client = ThermacellClient(username="u", password="p")
        flaky = ThermacellDevice(api=_api(get_node_params=AsyncMock(side_effect=TimeoutError)), state=_state())
        client._devices = {"a": flaky}
        await client.refresh_all()

    async def test_auto_refresh_stops_and_records_rejection(self) -> None:
        api = _api(get_node_params=AsyncMock(side_effect=CredentialsRejectedError("rejected", status=401)))
        device = ThermacellDevice(api=api, state=_state())
        assert device.auto_refresh_error is None
        await device.start_auto_refresh(interval=0)
        try:
            await _wait_until(lambda: device.auto_refresh_error is not None)
            calls = api.get_node_params.await_count
            for _ in range(20):
                await asyncio.sleep(0)
            # The loop stopped: no more logins with rejected credentials.
            assert api.get_node_params.await_count == calls
            assert isinstance(device.auto_refresh_error, CredentialsRejectedError)
        finally:
            await device.shutdown()  # must not raise

    async def test_restarting_auto_refresh_clears_recorded_rejection(self) -> None:
        params = AsyncMock(side_effect=CredentialsRejectedError("rejected", status=401))
        device = ThermacellDevice(api=_api(get_node_params=params), state=_state())
        await device.start_auto_refresh(interval=0)
        await _wait_until(lambda: device.auto_refresh_error is not None)
        params.side_effect = None
        params.return_value = (HTTPStatus.OK, {"LIV Hub": {"Power": True}})
        await device.start_auto_refresh(interval=3600)
        assert device.auto_refresh_error is None
        await device.shutdown()


# ---------------------------------------------------------------------------
# (2) concurrent authenticate() callers share one login attempt
# ---------------------------------------------------------------------------


async def _gated_login(
    aiohttp_client: Any, status: int, body: object
) -> tuple[TestClient[Any, Any], list[int], asyncio.Event]:
    posts: list[int] = []
    release = asyncio.Event()

    async def login(_request: web.Request) -> web.Response:
        posts.append(status)
        await release.wait()
        return web.json_response(body, status=status)

    app = web.Application()
    app.router.add_post("/v1/login2", login)
    client: TestClient[Any, Any] = await aiohttp_client(app)
    return client, posts, release


def _handler(client: TestClient[Any, Any], **kwargs: Any) -> AuthenticationHandler:
    return AuthenticationHandler(
        username="user@example.com",
        password="pw",
        base_url=str(client.make_url("/")).rstrip("/"),
        session=client.session,
        **kwargs,
    )


async def _run_concurrently(calls: list[Any], posts: list[int], release: asyncio.Event) -> list[Any]:
    tasks = [asyncio.ensure_future(call) for call in calls]
    await _wait_until(lambda: posts)
    for _ in range(20):
        await asyncio.sleep(0)
    release.set()
    return await asyncio.gather(*tasks, return_exceptions=True)


class TestSingleFlightAuthentication:
    async def test_concurrent_rejection_sends_password_once(self, aiohttp_client: Any) -> None:
        client, posts, release = await _gated_login(aiohttp_client, 401, {})
        handler = _handler(client)
        results = await _run_concurrently([handler.authenticate() for _ in range(5)], posts, release)
        assert posts == [401]
        assert all(isinstance(r, CredentialsRejectedError) for r in results)

    async def test_concurrent_success_logs_in_once(self, aiohttp_client: Any) -> None:
        client, posts, release = await _gated_login(aiohttp_client, 200, GOOD_LOGIN)
        handler = _handler(client)
        results = await _run_concurrently([handler.authenticate() for _ in range(5)], posts, release)
        assert posts == [200]
        assert results == [True] * 5

    async def test_concurrent_forced_reauthentication_logs_in_once(self, aiohttp_client: Any) -> None:
        client, posts, release = await _gated_login(aiohttp_client, 401, {})
        handler = _handler(client)
        handler.access_token, handler.user_id = "old", "user-1"
        handler.last_authenticated_at = datetime.now(UTC)
        results = await _run_concurrently([handler.handle_auth_retry(401) for _ in range(4)], posts, release)
        assert posts == [401]
        assert all(isinstance(r, CredentialsRejectedError) for r in results)

    async def test_later_call_after_flight_sends_a_new_attempt(self, aiohttp_client: Any) -> None:
        client, posts, release = await _gated_login(aiohttp_client, 401, {})
        release.set()
        handler = _handler(client)
        for _ in range(2):
            with pytest.raises(CredentialsRejectedError):
                await handler.authenticate()
        assert posts == [401, 401]

    async def test_cancelled_waiter_does_not_cancel_shared_attempt(self, aiohttp_client: Any) -> None:
        client, posts, release = await _gated_login(aiohttp_client, 200, GOOD_LOGIN)
        handler = _handler(client)
        first = asyncio.ensure_future(handler.authenticate())
        second = asyncio.ensure_future(handler.authenticate())
        await _wait_until(lambda: posts)
        first.cancel()
        release.set()
        assert await second is True
        assert posts == [200]
        with pytest.raises(asyncio.CancelledError):
            await first

    async def test_failed_flight_after_cancelled_waiter_is_not_reported_to_the_loop(self, aiohttp_client: Any) -> None:
        client, posts, release = await _gated_login(aiohttp_client, 401, {})
        handler = _handler(client)
        reported: list[dict[str, Any]] = []
        asyncio.get_running_loop().set_exception_handler(lambda _loop, context: reported.append(context))
        waiter = asyncio.ensure_future(handler.authenticate())
        await _wait_until(lambda: posts)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        release.set()
        await _wait_until(lambda: handler._auth_flight is None)
        for _ in range(5):
            await asyncio.sleep(0)
        assert posts == [401]
        assert reported == []


# ---------------------------------------------------------------------------
# (3) a rejection in HALF_OPEN is a service response, not a stuck probe
# ---------------------------------------------------------------------------


class TestRejectionInHalfOpen:
    async def test_rejection_counts_as_recovery_evidence(self, aiohttp_client: Any) -> None:
        responses = [503, 401]

        async def login(_request: web.Request) -> web.Response:
            return web.json_response({}, status=responses.pop(0))

        app = web.Application()
        app.router.add_post("/v1/login2", login)
        client = await aiohttp_client(app)
        clock = FakeClock()
        breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=30.0, success_threshold=1, clock=clock)
        handler = _handler(client, circuit_breaker=breaker)

        with pytest.raises(TransientAuthenticationError):
            await handler.authenticate()
        assert breaker.state is CircuitState.OPEN
        clock.advance(30.0)
        assert breaker.state is CircuitState.HALF_OPEN

        with pytest.raises(CredentialsRejectedError):
            await handler.authenticate()
        # The service answered, so the probe succeeded and the breaker closes.
        assert breaker.state is CircuitState.CLOSED
        assert breaker.failure_count == 0


# ---------------------------------------------------------------------------
# (4) CircuitBreaker accepts an injected clock
# ---------------------------------------------------------------------------


def test_breaker_uses_injected_clock() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=10.0, clock=clock)
    breaker.record_failure(RuntimeError("down"))
    assert breaker.state is CircuitState.OPEN
    clock.advance(9.999)
    assert breaker.state is CircuitState.OPEN
    clock.advance(0.001)
    assert breaker.state is CircuitState.HALF_OPEN


# ---------------------------------------------------------------------------
# Review follow-ups on #90
# ---------------------------------------------------------------------------


async def test_exit_cancels_orphaned_flight(aiohttp_client: Any) -> None:
    client, posts, release = await _gated_login(aiohttp_client, 200, GOOD_LOGIN)
    handler = _handler(client)
    waiter = asyncio.ensure_future(handler.authenticate())
    await _wait_until(lambda: posts)
    flight = handler._auth_flight
    assert flight is not None
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert not flight.done()  # the shared attempt outlives its cancelled waiter
    await handler.__aexit__(None, None, None)
    assert flight.cancelled()
    release.set()


async def test_auto_refresh_survives_unexpected_error_and_shutdown_does_not_raise() -> None:
    calls = 0
    recovered = asyncio.Event()

    async def refresh(*, skip_config: bool = False) -> bool:
        del skip_config
        nonlocal calls
        calls += 1
        if calls == 1:
            msg = "unexpected"
            raise ValueError(msg)
        recovered.set()
        return True

    device = ThermacellDevice(api=_api(), state=_state())
    device.refresh = refresh  # type: ignore[method-assign]
    await device.start_auto_refresh(interval=0)
    async with asyncio.timeout(5):
        await recovered.wait()
    assert device.auto_refresh_error is None
    await device.shutdown()  # must not raise


async def test_rejection_in_closed_state_resets_failure_count(aiohttp_client: Any) -> None:
    statuses = [503, 503, 401, 503, 503]

    async def login(_request: web.Request) -> web.Response:
        return web.json_response({}, status=statuses.pop(0))

    app = web.Application()
    app.router.add_post("/v1/login2", login)
    client = await aiohttp_client(app)
    breaker = CircuitBreaker(failure_threshold=3, clock=FakeClock())
    handler = _handler(client, circuit_breaker=breaker)
    for _ in range(5):
        with pytest.raises((TransientAuthenticationError, CredentialsRejectedError)):
            await handler.authenticate()
    assert breaker.state is CircuitState.CLOSED
    assert breaker.failure_count == 2


async def test_exit_does_not_swallow_its_own_cancellation(aiohttp_client: Any) -> None:
    client, posts, release = await _gated_login(aiohttp_client, 200, GOOD_LOGIN)
    handler = _handler(client)
    waiter = asyncio.ensure_future(handler.authenticate())
    await _wait_until(lambda: posts)
    flight = handler._auth_flight
    assert flight is not None

    # Make the flight ignore cancellation, so __aexit__ stays blocked on it.
    original_cancel = flight.cancel
    flight.cancel = lambda msg=None: False  # type: ignore[method-assign]
    try:
        exiting = asyncio.ensure_future(handler.__aexit__(None, None, None))
        for _ in range(5):
            await asyncio.sleep(0)
        assert not exiting.done()
        # Let the login finish later, so an implementation that ignores the
        # cancellation still returns (instead of deadlocking the test).
        asyncio.get_running_loop().call_later(1.0, release.set)
        exiting.cancel()
        # Before the fix, __aexit__ swallowed this cancellation and returned.
        with pytest.raises(asyncio.CancelledError):
            await exiting
    finally:
        flight.cancel = original_cancel  # type: ignore[method-assign]
        release.set()
    assert await waiter is True


async def test_cancelled_exit_still_closes_owned_session(aiohttp_client: Any) -> None:
    client, posts, release = await _gated_login(aiohttp_client, 200, GOOD_LOGIN)
    handler = AuthenticationHandler(
        username="user@example.com", password="pw", base_url=str(client.make_url("/")).rstrip("/")
    )
    await handler.__aenter__()
    session = handler._session
    assert session is not None
    waiter = asyncio.ensure_future(handler.authenticate())
    await _wait_until(lambda: posts)
    flight = handler._auth_flight
    assert flight is not None
    original_cancel = flight.cancel
    flight.cancel = lambda msg=None: False  # type: ignore[method-assign]
    try:
        exiting = asyncio.ensure_future(handler.__aexit__(None, None, None))
        for _ in range(5):
            await asyncio.sleep(0)
        asyncio.get_running_loop().call_later(1.0, release.set)
        exiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await exiting
        assert session.closed
    finally:
        flight.cancel = original_cancel  # type: ignore[method-assign]
        release.set()
    with contextlib.suppress(Exception):
        await waiter


async def test_api_exit_closes_owned_session_when_handler_exit_is_cancelled() -> None:
    from pythermacell.api import ThermacellAPI

    handler = MagicMock()
    handler.__aenter__ = AsyncMock(return_value=handler)
    handler.__aexit__ = AsyncMock(side_effect=asyncio.CancelledError)
    api = ThermacellAPI(auth_handler=handler)
    await api.__aenter__()
    session = api._session
    assert session is not None
    with pytest.raises(asyncio.CancelledError):
        await api.__aexit__(None, None, None)
    assert session.closed


# ---------------------------------------------------------------------------
# (#100) a late 401 for a token that was already replaced doesn't log in again
# ---------------------------------------------------------------------------


async def _api_with_late_401(
    aiohttp_client: Any, late_answer: Callable[[web.Request], Awaitable[web.Response]]
) -> tuple[ThermacellAPI, list[int]]:
    """Return an API client holding an expired token, and the list of logins it sends.

    GET /user/nodes answers at once; GET /user/node_group is `late_answer`.
    """
    logins: list[int] = []

    async def login(_request: web.Request) -> web.Response:
        logins.append(len(logins) + 1)
        return web.json_response({**GOOD_LOGIN, "accesstoken": f"new-{logins[-1]}"})

    async def nodes(request: web.Request) -> web.Response:
        return web.json_response({}, status=401 if request.headers["Authorization"] == "expired" else 200)

    app = web.Application()
    app.router.add_post("/v1/login2", login)
    app.router.add_get("/v1/user/nodes", nodes)
    app.router.add_get("/v1/user/node_group", late_answer)
    client = await aiohttp_client(app)
    handler = _handler(client)
    handler.access_token, handler.user_id = "expired", "user-1"
    handler.last_authenticated_at = datetime.now(UTC)
    return ThermacellAPI(auth_handler=handler, session=client.session, base_url=handler.base_url), logins


@pytest.mark.parametrize("status", [401, 403])
async def test_late_401_retries_with_the_token_another_request_got(aiohttp_client: Any, status: int) -> None:
    arrived, release = asyncio.Event(), asyncio.Event()
    tokens: list[str] = []

    async def late(request: web.Request) -> web.Response:
        tokens.append(request.headers["Authorization"])
        if tokens[-1] != "expired":
            return web.json_response({"groups": []})
        arrived.set()
        await release.wait()
        return web.json_response({}, status=status)

    api, logins = await _api_with_late_401(aiohttp_client, late)
    late_request = asyncio.ensure_future(api.get_groups())
    async with asyncio.timeout(5):
        await arrived.wait()
        assert (await api.get_nodes())[0] == 200  # gets a 401 and logs in
        release.set()
        assert await late_request == (200, {"groups": []})
    assert tokens == ["expired", "new-1"]
    assert logins == [1]


async def test_late_401_is_retried_only_once(aiohttp_client: Any) -> None:
    """If the replacement token is refused too, the status is returned as before."""
    arrived, release = asyncio.Event(), asyncio.Event()
    tokens: list[str] = []

    async def late(request: web.Request) -> web.Response:
        tokens.append(request.headers["Authorization"])
        arrived.set()
        await release.wait()
        return web.json_response({}, status=401)

    api, logins = await _api_with_late_401(aiohttp_client, late)
    late_request = asyncio.ensure_future(api.get_groups())
    async with asyncio.timeout(5):
        await arrived.wait()
        await api.get_nodes()
        release.set()
        assert (await late_request)[0] == 401
    assert tokens == ["expired", "new-1"]
    assert logins == [1]


# ---------------------------------------------------------------------------
# (#100) an answer after the breaker opened mid-login lets later logins through
# ---------------------------------------------------------------------------


async def _breaker_login(
    aiohttp_client: Any, statuses: list[int], breaker: CircuitBreaker
) -> tuple[AuthenticationHandler, list[int]]:
    """Return a handler whose logins get the given statuses in order."""
    posts: list[int] = []

    async def login(_request: web.Request) -> web.Response:
        posts.append(statuses[len(posts)])
        return web.json_response(GOOD_LOGIN if posts[-1] == 200 else {}, status=posts[-1])

    app = web.Application()
    app.router.add_post("/v1/login2", login)
    client = await aiohttp_client(app)
    backoff = ExponentialBackoff(base_delay=0, max_retries=5)
    return _handler(client, circuit_breaker=breaker, backoff=backoff), posts


async def test_login_that_succeeds_after_the_breaker_opened_allows_the_next_login(aiohttp_client: Any) -> None:
    breaker = CircuitBreaker(failure_threshold=3, success_threshold=2, clock=FakeClock())
    handler, posts = await _breaker_login(aiohttp_client, [503, 503, 503, 200, 200], breaker)
    assert await handler.authenticate() is True
    assert breaker.state is CircuitState.HALF_OPEN
    assert await handler.force_reauthenticate() is True  # raised RuntimeError before
    assert breaker.state is CircuitState.CLOSED
    assert posts == [503, 503, 503, 200, 200]


async def test_rejection_after_the_breaker_opened_stays_visible(aiohttp_client: Any) -> None:
    breaker = CircuitBreaker(failure_threshold=3, success_threshold=2, clock=FakeClock())
    handler, _posts = await _breaker_login(aiohttp_client, [503, 503, 503, 401, 401], breaker)
    for _ in range(2):
        with pytest.raises(CredentialsRejectedError):
            await handler.authenticate()


async def test_failure_after_early_recovery_reopens_the_breaker(aiohttp_client: Any) -> None:
    breaker = CircuitBreaker(failure_threshold=3, success_threshold=2, clock=FakeClock())
    handler, _posts = await _breaker_login(aiohttp_client, [503, 503, 503, 200], breaker)
    assert await handler.authenticate() is True
    breaker.record_failure(TransientAuthenticationError("down again", status=503))
    assert breaker.state is CircuitState.OPEN
    assert not breaker.can_execute()
