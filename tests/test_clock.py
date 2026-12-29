"""Setting the scale's clock, reading its battery, and weigh-ins made while it is wrong."""

from __future__ import annotations

import asyncio
import json
import time
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.xiaomi_s400.const import EVENT_MEASUREMENT
from custom_components.xiaomi_s400.s400 import S400Session
from custom_components.xiaomi_s400.s400.miot import build_get_property, build_set_property, parse_message
from custom_components.xiaomi_s400.s400.offline import parse_records

from .fake_scale import FakeScale
from .test_integration import ADDRESS, TOKEN_HEX, _entry, no_bluetooth  # noqa: F401

COORD = "custom_components.xiaomi_s400.coordinator."
TOKEN = bytes.fromhex(TOKEN_HEX)


def record(ts: int, weight: int = 909, index: int = 7, user: int = 1, account: int = 1) -> str:
    return (
        f"{index},{account},{user},1,{weight},0,1,{ts},251,620,535,31,12,170,310,297,700,-10,-50,-40,11,1810,4,40,71,"
        "682,34,228,681,486,155,4890,4413"
    )


def test_property_messages() -> None:
    assert build_set_property(7, 2, 3, 5, 1796600000) == bytes.fromhex("0f20 0700 00 01 02 0300 0450") + (1796600000).to_bytes(4, "little")
    assert build_get_property(8, 12, 1) == bytes.fromhex("0920 0800 02 01 0c 0100")
    written = parse_message(bytes.fromhex("0b20 0700 01 01 02 0300 0000")).properties[0]
    assert (written.siid, written.piid, written.code) == (2, 3, 0)
    read = parse_message(bytes.fromhex("0e20 0800 03 01 0c 0100 0000 0110 01")).properties[0]
    assert (read.siid, read.piid, read.code, read.value) == (12, 1, 0, 1)
    refused = parse_message(bytes.fromhex("0b20 0800 03 01 0c 0100 fcff")).properties[0]
    assert (refused.code, refused.value) == (-4, None)
    assert parse_message(bytes.fromhex("0820 0800 03 01 0c 01")) is None


async def test_session_properties() -> None:
    scale = FakeScale(TOKEN)
    scale.battery = 2
    scale.stored = record(1790000000)
    session = S400Session(scale, TOKEN)
    await session.login()
    scale.send_csv("612,0")  # someone steps on meanwhile: must not get lost
    await session.sync_clock(1790000001)
    assert scale.clock == 1790000001
    assert await session.read_battery_level() == 2
    assert len(await session.request_offline_data()) == 1
    assert (await session.next_event(1)).weight_kg == 61.2
    scale.property_code = -4
    with pytest.raises(RuntimeError):
        await session.sync_clock(1790000002)
    scale.property_code = None
    with pytest.raises(TimeoutError):
        await session.read_battery_level(timeout=0.1)


async def setup(hass: HomeAssistant, persons=(("Dave", 1, "male"),), mode: str = "after"):
    entry = _entry(list(persons))
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, options={"mode": mode})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, entry.runtime_data


def connected(scale: FakeScale):
    scale.disconnect = AsyncMock()

    async def connect(*args, **kwargs):
        return scale

    p = [
        patch(COORD + "establish_connection", side_effect=connect),
        patch(COORD + "close_stale_connections_by_address", AsyncMock()),
        patch(COORD + "bluetooth.async_ble_device_from_address", return_value=object()),
    ]

    class All:
        def __enter__(self):
            for x in p:
                x.start()

        def __exit__(self, *_):
            for x in p:
                x.stop()

    return All()


def entity(hass: HomeAssistant, entry, key: str) -> str:
    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    return next(e.entity_id for e in entities if e.unique_id == f"{ADDRESS}_{key}")


async def press(hass: HomeAssistant, entry) -> None:
    await hass.services.async_call("button", "press", {"entity_id": entity(hass, entry, "sync_clock")}, blocking=True)


async def session_with(coordinator, scale: FakeScale) -> None:
    coordinator._read_due = 0.0
    with connected(scale):
        await asyncio.wait_for(coordinator._async_session(object()), 5)


@pytest.mark.parametrize("persons", [(), (("Dave", 1, "male"), ("Asia", 2, "female"))])
@pytest.mark.parametrize("mode", ["after", "live"])
async def test_button_sets_clock(hass: HomeAssistant, mode: str, persons) -> None:
    entry, coordinator = await setup(hass, persons, mode=mode)
    coordinator._read_due = None
    coordinator.state.clock_wrong = True
    first, scale = FakeScale(TOKEN), FakeScale(TOKEN)
    if mode == "live":
        # Already connected and idle: the button has to start a new connection.
        with connected(first):
            coordinator._async_tick()
            for _ in range(200):
                await asyncio.sleep(0.01)
                if coordinator.state.battery_level is not None:
                    break
            assert coordinator.state.connected and first.clock
    with connected(scale):
        await press(hass, entry)
        assert abs(scale.clock - time.time()) < 5
        assert coordinator.state.clock_wrong is False
        await asyncio.sleep(0.3)
        assert coordinator.state.connected is (mode == "live")
        assert await hass.config_entries.async_unload(entry.entry_id)
    if mode == "live":
        first.disconnect.assert_awaited()


