"""Fork addition: door locks that the hub can open (tested with a C200, SL_LK_DJ).

Upstream treats locks as read-only. The LifeSmart app's remote unlock is a hub AI
linked in the valtag of the lock's P1 IO; running that AI opens the door. Locks with
such an AI get a lock entity plus the doorbell and alarm sensors HomeKit uses.
Unique IDs match the v2026.05 fork, so entity IDs and HomeKit pairings carry over.
"""

from collections.abc import Callable
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.components.lock import LockEntity
from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later

from .core.const import DEVICE_DATA_KEY
from .core.hub import LifeSmartConfigEntry
from .core.log_redaction import get_logger
from .entity import LifeSmartDeviceEntity, LifeSmartEntityDescription, LifeSmartIO

_LOGGER = get_logger(__name__)

# The lock usually reports opening within ~3 s; give up so HomeKit does not hang.
UNLOCK_TIMEOUT_SECONDS = 15
# The lock reports a ring but no release, so each ring is a short pulse.
DOORBELL_PULSE_SECONDS = 5


def unlock_ai(device: dict[str, Any]) -> str | None:
    """Return the id of the hub AI that opens this lock, if it has one."""
    data = device.get(DEVICE_DATA_KEY, {})
    valtag = data.get("P1", {}).get("valtag")
    if "EVTLO" in data and isinstance(valtag, str) and "/ai/" in valtag:
        return valtag.rstrip("/").rsplit("/", 1)[-1]
    return None


def is_locked(io: dict[str, Any]) -> bool:
    """type%2==1 means open; method 15 is an error report, not an unlock."""
    opened = io.get("type", 0) & 1 == 1
    errored = (io.get("val", 0) >> 12) & 0xF == 15
    return not opened or errored


def _alarm(name: str, suffix: str, bit: int) -> tuple:
    return (
        "ALM",
        suffix,
        name,
        BinarySensorDeviceClass.OPENING,  # HomeKit has no tamper/safety sensor
        lambda io: bool(io.get("val", 0) >> bit & 1),
    )


# (source IO, unique ID suffix, name, device class, is triggered)
LOCK_EVENT_SENSORS = (
    ("EVTBELL", "doorbell", "Doorbell", None, lambda io: io.get("type", 0) & 1 == 1),
    _alarm("Duress Alarm", "duress", 1),
    _alarm("Tamper Alarm", "tamper", 2),
    _alarm("Intrusion Alarm", "intrusion", 8),
)


def _description(key: str, io_key: str) -> LifeSmartEntityDescription:
    return LifeSmartEntityDescription(
        key=key, ios={io_key: LifeSmartIO(key=io_key, processor_type="direct_value")}
    )


def build_locks(entry: LifeSmartConfigEntry) -> list["HubUnlockLock"]:
    return [
        HubUnlockLock(entry, device, config.model, _description("EVTLO", "EVTLO"))
        for device, config in entry.runtime_data.resolved_devices
        if unlock_ai(device)
    ]


def build_event_sensors(entry: LifeSmartConfigEntry) -> list["LockEventSensor"]:
    return [
        LockEventSensor(entry, device, config.model, *spec)
        for device, config in entry.runtime_data.resolved_devices
        if unlock_ai(device)
        for spec in LOCK_EVENT_SENSORS
        if spec[0] in device[DEVICE_DATA_KEY]
    ]


class HubUnlockLock(LifeSmartDeviceEntity, LockEntity):
    """Door lock opened by running its hub AI. It relocks by itself."""

    _attr_name = None
    _unlock_ai: str | None = None
    _cancel_timeout: CALLBACK_TYPE | None = None

    def _update_from_device(self, device: dict[str, Any]) -> None:
        self._unlock_ai = unlock_ai(device)
        io = device.get(DEVICE_DATA_KEY, {}).get("EVTLO")
        self._attr_is_locked = None if io is None else is_locked(io)

    def _update_from_push(self, io_key: str, io: dict[str, Any]) -> None:
        self._stop_unlocking()
        self._attr_is_locked = is_locked(io)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._stop_unlocking)

    @callback
    def _stop_unlocking(self) -> None:
        self._attr_is_unlocking = False
        if self._cancel_timeout:
            self._cancel_timeout()
            self._cancel_timeout = None

    @callback
    def _unlock_timed_out(self, _now) -> None:
        self._cancel_timeout = None
        _LOGGER.warning(
            "%s did not report opening within %ss of unlock",
            self.entity_id,
            UNLOCK_TIMEOUT_SECONDS,
        )
        self._stop_unlocking()
        self.async_write_ha_state()

    async def async_unlock(self, **kwargs: Any) -> None:
        if not self._unlock_ai:
            raise HomeAssistantError(
                f"{self.entity_id} has no unlock automation linked on the hub"
            )
        # Enter "unlocking" before sending, so a failed send still ends in a state
        # change: HomeKit resets its target state only when the HA state changes.
        self._stop_unlocking()
        self._attr_is_unlocking = True
        self._cancel_timeout = async_call_later(
            self.hass, UNLOCK_TIMEOUT_SECONDS, self._unlock_timed_out
        )
        self.async_write_ha_state()
        try:
            await self._async_run(
                self._client.async_set_scene(self._agt, self._unlock_ai)
            )
        except Exception:
            self._stop_unlocking()
            self.async_write_ha_state()
            raise

    async def async_lock(self, **kwargs: Any) -> None:
        raise HomeAssistantError(f"{self.entity_id} locks automatically")


class LockEventSensor(LifeSmartDeviceEntity, BinarySensorEntity):
    """Doorbell pulse, or a single alarm bit, derived from a lock IO."""

    _cancel_pulse: CALLBACK_TYPE | None = None

    def __init__(
        self,
        entry: LifeSmartConfigEntry,
        device: dict[str, Any],
        model: str,
        io_key: str,
        suffix: str,
        name: str,
        device_class: BinarySensorDeviceClass | None,
        triggered: Callable[[dict[str, Any]], bool],
    ) -> None:
        self._io_key = io_key
        self._triggered = triggered
        self._pulse = io_key == "EVTBELL"
        self._attr_name = name
        self._attr_device_class = device_class
        self._attr_is_on = False
        description = _description(f"{io_key}_{suffix}", io_key)
        super().__init__(entry, device, model, description)

    def _update_from_device(self, device: dict[str, Any]) -> None:
        # A table refresh repeats the last ring; only a push is a new one.
        if not self._pulse:
            io = device.get(DEVICE_DATA_KEY, {}).get(self._io_key)
            self._attr_is_on = None if io is None else self._triggered(io)

    def _update_from_push(self, io_key: str, io: dict[str, Any]) -> None:
        triggered = self._triggered(io)
        if self._pulse:
            if not triggered:
                return
            self._stop_pulse()
            self._cancel_pulse = async_call_later(
                self.hass, DOORBELL_PULSE_SECONDS, self._end_pulse
            )
        self._attr_is_on = triggered

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._stop_pulse)

    @callback
    def _stop_pulse(self) -> None:
        if self._cancel_pulse:
            self._cancel_pulse()
            self._cancel_pulse = None

    @callback
    def _end_pulse(self, _now) -> None:
        self._cancel_pulse = None
        self._attr_is_on = False
        self.async_write_ha_state()
