"""Login failure classification: rejected credentials vs transient failures (#76).

Every peer here is a synthetic aiohttp application. No real cloud or hub is
contacted.
"""

from __future__ import annotations

import base64
import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientSession, web

from pythermacell import (
    AuthenticationError,
    CircuitBreaker,
    CircuitState,
    CredentialsRejectedError,
    ThermacellClient,
    ThermacellConnectionError,
    TransientAuthenticationError,
)
from pythermacell.api import ThermacellAPI
from pythermacell.auth import AuthenticationHandler
from pythermacell.resilience import ExponentialBackoff, RateLimiter


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from aiohttp.test_utils import TestClient

    LoginHandler = Callable[[web.Request], Awaitable[web.StreamResponse]]

PASSWORD = "s3cret-password-value"


def _id_token(payload: object) -> str:
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"header.{body}.sig"


GOOD_LOGIN = {"accesstoken": "access-1", "idtoken": _id_token({"custom:user_id": "user-1"})}


async def _start(aiohttp_client: Any, login: LoginHandler, *, nodes_status: int = 200) -> TestClient[Any, Any]:
    app = web.Application()
    app.router.add_post("/v1/login2", login)

    async def nodes(_request: web.Request) -> web.Response:
        return web.json_response({"nodes": []}, status=nodes_status)

    app.router.add_get("/v1/user/nodes", nodes)
    client: TestClient[Any, Any] = await aiohttp_client(app)
    return client


def _handler(client: TestClient[Any, Any], **kwargs: Any) -> AuthenticationHandler:
    return AuthenticationHandler(
        username="user@example.com",
        password=PASSWORD,
        base_url=str(client.make_url("/")).rstrip("/"),
        session=client.session,
        **kwargs,
    )


def _fixed(status: int, body: str = "", content_type: str = "application/json", **headers: str) -> LoginHandler:
    async def login(_request: web.Request) -> web.Response:
        return web.Response(status=status, text=body, content_type=content_type, headers=headers)

    return login


def _json(status: int, payload: object) -> LoginHandler:
    return _fixed(status, json.dumps(payload))


class TestRejectedCredentials:
    """Only documented rejections raise CredentialsRejectedError."""

    async def test_401_is_rejection(self, aiohttp_client: Any) -> None:
        client = await _start(aiohttp_client, _json(401, {"status": "failure"}))
        with pytest.raises(CredentialsRejectedError) as info:
            await _handler(client).authenticate()
        assert isinstance(info.value, AuthenticationError)
        assert info.value.status == 401

    @pytest.mark.parametrize("code", [101009, "101009", " 101009 "])
    async def test_400_with_documented_invalid_credentials_code(self, aiohttp_client: Any, code: object) -> None:
        body = {"status": "failure", "error_code": code, "description": f"Incorrect user name or {PASSWORD}"}
        client = await _start(aiohttp_client, _json(400, body))
        with pytest.raises(CredentialsRejectedError) as info:
            await _handler(client).authenticate()
        assert info.value.status == 400
        # The response body is never copied into the exception.
        assert PASSWORD not in str(info.value)

    async def test_400_code_in_body_with_wrong_content_type(self, aiohttp_client: Any) -> None:
        client = await _start(aiohttp_client, _fixed(400, '{"error_code": 101009}', content_type="text/plain"))
        with pytest.raises(CredentialsRejectedError):
            await _handler(client).authenticate()


