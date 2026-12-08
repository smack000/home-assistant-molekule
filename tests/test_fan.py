"""Fan commands: pending state, order, failures, speed mapping."""
import asyncio
from datetime import timedelta

import pytest
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from .conftest import FAN, device


async def call(hass, service, **data):
    await hass.services.async_call("fan", service, {"entity_id": FAN, **data}, blocking=True)


def coordinator(hass, entry):
    return hass.data["molekule"][entry.entry_id]["coordinator"]


def start(hass, service, **data):
    return hass.async_create_task(call(hass, service, **data))


async def test_accepted_command_shows_until_reported(hass, make_entry):
    entry, api = await make_entry([device(mode="manual", fanspeed="2")])
    await call(hass, "set_percentage", percentage=100)
    assert api.commands == [("speed", 6)]
    assert hass.states.get(FAN).attributes["percentage"] == 100
    await coordinator(hass, entry).async_refresh()  # not reported yet
    assert hass.states.get(FAN).attributes["percentage"] == 100


async def test_second_toggle_reverses_the_first(hass, make_entry):
    entry, api = await make_entry([device(mode="manual")])
    await call(hass, "toggle")
    assert hass.states.get(FAN).state == "off"
    await call(hass, "toggle")
    assert api.commands == [("power", False), ("power", True), ("speed", 1)]
    assert hass.states.get(FAN).state == "on"


async def test_report_before_off_then_on_clears_neither(hass, make_entry):
    """The report from before off-then-on shows on; it must not clear the on."""
    entry, api = await make_entry([device(mode="manual")])
    await call(hass, "turn_off")
    await call(hass, "turn_on")
    coord = coordinator(hass, entry)
    await coord.async_refresh()  # the purifier has done neither yet: still on
    assert hass.states.get(FAN).state == "on"
    api.report(mode="off")  # it has done the off
    await coord.async_refresh()
    assert hass.states.get(FAN).state == "on"  # the on is still pending
    api.report(mode="off")  # a second report still shows off: the on stays
    await coord.async_refresh()
    assert hass.states.get(FAN).state == "on"
    api.report(mode="manual", fanspeed="1")
    await coord.async_refresh()
    assert hass.states.get(FAN).state == "on"
    assert not coord._pending


async def test_window_ends_and_device_is_read_again(hass, make_entry):
    # An hour between regular polls, so only the window's own read counts.
    entry, api = await make_entry([device(mode="manual")], options={"conf_refresh_rate": 3600})
    await call(hass, "turn_off")
    assert hass.states.get(FAN).state == "off"
    now = dt_util.utcnow()
    async_fire_time_changed(hass, now + timedelta(seconds=100))  # follow-ups done
    await hass.async_block_till_done()
    # and the refresh debouncer's held-back read
    async_fire_time_changed(hass, now + timedelta(seconds=200))
    await hass.async_block_till_done()
    assert hass.states.get(FAN).state == "off"  # still pending
    polls = api.polls
    async_fire_time_changed(hass, now + timedelta(seconds=301))
    await hass.async_block_till_done()
    # Never reported: after the window the real state shows again, read afresh.
    assert hass.states.get(FAN).state == "on"
    assert api.polls == polls + 1


async def test_off_then_on_sends_both(hass, make_entry):
    entry, api = await make_entry([device(mode="manual")])
    await call(hass, "turn_off")
    await call(hass, "turn_on")
    assert api.commands == [("power", False), ("power", True), ("speed", 1)]
    assert hass.states.get(FAN).state == "on"


async def test_turn_on_when_on_sets_the_lowest_speed(hass, make_entry):
    """No speed given: the lowest speed, as before (kept by choice); no power-on."""
    entry, api = await make_entry([device(mode="smart", fanspeed="4")])
    await call(hass, "turn_on")
    assert api.commands == [("speed", 1)]
    assert hass.states.get(FAN).attributes["preset_mode"] == "manual"


async def test_turn_on_from_off(hass, make_entry):
    entry, api = await make_entry([device(mode="off", fanspeed="4")])
    await call(hass, "turn_on")
    assert api.commands == [("power", True), ("speed", 1)]
    assert hass.states.get(FAN).state == "on"


async def test_preset_manual_keeps_speed(hass, make_entry):
    entry, api = await make_entry([device(mode="manual", fanspeed="5")])
    await call(hass, "set_preset_mode", preset_mode="manual")
    assert api.commands == []
    entry2_api = api
    entry2_api.report(mode="smart", fanspeed="4")
    await coordinator(hass, entry).async_refresh()
    await call(hass, "set_preset_mode", preset_mode="manual")
    assert api.commands == [("speed", 4)]
    assert hass.states.get(FAN).attributes["preset_mode"] == "manual"


