"""Tests for ThermacellDevice class."""

from __future__ import annotations

import asyncio
from http import HTTPStatus
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock

import pytest

from pythermacell.devices import ThermacellDevice
from pythermacell.exceptions import InvalidParameterError
from pythermacell.models import DeviceInfo, DeviceParams, DeviceState, DeviceStatus


if TYPE_CHECKING:
    from pythermacell.api import ThermacellAPI


@pytest.fixture
def mock_api() -> ThermacellAPI:
    """Create a mock ThermacellAPI."""
    api = AsyncMock()
    # Mock update_node_params to return (200, {})
    api.update_node_params = AsyncMock(return_value=(HTTPStatus.OK, {}))
    # Mock get_node_* methods for refresh tests
    api.get_node_params = AsyncMock(
        return_value=(
            HTTPStatus.OK,
            {
                "LIV Hub": {
                    "Power": True,
                    "LED Brightness": 80,
                    "LED Hue": 120,
                    "LED Saturation": 100,
                    "Refill Life": 75.5,
                    "System Runtime": 120,
                    "System Status": 3,
                    "Error": 0,
                    "Enable Repellers": True,
                }
            },
        )
    )
    api.get_node_status = AsyncMock(return_value=(HTTPStatus.OK, {"connectivity": {"connected": True}}))
    api.get_node_config = AsyncMock(
        return_value=(
            HTTPStatus.OK,
            {
                "info": {"name": "Test Device", "type": "thermacell-hub", "fw_version": "5.3.3"},
                "devices": [{"serial_num": "SN123456"}],
            },
        )
    )
    return api


@pytest.fixture
def device_info() -> DeviceInfo:
    """Create sample device info."""
    return DeviceInfo(
        node_id="test-node-123",
        name="Test Device",
        model="Thermacell LIV Hub",
        firmware_version="5.3.2",
        serial_number="SN123456",
    )


@pytest.fixture
def device_status() -> DeviceStatus:
    """Create sample device status."""
    return DeviceStatus(
        node_id="test-node-123",
        connected=True,
    )


@pytest.fixture
def device_params() -> DeviceParams:
    """Create sample device parameters."""
    return DeviceParams(
        power=True,
        led_power=True,
        led_brightness=80,
        led_hue=120,
        led_saturation=100,
        refill_life=75.5,
        system_runtime=120,
        system_status=3,
        error=0,
        enable_repellers=True,
    )


@pytest.fixture
def device_state(device_info: DeviceInfo, device_status: DeviceStatus, device_params: DeviceParams) -> DeviceState:
    """Create complete device state."""
    return DeviceState(
        info=device_info,
        status=device_status,
        params=device_params,
    )


@pytest.fixture
def device(mock_api: ThermacellAPI, device_state: DeviceState) -> ThermacellDevice:
    """Create a ThermacellDevice instance."""
    return ThermacellDevice(api=mock_api, state=device_state)


class TestDeviceInitialization:
    """Test device initialization."""

    async def test_init_with_state(self, mock_api: ThermacellAPI, device_state: DeviceState) -> None:
        """Test device initialization with state."""
        device = ThermacellDevice(api=mock_api, state=device_state)

        assert device.node_id == "test-node-123"
        assert device.name == "Test Device"
        assert device.model == "Thermacell LIV Hub"
        assert device.firmware_version == "5.3.2"
        assert device.serial_number == "SN123456"

    async def test_properties_from_state(self, device: ThermacellDevice) -> None:
        """Test that properties correctly reflect state."""
        assert device.is_online is True
        assert device.is_powered_on is True
        assert device.has_error is False
        assert device.power is True
        assert device.led_power is True
        assert device.led_brightness == 80
        assert device.led_hue == 120
        assert device.led_saturation == 100
        assert device.refill_life == 75.5