class TestUnknownFailures:
    """Undocumented failures stay plain AuthenticationError: neither rejected nor transient."""

    @pytest.mark.parametrize(
        ("status", "body"),
        [
            (400, json.dumps({"error_code": 101015})),  # account not verified
            (400, json.dumps({"error_code": 101016})),  # login failed
            (400, json.dumps({"error_code": True})),
            (400, json.dumps({"error_code": 1010090})),
            (400, json.dumps(["101009"])),
            (400, "not json"),
            (400, ""),
            (403, json.dumps({"error_code": 101009})),
            (404, ""),
        ],
    )
    async def test_plain_authentication_error(self, aiohttp_client: Any, status: int, body: str) -> None:
        client = await _start(aiohttp_client, _fixed(status, body))
        with pytest.raises(AuthenticationError) as info:
            await _handler(client).authenticate()
        assert type(info.value) is AuthenticationError

    async def test_missing_access_token(self, aiohttp_client: Any) -> None:
        client = await _start(aiohttp_client, _json(200, {"idtoken": GOOD_LOGIN["idtoken"]}))
        with pytest.raises(AuthenticationError, match="Missing access token") as info:
            await _handler(client).authenticate()
        assert type(info.value) is AuthenticationError

    @pytest.mark.parametrize(
        "payload",
        [
            {"accesstoken": "access-2"},
            {"accesstoken": "access-2", "idtoken": "not-a-jwt"},
            {"accesstoken": "access-2", "idtoken": _id_token({"custom:user_id": 42})},
            {"accesstoken": "access-2", "idtoken": _id_token({"custom:user_id": ""})},
            {"accesstoken": "access-2", "idtoken": 7},
            {"accesstoken": 7, "idtoken": GOOD_LOGIN["idtoken"]},
            {"accesstoken": "access-2", "idtoken": _id_token(["user-1"])},
            {"accesstoken": "access-2", "idtoken": _id_token("user-1")},
        ],
    )
    async def test_relogin_without_valid_identity_clears_previous_session(
        self, aiohttp_client: Any, payload: dict[str, Any]
    ) -> None:
        """A failed relogin never pairs a new token with the previous account's user ID."""
        responses = [GOOD_LOGIN, payload]

        async def login(_request: web.Request) -> web.Response:
            return web.json_response(responses.pop(0))

        client = await _start(aiohttp_client, login)
        handler = _handler(client)
        await handler.authenticate()
        assert (handler.access_token, handler.user_id) == ("access-1", "user-1")

        with pytest.raises(AuthenticationError) as info:
            await handler.authenticate(force=True)
        assert type(info.value) is AuthenticationError
        assert handler.access_token is None
        assert handler.user_id is None
        assert not handler.is_authenticated()


class TestTransientFailures:
    """Outages, throttling and malformed responses never look like rejection."""

    @pytest.mark.parametrize("status", [500, 502, 503, 504])
    async def test_5xx_is_transient(self, aiohttp_client: Any, status: int) -> None:
        # Even a 5xx body carrying the rejection code is not a rejection.
        client = await _start(aiohttp_client, _json(status, {"error_code": 101009}))
        with pytest.raises(TransientAuthenticationError) as info:
            await _handler(client).authenticate()
        assert info.value.status == status
        assert not isinstance(info.value, CredentialsRejectedError)

    @pytest.mark.parametrize(("header", "expected"), [("7", 7), (" 12 ", 12), ("Wed, 21 Oct 2026 07:28:00 GMT", None)])
    async def test_429_without_rate_limiter(self, aiohttp_client: Any, header: str, expected: int | None) -> None:
        client = await _start(aiohttp_client, _fixed(429, "{}", **{"Retry-After": header}))
        with pytest.raises(TransientAuthenticationError) as info:
            await _handler(client).authenticate()
        assert info.value.status == 429
        assert info.value.retry_after == expected

    async def test_429_with_unconvertible_retry_after(self, aiohttp_client: Any) -> None:
        # More digits than int() accepts (sys.get_int_max_str_digits(), 4300).
        client = await _start(aiohttp_client, _fixed(429, "{}", **{"Retry-After": "9" * 5000}))
        with pytest.raises(TransientAuthenticationError) as info:
            await _handler(client).authenticate()
        assert info.value.status == 429
        assert info.value.retry_after is None

    @pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
    async def test_redirect_is_transient_and_not_followed(self, aiohttp_client: Any, status: int) -> None:
        other_logins: list[object] = []

        async def other_login(request: web.Request) -> web.Response:
            other_logins.append(await request.read())
            return web.json_response(GOOD_LOGIN)

        other_app = web.Application()
        other_app.router.add_route("*", "/login", other_login)
        other = await aiohttp_client(other_app)
        target = str(other.make_url("/login"))
        client = await _start(aiohttp_client, _fixed(status, "", Location=target))
        with pytest.raises(TransientAuthenticationError) as info:
            await _handler(client).authenticate()
        assert info.value.status == status
        assert target not in str(info.value)
        assert other_logins == []

    async def test_429_without_retry_after(self, aiohttp_client: Any) -> None:
        client = await _start(aiohttp_client, _fixed(429, "{}"))
        with pytest.raises(TransientAuthenticationError) as info:
            await _handler(client).authenticate()
        assert info.value.retry_after is None

    async def test_429_with_rate_limiter_waits_then_raises_transient(self, aiohttp_client: Any) -> None:
        client = await _start(aiohttp_client, _fixed(429, "{}", **{"Retry-After": "3"}))
        handler = _handler(client, rate_limiter=RateLimiter())
        with patch("pythermacell.auth.asyncio.sleep", new=AsyncMock()) as sleep:
            with pytest.raises(TransientAuthenticationError) as info:
                await handler.authenticate()
            sleep.assert_awaited_once()
        assert info.value.retry_after == 3

    @pytest.mark.parametrize("body", ["{not json", "[1, 2]", '"token"', "null", "\xff"])
    async def test_malformed_success_body_is_transient(self, aiohttp_client: Any, body: str) -> None:
        client = await _start(aiohttp_client, _fixed(200, body))
        with pytest.raises(TransientAuthenticationError) as info:
            await _handler(client).authenticate()
        assert info.value.status == 200

    async def test_non_json_content_type_stays_connection_error(self, aiohttp_client: Any) -> None:
        """Unchanged: a 200 HTML page is reported as a connection-level failure."""
        client = await _start(aiohttp_client, _fixed(200, "<html></html>", content_type="text/html"))
        with pytest.raises(ThermacellConnectionError):
            await _handler(client).authenticate()

    async def test_backoff_retries_transient_then_succeeds(self, aiohttp_client: Any) -> None:
        responses: list[tuple[int, object]] = [(503, {}), (200, GOOD_LOGIN)]

        async def login(_request: web.Request) -> web.Response:
            status, body = responses.pop(0)
            return web.json_response(body, status=status)

        client = await _start(aiohttp_client, login)
        handler = _handler(client, backoff=ExponentialBackoff(base_delay=0.0, max_delay=0.0, max_retries=2))
        assert await handler.authenticate() is True
        assert handler.user_id == "user-1"

    async def test_connection_refused_stays_connection_error(self, unused_tcp_port: int) -> None:
        async with ClientSession() as session:
            handler = AuthenticationHandler(
                username="user@example.com",
                password=PASSWORD,
                base_url=f"http://127.0.0.1:{unused_tcp_port}",
                session=session,
            )
            with pytest.raises(ThermacellConnectionError):
                await handler.authenticate()


