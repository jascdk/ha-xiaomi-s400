"""Setting the scale's clock, and weigh-ins made while it is wrong."""

from __future__ import annotations

import asyncio
import json
import logging
import struct
import time
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.xiaomi_s400.const import EVENT_MEASUREMENT
from custom_components.xiaomi_s400.s400 import S400Session
from custom_components.xiaomi_s400.s400.clock import ClockProfile, build_hello, build_sync
from custom_components.xiaomi_s400.s400.offline import parse_records

from .fake_scale import FakeScale
from .test_integration import ADDRESS, TOKEN_HEX, _entry, no_bluetooth  # noqa: F401

COORD = "custom_components.xiaomi_s400.coordinator."
TOKEN = bytes.fromhex(TOKEN_HEX)
PROFILE = ClockProfile(uid=1, male=True, age=30, height_cm=170, weight_kg=70.0)


def record(ts: int, weight: int = 909, index: int = 7, user: int = 1, account: int = 1) -> str:
    return (
        f"{index},{account},{user},1,{weight},0,1,{ts},251,620,535,31,12,170,310,297,700,-10,-50,-40,11,1810,4,40,71,"
        "682,34,228,681,486,155,4890,4413"
    )


def reference_message(ts: int) -> bytes:
    """The bytes the published script sends for its default profile, written out independently."""
    profile = (
        b'{"mid":"1234567890","uid":1,"uc":1,"ow":1,"hash":"00000000000000000000000000000000",'
        b'"ud":[{"uid":1,"ut":1,"age":30,"sex":1,"hi":170,"wt":700,"time":0}]}'
    )
    body = bytes.fromhex("2003 00 05 0d01 05") + bytes.fromhex("01000230a700 0200011001")
    body += bytes.fromhex("04000450") + struct.pack("<I", ts) + bytes.fromhex("0300010000")
    body += bytes.fromhex("0500") + bytes([len(profile), 0xA0]) + profile
    return bytes([len(body) + 1]) + body


def test_messages_match_published_script() -> None:
    assert build_hello(2) == bytes.fromhex("05200200f0")
    assert build_sync(3, 1790000000, PROFILE) == reference_message(1790000000)


def test_too_long_message_is_refused() -> None:
    with pytest.raises(ValueError):
        build_sync(3, 1790000000, PROFILE, "9" * 80)


async def test_session_sync_then_read(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    scale = FakeScale(TOKEN)
    scale.stored = record(1790000000, account=6123456789)
    session = S400Session(scale, TOKEN)
    await session.login()
    await session.sync_clock(1790000001, PROFILE, "6123456789")
    assert scale.app_in[0] == build_hello(2)
    assert scale.sync_message == build_sync(3, 1790000001, PROFILE, "6123456789")
    assert scale.inline_acks == 2
    # The rest of the session still works, and learns the account ID without logging it.
    assert len(await session.request_offline_data()) == 1
    assert session.account_id == "6123456789"
    assert "6123456789" not in caplog.text and b"6123456789".hex(" ") not in caplog.text


async def test_session_sync_refused() -> None:
    scale = FakeScale(TOKEN)
    scale.sync_code = -5
    session = S400Session(scale, TOKEN)
    await session.login()
    with pytest.raises(RuntimeError):
        await session.sync_clock(1790000001, PROFILE)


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


@pytest.mark.parametrize("mode", ["after", "live"])
async def test_button_sets_clock(hass: HomeAssistant, mode: str) -> None:
    entry, coordinator = await setup(hass, mode=mode)
    dave = next(iter(entry.subentries))
    coordinator.restored_weights = {dave: 90.9}
    coordinator._read_due = None
    coordinator.state.clock_wrong = True
    first, scale = FakeScale(TOKEN), FakeScale(TOKEN)
    if mode == "live":
        # Already connected and idle: the button has to start a new connection.
        with connected(first):
            coordinator._async_tick()
            for _ in range(100):
                await asyncio.sleep(0.01)
                if first.app_in:
                    break
            assert coordinator.state.connected
    with connected(scale):
        await press(hass, entry)
        await asyncio.sleep(0.3)
        assert coordinator.state.connected is (mode == "live")
        assert await hass.config_entries.async_unload(entry.entry_id)
    if mode == "live":
        first.disconnect.assert_awaited()
    msg = scale.sync_message
    ts = struct.unpack_from("<I", msg, msg.index(bytes.fromhex("04000450")) + 4)[0]
    assert abs(ts - time.time()) < 5
    user = json.loads(msg[msg.index(b"{") :])["ud"][0]
    assert (user["uid"], user["sex"], user["hi"], user["wt"]) == (1, 1, 175, 909)
    assert coordinator.state.clock_wrong is False


async def test_button_errors(hass: HomeAssistant) -> None:
    entry, coordinator = await setup(hass)
    with pytest.raises(HomeAssistantError) as err:
        await press(hass, entry)
    assert err.value.translation_key == "clock_no_weight"

    coordinator.restored_weights = {next(iter(entry.subentries)): 90.9}
    with (
        patch(COORD + "CLOCK_SYNC_TIMEOUT", 0.05),
        patch(COORD + "bluetooth.async_ble_device_from_address", return_value=None),
        pytest.raises(HomeAssistantError) as err,
    ):
        await press(hass, entry)
    assert err.value.translation_key == "clock_timeout"
    assert not coordinator._sync_pending

    scale = FakeScale(TOKEN)
    scale.sync_code = -5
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


async def test_new_person_uses_unassigned_weigh_in(hass: HomeAssistant) -> None:
    """The scale doesn't know a new person yet, so their first weigh-in belongs to no one."""
    entry, coordinator = await setup(hass)
    coordinator._apply_records(parse_records(record(int(time.time()), 823, user=0)), fire=False)
    assert coordinator.person_measurements == {}
    scale = FakeScale(TOKEN)
    with connected(scale):
        await press(hass, entry)
        await asyncio.sleep(0.2)
    assert json.loads(scale.sync_message[scale.sync_message.index(b"{") :])["ud"][0]["wt"] == 823
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_button_never_overwrites_several_profiles(hass: HomeAssistant) -> None:
    entry, _ = await setup(hass, (("Dave", 1, "male"), ("Asia", 2, "female")))
    with (
        patch(COORD + "bluetooth.async_ble_device_from_address") as lookup,
        pytest.raises(HomeAssistantError) as err,
    ):
        await press(hass, entry)
    assert err.value.translation_key == "clock_many_persons"
    lookup.assert_not_called()
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_weigh_in_with_reset_clock_is_not_ignored(hass: HomeAssistant) -> None:
    entry, coordinator = await setup(hass)
    dave = next(iter(entry.subentries))
    events = []
    hass.bus.async_listen(EVENT_MEASUREMENT, events.append)
    now = int(dt_util.utcnow().timestamp())

    async def read(stored: str) -> None:
        scale = FakeScale(TOKEN)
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

    # With the clock right again, the sensor clears.
    await read(reset + "_" + record(int(time.time()), 890, 9))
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