async def test_button_errors(hass: HomeAssistant) -> None:
    entry, coordinator = await setup(hass)
    with (
        patch(COORD + "CLOCK_SYNC_TIMEOUT", 0.05),
        patch(COORD + "bluetooth.async_ble_device_from_address", return_value=None),
        pytest.raises(HomeAssistantError) as err,
    ):
        await press(hass, entry)
    assert err.value.translation_key == "clock_timeout"
    assert not coordinator._sync_pending

    scale = FakeScale(TOKEN)
    scale.property_code = -5
    with connected(scale):
        with pytest.raises(HomeAssistantError) as err:
            await press(hass, entry)
        assert err.value.translation_key == "clock_failed"
        await asyncio.sleep(0.2)

    wrong = FakeScale(bytes(12))
    with connected(wrong), pytest.raises(HomeAssistantError) as err:
        await press(hass, entry)
    assert err.value.translation_key == "clock_bad_token"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_battery(hass: HomeAssistant) -> None:
    entry, coordinator = await setup(hass)
    assert hass.states.get(entity(hass, entry, "battery_low")).state == "unknown"
    for level, state in ((0, "off"), (1, "on"), (2, "on"), (0, "off")):
        scale = FakeScale(TOKEN)
        scale.battery = level
        await session_with(coordinator, scale)
        await hass.async_block_till_done()
        assert hass.states.get(entity(hass, entry, "battery_low")).state == state
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_unsupported_scale_still_works(hass: HomeAssistant) -> None:
    """Weigh-ins are read as before, and the scale isn't asked again at every login."""
    entry, coordinator = await setup(hass)
    scale = FakeScale(TOKEN)
    scale.property_code = -4
    scale.stored = record(int(time.time()))
    await session_with(coordinator, scale)
    assert coordinator.state.last_measurement.weight_kg == 90.9 and coordinator._read_due is None
    assert sum(m[4] in (0x00, 0x02) for m in scale.app_in) == 2
    again = FakeScale(TOKEN)
    await session_with(coordinator, again)
    assert again.clock is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_weigh_in_with_reset_clock_is_not_ignored(hass: HomeAssistant) -> None:
    entry, coordinator = await setup(hass)
    dave = next(iter(entry.subentries))
    events = []
    hass.bus.async_listen(EVENT_MEASUREMENT, events.append)
    now = int(dt_util.utcnow().timestamp())

    async def read(stored: str, code: int = -4) -> None:
        scale = FakeScale(TOKEN)
        scale.property_code = code
        coordinator._next_clock_try = 0.0
        scale.stored = stored
        coordinator._read_due = 0.0
        with connected(scale):
            await asyncio.wait_for(coordinator._async_session(object()), 5)
        await hass.async_block_till_done()

    before = record(now - 86400)
    await read(before)
    assert coordinator.person_measurements[dave].weight_kg == 90.9 and not events
    assert hass.states.get(entity(hass, entry, "clock_wrong")).state == "off"

    # Batteries changed: the clock restarted years ago.
    reset = before + "_" + record(1577836900, 895, 8)
    await read(reset)
    m = coordinator.person_measurements[dave]
    assert m.weight_kg == 89.5 and abs(m.measured_at.timestamp() - now) < 10
    assert len(events) == 1 and events[0].data["stored"] is False
    assert hass.states.get(entity(hass, entry, "clock_wrong")).state == "on"

    # Reading the same records again changes nothing.
    await read(reset)
    assert len(events) == 1 and coordinator.person_measurements[dave] is m

    # After a reload the corrected weigh-in is still the newest.
    await asyncio.sleep(0)
    await coordinator._store.async_save(coordinator._corrected)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    await read(reset)
    assert coordinator.person_measurements[dave].weight_kg == 89.5

    # Once the clock can be set, the sensor clears.
    await read(reset + "_" + record(int(time.time()) + 5, 890, 9), code=0)
    assert coordinator.person_measurements[dave].weight_kg == 89.0
    assert hass.states.get(entity(hass, entry, "clock_wrong")).state == "off"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_backfill_keeps_its_own_time(hass: HomeAssistant) -> None:
    """A weigh-in made out of range since the last read has a plausible time: leave it."""
    entry, coordinator = await setup(hass)
    now = dt_util.utcnow().timestamp()
    coordinator._last_full_read = now - 7200
    records = parse_records(record(int(now - 3600)))
    coordinator._correct_times(records)
    assert coordinator._corrected == {} and coordinator.state.clock_wrong is False
    assert await hass.config_entries.async_unload(entry.entry_id)


def test_translations_complete() -> None:
    from pathlib import Path

    base = Path(__file__).parents[1] / "custom_components/xiaomi_s400/translations"

    def keys(d, prefix=""):
        return {k for a, b in d.items() for k in (keys(b, f"{prefix}{a}.") if isinstance(b, dict) else {prefix + a})}

    en, *others = (keys(json.loads((base / f"{lang}.json").read_text())) for lang in ("en", "pl", "da"))
    assert all(o == en for o in others)
