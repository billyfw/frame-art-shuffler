"""Persist each display's upcoming overrides and run its next change on the house clock."""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.util import dt as dt_util

from .activity import log_activity
from .config_entry import get_global_tagsets, get_tv_config, list_tv_configs, update_tv_config
from .const import (
    CONF_ACTIVE_OVERRIDE_ID, CONF_ACTIVE_OVERRIDE_REFERENCE, CONF_OVERRIDE_EXPIRY_TIME, CONF_OVERRIDE_TAGSET,
    CONF_SCHEDULED_OVERRIDES, DOMAIN,
)
from .shuffle import async_shuffle_tv

def _instant(value: object, zone: ZoneInfo) -> datetime:
    """Resolve a house wall time unambiguously, or accept an instant with an offset."""
    try:
        when = datetime.fromisoformat(str(value))
        if when.tzinfo is not None:
            return when.astimezone(timezone.utc)
        candidates = {
            when.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc) for fold in (0, 1)
        }
        valid = [t for t in candidates if t.astimezone(zone).replace(tzinfo=None) == when]
    except (ValueError, OverflowError):
        raise ServiceValidationError("Choose a valid date and time.") from None
    if not valid:
        raise ServiceValidationError("That time is skipped when the clocks change. Choose another time.")
    if len(valid) > 1:
        raise ServiceValidationError("That time occurs twice when the clocks change. Choose another time or specify its UTC offset.")
    return valid[0]


def _end(start: datetime, minutes: object) -> datetime:
    try:
        if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or minutes <= 0:
            raise ValueError
        end = start + timedelta(minutes=minutes)
        if end <= start:
            raise ValueError
        return end
    except (OverflowError, ValueError):
        raise ServiceValidationError("Choose a positive duration within the calendar.") from None


