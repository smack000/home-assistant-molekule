from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from homeassistant.components.fan import FanEntity, FanEntityFeature
from homeassistant.util.percentage import (
    int_states_in_range,
    ranged_value_to_percentage,
    percentage_to_ranged_value,
)
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from .const import DOMAIN, CONF_SILENT_AUTO, CAPABILITY_AUTO, CAPABILITY_MAX_FAN_SPEED
from .coordinator import AUTO, POWER, SPEED, Command, MolekuleCoordinator
import logging
import math

_LOGGER = logging.getLogger(__name__)

# Device-specific capabilities
MODEL_CAPABILITIES = {
    "Molekule Air": {
        CAPABILITY_MAX_FAN_SPEED: 3,
        CAPABILITY_AUTO: False,
    },
    "Molekule Air Pro": {
        CAPABILITY_MAX_FAN_SPEED: 6,
        CAPABILITY_AUTO: True,
    }
}

DEFAULT_CAPABILITIES = {
    CAPABILITY_MAX_FAN_SPEED: 3,
    CAPABILITY_AUTO: False,
}

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities):
    api = hass.data[DOMAIN][entry.entry_id]["api"]
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    
    fans = []

    # __init__.py already ran the first refresh. Running it again here made a
    # second full round of cloud requests, and a cloud error at that moment
    # dropped every fan with no retry.
    if not coordinator.data or "content" not in coordinator.data:
        _LOGGER.error("No data received from the Molekule API")
        return

    for device in coordinator.data["content"]:
        fans.append(MolekuleFan(coordinator, device["serialNumber"], api))
    
    # No update_before_add: the coordinator already holds fresh data, and asking
    # for an update here made one more full round of cloud requests at startup.
    async_add_entities(fans)

class MolekuleFan(CoordinatorEntity, FanEntity):
    def __init__(self, coordinator: MolekuleCoordinator, device_id: str, api):
        super().__init__(coordinator)
        self._device_id = device_id
        self._api = api
        self._attr_unique_id = f"{device_id}_fan"
        
        # Get model capabilities
        model = self._get_model()
        capabilities = MODEL_CAPABILITIES.get(model, DEFAULT_CAPABILITIES)
        
        # Set up supported features based on model capabilities
        self._attr_supported_features = FanEntityFeature.SET_SPEED | FanEntityFeature.TURN_ON | FanEntityFeature.TURN_OFF
        if capabilities[CAPABILITY_AUTO]:
            self._attr_supported_features |= FanEntityFeature.PRESET_MODE
            self._attr_preset_modes = ["auto", "manual"]
        
        self._attr_device_info = coordinator.data[device_id]["device_info"]

    def _get_model(self):
        device = self.coordinator.report(self._device_id)
        if not device:
            return "Unknown"
        return device.get('subProduct', {}).get('name', 'Unknown')

    @property
    def _device(self):
        # The newest report with this purifier's pending commands applied: the
        # cloud reports a command a poll or more after it accepts it.
        return self.coordinator.device_state(self._device_id)

    @property
    def available(self) -> bool:
        # A purifier removed from the account must not stay commandable.
        return super().available and self._device is not None

    @property
    def _speed_range(self):
        model = self._get_model()
        capabilities = MODEL_CAPABILITIES.get(model, DEFAULT_CAPABILITIES)
        return (1, capabilities[CAPABILITY_MAX_FAN_SPEED])

    @property
    def name(self):
        return f"{self._device['name']} Fan" if self._device else None

    @property
    def is_on(self):
        return self._device['mode'] != "off" if self._device else None

    def _fanspeed(self) -> int | None:
        """The reported speed, kept within the model's range; None if unreadable."""
        try:
            speed = int(self._device['fanspeed'])
        except (KeyError, TypeError, ValueError):
            return None
        low, high = self._speed_range
        return min(max(speed, low), high)

    @property
    def percentage(self):
        if not self._device or self._device['mode'] == "off":
            return 0
        speed = self._fanspeed()
        if speed is None:
            return None
        return ranged_value_to_percentage(self._speed_range, speed)

    @property
    def preset_mode(self):
        model = self._get_model()
        capabilities = MODEL_CAPABILITIES.get(model, DEFAULT_CAPABILITIES)
        if not capabilities[CAPABILITY_AUTO]:
            return None
        return "auto" if self._device and self._device['mode'] == "smart" else "manual"

    @property
    def speed_count(self):
        return int_states_in_range(self._speed_range)

    def _speed_for(self, percentage: int) -> int:
        # Rounded up, so any percentage above 0 runs the fan: round() sent speed 0
        # for 1-16 % on the Air, and rounded 75 % half to even on the Air Pro.
        low, high = self._speed_range
        return min(max(math.ceil(percentage_to_ranged_value(self._speed_range, percentage)), low), high)

    async def _send(self, command: Command) -> bool:
        if command.kind == POWER:
            return await self._api.set_power_status(self._device_id, command.value)
        if command.kind == SPEED:
            return await self._api.set_fan_speed(self._device_id, command.value)
        return await self._api.set_auto_mode(self._device_id, True, command.value)

    async def _run(self, *steps: Command) -> None:
        await self.coordinator.async_command(self._device_id, list(steps), self._send)

    def _preset_steps(self, preset_mode: str) -> list[Command]:
        if preset_mode == "auto":
            silent_auto = self.coordinator.config_entry.options.get(CONF_SILENT_AUTO, False)
            return [Command(AUTO, silent_auto)]
        # "manual": leave auto at the speed it is running at, and change nothing if
        # it is not in auto.
        if self._device and self._device['mode'] == "smart":
            return [Command(SPEED, self._fanspeed() or self._speed_range[0])]
        return []

    async def async_set_percentage(self, percentage: int) -> None:
        if percentage == 0:
            await self.async_turn_off()
        else:
            await self._run(Command(SPEED, self._speed_for(percentage)))

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        model = self._get_model()
        capabilities = MODEL_CAPABILITIES.get(model, DEFAULT_CAPABILITIES)
        if not capabilities[CAPABILITY_AUTO]:
            _LOGGER.warning(f"Auto mode not supported on {model}")
            return
        await self._run(*self._preset_steps(preset_mode))

    async def async_turn_on(self, percentage: int | None = None, preset_mode: str | None = None, **kwargs) -> None:
        if percentage == 0:
            # 0 % is off, as in set_percentage.
            await self.async_turn_off()
            return
        # The power-on is skipped under the coordinator's lock if the purifier is
        # already on by then.
        steps = [Command(POWER, True)]
        model = self._get_model()
        capabilities = MODEL_CAPABILITIES.get(model, DEFAULT_CAPABILITIES)
        if percentage is not None and percentage > 0:
            steps.append(Command(SPEED, self._speed_for(percentage)))
        elif preset_mode is not None and capabilities[CAPABILITY_AUTO]:
            steps += self._preset_steps(preset_mode)
        else:
            # With no speed or preset, set the lowest speed, as before.
            steps.append(Command(SPEED, self._speed_range[0]))
        await self._run(*steps)

    async def async_turn_off(self, **kwargs) -> None:
        await self._run(Command(POWER, False))
