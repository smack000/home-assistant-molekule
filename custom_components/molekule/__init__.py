from __future__ import annotations
import asyncio
import logging
from datetime import timedelta
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.const import CONF_MODEL
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from .const import DOMAIN, MANUFACTURER, CONF_EMAIL, CONF_PASSWORD, CONF_REFRESH_RATE, CONF_REFRESH_RATE_DEFAULT
from .api import MolekuleApi
from .coordinator import MolekuleCoordinator

PLATFORMS: list[str] = ["fan", "sensor"]
_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Molekule from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    api = MolekuleApi(entry.data[CONF_EMAIL], entry.data[CONF_PASSWORD])
    
    try:
        await api.authenticate()
    except Exception as err:
        await api.close()
        raise ConfigEntryNotReady from err

    async def async_update_data():
        """Fetch data from API endpoint."""
        try:
            devices_data = await api.get_devices()
            if devices_data is None:
                raise UpdateFailed("No data received from API")
                
            processed_data = {"content": devices_data.get("content", [])}
            coordinator.note_device_list(
                {d["serialNumber"] for d in processed_data["content"]}
            )
            
            # Fetch sensor data for each device
            for device in processed_data["content"]:
                serial = device["serialNumber"]
                mac_address = device.get("macAddress", "")
                device_model = device.get("subProduct", {}).get("name", "Unknown Model")
                
                _LOGGER.debug(f"Processing device {serial} ({device_model})")
                
                # Ensure all required fields exist with defaults
                device["fanspeed"] = device.get("fanspeed", "1")
                device["pecoFilter"] = device.get("pecoFilter", "0")
                device["mode"] = device.get("mode", "manual")
                device["online"] = device.get("online", "false")

                # Kept on the coordinator at once: this clears the pending
                # commands the report shows, and entities read it before the
                # rest of this poll is published.
                coordinator.note_report(serial, device)
                
                # Only fetch sensor data for supported models
                sensor_data = None
                if device_model not in ["Molekule Air", "Unknown Model"]:
                    try:
                        sensor_data = await api.get_sensor_data(serial)
                    except Exception as err:
                        _LOGGER.warning(f"Failed to get sensor data for {serial}: {err}")
                
                if sensor_data:
                    processed_data[serial] = sensor_data
                else:
                    # Provide empty sensor data structure for models without sensors
                    processed_data[serial] = {
                        "PM2_5": None,
                        "PM10": None,
                        "RH": None,
                        "TVOC": None,
                        "CO2": None,
                    }
                
                # Build every field before creating the DeviceInfo. Core 2026.12
                # made device infos dataclasses and deprecated reading or
                # changing them as dicts (device_info["identifiers"]), which
                # logged a warning on every start.
                identifiers = {(DOMAIN, serial)}
                extra = {}
                if mac_address:
                    identifiers.add((DOMAIN, mac_address))
                    extra["connections"] = {("mac", mac_address)}
                device_info = DeviceInfo(
                    identifiers=identifiers,
                    name=device.get("name", f"Molekule {serial}"),
                    manufacturer=MANUFACTURER,
                    model=device_model,
                    sw_version=device.get("firmwareVersion", "Unknown"),
                    **extra,
                )

                processed_data[serial]["device_info"] = device_info
            
            return processed_data

        # Let cancellation and our own UpdateFailed pass through untouched.
        # Before this fix asyncio wasn't imported, so evaluating this clause
        # raised NameError whenever the Molekule cloud returned an error (a 504,
        # for example). Re-wrapping UpdateFailed below would also log a full
        # traceback for an ordinary cloud outage.
        except (asyncio.CancelledError, UpdateFailed):
            raise
        except Exception as err:
            _LOGGER.error(f"Error communicating with API: {err}", exc_info=True)
            raise UpdateFailed(f"Error communicating with API: {err}")

    # Clamped: options saved before the form had an upper bound may hold any
    # number, and timedelta() raises for a huge one, so setup would fail.
    refresh_rate = min(
        max(int(entry.options.get(CONF_REFRESH_RATE, CONF_REFRESH_RATE_DEFAULT)), 30),
        86400,
    )
    coordinator = MolekuleCoordinator(
        hass,
        _LOGGER,
        config_entry=entry,
        name="molekule_devices",
        update_method=async_update_data,
        update_interval=timedelta(seconds=refresh_rate),
    )

    # Fetch initial data so we have data when entities subscribe.
    # If this first refresh fails, Home Assistant retries the whole setup later
    # and builds a new MolekuleApi each time. Close this one first so the failed
    # attempts don't leave HTTP sessions and executor threads behind.
    try:
        await coordinator.async_config_entry_first_refresh()
    except BaseException:
        await api.close()
        raise

    hass.data[DOMAIN][entry.entry_id] = {
        "api": api,
        "coordinator": coordinator,
    }

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(entry.add_update_listener(update_listener))

    return True

async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        data = hass.data[DOMAIN].pop(entry.entry_id)
        api = data["api"]
        await api.close()

    return unload_ok

async def update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Update listener."""
    await hass.config_entries.async_reload(entry.entry_id)
