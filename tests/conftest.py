"""Fixtures for the Molekule tests. Nothing here talks to the Molekule cloud."""
import asyncio
import copy
import sys
import types
from unittest.mock import patch

import pytest

# warrant does not import on current Python (its jose dependency imports
# collections.Mapping). The tests never log in, so a stand-in is enough.
_warrant = types.ModuleType("warrant")
_warrant.Cognito = object
sys.modules.setdefault("warrant", _warrant)

from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

import custom_components.molekule  # noqa: E402,F401  (import before hass changes sys.path)

DOMAIN = "molekule"
FAN = "fan.bedroom_fan"


def device(serial="SN1", name="Bedroom", model="Molekule Air Pro", mode="manual", fanspeed="3"):
    return {
        "serialNumber": serial,
        "name": name,
        "macAddress": f"AA:BB:CC:00:00:{serial[-1:]}1",
        "subProduct": {"name": model},
        "mode": mode,
        "fanspeed": fanspeed,
        "online": "true",
        "pecoFilter": "80",
        "firmwareVersion": "1.0",
    }


class FakeApi:
    """Stands in for MolekuleApi.

    The cloud accepts a command at once, but the device list only shows it when
    the test calls report(), as the real purifier reports a poll or more later.
    """

    def __init__(self, devices):
        self.reported = {d["serialNumber"]: d for d in devices}
        self.desired = copy.deepcopy(self.reported)
        self.commands = []  # in the order the cloud received them
        self.polls = 0
        self.refuse = set()  # command names the cloud refuses
        self.hold = {}  # command name -> asyncio.Event the command waits for
        self.started = asyncio.Event()  # set when a held command starts
        self.closed = False

    async def authenticate(self):
        return None

    async def close(self):
        self.closed = True

    async def get_devices(self):
        self.polls += 1
        return {"content": copy.deepcopy(list(self.reported.values()))}

    async def get_sensor_data(self, serial):
        return {"PM2_5": 1, "PM10": 1, "RH": 40, "TVOC": 1, "CO2": 500}

    def report(self, **changes):
        """The purifier reports what was commanded (or the given fields)."""
        if changes:
            for d in self.reported.values():
                d.update(changes)
        else:
            self.reported = copy.deepcopy(self.desired)

    async def _cmd(self, name, serial, value, apply):
        if name in self.hold:
            self.started.set()
            await self.hold[name].wait()
        self.commands.append((name, value))
        if name in self.refuse:
            return False
        apply(self.desired[serial])
        return True

    async def set_power_status(self, serial, status):
        def apply(d):
            d["mode"] = "manual" if status else "off"

        return await self._cmd("power", serial, status, apply)

    async def set_fan_speed(self, serial, speed):
        def apply(d):
            d["fanspeed"] = str(speed)
            if d["mode"] == "smart":
                d["mode"] = "manual"

        return await self._cmd("speed", serial, speed, apply)

    async def set_auto_mode(self, serial, auto, silent=False):
        def apply(d):
            d["mode"] = "smart"

        return await self._cmd("auto", serial, silent, apply)


@pytest.fixture(autouse=True)
def _enable(enable_custom_integrations):
    yield


@pytest.fixture
async def make_entry(hass):
    """Set up the integration on a FakeApi; unload it after the test."""
    entries = []

    async def _make(devices, options=None):
        api = FakeApi(devices)
        entry = MockConfigEntry(
            domain=DOMAIN,
            unique_id="a@b.c",
            options=options or {},
            data={"email": "a@b.c", "password": "pw"},
        )
        entry.add_to_hass(hass)
        with patch("custom_components.molekule.MolekuleApi", return_value=api):
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
        entries.append(entry)
        return entry, api

    yield _make
    for entry in entries:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