@pytest.mark.parametrize(
    ("model", "pct", "sent"),
    [
        ("Molekule Air", 1, 1),
        ("Molekule Air", 16, 1),
        ("Molekule Air", 34, 2),
        ("Molekule Air", 100, 3),
        ("Molekule Air Pro", 1, 1),
        ("Molekule Air Pro", 75, 5),
        ("Molekule Air Pro", 100, 6),
    ],
)
async def test_percentage_to_speed(hass, make_entry, model, pct, sent):
    entry, api = await make_entry([device(model=model, mode="manual", fanspeed="2")])
    await call(hass, "set_percentage", percentage=pct)
    assert api.commands == [("speed", sent)]


async def test_commands_go_out_in_order(hass, make_entry):
    """turn_on's speed is in flight when turn_off is called: off goes last."""
    entry, api = await make_entry([device(mode="off", fanspeed="2")])
    api.hold = {"speed": asyncio.Event()}
    on = start(hass, "turn_on", percentage=100)
    async with asyncio.timeout(5):
        await api.started.wait()
    off = start(hass, "turn_off")
    await asyncio.sleep(0)
    assert hass.states.get(FAN).state == "off"  # shown before it is sent
    api.hold["speed"].set()
    async with asyncio.timeout(5):
        await asyncio.gather(on, off)
    assert api.commands == [("power", True), ("speed", 6), ("power", False)]
    assert hass.states.get(FAN).state == "off"


async def test_power_on_decided_after_earlier_commands(hass, make_entry):
    """Off is refused while turn_on waits: the purifier is on, so no power-on."""
    entry, api = await make_entry([device(mode="manual")])
    api.hold = {"power": asyncio.Event()}
    api.refuse = {"power"}
    off = start(hass, "turn_off")
    async with asyncio.timeout(5):
        await api.started.wait()
    on = start(hass, "turn_on")
    await asyncio.sleep(0)
    api.hold["power"].set()
    async with asyncio.timeout(5):
        results = await asyncio.gather(off, on, return_exceptions=True)
    assert isinstance(results[0], HomeAssistantError)
    assert results[1] is None
    assert api.commands == [("power", False), ("speed", 1)]
    assert hass.states.get(FAN).state == "on"


async def test_speed_refused_after_power_on(hass, make_entry):
    entry, api = await make_entry([device(mode="off", fanspeed="2")])
    api.refuse = {"speed"}
    with pytest.raises(HomeAssistantError, match="turned the purifier on"):
        await call(hass, "turn_on", percentage=100)
    assert api.commands == [("power", True), ("speed", 6)]
    state = hass.states.get(FAN)
    assert state.state == "on"  # the accepted power-on stays shown
    assert state.attributes["percentage"] == 33  # speed 2: the refused 6 is not shown


async def test_refused_command_is_not_shown(hass, make_entry):
    entry, api = await make_entry([device(mode="manual")])
    api.refuse = {"power"}
    with pytest.raises(HomeAssistantError, match="did not accept"):
        await call(hass, "turn_off")
    assert hass.states.get(FAN).state == "on"


async def test_cancel_keeps_accepted_and_drops_unsent(hass, make_entry):
    entry, api = await make_entry([device(mode="off", fanspeed="2")])
    api.hold = {"speed": asyncio.Event()}
    task = start(hass, "turn_on", percentage=100)
    async with asyncio.timeout(5):
        await api.started.wait()
    assert hass.states.get(FAN).attributes["percentage"] == 100
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    state = hass.states.get(FAN)
    assert state.state == "on"  # the power-on was accepted
    assert state.attributes["percentage"] == 33  # speed 2: the 6 never went out
    assert api.commands == [("power", True)]


async def test_follow_up_reads_after_a_command(hass, make_entry):
    entry, api = await make_entry([device(mode="manual")])
    await call(hass, "turn_off")
    polls = api.polls
    api.report()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
    await hass.async_block_till_done()
    assert api.polls == polls + 1
    assert not coordinator(hass, entry)._pending


async def test_unreadable_speed_and_unknown_model(hass, make_entry):
    entry, api = await make_entry([device(model="Molekule Air Mini+", fanspeed="5")])
    assert hass.states.get(FAN).attributes["percentage"] == 100
    api.report(fanspeed="")
    await coordinator(hass, entry).async_refresh()
    assert hass.states.get(FAN).attributes["percentage"] is None


async def test_removed_purifier_is_unavailable(hass, make_entry):
    entry, api = await make_entry([device()])
    api.reported = {}
    await coordinator(hass, entry).async_refresh()
    assert hass.states.get(FAN).state == "unavailable"