class TestDevicePowerControl:
    """Test device power control methods."""

    async def test_turn_on(self, device: ThermacellDevice, mock_api: ThermacellAPI) -> None:
        """Test turning device on."""
        result = await device.turn_on()

        assert result is True
        mock_api.update_node_params.assert_called_once_with(
            device.node_id,
            {"LIV Hub": {"Enable Repellers": True}},
        )

    async def test_turn_off(self, device: ThermacellDevice, mock_api: ThermacellAPI) -> None:
        """Test turning device off."""
        result = await device.turn_off()

        assert result is True
        mock_api.update_node_params.assert_called_once_with(
            device.node_id,
            {"LIV Hub": {"Enable Repellers": False}},
        )

    async def test_set_power_on(self, device: ThermacellDevice, mock_api: ThermacellAPI) -> None:
        """Test setting power to on."""
        result = await device.set_power(True)

        assert result is True
        mock_api.update_node_params.assert_called_once_with(
            device.node_id,
            {"LIV Hub": {"Enable Repellers": True}},
        )

    async def test_set_power_off(self, device: ThermacellDevice, mock_api: ThermacellAPI) -> None:
        """Test setting power to off."""
        result = await device.set_power(False)

        assert result is True
        mock_api.update_node_params.assert_called_once_with(
            device.node_id,
            {"LIV Hub": {"Enable Repellers": False}},
        )

    async def test_turn_on_failure(self, device: ThermacellDevice, mock_api: ThermacellAPI) -> None:
        """Test turn on when API call fails."""
        mock_api.update_node_params.return_value = (HTTPStatus.INTERNAL_SERVER_ERROR, None)

        result = await device.turn_on()

        assert result is False


class TestLEDControl:
    """Test LED control methods."""

    async def test_set_led_power_on(self, device: ThermacellDevice, mock_api: ThermacellAPI) -> None:
        """Test turning LED on."""
        result = await device.set_led_power(True)

        assert result is True
        mock_api.update_node_params.assert_called_once_with(
            device.node_id,
            {"LIV Hub": {"LED Brightness": 100}},
        )

    async def test_set_led_power_off(self, device: ThermacellDevice, mock_api: ThermacellAPI) -> None:
        """Test turning LED off."""
        result = await device.set_led_power(False)

        assert result is True
        mock_api.update_node_params.assert_called_once_with(
            device.node_id,
            {"LIV Hub": {"LED Brightness": 0}},
        )

    async def test_set_led_brightness_valid(self, device: ThermacellDevice, mock_api: ThermacellAPI) -> None:
        """Test setting LED brightness with valid value."""
        result = await device.set_led_brightness(50)

        assert result is True
        mock_api.update_node_params.assert_called_once_with(
            device.node_id,
            {"LIV Hub": {"LED Brightness": 50}},
        )

    async def test_set_led_brightness_min(self, device: ThermacellDevice, mock_api: ThermacellAPI) -> None:
        """Test setting LED brightness to minimum."""
        result = await device.set_led_brightness(0)

        assert result is True
        mock_api.update_node_params.assert_called_once_with(
            device.node_id,
            {"LIV Hub": {"LED Brightness": 0}},
        )

    async def test_set_led_brightness_max(self, device: ThermacellDevice, mock_api: ThermacellAPI) -> None:
        """Test setting LED brightness to maximum."""
        result = await device.set_led_brightness(100)

        assert result is True
        mock_api.update_node_params.assert_called_once_with(
            device.node_id,
            {"LIV Hub": {"LED Brightness": 100}},
        )

    async def test_set_led_brightness_invalid_low(self, device: ThermacellDevice) -> None:
        """Test setting LED brightness below minimum raises error."""
        with pytest.raises(InvalidParameterError) as exc_info:
            await device.set_led_brightness(-1)

        assert "brightness" in str(exc_info.value).lower()
        assert exc_info.value.parameter_name == "brightness"
        assert exc_info.value.value == -1

    async def test_set_led_brightness_invalid_high(self, device: ThermacellDevice) -> None:
        """Test setting LED brightness above maximum raises error."""
        with pytest.raises(InvalidParameterError) as exc_info:
            await device.set_led_brightness(101)

        assert "brightness" in str(exc_info.value).lower()
        assert exc_info.value.parameter_name == "brightness"
        assert exc_info.value.value == 101

    async def test_set_led_color_valid(self, device: ThermacellDevice, mock_api: ThermacellAPI) -> None:
        """Test setting LED color with valid hue and brightness values.

        Note: Saturation is not supported - always assumed to be 100%.
        """
        result = await device.set_led_color(hue=180, brightness=75)

        assert result is True
        mock_api.update_node_params.assert_called_once_with(
            device.node_id,
            {
                "LIV Hub": {
                    "LED Hue": 180,
                    "LED Brightness": 75,
                }
            },
        )

    async def test_set_led_color_min_values(self, device: ThermacellDevice, mock_api: ThermacellAPI) -> None:
        """Test setting LED color with minimum values."""
        result = await device.set_led_color(hue=0, brightness=0)

        assert result is True
        mock_api.update_node_params.assert_called_once()

    async def test_set_led_color_max_values(self, device: ThermacellDevice, mock_api: ThermacellAPI) -> None:
        """Test setting LED color with maximum values."""
        result = await device.set_led_color(hue=360, brightness=100)

        assert result is True
        mock_api.update_node_params.assert_called_once()

    async def test_set_led_color_invalid_hue_low(self, device: ThermacellDevice) -> None:
        """Test setting LED color with hue below minimum."""
        with pytest.raises(InvalidParameterError) as exc_info:
            await device.set_led_color(hue=-1, brightness=50)

        assert exc_info.value.parameter_name == "hue"
        assert exc_info.value.value == -1

    async def test_set_led_color_invalid_hue_high(self, device: ThermacellDevice) -> None:
        """Test setting LED color with hue above maximum."""
        with pytest.raises(InvalidParameterError) as exc_info:
            await device.set_led_color(hue=361, brightness=50)

        assert exc_info.value.parameter_name == "hue"