class OverrideSchedule:
    """One boundary timer per display. Config entry data is authoritative at every wakeup."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.timers: dict[str, Callable[[], None]] = {}
        entry.async_on_unload(self._unload)

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.hass.config.time_zone)

    def _stamp(self, instant: datetime) -> str:
        return instant.astimezone(self.zone).strftime("%a %b %-d, %-I:%M %p %Z")

    def _end_stamp(self, instant: datetime) -> str:
        # An immediate override can expire partway through the minute offered in a date picker.
        stamp = self._stamp(instant)
        if instant.second or instant.microsecond:
            next_minute = instant.replace(second=0, microsecond=0) + timedelta(minutes=1)
            return f"{stamp} (choose {self._stamp(next_minute)} or later)"
        return stamp

    @callback
    def _unload(self) -> None:
        for cancel in self.timers.values():
            cancel()
        self.timers.clear()

    def _changed(self, tv_id: str) -> None:
        async_dispatcher_send(self.hass, f"{DOMAIN}_tagset_updated_{self.entry.entry_id}_{tv_id}")

    def _log(self, tv_id: str, event: str, message: str) -> None:
        log_activity(self.hass, self.entry.entry_id, tv_id, event, message)

    def _validate_name(self, name: str) -> None:
        if name not in get_global_tagsets(self.entry):
            raise ServiceValidationError(f"Tagset '{name}' not found")

    def _check_available(
        self, tv: dict, start: datetime, end: datetime, *,
        replacing: str | None = None, replace_immediate: bool = False,
    ) -> None:
        # Check and write in the same HA event-loop turn. Two clients cannot both book the gap.
        display = tv.get("name", "This display")
        active = tv.get(CONF_OVERRIDE_TAGSET)
        expiry = tv.get(CONF_OVERRIDE_EXPIRY_TIME)
        keep_active = tv.get(CONF_ACTIVE_OVERRIDE_ID) or not replace_immediate
        if active and expiry and keep_active:
            until = datetime.fromisoformat(expiry)
            if start < until:
                raise ServiceValidationError(f"{display} already has '{active}' until {self._end_stamp(until)}.")
        for item in tv.get(CONF_SCHEDULED_OVERRIDES, []):
            if item['id'] == replacing:
                continue
            booked_start = datetime.fromisoformat(item['starts_at'])
            booked_end = datetime.fromisoformat(item['ends_at'])
            if start < booked_end and booked_start < end:
                raise ServiceValidationError(
                    f"{display} already has '{item['name']}' from {self._stamp(booked_start)} to {self._end_stamp(booked_end)}."
                )

    def save(
        self, tv_id: str, name: str, starts_at: object, minutes: object,
        ends_at: object, schedule_id: str | None = None, reference: str | None = None,
    ) -> dict:
        self._validate_name(name)
        now = dt_util.utcnow()
        start = now if starts_at == "now" else _instant(starts_at, self.zone)
        if (ends_at is None) == (minutes is None):
            raise ServiceValidationError("Choose a duration or an end date.")
        end = _instant(ends_at, self.zone) if ends_at is not None else _end(start, minutes)
        if (starts_at != "now" and start <= now) or end <= start:
            raise ServiceValidationError("Choose a future start and an end after the start.")
        tv = get_tv_config(self.entry, tv_id)
        pending = tv.get(CONF_SCHEDULED_OVERRIDES, [])
        if reference is not None:
            try:
                reference = str(UUID(str(reference)))
            except ValueError:
                raise ServiceValidationError("The booking reference must be a UUID.") from None
        if schedule_id is not None:
            previous = next((item for item in pending if item["id"] == schedule_id), None)
            if previous is None or datetime.fromisoformat(previous["starts_at"]) <= now:
                raise ServiceValidationError("This override is no longer upcoming. Reopen this display's schedule.")
            if reference is not None and reference != previous.get("reference"):
                raise ServiceValidationError("This booking belongs to a different assignment.")
            reference = previous.get("reference")
        self._check_available(tv, start, end, replacing=schedule_id)
        booking = {
            "id": schedule_id or uuid4().hex,
            "name": name,
            "starts_at": start.isoformat(),
            "ends_at": end.isoformat(),
        }
        if reference is not None:
            booking["reference"] = reference
        updated = [item for item in pending if item["id"] != schedule_id]
        updated.append(booking)
        updated.sort(key=lambda item: item["starts_at"])
        update_tv_config(self.hass, self.entry, tv_id, {CONF_SCHEDULED_OVERRIDES: updated})
        self._log(tv_id, "tagset_override_scheduled", f"'{name}' scheduled from {self._stamp(start)} to {self._stamp(end)}")
        if starts_at == "now":
            self.reconcile(tv_id)
        else:
            self._arm(tv_id)
            self._changed(tv_id)
        return dict(booking)

    def cancel(self, tv_id: str, schedule_id: str, reference: str | None = None) -> None:
        tv = get_tv_config(self.entry, tv_id)
        if schedule_id and tv.get(CONF_ACTIVE_OVERRIDE_ID) == schedule_id:
            if reference is not None and reference != tv.get(CONF_ACTIVE_OVERRIDE_REFERENCE):
                raise ServiceValidationError("This booking belongs to a different assignment.")
            self.clear(tv_id)
            return
        pending = tv.get(CONF_SCHEDULED_OVERRIDES, [])
        item = next((i for i in pending if i['id'] == schedule_id), None)
        if not item:
            raise ServiceValidationError("This override is no longer on the schedule.")
        if reference is not None and reference != item.get("reference"):
            raise ServiceValidationError("This booking belongs to a different assignment.")
        remaining = [item for item in pending if item["id"] != schedule_id]
        update_tv_config(self.hass, self.entry, tv_id, {CONF_SCHEDULED_OVERRIDES: remaining})
        self._arm(tv_id)
        self._log(tv_id, "tagset_override_cancelled", f"Cancelled scheduled override '{item['name']}'")
        self._changed(tv_id)

    async def apply_now(self, tv_id: str, name: str, minutes: object) -> None:
        self._validate_name(name)
        start = dt_util.utcnow()
        end = _end(start, minutes)
        self._check_available(get_tv_config(self.entry, tv_id), start, end, replace_immediate=True)
        update_tv_config(self.hass, self.entry, tv_id, {
            CONF_OVERRIDE_TAGSET: name, CONF_OVERRIDE_EXPIRY_TIME: end.isoformat(), CONF_ACTIVE_OVERRIDE_ID: None,
            CONF_ACTIVE_OVERRIDE_REFERENCE: None,
        })
        self._arm(tv_id)
        self._log(tv_id, "tagset_override_applied", f"Override '{name}' applied for {minutes}m")
        self._changed(tv_id)
        await self._shuffle(tv_id, name)

    def clear(self, tv_id: str) -> None:
        name = get_tv_config(self.entry, tv_id).get(CONF_OVERRIDE_TAGSET)
        update_tv_config(self.hass, self.entry, tv_id, {
            CONF_OVERRIDE_TAGSET: None, CONF_OVERRIDE_EXPIRY_TIME: None, CONF_ACTIVE_OVERRIDE_ID: None,
            CONF_ACTIVE_OVERRIDE_REFERENCE: None,
        })
        self._arm(tv_id)
        if name:
            self._log(tv_id, "tagset_override_cleared", f"Override '{name}' cleared")
        self._changed(tv_id)

    async def _shuffle(self, tv_id: str, name: str) -> None:
        # The first pick follows the same rounds as subsequent override shuffles.
        log = self.hass.data[DOMAIN][self.entry.entry_id].get("display_log")
        history = await log.async_get_tagset_run(tv_id, name) if log else None
        tv = get_tv_config(self.entry, tv_id)
        if tv and tv.get(CONF_OVERRIDE_TAGSET) == name:
            await async_shuffle_tv(self.hass, self.entry, tv_id, reason="override", recent_images=None, round_history=history)

    def _arm(self, tv_id: str) -> None:
        cancel = self.timers.pop(tv_id, None)
        if cancel:
            cancel()
        tv = get_tv_config(self.entry, tv_id)
        times = []
        if tv.get(CONF_OVERRIDE_EXPIRY_TIME):
            times.append(datetime.fromisoformat(tv[CONF_OVERRIDE_EXPIRY_TIME]))
        if tv.get(CONF_SCHEDULED_OVERRIDES):
            times.append(datetime.fromisoformat(tv[CONF_SCHEDULED_OVERRIDES][0]['starts_at']))
        if times:
            @callback
            def wake(_now: datetime) -> None:
                # An old timer can already be queued when cancelled. Only its replacement owns the next change.
                if self.timers.get(tv_id) is armed:
                    self.reconcile(tv_id)

            armed = async_track_point_in_utc_time(self.hass, wake, min(times))
            self.timers[tv_id] = armed

    def reconcile(self, tv_id: str) -> None:
        tv = get_tv_config(self.entry, tv_id)
        if not tv:
            return
        now = dt_util.utcnow()
        expiry = tv.get(CONF_OVERRIDE_EXPIRY_TIME)
        updates = {}
        if expiry:
            try:
                expired = datetime.fromisoformat(expiry) <= now
            except (TypeError, ValueError):
                expired = True
            if expired:
                updates = {CONF_OVERRIDE_TAGSET: None, CONF_OVERRIDE_EXPIRY_TIME: None, CONF_ACTIVE_OVERRIDE_ID: None,
                           CONF_ACTIVE_OVERRIDE_REFERENCE: None}
                self._log(tv_id, "tagset_override_expired", f"Override '{tv.get(CONF_OVERRIDE_TAGSET)}' expired, reverted to selected tagset")

        pending = tv.get(CONF_SCHEDULED_OVERRIDES, [])
        future = []
        starting = None
        for item in pending:
            if datetime.fromisoformat(item['starts_at']) > now:
                future.append(item)
            elif now < datetime.fromisoformat(item['ends_at']):
                starting = item
        if len(future) != len(pending):
            updates[CONF_SCHEDULED_OVERRIDES] = future
        if starting:
            updates.update({
                CONF_OVERRIDE_TAGSET: starting["name"],
                CONF_OVERRIDE_EXPIRY_TIME: starting["ends_at"],
                CONF_ACTIVE_OVERRIDE_ID: starting["id"],
                CONF_ACTIVE_OVERRIDE_REFERENCE: starting.get("reference"),
            })
            self._log(tv_id, "tagset_override_applied", f"Scheduled override '{starting['name']}' started")
        if updates:
            update_tv_config(self.hass, self.entry, tv_id, updates)
            self._changed(tv_id)
        # Commit the transition and its original end before waiting on a display.
        self._arm(tv_id)
        if starting:
            self.entry.async_create_task(
                self.hass, self._shuffle(tv_id, starting["name"]), f"Start scheduled art on {tv_id}"
            )

    def restore(self) -> None:
        for tv_id in list_tv_configs(self.entry):
            self.reconcile(tv_id)
