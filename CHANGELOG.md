# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.4.1] - 2026-12-24

Bug fixes for login, shutdown and the circuit breaker. No API changes; declared
requirements are unchanged from 0.4.0.

### Security
- The login request no longer follows redirects, which could have sent the
  password to another address. A redirected login raises
  `TransientAuthenticationError`.

### Fixed (#100)
- A queued power or LED command that is being sent when its device or the client
  shuts down ends at once with `ThermacellConnectionError`, because the device
  may have received it. Before, its caller waited for the 10-second command
  timeout and got a `TimeoutError`. A command that arrives while the device's
  command queue is stopping returns `False` and isn't sent.
- Cancelling `flush_commands()` no longer leaves callers waiting: the command
  being sent raises `ThermacellConnectionError`, and the ones not sent yet return
  `False`.
- A command issued after shutdown no longer leaves a queue processor running.
- Restarting auto-refresh while the client exits no longer leaves a poller
  running.
- `CircuitBreaker`: a success while OPEN, such as a login that succeeds on a
  later retry, moves the breaker to HALF_OPEN and counts towards closing it.
  Before, forced logins raised `RuntimeError` until the recovery timeout.
- A request whose 401 or 403 arrives after another request has already logged in
  again retries with the new token instead of sending the password again.

### Validation
- Nothing in 0.4.1 was tested against a real hub or the live Thermacell service.
  The fixes were tested with simulated servers.