class TestRefillControl:
    """Test refill-related methods."""

    async def test_reset_refill(self, device: ThermacellDevice, mock_api: ThermacellAPI) -> None:
        """Test resetting refill life to 100%.

        Uses default refill type 1 (100 Hour - Blue Cap).
        """
        result = await device.reset_refill()

        assert result is True
        mock_api.update_node_params.assert_called_once_with(
            device.node_id,
            {"LIV Hub": {"Refill Reset": 1}},
        )


class TestDeviceRefresh:
    """Test device state refresh."""

    async def test_refresh_success(self, device: ThermacellDevice, mock_api: ThermacellAPI) -> None:
        """Test refreshing device state."""
        # Mock the three API calls that refresh() makes
        mock_api.get_node_params = AsyncMock(
            return_value=(
                HTTPStatus.OK,
                {
                    "LIV Hub": {
                        "Power": False,
                        "LED Brightness": 50,
                        "LED Hue": 200,
                        "LED Saturation": 100,
                        "Refill Life": 50.0,
                        "System Runtime": 60,
                        "System Status": 1,
                        "Error": 0,
                        "Enable Repellers": False,
                    }
                },
            )
        )
        mock_api.get_node_status = AsyncMock(return_value=(HTTPStatus.OK, {"connectivity": {"connected": True}}))
        mock_api.get_node_config = AsyncMock(
            return_value=(
                HTTPStatus.OK,
                {
                    "info": {"name": "Test Device", "type": "thermacell-hub", "fw_version": "5.3.3"},
                    "devices": [{"serial_num": "SN123456"}],
                },
            )
        )

        result = await device.refresh()

        assert result is True
        assert device.firmware_version == "5.3.3"
        assert device.power is False
        assert device.led_brightness == 50
        mock_api.get_node_params.assert_called_once_with(device.node_id)
        mock_api.get_node_status.assert_called_once_with(device.node_id)
        mock_api.get_node_config.assert_called_once_with(device.node_id)

    async def test_refresh_failure(self, device: ThermacellDevice, mock_api: ThermacellAPI) -> None:
        """Test refresh when API call fails."""
        mock_api.get_node_params = AsyncMock(return_value=(HTTPStatus.INTERNAL_SERVER_ERROR, None))

        result = await device.refresh()

        assert result is False


