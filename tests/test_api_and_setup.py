"""MolekuleApi against a local aiohttp server (never the Molekule cloud), and setup."""
import asyncio
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from aiohttp import web
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import InvalidData

from custom_components.molekule import api as api_mod

from .conftest import FakeApi, device


@pytest.fixture
async def cloud(socket_enabled, aiohttp_server):
    calls = []
    behaviour = {"post": "204", "get_delay": 0}

    async def get_devices(request):
        calls.append("GET")
        await asyncio.sleep(behaviour["get_delay"])
        return web.json_response({"content": [device()]})

    async def post(request):
        calls.append("POST")
        mode = behaviour["post"]
        if mode == "200-empty":
            return web.Response(status=200)
        if mode == "200-text":
            return web.Response(status=200, text="OK")
        if mode == "drop":
            behaviour["post"] = "204"
            request.transport.close()
            await asyncio.sleep(0.01)
        return web.Response(status=204 if mode in ("204", "drop") else int(mode))

    app = web.Application()
    app.router.add_get("/users/me/devices/", get_devices)
    app.router.add_post("/users/me/devices/{serial}/actions/{action}", post)
    server = await aiohttp_server(app)
    with patch.object(api_mod, "API_URL", str(server.make_url("/users/me/devices/"))):
        client = api_mod.MolekuleApi("a@b.c", "pw")
        client._retry_delay = 0.01
        client.token = "tok"
        client.token_expiration = datetime.now() + timedelta(hours=1)
        yield client, calls, behaviour
        await client.close()


@pytest.mark.parametrize("reply", ["200-empty", "200-text"])
async def test_command_with_empty_or_text_reply_is_sent_once(cloud, reply):
    client, calls, behaviour = cloud
    behaviour["post"] = reply
    assert await client.set_power_status("SN1", False) is True
    assert calls.count("POST") == 1


async def test_retry_keeps_the_session_a_poll_is_using(cloud):
    client, calls, behaviour = cloud
    behaviour["post"] = "drop"
    behaviour["get_delay"] = 0.3
    poll = asyncio.create_task(client.get_devices())
    await asyncio.sleep(0.05)
    assert await client.set_power_status("SN1", True) is True
    async with asyncio.timeout(5):
        assert await poll is not None
    assert calls.count("GET") == 1


async def test_huge_saved_refresh_rate_still_loads(hass, make_entry):
    entry, api = await make_entry([device()], options={"conf_refresh_rate": 10**18})
    assert entry.state is ConfigEntryState.LOADED


async def test_options_refuse_refresh_rate_over_a_day(hass, make_entry):
    entry, api = await make_entry([device()])
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            flow["flow_id"], {"conf_refresh_rate": 86401, "conf_silent_auto": False}
        )


async def test_failed_login_in_flow_closes_the_api(hass):
    api = FakeApi([device()])

    async def refuse():
        raise RuntimeError("bad password")

    api.authenticate = refuse
    with patch("custom_components.molekule.config_flow.MolekuleApi", return_value=api):
        flow = await hass.config_entries.flow.async_init("molekule", context={"source": "user"})
        await hass.config_entries.flow.async_configure(
            flow["flow_id"], {"email": "x@y.z", "password": "p"}
        )
    assert api.closed
