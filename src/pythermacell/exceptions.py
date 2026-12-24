"""Custom exceptions for pythermacell library."""

from __future__ import annotations

from typing import Any


__all__ = [
    "AuthenticationError",
    "CredentialsRejectedError",
    "DeviceError",
    "InvalidParameterError",
    "RateLimitError",
    "ThermacellConnectionError",
    "ThermacellError",
    "ThermacellTimeoutError",
    "TransientAuthenticationError",
]


class ThermacellError(Exception):
    """Base exception for all Thermacell errors."""


class AuthenticationError(ThermacellError):
    """Exception raised for authentication failures.

    The base class covers every failed login, including ones that say nothing
    about the credentials. Catch the subclasses to tell them apart:

    - `CredentialsRejectedError`: the API explicitly rejected the credentials.
    - `TransientAuthenticationError`: the login could not complete (rate
      limiting, a server error, a redirect, or a malformed response). The
      credentials may still be valid.

    A plain `AuthenticationError` is a failure that is neither documented as a
    rejection nor known to be transient (for example an undocumented 4xx).
    Treat it as unknown: not as success, and not as proof that the credentials
    are wrong.
    """


class CredentialsRejectedError(AuthenticationError):
    """The API explicitly rejected the username or password.

    Raised for a login HTTP 401, and for an HTTP 400 whose `error_code` the
    API documents as "Incorrect user name or password" (101009). Callers
    should ask the user for new credentials rather than retry.

    Attributes:
        status: HTTP status of the login response.
    """

    def __init__(self, message: str = "", *, status: int | None = None) -> None:
        """Initialize CredentialsRejectedError.

        Args:
            message: Error message.
            status: HTTP status of the login response.
        """
        super().__init__(message)
        self.status = status


class TransientAuthenticationError(AuthenticationError):
    """The login could not complete, but the credentials were not rejected.

    Raised for a login HTTP 429, any HTTP 5xx, a redirect (never followed), and
    a success response whose body is not a JSON object. Retry later; don't start a reauthentication
    flow because of it. Timeouts and connection failures
    keep raising `ThermacellTimeoutError` and `ThermacellConnectionError`.

    Attributes:
        status: HTTP status of the login response, or None if there was no
            usable response status.
        retry_after: Seconds from a numeric `Retry-After` header, if present.
    """

    def __init__(self, message: str = "", *, status: int | None = None, retry_after: int | None = None) -> None:
        """Initialize TransientAuthenticationError.

        Args:
            message: Error message.
            status: HTTP status of the login response.
            retry_after: Seconds from a numeric `Retry-After` header.
        """
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class ThermacellConnectionError(ThermacellError):
    """Exception raised for connection failures."""


class ThermacellTimeoutError(ThermacellError):
    """Exception raised when API requests timeout."""


class RateLimitError(ThermacellError):
    """Exception raised when API rate limit is exceeded.

    Attributes:
        retry_after: Optional number of seconds to wait before retrying.
    """

    def __init__(self, message: str = "", retry_after: int | None = None) -> None:
        """Initialize RateLimitError.

        Args:
            message: Error message.
            retry_after: Optional number of seconds to wait before retrying.
        """
        super().__init__(message)
        self.retry_after = retry_after


class DeviceError(ThermacellError):
    """Exception raised for device-related errors.

    Attributes:
        device_id: Optional device ID associated with the error.
    """

    def __init__(self, message: str = "", device_id: str | None = None) -> None:
        """Initialize DeviceError.

        Args:
            message: Error message.
            device_id: Optional device ID associated with the error.
        """
        super().__init__(message)
        self.device_id = device_id


class InvalidParameterError(ThermacellError):
    """Exception raised for invalid parameter values.

    Attributes:
        parameter_name: Optional name of the invalid parameter.
        value: Optional value that was invalid.
    """

    def __init__(
        self,
        message: str = "",
        parameter_name: str | None = None,
        value: Any = None,
    ) -> None:
        """Initialize InvalidParameterError.

        Args:
            message: Error message.
            parameter_name: Optional name of the invalid parameter.
            value: Optional value that was invalid.
        """
        super().__init__(message)
        self.parameter_name = parameter_name
        self.value = value
