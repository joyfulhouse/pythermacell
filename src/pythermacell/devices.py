"""Stateful device objects for Thermacell hubs.

This module provides rich device objects that maintain local state, support
optimistic updates for responsive control, and provide change notifications.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, cast

from pythermacell.const import (
    DEFAULT_MIN_REQUEST_INTERVAL,
    DEVICE_TYPE_LIV_HUB,
    LED_BRIGHTNESS_MAX,
    LED_BRIGHTNESS_MIN,
    LED_HUE_MAX,
    LED_HUE_MIN,
)
from pythermacell.exceptions import CredentialsRejectedError, InvalidParameterError
from pythermacell.parsers import get_power_parameter_name, parse_device_state
from pythermacell.queue import CommandQueue
from pythermacell.services import HubServices


if TYPE_CHECKING:
    from collections.abc import Callable

    from pythermacell.api import ThermacellAPI
    from pythermacell.models import DeviceState

_LOGGER = logging.getLogger(__name__)


def _first_failure(results: list[Any]) -> BaseException | None:
    """Return the first exception among gathered results, if any.

    Raises:
        CredentialsRejectedError: If any result is a credential rejection.
            Rejected credentials must surface, never collapse into False.
    """
    for result in results:
        if isinstance(result, CredentialsRejectedError):
            raise result
    return next((result for result in results if isinstance(result, BaseException)), None)


class ThermacellDevice:
    """Stateful representation of a Thermacell device with optimistic updates.

    This class represents a real-world Thermacell hub, maintaining local state cache,
    providing responsive control via optimistic updates, and supporting change notifications.

    **Key Features:**
    - **State Caching**: Properties return cached values for instant access
    - **Optimistic Updates**: Control methods update UI immediately, then call API
    - **Auto-refresh**: Optional background polling to keep state current
    - **Change Listeners**: Callbacks for reactive UI updates
    - **Smart Reversion**: Automatic rollback on API failures

    Example:
        Basic usage with manual refresh:

        ```python
        from pythermacell import ThermacellClient

        async with ThermacellClient(username="user@example.com", password="password") as client:
            devices = await client.get_devices()
            device = devices[0]

            # Turn on (optimistic update - instant UI feedback)
            await device.turn_on()

            # Access cached state (no API call)
            print(f"Refill life: {device.refill_life}%")
            print(f"Runtime: {device.system_runtime} minutes")

            # Refresh to get latest state from API
            await device.refresh()
        ```

        Advanced usage with auto-refresh and change listeners:

        ```python
        def on_state_change(device: ThermacellDevice):
            print(f"{device.name} state changed!")
            print(f"  Power: {device.is_powered_on}")
            print(f"  Refill: {device.refill_life}%")


        async with ThermacellClient(username="user@example.com", password="password") as client:
            devices = await client.get_devices()
            device = devices[0]

            # Register change listener
            device.add_listener(on_state_change)

            # Start auto-refresh (polls every 60 seconds)
            await device.start_auto_refresh(interval=60)

            # Control device (optimistic update + listener notification)
            await device.set_led_color(hue=240, brightness=100)

            # Listener will be called on refresh and control operations
            await asyncio.sleep(120)  # Auto-refresh happens in background

            # Cleanup happens automatically on context exit
        ```

    Attributes:
        node_id: Unique device identifier.
        name: Human-readable device name.
        model: Device model (e.g., "Thermacell LIV Hub").
        firmware_version: Current firmware version.
        serial_number: Device serial number.
        is_online: Whether device is currently connected.
        is_powered_on: Whether device is powered on.
        has_error: Whether the device reports a fault (benign Error bits masked).
    """

    def __init__(
        self,
        api: ThermacellAPI,
        state: DeviceState,
        *,
        enable_queue: bool = True,
        min_request_interval: float = DEFAULT_MIN_REQUEST_INTERVAL,
    ) -> None:
        """Initialize the device.

        Args:
            api: ThermacellAPI instance for HTTP communication.
            state: Initial device state containing info, status, and parameters.
            enable_queue: If True (default), use command queue with coalescing and rate limiting.
                Set to False for direct API calls without queuing.
            min_request_interval: Minimum seconds between API calls when queue is enabled.
        """
        self._api = api
        self._state = state
        self.services = HubServices(api, lambda: self._state)
        self._last_refresh: datetime = datetime.now(UTC)

        # Change listeners (callbacks that fire on state updates)
        self._listeners: list[Callable[[ThermacellDevice], None]] = []

        # Auto-refresh task
        self._auto_refresh_task: asyncio.Task[None] | None = None
        self._auto_refresh_error: CredentialsRejectedError | None = None
        self._auto_refresh_interval: int = 60  # Default 60 seconds
        self._shutdown_requests = 0  # lets start_auto_refresh() notice a shutdown while it waits

        # Command queue for rate limiting and coalescing
        self._enable_queue = enable_queue
        self._command_queue: CommandQueue | None = None
        if enable_queue:
            self._command_queue = CommandQueue(min_interval=min_request_interval)

    # -------------------------------------------------------------------------
    # Device Info Properties (from DeviceInfo)
    # -------------------------------------------------------------------------

    @property
    def node_id(self) -> str:
        """Get device node ID."""
        return self._state.info.node_id

    @property
    def name(self) -> str:
        """Get device name."""
        return self._state.info.name

    @property
    def model(self) -> str:
        """Get device model."""
        return self._state.info.model

    @property
    def firmware_version(self) -> str:
        """Get firmware version."""
        return self._state.info.firmware_version

    @property
    def serial_number(self) -> str:
        """Get device serial number."""
        return self._state.info.serial_number

    # -------------------------------------------------------------------------
    # Device Status Properties (computed from DeviceState)
    # -------------------------------------------------------------------------

    @property
    def is_online(self) -> bool:
        """Check if device is online."""
        return self._state.is_online

    @property
    def is_powered_on(self) -> bool:
        """Check if device is powered on."""
        return self._state.is_powered_on

    @property
    def has_error(self) -> bool:
        """Heuristic masking benign undocumented Error bits; raw ``.error`` remains, not operational status."""
        return self._state.has_error

    @property
    def last_refresh(self) -> datetime:
        """Get timestamp of last state refresh."""
        return self._last_refresh

    @property
    def state_age_seconds(self) -> float:
        """Get the age of the cached state in seconds.

        Returns:
            Number of seconds since the last state refresh.

        Example:
            >>> if device.state_age_seconds > 60:
            ...     await device.refresh()
        """
        return (datetime.now(UTC) - self._last_refresh).total_seconds()

    # -------------------------------------------------------------------------
    # Device Parameter Properties (from DeviceParams)
    # -------------------------------------------------------------------------

    @property
    def power(self) -> bool | None:
        """Get device power state."""
        return self._state.params.power

    @property
    def led_power(self) -> bool | None:
        """Get LED power state.

        Note: LED is only "on" when device is powered AND brightness > 0.
        """
        return self._state.params.led_power

    @property
    def led_brightness(self) -> int | None:
        """Get LED brightness (0-100)."""
        return self._state.params.led_brightness

    @property
    def led_hue(self) -> int | None:
        """Get LED hue (0-360)."""
        return self._state.params.led_hue

    @property
    def led_saturation(self) -> int | None:
        """Get LED saturation (0-100)."""
        return self._state.params.led_saturation

    @property
    def refill_life(self) -> float | None:
        """Get refill cartridge life percentage (0-100)."""
        return self._state.params.refill_life

    @property
    def cartridge_present(self) -> bool | None:
        """Return cartridge presence separately from percent remaining."""
        return self._state.params.cartridge_present

    @property
    def system_runtime(self) -> int | None:
        """Get current session runtime in minutes."""
        return self._state.params.system_runtime

    @property
    def system_status(self) -> int | None:
        """Get system operational status (1=Off, 2=Warming, 3=Protected)."""
        return self._state.params.system_status

    @property
    def error(self) -> int | None:
        """Get the raw error bitfield (0 = no error; may include benign bits)."""
        return self._state.params.error

    @property
    def enable_repellers(self) -> bool | None:
        """Get whether repellers are enabled."""
        return self._state.params.enable_repellers

    # -------------------------------------------------------------------------
    # Control Methods (with Optimistic Updates)
    # -------------------------------------------------------------------------

    async def turn_on(self) -> bool:
        """Turn the device on.

        Uses optimistic update: UI updates immediately, then API is called.
        If API call fails, state is reverted automatically.

        Returns:
            True if successful, False otherwise.
        """
        return await self.set_power(True)

    async def turn_off(self) -> bool:
        """Turn the device off.

        Uses optimistic update: UI updates immediately, then API is called.
        If API call fails, state is reverted automatically.

        Returns:
            True if successful, False otherwise.
        """
        return await self.set_power(False)

    async def set_power(self, power_on: bool, *, verify: bool = False) -> bool:
        """Set device power state with optimistic update.

        Args:
            power_on: True to turn on, False to turn off.
            verify: Poll reported parameters to confirm the command took effect.

        Returns:
            True if successful, False otherwise.
        """
        # Save old state for reversion
        old_power = self._state.params.power
        old_enable_repellers = self._state.params.enable_repellers
        old_led_power = self._state.params.led_power

        # Optimistic update: Update local state immediately
        self._state.params.enable_repellers = power_on
        self._state.params.power = power_on  # Update read-only status too

        # Recalculate LED power based on new device power
        brightness = self._state.params.led_brightness or 0
        self._state.params.led_power = power_on and brightness > 0

        # Notify listeners immediately (instant UI update)
        self._notify_listeners()

        # Define the API call
        async def execute() -> bool:
            params: dict[str, dict[str, int | float | bool]] = {
                DEVICE_TYPE_LIV_HUB: {self._power_parameter_name(): power_on}
            }
            return await self._update_params(params)

        success = False
        try:
            # Execute via queue (with coalescing) or directly
            if self._command_queue is not None:
                success = await self._command_queue.enqueue(
                    command_type="power",
                    params={"power_on": power_on},
                    execute_fn=execute,
                )
            else:
                success = await execute()
            if success and verify:
                success = False
                success = await self._confirm_power(power_on)
        finally:
            if not success:
                self._state.params.enable_repellers = old_enable_repellers
                self._state.params.power = old_power
                self._state.params.led_power = old_led_power
                self._notify_listeners()  # Notify of reversion

        return success

    def _power_parameter_name(self) -> str:
        """Use the advertised writable power parameter, as the Android app does."""
        return get_power_parameter_name(self._state.raw_data.get("config", {}))

    async def _confirm_power(self, power_on: bool) -> bool:
        """Confirm reported power and operational status with bounded polling.

        A cloud acknowledgement alone does not confirm that the hub stopped.
        Delays match the Android PowerStateCoordinator reconciliation schedule.
        """
        power_param = self._power_parameter_name()
        last_report: dict[str, Any] = {}
        last_status: int | None = None
        try:
            async with asyncio.timeout(20):
                for delay in (0, 0.5, 1, 2, 4, 5):
                    if delay:
                        await asyncio.sleep(delay)
                    status, data = await self._api.get_node_params(self.node_id)
                    last_status = status
                    if status != HTTPStatus.OK or data is None:
                        continue
                    hub = data.get(DEVICE_TYPE_LIV_HUB, {})
                    last_report = {
                        key: hub[key] for key in (power_param, "System State", "System Status", "Error") if key in hub
                    }
                    _LOGGER.debug("Device %s confirming power=%s: %s", self.node_id, power_on, last_report)
                    if hub.get(power_param) is not power_on:
                        continue
                    states = [hub[key] for key in ("System State", "System Status") if key in hub]
                    if power_on:
                        confirmed = not states or any(state in (2, 3) for state in states)
                    else:
                        confirmed = bool(states) and all(type(state) is int and state == 1 for state in states)
                    if confirmed:
                        return True
        except TimeoutError:
            _LOGGER.warning("Timed out confirming device %s power", self.node_id)
        _LOGGER.warning(
            "Device %s did not confirm power=%s; last HTTP status=%s, reported parameters=%s",
            self.node_id,
            power_on,
            last_status,
            last_report,
        )
        return False

    async def set_led_power(self, power_on: bool) -> bool:
        """Set LED power state.

        Note: LED power is controlled via brightness, not a separate parameter.
        Turning off sets brightness to 0; turning on sets to 100.

        Args:
            power_on: True to turn LED on, False to turn off.

        Returns:
            True if successful, False otherwise.
        """
        # LED power is controlled by setting brightness to 0 (off) or 100 (on)
        brightness = 100 if power_on else 0
        return await self.set_led_brightness(brightness)

    async def set_led_brightness(self, brightness: int) -> bool:
        """Set LED brightness with optimistic update.

        Args:
            brightness: Brightness level (0-100).

        Returns:
            True if successful, False otherwise.

        Raises:
            InvalidParameterError: If brightness is outside valid range.
        """
        if not LED_BRIGHTNESS_MIN <= brightness <= LED_BRIGHTNESS_MAX:
            msg = f"LED brightness must be {LED_BRIGHTNESS_MIN}-{LED_BRIGHTNESS_MAX}, got {brightness}"
            raise InvalidParameterError(msg, parameter_name="brightness", value=brightness)

        # Save old state for reversion
        old_brightness = self._state.params.led_brightness
        old_led_power = self._state.params.led_power

        # Optimistic update
        self._state.params.led_brightness = brightness

        # Recalculate LED power state (device must be on AND brightness > 0)
        device_powered = self._state.params.enable_repellers or False
        self._state.params.led_power = device_powered and brightness > 0

        # Notify listeners
        self._notify_listeners()

        # Define the API call
        async def execute() -> bool:
            params: dict[str, dict[str, int | float | bool]] = {DEVICE_TYPE_LIV_HUB: {"LED Brightness": brightness}}
            return await self._update_params(params)

        success = False
        try:
            # Execute via queue (with coalescing) or directly
            if self._command_queue is not None:
                success = await self._command_queue.enqueue(
                    command_type="led_brightness",
                    params={"brightness": brightness},
                    execute_fn=execute,
                )
            else:
                success = await execute()
        finally:
            if not success:
                self._state.params.led_brightness = old_brightness
                self._state.params.led_power = old_led_power
                self._notify_listeners()

        return success

    async def set_led_color(self, hue: int, brightness: int) -> bool:
        """Set LED color using hue and brightness with optimistic update.

        Note: The Thermacell API only accepts hue and brightness for LED color
        control. Saturation is not supported and sending it causes device crashes.
        This matches the Home Assistant reference implementation.

        Args:
            hue: Hue value (0-360).
            brightness: Brightness percentage (0-100).

        Returns:
            True if successful, False otherwise.

        Raises:
            InvalidParameterError: If any parameter is outside valid range.
        """
        # Validate hue
        if not LED_HUE_MIN <= hue <= LED_HUE_MAX:
            msg = f"LED hue must be {LED_HUE_MIN}-{LED_HUE_MAX}, got {hue}"
            raise InvalidParameterError(msg, parameter_name="hue", value=hue)

        # Validate brightness
        if not LED_BRIGHTNESS_MIN <= brightness <= LED_BRIGHTNESS_MAX:
            msg = f"LED brightness must be {LED_BRIGHTNESS_MIN}-{LED_BRIGHTNESS_MAX}, got {brightness}"
            raise InvalidParameterError(msg, parameter_name="brightness", value=brightness)

        # Save old state for reversion
        old_hue = self._state.params.led_hue
        old_brightness = self._state.params.led_brightness
        old_led_power = self._state.params.led_power

        # Optimistic update
        self._state.params.led_hue = hue
        self._state.params.led_brightness = brightness

        # Recalculate LED power state
        device_powered = self._state.params.enable_repellers or False
        self._state.params.led_power = device_powered and brightness > 0

        # Notify listeners
        self._notify_listeners()

        # Define the API call (only send hue and brightness - saturation is not supported)
        async def execute() -> bool:
            params: dict[str, dict[str, int | float | bool]] = {
                DEVICE_TYPE_LIV_HUB: {
                    "LED Hue": hue,
                    "LED Brightness": brightness,
                }
            }
            return await self._update_params(params)

        success = False
        try:
            # Execute via queue (with coalescing) or directly
            if self._command_queue is not None:
                success = await self._command_queue.enqueue(
                    command_type="led_color",
                    params={"hue": hue, "brightness": brightness},
                    execute_fn=execute,
                )
            else:
                success = await execute()
        finally:
            if not success:
                self._state.params.led_hue = old_hue
                self._state.params.led_brightness = old_brightness
                self._state.params.led_power = old_led_power
                self._notify_listeners()

        return success

    async def reset_refill(self, refill_type: int = 1) -> bool:
        """Reset refill life counter to 100%.

        Args:
            refill_type: Type of refill cartridge installed:
                - 0: 40 Hour - Yellow Cap
                - 1: 100 Hour - Blue Cap (default)
                - 2: 180 Hour - Gray Cap

        Returns:
            True if successful, False otherwise.

        Raises:
            InvalidParameterError: If refill_type is not 0, 1, or 2.
        """
        if type(refill_type) is not int or refill_type not in (0, 1, 2):
            msg = f"Refill type must be 0 (40hr), 1 (100hr), or 2 (180hr), got {refill_type}"
            raise InvalidParameterError(msg, parameter_name="refill_type", value=refill_type)

        # Save old state for reversion
        old_refill_life = self._state.params.refill_life

        # Optimistic update: Set to 100%
        self._state.params.refill_life = 100.0
        self._notify_listeners()

        # Use "Refill Reset" parameter with cartridge type value
        params: dict[str, dict[str, int | float | bool]] = {DEVICE_TYPE_LIV_HUB: {"Refill Reset": refill_type}}
        success = False
        try:
            success = await self._update_params(params)
        finally:
            if not success:
                self._state.params.refill_life = old_refill_life
                self._notify_listeners()

        return success

    async def _update_params(self, params: dict[str, dict[str, int | float | bool]]) -> bool:
        """Update device parameters via API.

        Args:
            params: Parameter updates in API format.

        Returns:
            True if successful, False otherwise.
        """
        status, data = await self._api.update_node_params(self.node_id, cast("dict[str, Any]", params))
        success = status in (HTTPStatus.OK, HTTPStatus.NO_CONTENT) and not (
            data and data.get("status") in ("failure", "failed", "error")
        )

        if success:
            _LOGGER.debug("Successfully updated device %s params: %s", self.node_id, params)
        else:
            _LOGGER.warning("Failed to update device %s params: HTTP %d", self.node_id, status)

        return success

    # -------------------------------------------------------------------------
    # State Management
    # -------------------------------------------------------------------------

    async def refresh(self, *, skip_config: bool = False) -> bool:
        """Refresh device state from API.

        This fetches the latest device state from the API and updates
        the internal state cache. Change listeners are notified of the update.

        Args:
            skip_config: If True, skip fetching config endpoint and reuse existing
                device info. This reduces API calls from 3 to 2 for lightweight
                refreshes. Config data (model, firmware, serial) rarely changes.

        Returns:
            True if successful, False otherwise (including transient and
            unclassified authentication failures).

        Raises:
            CredentialsRejectedError: If the cloud rejected the credentials while
                refreshing. It is never reported as False.
        """
        if self.node_id in self._api.local_transports and (snapshot := await self._api.read_local(self.node_id)):
            config, params = snapshot
            await self._update_state(
                parse_device_state(self.node_id, params, {"connectivity": {"connected": True}}, config)
            )
            return True

        # Determine which endpoints to fetch
        if skip_config:
            # Lightweight refresh: only params and status (2 API calls)
            results: tuple[Any, ...] = await asyncio.gather(
                self._api.get_node_params(self.node_id),
                self._api.get_node_status(self.node_id),
                return_exceptions=True,
            )
            params_result, status_result = results
            config_result = None
        else:
            # Full refresh: all three endpoints (3 API calls)
            results = await asyncio.gather(
                self._api.get_node_params(self.node_id),
                self._api.get_node_status(self.node_id),
                self._api.get_node_config(self.node_id),
                return_exceptions=True,
            )
            params_result, status_result, config_result = results

        # Check for exceptions in results
        results_to_check = [params_result, status_result]
        if config_result is not None:
            results_to_check.append(config_result)

        if (failure := _first_failure(results_to_check)) is not None:
            _LOGGER.error("Error refreshing device %s: %s", self.node_id, failure)
            return False

        # Unpack results (we know they're tuples now)
        params_status, params_data = cast("tuple[int, dict[str, Any] | None]", params_result)
        status_status, status_data = cast("tuple[int, dict[str, Any] | None]", status_result)

        # Validate params and status requests succeeded
        if params_status != HTTPStatus.OK or params_data is None:
            _LOGGER.warning("Failed to refresh params for device %s: HTTP %d", self.node_id, params_status)
            return False

        if status_status != HTTPStatus.OK or status_data is None:
            _LOGGER.warning("Failed to refresh status for device %s: HTTP %d", self.node_id, status_status)
            return False

        # Handle config data
        if config_result is not None:
            config_status, config_data = cast("tuple[int, dict[str, Any] | None]", config_result)
            if config_status != HTTPStatus.OK or config_data is None:
                _LOGGER.warning("Failed to refresh config for device %s: HTTP %d", self.node_id, config_status)
                return False
        else:
            # Reuse existing config data for lightweight refresh
            config_data = self._state.raw_data.get("config", {})

        # Use shared parsing function (no circular dependency!)
        new_state = parse_device_state(self.node_id, params_data, status_data, config_data)

        await self._update_state(new_state)
        return True

    async def _update_state(self, new_state: DeviceState) -> None:
        """Update internal state and notify listeners.

        This is called internally by refresh() and by ThermacellClient
        when updating cached devices.

        Args:
            new_state: New device state to apply.
        """
        self._state = new_state
        self._last_refresh = datetime.now(UTC)
        self._notify_listeners()

    def _notify_listeners(self) -> None:
        """Notify all registered listeners of state change.

        Listeners are called synchronously in the order they were registered.
        If a listener raises an exception, it is logged but doesn't affect
        other listeners.
        """
        for listener in self._listeners:
            try:
                listener(self)
            except Exception:
                _LOGGER.exception("Error in state change listener for device %s", self.node_id)

    def add_listener(self, callback: Callable[[ThermacellDevice], None]) -> None:
        """Register a callback to be called when device state changes.

        The callback will be called:
        - After successful API updates (optimistic updates)
        - After state refresh from API
        - After optimistic update reversion (on API failure)

        Args:
            callback: Callable that takes a ThermacellDevice instance.

        Example:
            ```python
            def on_change(device: ThermacellDevice):
                print(f"{device.name} changed: power={device.is_powered_on}")


            device.add_listener(on_change)
            ```
        """
        if callback not in self._listeners:
            self._listeners.append(callback)
            _LOGGER.debug("Added state change listener for device %s", self.node_id)

    def remove_listener(self, callback: Callable[[ThermacellDevice], None]) -> None:
        """Unregister a state change callback.

        Args:
            callback: Previously registered callback to remove.
        """
        if callback in self._listeners:
            self._listeners.remove(callback)
            _LOGGER.debug("Removed state change listener for device %s", self.node_id)

    # -------------------------------------------------------------------------
    # Auto-refresh
    # -------------------------------------------------------------------------

    async def start_auto_refresh(self, interval: int = 60) -> None:
        """Start automatic background polling to keep state current.

        This creates a background task that refreshes device state at
        the specified interval. Useful for applications that need
        real-time state updates without manual polling.

        Args:
            interval: Refresh interval in seconds (default: 60).

        Example:
            ```python
            # Start auto-refresh every 30 seconds
            await device.start_auto_refresh(interval=30)

            # Device state will be updated automatically
            # Listeners will be notified on each refresh
            ```
        """
        # A shutdown requested while this call waits below wins over it.
        shutdown_requests = self._shutdown_requests

        # Stop existing task if running. Loop because a concurrent call may
        # have started a new poller while this one waited; there is no await
        # between the final check and creating the task, so one poller remains.
        while self._auto_refresh_task is not None:
            await self.stop_auto_refresh()

        if self._shutdown_requests != shutdown_requests:
            _LOGGER.debug("Not starting auto-refresh for device %s: it was shut down", self.node_id)
            return

        self._auto_refresh_interval = interval
        self._auto_refresh_error = None
        self._auto_refresh_task = asyncio.create_task(self._auto_refresh_loop())
        _LOGGER.debug("Started auto-refresh for device %s (interval: %ds)", self.node_id, interval)

    @property
    def auto_refresh_error(self) -> CredentialsRejectedError | None:
        """The credential rejection that stopped auto-refresh, if any.

        Auto-refresh stops on the first `CredentialsRejectedError` instead of
        polling with rejected credentials. This is reset by
        `start_auto_refresh()`.
        """
        return self._auto_refresh_error

    def _request_stop_auto_refresh(self) -> None:
        """Cancel auto-refresh for a shutdown without waiting for it to finish.

        A `start_auto_refresh()` call still waiting for the old poller to stop
        will not start a new one.
        """
        self._shutdown_requests += 1
        if self._auto_refresh_task is not None:
            self._auto_refresh_task.cancel()

    async def stop_auto_refresh(self) -> None:
        """Stop automatic background polling.

        This cancels the auto-refresh task if it's running.
        """
        task = self._auto_refresh_task
        if task is None:
            return
        task.cancel()
        try:
            # asyncio.wait() doesn't raise the task's outcome, but still
            # propagates a cancellation of the caller (which awaiting the task
            # inside suppress(CancelledError) would swallow).
            await asyncio.wait({task})
        finally:
            # Keep a reference until the task has finished, so a cancelled
            # caller can stop it again later.
            if task.done() and self._auto_refresh_task is task:
                self._auto_refresh_task = None
                _LOGGER.debug("Stopped auto-refresh for device %s", self.node_id)

    async def shutdown(self) -> None:
        """Shutdown the device and clean up resources.

        This stops auto-refresh and shuts down the command queue.
        Should be called when the device is no longer needed. The command
        queue is shut down even if stopping auto-refresh is cancelled.
        """
        self._request_stop_auto_refresh()
        try:
            await self.stop_auto_refresh()
        finally:
            if self._command_queue is not None:
                await self._command_queue.shutdown()
                _LOGGER.debug("Shutdown complete for device %s", self.node_id)

    async def flush_commands(self) -> None:
        """Execute all pending commands immediately.

        Useful for cleanup or when you need to ensure all pending
        operations complete before continuing.
        """
        if self._command_queue is not None:
            await self._command_queue.flush()

    def _log_auto_refresh_error(self, exc: Exception, consecutive: int, *, new_kind: bool) -> None:
        """Log an unexpected auto-refresh error.

        The full traceback is logged for the first error after a successful
        refresh and whenever the exception type changes; repeats of the same
        type are logged at DEBUG.
        """
        if consecutive == 1 or new_kind:
            _LOGGER.error("Auto-refresh failed for device %s", self.node_id, exc_info=exc)
        else:
            _LOGGER.debug(
                "Auto-refresh for device %s still failing (%d consecutive errors, last %s)",
                self.node_id,
                consecutive,
                type(exc).__name__,
            )

    async def _auto_refresh_loop(self) -> None:
        """Background task that refreshes state at regular intervals.

        This runs until cancelled by stop_auto_refresh().
        """
        errors = 0  # consecutive unexpected errors since the last successful refresh
        last_error: type[Exception] | None = None
        try:
            while True:
                await asyncio.sleep(self._auto_refresh_interval)
                try:
                    success = await self.refresh()
                except asyncio.CancelledError:
                    raise
                except CredentialsRejectedError as exc:
                    # Stop polling: every further poll would re-send rejected
                    # credentials. Keep the error visible for the caller and
                    # tell listeners, since no further state updates will come.
                    self._auto_refresh_error = exc
                    _LOGGER.error("Auto-refresh stopped for device %s: credentials were rejected", self.node_id)  # noqa: TRY400
                    self._notify_listeners()
                    return
                except Exception as exc:
                    # An unexpected error must not end the loop silently, and
                    # must not resurface from stop_auto_refresh()/shutdown().
                    errors += 1
                    self._log_auto_refresh_error(exc, errors, new_kind=type(exc) is not last_error)
                    last_error = type(exc)
                    continue
                if success and errors:
                    _LOGGER.info(
                        "Auto-refresh for device %s recovered after %d consecutive errors", self.node_id, errors
                    )
                    errors = 0
                    last_error = None
                if not success:
                    _LOGGER.warning("Auto-refresh failed for device %s", self.node_id)
        except asyncio.CancelledError:
            _LOGGER.debug("Auto-refresh loop cancelled for device %s", self.node_id)

    # -------------------------------------------------------------------------
    # String Representation
    # -------------------------------------------------------------------------

    def __str__(self) -> str:
        """Return string representation of device."""
        return f"{self.name} ({self.node_id})"

    def __repr__(self) -> str:
        """Return detailed string representation of device."""
        return f"ThermacellDevice(node_id='{self.node_id}', name='{self.name}')"