- Unchanged: LAN control is experimental and tested only against simulators, and
  offline startup is unsupported (#76).

### Known Limitations
- After a login that failed there is no new token, so each 401 that arrives later
  can send the password once more.
- `start_auto_refresh()` called while `ThermacellDevice.shutdown()` is still
  running can start a poller that survives that shutdown. Exiting the client
  stops it.

## [0.4.0] - 2026-12-23

First stable release of the 0.4 line. It tells rejected credentials apart from a
login that could not complete, and fixes several shutdown and cancellation bugs.
It consolidates 0.4.0b1-0.4.0b4, whose entries below have the details.

### Upgrading from 0.3.1
- `except AuthenticationError` still catches every classified login failure.
  Catch `CredentialsRejectedError` to ask for new credentials and
  `TransientAuthenticationError` to retry later. A plain `AuthenticationError`
  is unclassified, not proof that the credentials are wrong.
- `ThermacellDevice.refresh()`, `ThermacellClient.refresh_all()` and
  `ThermacellClient.get_device()` (when it refreshes a cached device) now raise
  `CredentialsRejectedError` when the credentials are rejected. In 0.3.1,
  `refresh()` returned `False` and the other two hid the failure. Other failures
  behave as before.
- Auto-refresh stops on a credential rejection. Check
  `ThermacellDevice.auto_refresh_error`, then call `start_auto_refresh()` once
  the credentials are fixed.
- A caller waiting on a login when the handler is closed gets
  `ThermacellConnectionError`.

### Fixed since 0.4.0b4
- Cancelling a caller that waits on a login which then fails no longer reports
  "exception in shielded future" to the event loop's exception handler.
- A login 429 with a `Retry-After` too long for Python to convert raised a bare
  `ValueError`; it now raises `TransientAuthenticationError` with no
  `retry_after`.

### Dependencies
- Lock refresh only (including cryptography 51.0.1). Declared requirements are
  unchanged from 0.3.1.

### Validation
- Nothing in 0.4.0 was tested against a real hub or the live Thermacell cloud.
  Login classification, polling and shutdown were tested with simulated servers.
  Error code 101009 comes from the API documentation. HTTP 401 is treated as a
  rejection as in earlier releases; the API documentation doesn't list it for
  login.
- Unchanged from 0.3.1: LAN control is experimental and tested only against
  simulators, and offline startup is unsupported (#76).

### Known Limitations
- A command in flight when the client exits is not resolved: its caller waits
  for the 10-second command timeout. 0.3.1 did the same.
- Restarting auto-refresh while the client exits can leave a poller running if
  you injected your own session. 0.3.1 did the same.
- Login attempts are shared only while they overlap, so requests that get a 401
  at different times can cause more than one login.

## [0.4.0b4] - 2026-12-21

Pre-release. Client exit follow-ups to 0.4.0b3 (#92, #94). No local-control or
offline-startup behavior changes.

### Fixed
- `ThermacellClient.__aexit__` shuts down every device and always exits the
  API client even if one device's shutdown raises an error or is cancelled; it then raises the first
  error and logs any others. Before, a failing device skipped the command-queue
  shutdown of every later device.
- A cancellation caught during `ThermacellClient.__aexit__` is no longer
  replaced by an error from exiting the API client; the cancellation is
  re-raised and the error is logged.
- An exception raised inside `async with ThermacellClient(...)` is no longer
  replaced by a shutdown error on exit; it propagates unchanged and the
  shutdown errors are logged. Shutdown errors are also logged when a
  non-`Exception` `BaseException` escapes the exit, including one raised
  while exiting the API client.

### Dependencies
- Development tool lock refresh (#93: mypy, Ruff, types-protobuf and their
  transitive dependencies). No change to declared requirements.

## [0.4.0b3] - 2026-12-18

Pre-release. Lifecycle and logging follow-ups to 0.4.0b2. No local-control or
offline-startup behavior changes.

### Changed
- When `AuthenticationHandler` exits while a login is in flight, callers still
  waiting on it get `ThermacellConnectionError` instead of a bare
  `CancelledError` in a task nobody cancelled. A caller that was itself
  cancelled still gets `CancelledError`.
- Auto-refresh logs an unexpected error with its traceback once per run of
  consecutive errors (and again whenever the exception type changes), then at
  DEBUG, and logs at INFO when a refresh next succeeds.
- Auto-refresh notifies listeners when it stops on a credential rejection
  (`auto_refresh_error` is set before the call).

### Fixed
- `stop_auto_refresh()` and `CommandQueue.shutdown()` (and so
  `ThermacellDevice.shutdown()` and `ThermacellClient.__aexit__`) no longer
  swallow a cancellation of their caller.
- `ThermacellDevice.shutdown()` shuts down the command queue, and
  `ThermacellClient.__aexit__` exits the API (closing owned sessions), even if
  stopping auto-refresh is cancelled. `ThermacellClient.__aexit__` cancels
  every device's poller up front and finishes shutting down every device
  before re-raising a cancellation, so no poller outlives the closed session.
- Concurrent `start_auto_refresh()` calls no longer orphan a poller.

## [0.4.0b2] - 2026-12-18

Pre-release. Follow-ups to 0.4.0b1's login classification. No local-control or
offline-startup behavior changes (#76 Phase 2 stays gated on hardware
evidence).

### Changed
- `ThermacellDevice.refresh()` raises `CredentialsRejectedError` instead of
  returning `False` when the credentials are rejected. Transient and other
  failures still return `False`.
- `ThermacellClient.refresh_all()` raises `CredentialsRejectedError` if any
  device refresh hit a rejection (after refreshing every device). Other
  failures are still swallowed.
- Auto-refresh stops on a credential rejection instead of polling with
  rejected credentials, and records it in the new
  `ThermacellDevice.auto_refresh_error` property (reset by
  `start_auto_refresh()`).
- A credential rejection counts as a success for the `CircuitBreaker` (the
  service answered): a HALF_OPEN probe that is rejected can close the breaker
  instead of leaving it HALF_OPEN. It is still never counted as a failure. In
  the CLOSED state it resets the consecutive-failure count.

### Fixed
- Concurrent `authenticate()` / `force_reauthenticate()` /
  `handle_auth_retry()` callers now share one login attempt (single flight).
  Before, each caller sent its own login, so N concurrent callers re-sent a
  rejected password N times (and also logged in N times on success). Leaving
  the handler's context cancels an attempt still in flight.
- Auto-refresh no longer ends silently on an unexpected `refresh()` error, and
  that error no longer resurfaces from `stop_auto_refresh()`/`shutdown()` (and
  so from `ThermacellClient.__aexit__`); it is logged and polling continues.

### Added
- `CircuitBreaker(..., clock=...)`: optional injected time source (defaults to
  `datetime.now(UTC)`), used to make the half-open recovery test
  deterministic.

## [0.4.0b1] - 2026-12-18

Pre-release. Additive: existing `except AuthenticationError` handling is
unchanged. No local-control or offline-startup behavior changes (#76 Phase 2
stays gated on hardware evidence).

### Added
- `CredentialsRejectedError(AuthenticationError)`, raised when login is
  explicitly rejected: HTTP 401, or HTTP 400 with the documented
  "Incorrect user name or password" code 101009. Carries `status`.
- `TransientAuthenticationError(AuthenticationError)`, raised when login can't
  complete: HTTP 429, HTTP 5xx, or a 200 JSON response whose body is invalid
  JSON or not a JSON object. Carries `status` and `retry_after` (numeric `Retry-After`
  only). Prerequisite for offline bootstrap (#76): a cloud outage must not look
  like rejected credentials.

### Changed
- A `CredentialsRejectedError` is no longer retried by `ExponentialBackoff` and
  no longer counts toward the `CircuitBreaker`. Before, a rejected password was
  re-sent `max_retries` times, a later 503 or timeout could replace the
  rejection, and enough rejections opened the breaker, so callers got a bare
  `RuntimeError` that cached membership could mask. A rejection now also clears
  the stored tokens. Transient and unclassified failures are retried and
  counted as before.
- `handle_auth_retry()` for an unclassified failure now says "Cause
  unclassified" instead of "Credentials may be invalid".

### Fixed
- An ID token whose JWT payload is valid JSON but not an object raised
  `AttributeError`; it now raises `AuthenticationError`.
- `handle_auth_retry()` no longer re-wraps every reauthentication failure as a
  plain `AuthenticationError`; it keeps the rejected/transient class.
- A 429 login response raises the transient class whether or not a
  `RateLimiter` is configured.
- A 200 login response with a non-object JSON body raised `AttributeError`; it
  now raises `TransientAuthenticationError`.
- A relogin whose response lacks a valid access token or `custom:user_id` now
  clears the stored authentication state. Before, the previous session's user ID
  could be kept next to a new access token.

## [0.3.1] - 2026-10-23

First stable release of the 0.3 line. (Version 0.3.0 was never published:
PyPI permanently reserves that previously deleted filename.) This
release covers native services, verified power control, and experimental RainMaker LAN transport, consolidating 0.3.0b1-0.3.0b5.

### Fixed
- A rejected cloud reauthentication (`AuthenticationError`) during device
  discovery is no longer masked by cached membership when local transports are
  registered; it always propagates so callers can prompt for new credentials.

### Changed
- Bump cryptography to 50.0.2 (#74).
- LAN control is documented as **experimental**: it is validated only against
  HTTP/protocol simulators because no tested firmware (5.4.7) advertises local
  control. Offline startup remains unsupported (#76).

### Validated
- Native shutdown timers, verified power control, and bulk results on two live
  hubs (firmware 5.4.7): the opt-in native 20-second timer regression passed
  3/3 repetitions on each hub (2026-10-23), each confirming operational Off at
  expiry with no settling polls, followed by a verified timed run and verified
  off. No writable settings changed; no reboot was needed.

### Known Limitation
- Firmware 5.4.7 has intermittently reported Warming after native timer expiry
  while the enable flag is false (joyfulhouse/thermacell_liv#30). Verified off
  requires explicit integer operational Off evidence, so such reports fail
  confirmation instead of passing silently. Cloud reports cannot prove physical
  heater state, and the library never reboots a hub automatically.

## [0.3.0b5] - 2026-10-20

### Added
- Opt-in LAN diagnostic with independent discovery/authentication/identity/read
  reporting, redacted artifacts, process-scoped cloud denial, and an explicit
  LED brightness write mode with verified finally restoration (Refs #72).
- Document live firmware 5.4.7 results for ADU/Pool: no advertised local-control
  metadata or matching mDNS endpoint; no live local reads or writes claimed.

### Fixed
- Keep LED restoration shielded through repeated cancellation; always write the
  original brightness and verify it, including after HTTP/protocol errors that
  may follow a dispatched change. Verify even after a refused/failed restore
  write; failed restoration remains unconfirmed even with matching stale reads.
  Only a typed pre-dispatch read-only refusal permits unchanged-state confirmation.
- Refuse LED mutations when the snapshot contains a known credential and redact
  restoration failure alerts, including numeric proof-of-possession values.
- Fail closed on diagnostic output errors and known credential leaks; validate
  metadata, explain missing prerequisites safely, and summarize text artifacts.
- Preserve IPv6 interface scopes under process cloud denial and try alternative
  discovered addresses for reads without retrying writes on another endpoint.
- Preserve restoration-failure exit status across interrupts and report refusals;
  retain safe stage-status stubs. Remove private ID-token capture from the diagnostic.

## [0.3.0b4] - 2026-10-19

### Fixed
- Verified off requires an explicit integer operational Off report; missing or
  malformed status can no longer pass on a false enable flag alone.
- Native shutdown hardware regression collects bounded settling evidence after
  expiry failure and logs only allowlisted shutdown fields, preserving strict
  assertions and the native safeguard when cleanup cannot confirm shutdown.

### Known Limitation
- Firmware 5.4.7 can still report Warming after native timer expiry despite the
  enable flag being false. This beta strengthens confirmation and diagnostics;
  it does not establish physical shutdown or automatically reboot the hub (#30
  in joyfulhouse/thermacell_liv).

## [0.3.0b3] - 2026-10-18

### Fixed
- Preserve HTTP 207 bulk response arrays, including per-node success/failure
  descriptions, with HTTP contract coverage for successful and mixed batches (#69).
- Include reported power, operational state/status, and error codes in failed
  power-confirmation logs. Preserve strict failure for contradictory off reports.

### Tests
- Add an opt-in firmware 5.4.7 timed shutdown reproduction with raw recovery
  polling and verified cleanup. Hardware root cause remains under investigation
  (joyfulhouse/thermacell_liv#30).

## [0.3.0b2] - 2026-10-18

### Fixed
- Allow protobuf 7 so Home Assistant installations pinned to protobuf 7.36.0
  can install the native-control beta. Test the supported protobuf 5, 6, and 7
  runtime families in CI.

## [0.2.7] - 2026-10-18

### Fixed
- Match Android 4.0.5 device queries using `node_id` and discover the writable
  power parameter from config metadata.
- Add optional `set_power(..., verify=True)` confirmation against reported power
  and system status; restore optimistic state on errors and cancellation.
- Skip cancelled queued commands and propagate coalesced cancellation correctly.
- Handle JSON-typed bodyless 204 responses and reject non-integer refill codes.
- Run hardware integration tests only through explicit workflow dispatch; ordinary
  release and pull-request checks no longer toggle hubs or reset cartridge usage.

### Documentation
- Add the Android/refill audit and correct refill, LED-write, and runtime schemas.

## [0.2.6] - 2026-09-13

### Fixed
- `has_error` no longer reports the latching firmware 5.4.1 bit `0x00000040`
  as a fault on healthy hubs; the raw bitfield remains available via `.error`.
  (joyfulhouse/thermacell_liv#22)

## [0.2.5] - 2026-08-10

### Fixed
- `has_error` no longer reports benign bits of the `Error` bitfield as faults.
  Bits `0x01000000` (constantly set on some healthy hubs) and `0x00000008`
  (firmware 5.4.1 warm-up) are masked via `pythermacell.const.BENIGN_ERROR_BITS`;
  the raw bitfield remains available via `.error`. (#54)

## [0.2.4] - 2026-03-05

### Fixed
- **System Runtime conversion**: API returns values in tenths of hours (6-minute intervals), not minutes. Values are now correctly multiplied by 6 to produce accurate minute values (#24, contributed by @sjafferali)
- **Missing System Runtime preserves None**: When the API doesn't report System Runtime, the value is now correctly `None` instead of silently defaulting to `0`
- **CI integration tests for fork PRs**: Fork PRs now gracefully skip integration tests instead of failing (GitHub Actions doesn't pass secrets to forks)

### Changed
- Integration test conftest uses `pytest.skip()` instead of raising `ValueError` when credentials are missing
- CI workflow detects fork PRs and skips integration tests automatically

### Added
- GitHub Secrets configured on `integration-tests` environment for CI
- `SYSTEM_RUNTIME_MULTIPLIER` constant (value: 6) for runtime unit conversion
- 3 new test cases for System Runtime conversion (normal, zero, missing)

## [0.2.3] - 2025-11-25

### Fixed
- **Device name parsing**: User-friendly device names (e.g., "Pool", "ADU") are now correctly parsed from `params["LIV Hub"]["Name"]` instead of the generic device type from `config["info"]["name"]`
- Falls back to config name, then node_id if params name is not available

### Changed
- Integration tests are now less aggressive to avoid knocking devices offline:
  - Increased rate limit delay between tests (10s for control tests, 5s for regular)
  - `verify_state()` delay increased from 5s to 8s with 5s retry delay
  - Reduced `test_led_color_range` from 11 to 5 test iterations
  - All short delays (1-2s) increased to 5s minimum

### Added
- 3 new test cases for device name parsing fallback logic

## [0.2.2] - 2025-11-25

### Fixed
- Queue now handles event loop changes for reusable clients
- Sequential operations test properly verifies power state

### Added
- Coalescing command queue for intelligent request handling
- Retry logic to integration tests for CI reliability

## [0.1.0] - 2025-11-22

### Added
- Initial release of pythermacell library
- Core functionality:
  - Authentication with ESP RainMaker API
  - Device discovery and management
  - Device control (power, LED, parameters)
  - Three-layer architecture (API, Client, Device)
  - Optimistic updates for responsive UX
  - Auto-refresh and state change listeners
  - Resilience patterns (circuit breaker, exponential backoff, rate limiting)
- ThermacellClient class for high-level device management
- ThermacellAPI class for low-level HTTP operations
- ThermacellDevice class for stateful device representation
- AuthenticationHandler for JWT token management
- Session injection support for Home Assistant integration
- Comprehensive error handling with custom exceptions
- Type-safe implementation (100% mypy strict mode)
- Test coverage: 90.13%
- 212 comprehensive tests (161 unit, 51 integration)
- Documentation: README.md, CLAUDE.md, inline code comments, Google-style docstrings

### Technical Details
- Python 3.13+ support
- aiohttp for async HTTP operations
- ESP RainMaker API integration
- JWT token authentication with 4-hour lifetime
- Automatic token refresh on 401/403
- Rate limiting support (Retry-After header)
- Circuit breaker pattern for fault tolerance
- Exponential backoff with jitter for retries
- Optimistic updates with automatic rollback on failure
- Background auto-refresh with configurable intervals
- State change listener support for reactive programming

---

[Unreleased]: https://github.com/joyfulhouse/pythermacell/compare/v0.2.4...HEAD
[0.2.4]: https://github.com/joyfulhouse/pythermacell/compare/v0.2.3...v0.2.4
[0.2.3]: https://github.com/joyfulhouse/pythermacell/compare/v0.2.2...v0.2.3
[0.2.2]: https://github.com/joyfulhouse/pythermacell/compare/v0.1.0...v0.2.2
[0.1.0]: https://github.com/joyfulhouse/pythermacell/releases/tag/v0.1.0