class TestDeviceStateProperties:
    """Test device state property accessors."""

    async def test_offline_device(self, mock_api: ThermacellAPI, device_state: DeviceState) -> None:
        """Test properties when device is offline."""
        device_state.status.connected = False
        device = ThermacellDevice(api=mock_api, state=device_state)

        assert device.is_online is False

    async def test_powered_off_device(self, mock_api: ThermacellAPI, device_state: DeviceState) -> None:
        """Test properties when device is powered off."""
        device_state.params.power = False
        device = ThermacellDevice(api=mock_api, state=device_state)

        assert device.is_powered_on is False
        assert device.power is False

    async def test_device_with_error(self, mock_api: ThermacellAPI, device_state: DeviceState) -> None:
        """Test properties when device has error."""
        device_state.params.error = 5
        device = ThermacellDevice(api=mock_api, state=device_state)

        assert device.has_error is True
        assert device.error == 5

    async def test_device_benign_error_bits_not_reported(
        self, mock_api: ThermacellAPI, device_state: DeviceState
    ) -> None:
        """Benign heartbeat/warm-up bits must not raise has_error, raw value stays exposed."""
        device_state.params.error = 0x01000008
        device = ThermacellDevice(api=mock_api, state=device_state)

        assert device.has_error is False
        assert device.error == 0x01000008

        device_state.params.error = 0x00000040

        assert device.has_error is False
        assert device.error == 0x00000040

    async def test_device_without_error(self, mock_api: ThermacellAPI, device_state: DeviceState) -> None:
        """Test properties when device has no error."""
        device_state.params.error = 0
        device = ThermacellDevice(api=mock_api, state=device_state)

        assert device.has_error is False
        assert device.error == 0

    async def test_none_parameter_values(self, mock_api: ThermacellAPI, device_state: DeviceState) -> None:
        """Test properties when parameters are None."""
        device_state.params.power = None
        device_state.params.led_brightness = None
        device = ThermacellDevice(api=mock_api, state=device_state)

        assert device.power is None
        assert device.led_brightness is None
        assert device.is_powered_on is False  # None treated as False

    async def test_state_age_seconds(self, mock_api: ThermacellAPI, device_state: DeviceState) -> None:
        """Test state_age_seconds property tracks time since last refresh."""
        import asyncio

        device = ThermacellDevice(api=mock_api, state=device_state)

        # Immediately after creation, age should be near 0
        initial_age = device.state_age_seconds
        assert initial_age >= 0
        assert initial_age < 0.1  # Should be very recent

        # Wait a bit and check age has increased
        await asyncio.sleep(0.2)
        age_after_wait = device.state_age_seconds
        assert age_after_wait >= 0.2
        assert age_after_wait < 0.3  # Allow some margin

        # After refresh, age should reset
        await device.refresh()
        age_after_refresh = device.state_age_seconds
        assert age_after_refresh >= 0
        assert age_after_refresh < 0.1  # Should be very recent again


class TestDeviceRepresentation:
    """Test device string representation."""

    async def test_str_representation(self, device: ThermacellDevice) -> None:
        """Test string representation of device."""
        result = str(device)

        assert "Test Device" in result
        assert "test-node-123" in result

    async def test_repr_representation(self, device: ThermacellDevice) -> None:
        """Test repr representation of device."""
        result = repr(device)

        assert "ThermacellDevice" in result
        assert "test-node-123" in result


@pytest.mark.parametrize("command", ["turn_off", "set_led_brightness", "set_led_color", "reset_refill"])
@pytest.mark.parametrize("failure", [False, True])
async def test_failed_command_restores_state(
    device: ThermacellDevice, mock_api: ThermacellAPI, command: str, failure: bool
) -> None:
    """A rejected request or network exception cannot leave a fictitious state."""
    from dataclasses import replace

    before = replace(device._state.params)
    mock_api.update_node_params.return_value = (HTTPStatus.BAD_REQUEST, None)
    if failure:
        mock_api.update_node_params.side_effect = TimeoutError("Hub did not respond")
    args = {"turn_off": (), "set_led_brightness": (0,), "set_led_color": (20, 10), "reset_refill": (2,)}
    if failure:
        with pytest.raises(TimeoutError):
            await getattr(device, command)(*args[command])
    else:
        assert await getattr(device, command)(*args[command]) is False
    assert device._state.params == before


