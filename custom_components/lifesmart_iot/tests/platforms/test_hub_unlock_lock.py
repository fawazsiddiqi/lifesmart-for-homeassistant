"""Fork addition: C200 lock opened through its hub AI, plus doorbell and alarms."""

from datetime import timedelta

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.lifesmart_iot.core.client.protocol import LifeSmartPacketFactory
from custom_components.lifesmart_iot.core.const import DOMAIN
from custom_components.lifesmart_iot.core.helpers import push_signal, refresh_signal
from custom_components.lifesmart_iot.hub_unlock_lock import is_locked, unlock_ai
from ..utils.helpers import create_mock_hub

AGT, ME, AI = "AzMAAPADjQ__w/me", "6b7b", "AI1768483799"
PREFIX = "sl_lk_dj_azmaapadjq__wme_6b7b"


@pytest.fixture
async def lock_setup(hass, mock_config_entry, mock_client, mock_hub_class):
    device = {
        "agt": AGT,
        "me": ME,
        "devtype": "SL_LK_DJ",
        "name": "Front Door",
        "data": {
            "BAT": {"val": 85},
            "ALM": {"type": 0, "val": 0},
            "EVTLO": {"type": 94, "val": 0},
            "EVTBELL": {"type": 1, "val": 0},
            "P1": {"valtag": f"/ai/{AGT}/ai/{AI}"},
        },
    }
    mock_client.async_set_scene.return_value = 0
    mock_hub_class.return_value = create_mock_hub([device], mock_client)
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    def entity_id(domain, key):
        registry = er.async_get(hass)
        found = registry.async_get_entity_id(domain, DOMAIN, f"{PREFIX}_{key}")
        assert found, key
        return found

    async def push(io_key, **io):
        signal = push_signal(mock_config_entry.entry_id, f"{PREFIX}_{io_key.lower()}")
        async_dispatcher_send(hass, signal, io)
        await hass.async_block_till_done()

    yield entity_id, push, mock_client, mock_config_entry
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)


async def _unlock(hass, entity_id):
    await hass.services.async_call(
        "lock", "unlock", {"entity_id": entity_id}, blocking=True
    )


async def _advance(hass, seconds):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()


async def test_unlock_cycle(hass, lock_setup):
    entity_id, push, client, _ = lock_setup
    lock = entity_id("lock", "evtlo")
    assert hass.states.get(lock).state == "locked"
    assert hass.states.get(lock).name == "Front Door"

    await _unlock(hass, lock)
    client.async_set_scene.assert_awaited_once_with(AGT, AI)
    assert hass.states.get(lock).state == "unlocking"

    await push("EVTLO", type=95, val=0x7001)
    assert hass.states.get(lock).state == "unlocked"
    await push("EVTLO", type=94, val=0)
    assert hass.states.get(lock).state == "locked"


async def test_unlock_timeout_and_failure_return_to_locked(hass, lock_setup):
    entity_id, _, client, _ = lock_setup
    lock = entity_id("lock", "evtlo")
    await _unlock(hass, lock)
    await _advance(hass, 16)
    assert hass.states.get(lock).state == "locked"

    client.async_set_scene.side_effect = HomeAssistantError("rejected")
    with pytest.raises(HomeAssistantError):
        await _unlock(hass, lock)
    assert hass.states.get(lock).state == "locked"


async def test_lock_command_is_refused(hass, lock_setup):
    entity_id, _, client, _ = lock_setup
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "lock", "lock", {"entity_id": entity_id("lock", "evtlo")}, blocking=True
        )
    client.async_set_scene.assert_not_awaited()


async def test_doorbell_pulses_only_on_push(hass, lock_setup):
    entity_id, push, _, entry = lock_setup
    bell = entity_id("binary_sensor", "evtbell_doorbell")
    async_dispatcher_send(hass, refresh_signal(entry.entry_id))
    await hass.async_block_till_done()
    assert hass.states.get(bell).state == "off"

    for _ in range(2):  # a second ring must be a new off -> on change
        await push("EVTBELL", type=1, val=0)
        assert hass.states.get(bell).state == "on"
        await _advance(hass, 6)
        assert hass.states.get(bell).state == "off"


@pytest.mark.parametrize(
    "suffix, bit", [("duress", 1), ("tamper", 2), ("intrusion", 8)]
)
async def test_alarm_bits(hass, lock_setup, suffix, bit):
    entity_id, push, _, _ = lock_setup
    alarm = entity_id("binary_sensor", f"alm_{suffix}")
    assert hass.states.get(alarm).attributes["device_class"] == "opening"
    await push("ALM", type=1, val=1 << bit)
    assert hass.states.get(alarm).state == "on"
    await push("ALM", type=1, val=1 << 4)  # low battery only
    assert hass.states.get(alarm).state == "off"


def test_parsing():
    assert is_locked({"type": 95, "val": 0xF000})  # method 15 = error
    assert is_locked({})
    evtlo = {"EVTLO": {}}
    assert unlock_ai({"data": {**evtlo, "P1": {"valtag": ""}}}) is None
    assert unlock_ai({"data": evtlo}) is None
    assert unlock_ai({"data": {"P1": {"valtag": f"/ai/x/ai/{AI}"}}}) is None


def test_unlock_packet_matches_the_one_that_opened_a_real_c200():
    """Key 0x0d is "id"; spelling it "cron_name" makes the hub reject the command."""
    packet = LifeSmartPacketFactory("AzTEST/me").build_set_scene_packet("AI123")
    assert packet.hex() == (
        "474c30300000000000360311045f73656c040213030313020414031304120113"
        "0d11054149313233130a110c417a544553542f6d652f61691309110452756e41"
    )