async def test_report_before_the_send_does_not_confirm_it(hass, make_entry):
    """A report read while the command waits to be sent cannot confirm it."""
    entry, api = await make_entry([device(mode="manual", fanspeed="2")])
    coord = coordinator(hass, entry)
    api.hold = {"speed": asyncio.Event()}
    task = start(hass, "set_percentage", percentage=50)  # speed 3
    async with asyncio.timeout(5):
        await api.started.wait()
    api.report(fanspeed="3")  # set at the unit before the command went out
    await coord.async_refresh()
    api.report(fanspeed="2")  # and back again
    api.hold["speed"].set()
    async with asyncio.timeout(5):
        await task
    await coord.async_refresh()  # a report that lags the command
    assert hass.states.get(FAN).attributes["percentage"] == 50


async def settle():
    for _ in range(50):
        await asyncio.sleep(0)


async def test_window_end_shows_no_stale_state(hass, make_entry):
    """The purifier did the off after the last follow-up; no poll saw it before the
    window ended. The fan must not flash on and back off."""
    entry, api = await make_entry([device(mode="manual")], options={"conf_refresh_rate": 3600})
    await call(hass, "turn_off")
    now = dt_util.utcnow()
    async_fire_time_changed(hass, now + timedelta(seconds=100))
    await hass.async_block_till_done()
    async_fire_time_changed(hass, now + timedelta(seconds=200))
    await hass.async_block_till_done()
    api.report()  # now reports off; nothing polls until the window ends
    seen = []
    async_track_state_change_event(
        hass, [FAN], callback(lambda e: seen.append(e.data["new_state"].state))
    )
    async_fire_time_changed(hass, now + timedelta(seconds=301))
    await hass.async_block_till_done()
    assert hass.states.get(FAN).state == "off"
    assert seen == []


async def test_command_accepted_after_the_window_still_expires(hass, make_entry):
    """Waiting for the lock when the window ends, accepted later, never reported."""
    entry, api = await make_entry(
        [device(mode="manual", fanspeed="2")], options={"conf_refresh_rate": 3600}
    )
    api.hold = {"power": asyncio.Event()}
    off = start(hass, "turn_off")
    async with asyncio.timeout(5):
        await api.started.wait()
    speed = start(hass, "set_percentage", percentage=100)
    await asyncio.sleep(0)
    now = dt_util.utcnow()
    async_fire_time_changed(hass, now + timedelta(seconds=301))
    await settle()
    api.hold["power"].set()
    async with asyncio.timeout(5):
        await asyncio.gather(off, speed)
    async_fire_time_changed(hass, now + timedelta(seconds=2000))
    await hass.async_block_till_done()
    assert not coordinator(hass, entry)._pending
    assert hass.states.get(FAN).state == "on"


async def test_no_timers_after_unload(hass, make_entry):
    entry, api = await make_entry([device(mode="manual")])
    coord = coordinator(hass, entry)
    api.hold = {"power": asyncio.Event()}
    off = start(hass, "turn_off")
    async with asyncio.timeout(5):
        await api.started.wait()
    await hass.config_entries.async_unload(entry.entry_id)
    api.hold["power"].set()
    async with asyncio.timeout(5):
        await asyncio.gather(off, return_exceptions=True)
    assert coord._follow_ups == []
    assert coord._windows == {}


async def test_cancel_in_flight_still_reads_back(hass, make_entry):
    """Cancelled while the request is out: the cloud may have it; read it back."""
    entry, api = await make_entry([device(mode="manual")], options={"conf_refresh_rate": 3600})
    api.hold = {"power": asyncio.Event()}
    task = start(hass, "turn_off")
    async with asyncio.timeout(5):
        await api.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    api.reported["SN1"]["mode"] = "off"  # the cloud did get it
    polls = api.polls
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=100))
    await hass.async_block_till_done()
    assert api.polls > polls
    assert hass.states.get(FAN).state == "off"


async def test_refused_command_is_still_read_back(hass, make_entry):
    """A refusal can be three timeouts the cloud acted on."""
    entry, api = await make_entry([device(mode="manual")], options={"conf_refresh_rate": 3600})
    api.refuse = {"power"}
    with pytest.raises(HomeAssistantError):
        await call(hass, "turn_off")
    api.reported["SN1"]["mode"] = "off"
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=100))
    await hass.async_block_till_done()
    assert hass.states.get(FAN).state == "off"


async def test_turn_on_at_zero_percent_turns_off(hass, make_entry):
    entry, api = await make_entry([device(mode="manual", fanspeed="2")])
    await call(hass, "turn_on", percentage=0)
    assert api.commands == [("power", False)]
    assert hass.states.get(FAN).state == "off"


async def test_auto_while_off_stays_off(hass, make_entry):
    entry, api = await make_entry([device(mode="off", fanspeed="2")])
    await call(hass, "set_preset_mode", preset_mode="auto")
    assert hass.states.get(FAN).state == "off"
