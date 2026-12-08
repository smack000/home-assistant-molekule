"""Coordinator for Molekule: polls the cloud and sends commands in order.

The cloud accepting a command means it was queued, not done: the purifier reports
the change a poll or more later. Until then each command stays pending here, on the
coordinator, so every entity shows the commanded state, and a second press (a
toggle) reverses the first instead of repeating it.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import logging
from typing import Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

# A pending command is dropped this long after the device's newest command, and the
# device is read again. A report that never shows a command must not hide the real
# state forever.
PENDING_WINDOW = 300
# Reads after a command, in seconds after the cloud accepted it.
FOLLOW_UP_DELAYS = (5, 30, 90)

POWER = "power"
SPEED = "speed"
AUTO = "auto"


@dataclass(eq=False)
class Command:
    """One command for one purifier. Compared by identity: two presses are two."""

    kind: str  # POWER, SPEED or AUTO
    value: Any  # bool for POWER, int for SPEED, the silent flag for AUTO
    created: float = 0.0
    sent: bool = False

    def apply(self, state: dict[str, Any]) -> None:
        """Change a device report to show this command done."""
        if self.kind == POWER:
            if not self.value:
                state["mode"] = "off"
            elif state.get("mode") == "off":
                # Whether it comes back in auto is not known; it is on.
                state["mode"] = "manual"
        elif self.kind == SPEED:
            state["fanspeed"] = str(self.value)
            if state.get("mode") == "smart":
                state["mode"] = "manual"
        elif self.kind == AUTO and state.get("mode") != "off":
            # Whether auto mode also turns an off purifier on is not known.
            state["mode"] = "smart"

    def shown_by(self, report: dict[str, Any]) -> bool:
        """Whether a report shows this command done."""
        mode = report.get("mode")
        if self.kind == POWER:
            return (mode != "off") if self.value else (mode == "off")
        if self.kind == SPEED:
            return str(report.get("fanspeed")) == str(self.value) and mode != "smart"
        return mode == "smart"



class CommandFailed(HomeAssistantError):
    """A command was refused or not sent."""


class MolekuleCoordinator(DataUpdateCoordinator):
    """Polls every purifier on the account and keeps their pending commands."""

    def __init__(self, hass: HomeAssistant, *args: Any, **kwargs: Any) -> None:
        super().__init__(hass, *args, **kwargs)
        # The newest report of each purifier, kept as soon as a poll reads it, so
        # entities never see pending commands cleared against data not yet published.
        self.reports: dict[str, dict[str, Any]] = {}
        self._pending: dict[str, list[Command]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._windows: dict[str, CALLBACK_TYPE] = {}
        self._follow_ups: list[CALLBACK_TYPE] = []
        self._shut_down = False

    # ------------------------------------------------------------------ state

    def report(self, serial: str) -> dict[str, Any] | None:
        """The newest report of a purifier, with nothing pending applied."""
        if serial in self.reports:
            return self.reports[serial]
        if not self.data:
            return None
        return next(
            (d for d in self.data.get("content", []) if d.get("serialNumber") == serial),
            None,
        )

    def device_state(self, serial: str) -> dict[str, Any] | None:
        """The newest report with every pending command applied, oldest first."""
        return self._state_before(serial, None)

    def _state_before(self, serial: str, stop: Command | None) -> dict[str, Any] | None:
        report = self.report(serial)
        if report is None:
            return None
        state = dict(report)
        for command in self._pending.get(serial, []):
            if command is stop:
                break
            command.apply(state)
        return state

    @callback
    def note_device_list(self, serials: set[str]) -> None:
        """Forget purifiers the account no longer lists, so their entities go unavailable."""
        for serial in set(self.reports) - serials:
            del self.reports[serial]
            self._pending.pop(serial, None)
            self._reschedule_window(serial)

    @callback
    def note_report(self, serial: str, report: dict[str, Any]) -> None:
        """Keep a report the poll just read, and clear the commands it shows.

        Only the leading commands, oldest first, and only ones the cloud already
        accepted: a report from before an on-then-off shows "on" but must not clear
        the off, which is still behind the on in the queue.
        """
        self.reports[serial] = report
        pending = self._pending.get(serial)
        while pending and pending[0].sent and pending[0].shown_by(report):
            pending.pop(0)
        # Clearing leading commands leaves the newest one, so the window only
        # changes when nothing is left.
        if not pending:
            self._reschedule_window(serial)

    # --------------------------------------------------------------- commands

    async def async_command(
        self,
        serial: str,
        steps: list[Command],
        send: Callable[[Command], Awaitable[bool]],
    ) -> None:
        """Send one call's commands to one purifier, in order, after earlier calls.

        The commands are recorded and shown before the lock is taken. What to send
        is decided under the lock: a power-on is skipped when the purifier is
        already on once the earlier commands have gone out or been refused.
        """
        if not steps:
            return
        now = self.hass.loop.time()
        queue = self._pending.setdefault(serial, [])
        for step in steps:
            step.created = now
            queue.append(step)
        self._reschedule_window(serial)
        self.async_update_listeners()

        accepted: list[Command] = []
        attempted = False
        try:
            async with self._locks.setdefault(serial, asyncio.Lock()):
                for step in steps:
                    if step.kind == POWER and step.value:
                        before = self._state_before(serial, step)
                        if before is not None and before.get("mode") != "off":
                            self._remove(serial, step)
                            continue
                    attempted = True
                    if not await send(step):
                        raise CommandFailed(self._refused_message(step, accepted))
                    step.sent = True
                    # The window runs from acceptance, not from the ask.
                    step.created = self.hass.loop.time()
                    self._reschedule_window(serial)
                    accepted.append(step)
        except BaseException:
            # Remove only what was refused or never sent. A command the cloud
            # accepted stays pending until a report shows it or the window ends.
            for step in steps:
                if not step.sent:
                    self._remove(serial, step)
            self.async_update_listeners()
            # A refusal can be a timeout the cloud acted on, and a cancelled
            # request may have arrived: read back either way.
            if attempted:
                self._schedule_follow_ups()
            raise
        if accepted:
            self._schedule_follow_ups()

    @staticmethod
    def _refused_message(step: Command, accepted: list[Command]) -> str:
        what = {
            POWER: "turn on" if step.value else "turn off",
            SPEED: "set the fan speed",
            AUTO: "turn on auto mode",
        }[step.kind]
        if any(a.kind == POWER and a.value for a in accepted):
            return f"Molekule turned the purifier on but did not accept the command to {what}"
        return f"Molekule did not accept the command to {what}"

    @callback
    def _remove(self, serial: str, command: Command) -> None:
        pending = self._pending.get(serial, [])
        pending[:] = [c for c in pending if c is not command]
        self._reschedule_window(serial)

    # ----------------------------------------------------------------- timers

    @callback
    def _reschedule_window(self, serial: str) -> None:
        """The window ends PENDING_WINDOW after the newest remaining command."""
        if cancel := self._windows.pop(serial, None):
            cancel()
        pending = self._pending.get(serial)
        if not pending:
            self._pending.pop(serial, None)
            return
        # Only accepted commands: an unsent one gets its window when the cloud
        # accepts it. Counting it re-armed a window that had already ended, and
        # the cloud was polled back to back while a slow send was out.
        sent = [c for c in pending if c.sent]
        if self._shut_down or not sent:
            return
        newest = max(c.created for c in sent)
        delay = max(newest + PENDING_WINDOW - self.hass.loop.time(), 0)

        @callback
        def _expire(_now: Any) -> None:
            self._windows.pop(serial, None)
            # Commands still waiting for the lock belong to a running call; it
            # removes them itself if they are not sent.
            expired = [c for c in self._pending.get(serial, []) if c.sent]
            if self.config_entry is not None:
                self.config_entry.async_create_background_task(
                    self.hass, self._end_window(serial, expired), "molekule window refresh"
                )

        self._windows[serial] = async_call_later(self.hass, delay, _expire)

    async def _end_window(self, serial: str, expired: list[Command]) -> None:
        """Read the purifier, then drop the expired commands the report did not show.

        Read first: dropping first published the report from before the command
        for a moment (off, on, off), and automations saw changes that never happened.
        """
        await self.async_refresh()
        queue = self._pending.get(serial, [])
        queue[:] = [c for c in queue if not any(c is e for e in expired)]
        self._reschedule_window(serial)
        self.async_update_listeners()

    @callback
    def _schedule_follow_ups(self) -> None:
        if self._shut_down:
            return
        for cancel in self._follow_ups:
            cancel()

        @callback
        def _poll(_now: Any) -> None:
            if self.config_entry is not None:
                self.config_entry.async_create_background_task(
                    self.hass, self.async_request_refresh(), "molekule follow-up"
                )

        self._follow_ups = [async_call_later(self.hass, d, _poll) for d in FOLLOW_UP_DELAYS]

    async def async_shutdown(self) -> None:
        """Cancel the timers."""
        self._shut_down = True
        for cancel in [*self._follow_ups, *self._windows.values()]:
            cancel()
        self._follow_ups = []
        self._windows = {}
        await super().async_shutdown()