class TestReauthenticationKeepsClassification:
    """handle_auth_retry() no longer collapses every failure into a rejection."""

    @pytest.mark.parametrize(
        ("login", "expected"),
        [
            (_json(503, {}), TransientAuthenticationError),
            (_fixed(429, "{}", **{"Retry-After": "5"}), TransientAuthenticationError),
            (_fixed(200, "{bad"), TransientAuthenticationError),
            (_json(401, {}), CredentialsRejectedError),
            (_json(400, {"error_code": 101009}), CredentialsRejectedError),
            (_json(403, {}), AuthenticationError),
        ],
    )
    async def test_handle_auth_retry(self, aiohttp_client: Any, login: LoginHandler, expected: type[Exception]) -> None:
        client = await _start(aiohttp_client, login)
        with pytest.raises(AuthenticationError) as info:
            await _handler(client).handle_auth_retry(401)
        assert type(info.value) is expected
        assert info.value.__cause__ is None
        assert PASSWORD not in str(info.value)

    async def test_transient_reauth_keeps_status_and_retry_after(self, aiohttp_client: Any) -> None:
        client = await _start(aiohttp_client, _fixed(429, "{}", **{"Retry-After": "5"}))
        with pytest.raises(TransientAuthenticationError) as info:
            await _handler(client).handle_auth_retry(403)
        assert (info.value.status, info.value.retry_after) == (429, 5)

    async def test_mid_session_503_surfaces_as_transient_through_api(self, aiohttp_client: Any) -> None:
        """A 401 on a data request, then a 503 on relogin: the caller sees a transient failure."""
        responses: list[tuple[int, object]] = [(200, GOOD_LOGIN), (503, {})]

        async def login(_request: web.Request) -> web.Response:
            status, body = responses.pop(0)
            return web.json_response(body, status=status)

        client = await _start(aiohttp_client, login, nodes_status=401)
        handler = _handler(client)
        api = ThermacellAPI(auth_handler=handler, session=client.session, base_url=handler.base_url)
        await handler.authenticate()

        with pytest.raises(TransientAuthenticationError) as info:
            await api.request("GET", "/user/nodes")
        assert info.value.status == 503

    async def test_mid_session_rejection_surfaces_through_api(self, aiohttp_client: Any) -> None:
        responses: list[tuple[int, object]] = [(200, GOOD_LOGIN), (401, {})]

        async def login(_request: web.Request) -> web.Response:
            status, body = responses.pop(0)
            return web.json_response(body, status=status)

        client = await _start(aiohttp_client, login, nodes_status=401)
        handler = _handler(client)
        api = ThermacellAPI(auth_handler=handler, session=client.session, base_url=handler.base_url)
        await handler.authenticate()

        with pytest.raises(CredentialsRejectedError):
            await api.request("GET", "/user/nodes")


