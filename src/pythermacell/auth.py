"""Authentication handler for Thermacell API."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from datetime import UTC, datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from aiohttp import ClientError, ClientResponse, ClientSession, ClientTimeout

from pythermacell.const import (
    BASE64_PADDING_MODULO,
    DEFAULT_AUTH_LIFETIME_SECONDS,
    DEFAULT_BASE_URL,
    DEFAULT_TIMEOUT,
    JWT_PARTS_COUNT,
)
from pythermacell.exceptions import (
    AuthenticationError,
    CredentialsRejectedError,
    ThermacellConnectionError,
    ThermacellTimeoutError,
    TransientAuthenticationError,
)


if TYPE_CHECKING:
    from collections.abc import Callable
    from types import TracebackType

    from pythermacell.resilience import CircuitBreaker, ExponentialBackoff, RateLimiter

_LOGGER = logging.getLogger(__name__)

# RainMaker login error code documented as "Incorrect user name or password"
# (docs/api/openapi.yaml, POST /v1/login2, HTTP 400).
_LOGIN_ERROR_INVALID_CREDENTIALS = 101009


def _retry_after_seconds(value: str | None) -> int | None:
    """Return a non-negative integer Retry-After value, or None.

    HTTP-date values and anything else that isn't a plain integer are ignored.
    """
    if value is None:
        return None
    stripped = value.strip()
    if not stripped.isascii() or not stripped.isdigit():
        return None
    try:
        return int(stripped)
    except ValueError:
        # Python refuses to convert absurdly long digit strings.
        return None


def _is_invalid_credentials_body(body: object) -> bool:
    """Check whether a login error body carries the documented rejection code."""
    if not isinstance(body, dict):
        return False
    code = body.get("error_code")
    if isinstance(code, bool):
        return False
    if isinstance(code, int):
        return code == _LOGIN_ERROR_INVALID_CREDENTIALS
    if isinstance(code, str):
        return code.strip() == str(_LOGIN_ERROR_INVALID_CREDENTIALS)
    return False


class AuthenticationHandler:
    """Handle authentication with the Thermacell ESP RainMaker API.

    This class manages JWT-based authentication, token storage, session
    management, and automatic reauthentication for the Thermacell API.

    Session Update Callback:
        When an injected session is provided and authentication succeeds,
        the on_session_updated callback will be invoked with the handler instance.
        This allows the client application to retrieve updated tokens:

        Example:
            def handle_session_update(handler: AuthenticationHandler) -> None:
                # Store updated tokens for future use
                my_app.access_token = handler.access_token
                my_app.user_id = handler.user_id

            handler = AuthenticationHandler(
                username="user@example.com",
                password="password",
                session=my_session,
                on_session_updated=handle_session_update
            )

    Attributes:
        username: User's email address for authentication.
        password: User's password for authentication.
        base_url: Base URL for the API (without trailing slash).
        access_token: JWT access token for API requests (None if not authenticated).
        user_id: User ID extracted from the ID token (None if not authenticated).
        last_authenticated_at: Timestamp of last successful authentication (None if never authenticated).
    """

    def __init__(
        self,
        username: str,
        password: str,
        base_url: str = DEFAULT_BASE_URL,
        *,
        session: ClientSession | None = None,
        on_session_updated: Callable[[AuthenticationHandler], None] | None = None,
        auth_lifetime_seconds: int = DEFAULT_AUTH_LIFETIME_SECONDS,
        circuit_breaker: CircuitBreaker | None = None,
        backoff: ExponentialBackoff | None = None,
        rate_limiter: RateLimiter | None = None,
    ) -> None:
        """Initialize the authentication handler.

        Args:
            username: User's email address.
            password: User's password.
            base_url: Base URL for the API. Defaults to Thermacell production API.
            session: Optional aiohttp ClientSession. If not provided, one will be
                created when entering the context manager. When a session is injected,
                automatic authentication does NOT occur - you must call authenticate()
                manually.
            on_session_updated: Optional callback invoked when authentication succeeds.
                Receives the handler instance with updated tokens. Use this to
                synchronize token state when using an injected session.
            auth_lifetime_seconds: Estimated lifetime of auth tokens in seconds.
                Defaults to 14400 (4 hours). Used to determine when reauthentication
                may be needed. This is conservative - actual tokens may last longer.
            circuit_breaker: Optional CircuitBreaker for fault tolerance. If provided,
                authentication attempts will be blocked when the circuit is open.
            backoff: Optional ExponentialBackoff for retry delays. If provided,
                failed authentication attempts will retry with exponential backoff.
            rate_limiter: Optional RateLimiter for handling 429 responses. If provided,
                will respect Retry-After headers from the API.
        """
        self.username = username
        self.password = password
        self.base_url = base_url.rstrip("/")
        self.access_token: str | None = None
        self.user_id: str | None = None
        self.last_authenticated_at: datetime | None = None

        self._session = session
        self._owns_session = session is None
        self._auth_lock = asyncio.Lock()
        self._auth_flight: asyncio.Task[bool] | None = None
        self._on_session_updated = on_session_updated
        self._auth_lifetime_seconds = auth_lifetime_seconds
        self._circuit_breaker = circuit_breaker
        self._backoff = backoff
        self._rate_limiter = rate_limiter

    def set_session(self, session: ClientSession) -> None:
        """Set the aiohttp session for this handler.

        This should be called by the client managing the session lifecycle.
        The handler will not take ownership and will not close this session.

        Args:
            session: The aiohttp ClientSession to use for requests.
        """
        self._session = session
        self._owns_session = False

    async def __aenter__(self) -> AuthenticationHandler:
        """Enter the context manager.

        Creates a new aiohttp session if one wasn't provided during initialization.

        Returns:
            Self for use in async with statements.
        """
        if self._session is None:
            self._session = ClientSession()
            self._owns_session = True
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Exit the context manager.

        Cancels a login still in flight (for example one whose callers were
        all cancelled while it waits in backoff), then closes the session if it
        was created by this handler.

        Args:
            exc_type: Exception type if an exception occurred.
            exc_val: Exception value if an exception occurred.
            exc_tb: Exception traceback if an exception occurred.
        """
        flight = self._auth_flight
        try:
            if flight is not None and not flight.done():
                flight.cancel()
                # asyncio.wait() doesn't raise the flight's outcome, but still
                # propagates a cancellation of the task running __aexit__.
                await asyncio.wait({flight})
        finally:
            # Close an owned session even if that cancellation arrives.
            if self._owns_session and self._session is not None:
                await self._session.close()

    def is_authenticated(self) -> bool:
        """Check if the handler has valid authentication tokens.

        Returns:
            True if both access_token and user_id are set, False otherwise.
        """
        return self.access_token is not None and self.user_id is not None

    def _validate_session(self) -> ClientSession:
        """Validate that the session is initialized and open, then return it.

        Returns:
            The validated ClientSession (narrows type from ClientSession | None).

        Raises:
            RuntimeError: If session is not initialized or is closed.
        """
        if self._session is None:
            msg = "Session not initialized. Use 'async with' or provide a session."
            raise RuntimeError(msg)

        if self._session.closed:
            msg = "Session is closed. Cannot make requests."
            raise RuntimeError(msg)

        return self._session

    def _decode_jwt_payload(self, jwt_token: str) -> dict[str, Any]:
        """Decode JWT token payload without verification.

        Args:
            jwt_token: JWT token string in format header.payload.signature.

        Returns:
            Dictionary containing the decoded payload, or empty dict if decoding fails.
        """
        try:
            parts = jwt_token.split(".")
            if len(parts) != JWT_PARTS_COUNT:
                _LOGGER.debug(
                    "Invalid JWT format: expected %d parts, got %d",
                    JWT_PARTS_COUNT,
                    len(parts),
                )
                return {}

            payload = parts[1]

            # Add base64 padding if needed
            padding = BASE64_PADDING_MODULO - len(payload) % BASE64_PADDING_MODULO
            if padding != BASE64_PADDING_MODULO:
                payload += "=" * padding

            decoded_bytes = base64.urlsafe_b64decode(payload)
            decoded_payload: object = json.loads(decoded_bytes.decode("utf-8"))
        except (ValueError, KeyError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            _LOGGER.debug("Failed to decode JWT payload: %s", exc)
            return {}
        if not isinstance(decoded_payload, dict):
            _LOGGER.debug("Invalid JWT payload: not a JSON object")
            return {}
        return decoded_payload

    async def authenticate(self, *, force: bool = False) -> bool:
        """Authenticate with the Thermacell API using username and password.

        This method performs the following:
        1. Makes a POST request to /v1/login2 with credentials
        2. Extracts the access token from the response
        3. Decodes the ID token to extract the user ID
        4. Stores both tokens for future API requests

        When resilience patterns are enabled:
        - Circuit breaker will block requests when open
        - Exponential backoff will retry failed attempts with delays
        - Rate limiter will respect 429 Retry-After headers

        A `CredentialsRejectedError` is never retried and never counted as a
        circuit breaker failure (it counts as a service response). It clears
        the stored authentication state and is raised on the first attempt,
        so a later attempt can't replace it with a transient error.

        Concurrent calls share one login attempt (single flight): the password
        is sent once and every caller receives the same result or exception.
        A call made while an attempt is in flight joins it even with
        `force=True`; it does not start a second login with credentials
        changed in the meantime.

        Args:
            force: If True, always authenticate even if tokens appear valid.
                If False (default), skip authentication if already authenticated
                and tokens haven't expired.

        Returns:
            True if authentication was successful.

        Raises:
            CredentialsRejectedError: If the API explicitly rejected the
                credentials (HTTP 401, or HTTP 400 with error code 101009).
            TransientAuthenticationError: If the login could not complete
                (HTTP 429, HTTP 5xx, a malformed response body, or a redirect,
                which is never followed).
            AuthenticationError: For any other login failure, such as an
                undocumented status or a response without tokens.
            ThermacellTimeoutError: If the request times out.
            ThermacellConnectionError: If a connection error occurs.
            RuntimeError: If circuit breaker is open.
            ThermacellConnectionError: Also raised if the handler is closed
                (``__aexit__``) while this call waits for an in-flight login.
        """
        self._validate_session()

        # Skip authentication if not forced and tokens are still valid.
        # needs_reauthentication() already handles the is_authenticated() check internally.
        if not force and not self.needs_reauthentication():
            _LOGGER.debug("Skipping authentication - valid tokens already exist")
            return True

        # Single flight: concurrent callers share one in-flight login instead
        # of each sending the password. A caller that is cancelled stops
        # waiting, but the shared attempt still completes for the others.
        flight = self._auth_flight
        if flight is None or flight.done():
            # Check circuit breaker before starting a new attempt
            if self._circuit_breaker is not None and not self._circuit_breaker.can_execute():
                msg = "Circuit breaker is open - authentication requests are blocked"
                raise RuntimeError(msg)
            flight = asyncio.get_running_loop().create_task(self._authenticate_with_retries())
            self._auth_flight = flight
            flight.add_done_callback(self._finish_auth_flight)
        # asyncio.wait() leaves the flight running if this caller is cancelled.
        # Unlike asyncio.shield(), it doesn't report the flight's later failure
        # to the event loop's exception handler.
        await asyncio.wait({flight})
        if flight.cancelled():
            # The shared attempt was cancelled by __aexit__, not this caller:
            # report it as a failed login rather than leaking a cancellation
            # into a task that was never cancelled.
            msg = "Login was cancelled because the authentication handler was closed"
            raise ThermacellConnectionError(msg)
        return flight.result()

    def _finish_auth_flight(self, flight: asyncio.Task[bool]) -> None:
        """Forget a finished shared login and mark its outcome as retrieved."""
        if self._auth_flight is flight:
            self._auth_flight = None
        if not flight.cancelled():
            # Every waiter re-raises the exception itself; retrieving it here
            # only avoids "exception was never retrieved" when all waiters
            # were cancelled.
            flight.exception()

    async def _authenticate_with_retries(self) -> bool:
        """Run one login with the configured backoff (the shared single flight).

        Raises:
            CredentialsRejectedError: If the credentials were rejected.
            TransientAuthenticationError: If the login could not complete.
            AuthenticationError: For any other login failure.
            ThermacellTimeoutError: If the request times out.
            ThermacellConnectionError: If a connection error occurs.
        """
        async with self._auth_lock:
            # Determine max retries from backoff config
            max_attempts = 1
            if self._backoff is not None:
                max_attempts = self._backoff.max_retries

            last_exception: Exception | None = None

            for attempt in range(max_attempts):
                try:
                    result = await self._authenticate_attempt()

                    # Record success with circuit breaker
                    if self._circuit_breaker is not None:
                        self._circuit_breaker.record_success()

                    return result

                except CredentialsRejectedError:
                    # A rejection is an answer, not a service failure. Don't
                    # retry it (re-sending a rejected password helps nothing
                    # and can lock the account), never count it as a circuit
                    # breaker failure (an open breaker would hide it behind a
                    # RuntimeError), and drop the session it invalidates. For
                    # the breaker it is evidence the service responds, so it
                    # is recorded as a success (a HALF_OPEN probe can close).
                    self.clear_authentication()
                    if self._circuit_breaker is not None:
                        self._circuit_breaker.record_success()
                    raise

                except (AuthenticationError, ThermacellTimeoutError, ThermacellConnectionError) as exc:
                    last_exception = exc

                    # Record failure with circuit breaker
                    if self._circuit_breaker is not None:
                        self._circuit_breaker.record_failure(exc)

                    # Check if we should retry
                    if attempt < max_attempts - 1:
                        # Calculate delay using backoff
                        if self._backoff is not None:
                            delay = self._backoff.calculate_delay(attempt)
                            _LOGGER.warning(
                                "Authentication attempt %d failed, retrying in %.2fs: %s",
                                attempt + 1,
                                delay,
                                exc,
                            )
                            await asyncio.sleep(delay)
                        else:
                            _LOGGER.warning("Authentication attempt %d failed: %s", attempt + 1, exc)
                    else:
                        _LOGGER.exception("Authentication failed after %d attempts", max_attempts)

            # All retries exhausted
            if last_exception is not None:
                raise last_exception

            # Should never reach here, but satisfy type checker
            msg = "Authentication failed for unknown reason"
            raise AuthenticationError(msg)

    async def _authenticate_attempt(self) -> bool:
        """Perform a single authentication attempt.

        This is a helper method that performs the actual HTTP request and token extraction.
        It's separated from authenticate() to enable retry logic.

        Returns:
            True if authentication was successful.

        Raises:
            CredentialsRejectedError: If the credentials were rejected.
            TransientAuthenticationError: If the login could not complete.
            AuthenticationError: For any other login failure.
            ThermacellTimeoutError: If the request times out.
            ThermacellConnectionError: If a connection error occurs.
        """
        try:
            url = f"{self.base_url}/v1/login2"
            data = {
                "user_name": self.username,
                "password": self.password,
            }

            timeout = ClientTimeout(total=DEFAULT_TIMEOUT)

            _LOGGER.debug("Authenticating with %s", url)

            session = self._validate_session()

            # Never follow a redirect: a 307 or 308 would send the password to
            # whatever address the response names.
            async with session.post(url, json=data, timeout=timeout, allow_redirects=False) as response:
                await self._raise_for_login_status(response)
                status = response.status

                try:
                    auth_data = await response.json()
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    msg = "Invalid JSON in authentication response"
                    raise TransientAuthenticationError(msg, status=status) from exc

                if not isinstance(auth_data, dict):
                    msg = "Unexpected authentication response format"
                    raise TransientAuthenticationError(msg, status=status)

                # Extract both values from this response before storing either,
                # so a failed login never pairs a new token with a previous
                # session's user ID.
                access_token = auth_data.get("accesstoken")
                if not isinstance(access_token, str) or not access_token:
                    self.clear_authentication()
                    msg = "Missing access token in authentication response"
                    raise AuthenticationError(msg)

                user_id: object = None
                id_token = auth_data.get("idtoken")
                if isinstance(id_token, str) and id_token:
                    user_id = self._decode_jwt_payload(id_token).get("custom:user_id")

                if not isinstance(user_id, str) or not user_id:
                    self.clear_authentication()
                    msg = "Failed to extract user ID from token"
                    raise AuthenticationError(msg)

                self.access_token = access_token
                self.user_id = user_id

                # Track when authentication occurred
                self.last_authenticated_at = datetime.now(UTC)

                _LOGGER.info("Authentication successful for user %s", self.user_id)

                # Invoke callback if provided (for session update notification)
                if self._on_session_updated is not None:
                    self._on_session_updated(self)

                return True

        except TimeoutError as exc:
            msg = "Authentication request timed out"
            raise ThermacellTimeoutError(msg) from exc

        except ClientError as exc:
            msg = f"Failed to connect to API: {exc}"
            raise ThermacellConnectionError(msg) from exc

    async def _raise_for_login_status(self, response: ClientResponse) -> None:
        """Raise the classified error for a non-200 login response.

        Raises:
            TransientAuthenticationError: For HTTP 429, HTTP 5xx and HTTP 3xx.
            CredentialsRejectedError: For HTTP 401, and HTTP 400 with the
                documented invalid-credentials error code.
            AuthenticationError: For any other non-200 status.
        """
        status = response.status

        if status == HTTPStatus.TOO_MANY_REQUESTS:
            retry_after_header = response.headers.get("Retry-After")
            # Handle rate limiting
            if self._rate_limiter is not None:
                delay = self._rate_limiter.get_retry_delay(status, retry_after_header)
                _LOGGER.warning("Rate limited, waiting %.2fs before retry", delay)
                await asyncio.sleep(delay)
            msg = f"Rate limited (status {status})"
            raise TransientAuthenticationError(msg, status=status, retry_after=_retry_after_seconds(retry_after_header))

        if HTTPStatus.MULTIPLE_CHOICES <= status < HTTPStatus.BAD_REQUEST:
            # Nothing has accepted or rejected the credentials, so this says
            # nothing about them. The target is untrusted and isn't logged.
            msg = f"Login was redirected (status {status}); redirects are not followed"
            raise TransientAuthenticationError(msg, status=status)

        if status == HTTPStatus.UNAUTHORIZED:
            msg = "Authentication failed: Invalid credentials"
            raise CredentialsRejectedError(msg, status=status)

        if status >= HTTPStatus.INTERNAL_SERVER_ERROR:
            msg = f"Authentication failed with status {status}"
            raise TransientAuthenticationError(msg, status=status)

        if status != HTTPStatus.OK:
            if status == HTTPStatus.BAD_REQUEST and _is_invalid_credentials_body(await self._read_error_body(response)):
                msg = "Authentication failed: Invalid credentials"
                raise CredentialsRejectedError(msg, status=status)
            msg = f"Authentication failed with status {status}"
            raise AuthenticationError(msg)

    @staticmethod
    async def _read_error_body(response: ClientResponse) -> object:
        """Read a login error body as JSON, or None if it isn't JSON.

        The body is only inspected for its documented `error_code`. It is never
        logged or included in an exception message.
        """
        try:
            return await response.json(content_type=None)
        except (ClientError, ValueError, UnicodeDecodeError):
            return None

    async def ensure_authenticated(self) -> None:
        """Ensure valid authentication, only reauthenticating if necessary.

        This is the recommended method to call before making API requests.
        It intelligently determines whether reauthentication is needed based on:
        - Whether tokens exist
        - Whether tokens have expired (based on configured lifetime)

        This method will NOT reauthenticate if valid tokens already exist,
        reducing unnecessary API calls and improving performance.

        Use this instead of calling authenticate() directly in most cases.

        Raises:
            AuthenticationError: If authentication fails.
            TimeoutError: If the request times out.
            ConnectionError: If a connection error occurs.
        """
        await self.authenticate(force=False)

    async def force_reauthenticate(self) -> bool:
        """Force reauthentication even if tokens appear valid.

        Useful when you know the tokens have been invalidated (e.g., after
        receiving a 401 Unauthorized response from an API call).

        Returns:
            True if authentication was successful.

        Raises:
            AuthenticationError: If authentication fails.
            TimeoutError: If the request times out.
            ConnectionError: If a connection error occurs.
        """
        _LOGGER.info("Forcing reauthentication")
        return await self.authenticate(force=True)

    def needs_reauthentication(self) -> bool:
        """Check if reauthentication may be needed.

        This method checks if the handler has never been authenticated or if the
        authentication timestamp suggests the tokens may have expired.

        Returns:
            True if reauthentication may be needed, False otherwise.
        """
        if not self.is_authenticated():
            return True

        if self.last_authenticated_at is None:
            return True

        # Check if auth is older than the configured lifetime
        time_since_auth = (datetime.now(UTC) - self.last_authenticated_at).total_seconds()
        return time_since_auth >= self._auth_lifetime_seconds

    def clear_authentication(self) -> None:
        """Clear all authentication state.

        This removes stored tokens and resets authentication tracking.
        Useful when explicitly logging out or when you want to force
        reauthentication on the next API call.
        """
        self.access_token = None
        self.user_id = None
        self.last_authenticated_at = None
        _LOGGER.debug("Authentication state cleared")

    def should_retry_on_status(self, status_code: int) -> bool:
        """Check if a status code should trigger authentication retry.

        Args:
            status_code: HTTP status code from API response.

        Returns:
            True if the status code indicates authentication should be retried
            (401 Unauthorized or 403 Forbidden), False otherwise.
        """
        return status_code in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN)

    async def handle_auth_retry(self, status_code: int) -> None:
        """Handle authentication retry for 401/403 errors.

        This method should be called when an API request returns 401 or 403.
        It will force reauthentication if the status code indicates auth failure.
        If reauthentication fails, it raises AuthenticationError.

        Args:
            status_code: HTTP status code that triggered the retry.

        Raises:
            CredentialsRejectedError: If reauthentication was explicitly rejected.
            TransientAuthenticationError: If reauthentication could not complete
                (HTTP 429, HTTP 5xx, a malformed response, or a redirect).
            AuthenticationError: If reauthentication failed for another reason.
            ThermacellTimeoutError: If the reauthentication request timed out.
            ThermacellConnectionError: If the reauthentication request could not connect.

        Example:
            response = await session.get(url, headers={"Authorization": auth.access_token})
            if auth.should_retry_on_status(response.status):
                await auth.handle_auth_retry(response.status)
                # Retry the request with new token
                response = await session.get(url, headers={"Authorization": auth.access_token})
        """
        if not self.should_retry_on_status(status_code):
            # No retry needed for this status code
            return

        _LOGGER.warning(
            "Received status %d, attempting reauthentication",
            status_code,
        )

        # Force reauthentication. Keep the failure's classification: a
        # transient login failure must not look like rejected credentials.
        try:
            await self.force_reauthenticate()
        except CredentialsRejectedError as exc:
            msg = f"Reauthentication failed after receiving status {status_code}. Credentials may be invalid."
            raise CredentialsRejectedError(msg, status=exc.status) from None
        except TransientAuthenticationError as exc:
            msg = f"Reauthentication after receiving status {status_code} could not complete. Retry later."
            raise TransientAuthenticationError(msg, status=exc.status, retry_after=exc.retry_after) from None
        except AuthenticationError:
            msg = f"Reauthentication failed after receiving status {status_code}. Cause unclassified."
            raise AuthenticationError(msg) from None