@pytest.mark.parametrize("refill_type", [0, 1, 2])
async def test_reset_refill_type_payload(device: ThermacellDevice, mock_api: ThermacellAPI, refill_type: int) -> None:
    """Each cartridge uses its integer code without any power write."""
    assert await device.reset_refill(refill_type)
    mock_api.update_node_params.assert_awaited_once_with(device.node_id, {"LIV Hub": {"Refill Reset": refill_type}})


@pytest.mark.parametrize("refill_type", [True, False, 1.0, -1, 3, "1"])
async def test_invalid_refill_type_does_not_write(
    device: ThermacellDevice, mock_api: ThermacellAPI, refill_type: object
) -> None:
    """Reject booleans and floats that compare equal to valid integer codes."""
    with pytest.raises(InvalidParameterError):
        await device.reset_refill(refill_type)  # type: ignore[arg-type]
    mock_api.update_node_params.assert_not_awaited()


async def test_off_confirmation_waits_for_reported_off(device: ThermacellDevice, mock_api: ThermacellAPI) -> None:
    """The writable flag alone cannot confirm off while the system is active."""
    from unittest.mock import patch

    mock_api.get_node_params.side_effect = [
        (HTTPStatus.OK, {"LIV Hub": {"Enable Repellers": False, "System Status": 3}}),
        (HTTPStatus.OK, {"LIV Hub": {"Enable Repellers": False, "System Status": 1}}),
    ]
    with patch("pythermacell.devices.asyncio.sleep", new_callable=AsyncMock):
        assert await device.set_power(False, verify=True)
    assert mock_api.get_node_params.await_count == 2


async def test_unconfirmed_off_fails(device: ThermacellDevice, mock_api: ThermacellAPI) -> None:
    """Cloud success with a still-running hub is a failed off command."""
    from unittest.mock import patch

    mock_api.get_node_params.return_value = (
        HTTPStatus.OK,
        {"LIV Hub": {"Enable Repellers": False, "System Status": 3}},
    )
    with patch("pythermacell.devices.asyncio.sleep", new_callable=AsyncMock):
        assert not await device.set_power(False, verify=True)
    assert mock_api.get_node_params.await_count == 6
    assert device.is_powered_on


@pytest.mark.parametrize(
    "states",
    [{}, {"System Status": None}, {"System Status": True}, {"System State": 1, "System Status": 2}],
)
async def test_off_requires_explicit_operational_evidence(
    device: ThermacellDevice, mock_api: ThermacellAPI, states: dict[str, object]
) -> None:
    """Missing, malformed, or contradictory reports must not clear a shutdown safeguard."""
    from unittest.mock import patch

    mock_api.get_node_params.return_value = (200, {"LIV Hub": {"Enable Repellers": False, **states}})
    with patch("pythermacell.devices.asyncio.sleep", new_callable=AsyncMock):
        assert not await device.set_power(False, verify=True)
    assert mock_api.get_node_params.await_count == 6
    mock_api.update_node_params.assert_awaited_once_with(device.node_id, {"LIV Hub": {"Enable Repellers": False}})


async def test_warming_up_after_acknowledged_off_preserves_failure_evidence(
    device: ThermacellDevice, mock_api: ThermacellAPI, caplog: pytest.LogCaptureFixture
) -> None:
    """Replay firmware 5.4.7's contradictory shutdown report (HA issue #30)."""
    from unittest.mock import patch

    mock_api.get_node_params.return_value = (
        HTTPStatus.OK,
        {"LIV Hub": {"Enable Repellers": False, "System State": 2, "System Status": 2, "Error": 0}},
    )
    with patch("pythermacell.devices.asyncio.sleep", new_callable=AsyncMock):
        assert not await device.set_power(False, verify=True)
    assert mock_api.get_node_params.await_count == 6
    assert device.is_powered_on
    assert "'Enable Repellers': False" in caplog.text
    assert "'System State': 2" in caplog.text
    assert "'System Status': 2" in caplog.text
    assert "'Error': 0" in caplog.text