def test_subclasses_preserve_existing_except_clauses() -> None:
    """Callers that catch AuthenticationError keep catching both new types."""
    assert issubclass(CredentialsRejectedError, AuthenticationError)
    assert issubclass(TransientAuthenticationError, AuthenticationError)
    assert not issubclass(TransientAuthenticationError, CredentialsRejectedError)
    assert not issubclass(CredentialsRejectedError, TransientAuthenticationError)
    assert CredentialsRejectedError("x").status is None
    err = TransientAuthenticationError("x")
    assert (err.status, err.retry_after) == (None, None)


async def test_undecodable_success_body_is_transient(aiohttp_client: Any) -> None:
    async def login(_request: web.Request) -> web.Response:
        return web.Response(status=200, body=b"\xff\xfe{", content_type="application/json", charset="utf-8")

    client = await _start(aiohttp_client, login)
    with pytest.raises(TransientAuthenticationError):
        await _handler(client).authenticate()


class TestRejectionWithResilience:
    """Backoff and the circuit breaker can't turn a rejection into something else."""

    @staticmethod
    def _sequence(*responses: tuple[int, object]) -> tuple[LoginHandler, list[int]]:
        queue = list(responses)
        seen: list[int] = []

        async def login(_request: web.Request) -> web.Response:
            status, body = queue.pop(0) if queue else (503, {})
            seen.append(status)
            return web.json_response(body, status=status)

        return login, seen

    async def test_rejection_is_not_retried_by_backoff(self, aiohttp_client: Any) -> None:
        login, seen = self._sequence((401, {}), (503, {}), (503, {}))
        client = await _start(aiohttp_client, login)
        handler = _handler(client, backoff=ExponentialBackoff(base_delay=0.0, max_delay=0.0, max_retries=3))
        with pytest.raises(CredentialsRejectedError):
            await handler.authenticate()
        # The password was sent once, and a later 503 can't replace the rejection.
        assert seen == [401]

    async def test_rejection_after_transient_retry_is_reported_as_rejection(self, aiohttp_client: Any) -> None:
        login, seen = self._sequence((503, {}), (400, {"error_code": 101009}), (503, {}))
        client = await _start(aiohttp_client, login)
        handler = _handler(client, backoff=ExponentialBackoff(base_delay=0.0, max_delay=0.0, max_retries=3))
        with pytest.raises(CredentialsRejectedError):
            await handler.authenticate()
        assert seen == [503, 400]

    async def test_rejections_never_open_the_circuit_breaker(self, aiohttp_client: Any) -> None:
        login, seen = self._sequence(*[(401, {})] * 5)
        client = await _start(aiohttp_client, login)
        breaker = CircuitBreaker(failure_threshold=2)
        handler = _handler(client, circuit_breaker=breaker)
        for _ in range(5):
            with pytest.raises(CredentialsRejectedError):
                await handler.authenticate()
        assert breaker.state is CircuitState.CLOSED
        assert breaker.failure_count == 0
        assert seen == [401] * 5

    async def test_transient_failures_still_open_the_circuit_breaker(self, aiohttp_client: Any) -> None:
        login, _ = self._sequence((503, {}), (503, {}))
        client = await _start(aiohttp_client, login)
        breaker = CircuitBreaker(failure_threshold=2)
        handler = _handler(client, circuit_breaker=breaker)
        for _ in range(2):
            with pytest.raises(TransientAuthenticationError):
                await handler.authenticate()
        assert breaker.state is CircuitState.OPEN

    async def test_rejection_clears_the_previous_session(self, aiohttp_client: Any) -> None:
        login, _ = self._sequence((200, GOOD_LOGIN), (401, {}))
        client = await _start(aiohttp_client, login)
        handler = _handler(client)
        await handler.authenticate()
        assert handler.is_authenticated()
        with pytest.raises(CredentialsRejectedError):
            await handler.authenticate(force=True)
        assert (handler.access_token, handler.user_id, handler.last_authenticated_at) == (None, None, None)

    async def test_repeated_rejection_is_never_masked_by_cached_membership(self, aiohttp_client: Any) -> None:
        """#77 invariant with a breaker configured: no RuntimeError, no cached node list."""
        login, _ = self._sequence(*[(401, {})] * 6)
        client = await _start(aiohttp_client, login)
        thermacell = ThermacellClient(
            username="user@example.com",
            password=PASSWORD,
            base_url=str(client.make_url("/")).rstrip("/"),
            session=client.session,
            circuit_breaker=CircuitBreaker(failure_threshold=2),
        )
        # Simulate a session with a registered local transport and cached devices.
        thermacell.api.local_transports["hub"] = MagicMock()
        thermacell._devices["hub"] = MagicMock()
        for _ in range(6):
            with pytest.raises(CredentialsRejectedError):
                await thermacell._get_node_ids()