async def test_config_advertised_power_parameter(device: ThermacellDevice, mock_api: ThermacellAPI) -> None:
    """Match the app's parameter-type lookup instead of assuming a field name."""
    device._state.raw_data["config"] = {
        "devices": [
            {
                "name": "LIV Hub",
                "params": [{"name": "Power", "type": "esp.param.power", "properties": ["read", "write"]}],
            }
        ]
    }
    mock_api.get_node_params.return_value = (HTTPStatus.OK, {"LIV Hub": {"Power": False, "System Status": 1}})
    assert await device.set_power(False, verify=True)
    mock_api.update_node_params.assert_awaited_once_with(device.node_id, {"LIV Hub": {"Power": False}})


async def test_confirmation_network_failure_restores_power(device: ThermacellDevice, mock_api: ThermacellAPI) -> None:
    """An accepted PUT followed by a failed GET must not leave optimistic off."""
    from aiohttp import ClientConnectionError

    mock_api.get_node_params.side_effect = ClientConnectionError("Disconnected")
    with pytest.raises(ClientConnectionError):
        await device.set_power(False, verify=True)
    assert device.is_powered_on


@pytest.mark.parametrize("endpoint", ["params", "status", "config"])
@pytest.mark.parametrize("failure", ["timeout", "unavailable", "missing"])
async def test_failed_refresh_preserves_last_snapshot(
    device: ThermacellDevice, mock_api: ThermacellAPI, endpoint: str, failure: str
) -> None:
    """A partial refresh cannot publish a new snapshot or reset its age."""
    listener = Mock()
    device.add_listener(listener)
    previous = device.last_refresh
    request = getattr(mock_api, f"get_node_{endpoint}")
    if failure == "timeout":
        request.side_effect = TimeoutError
    else:
        request.return_value = (503, {}) if failure == "unavailable" else (200, None)

    assert not await device.refresh()
    assert device.last_refresh == previous
    assert device.firmware_version == "5.3.2"
    listener.assert_not_called()


async def test_lightweight_poll_reuses_config_and_isolates_listeners(
    device: ThermacellDevice, mock_api: ThermacellAPI
) -> None:
    """A listener failure must not prevent another observer from receiving the new data."""
    assert await device.refresh()
    assert device.firmware_version == "5.3.3"
    bad_listener = Mock(side_effect=ValueError)
    observer = Mock()
    device.add_listener(bad_listener)
    device.add_listener(observer)
    device.add_listener(observer)
    mock_api.get_node_params.return_value = (
        200,
        {"LIV Hub": {"Enable Repellers": False, "System Runtime": 42, "System Status": 1}},
    )

    assert await device.refresh(skip_config=True)
    mock_api.get_node_config.assert_awaited_once_with(device.node_id)
    assert device.firmware_version == "5.3.3"
    assert device.system_runtime == 252  # 42 tenths of an hour, in minutes.
    assert device.system_status == 1
    assert device.enable_repellers is False
    assert device.cartridge_present is None
    bad_listener.assert_called_once_with(device)
    observer.assert_called_once_with(device)
    device.remove_listener(bad_listener)
    device.remove_listener(observer)
    assert await device.refresh(skip_config=True)
    observer.assert_called_once()


async def test_polling_recovers_then_stops_on_shutdown(device: ThermacellDevice) -> None:
    """A failed poll should not kill the task, and shutdown must stop it."""
    recovered = asyncio.Event()
    attempts = 0

    async def poll() -> bool:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return False
        recovered.set()
        return True

    device.refresh = poll
    await device.start_auto_refresh(interval=0)
    try:
        async with asyncio.timeout(5):
            await recovered.wait()
    finally:
        await device.shutdown()
    assert attempts >= 2
    stopped_at = attempts
    await asyncio.sleep(0)
    assert attempts == stopped_at
