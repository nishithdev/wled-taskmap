"""Behavior of rules, painting and services in a running Home Assistant."""
import asyncio
from datetime import timedelta

import pytest
from homeassistant.core import CoreState
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
)

from custom_components.wled_taskmap import (
    normalize_rule,
    normalize_rules,
    rules_revision,
    ws_ack_rule,
    ws_get_config,
    ws_save_rules,
)

BACKGROUND = "112233"


def rule(rule_id="one", entity_id="sensor.x", leds=(0,), **extra):
    return {
        "id": rule_id,
        "entity_id": entity_id,
        "leds": list(leds),
        "color": "FF0000",
        "alert_states": "error",
        **extra,
    }


async def set_state(hass, entity_id, state):
    hass.states.async_set(entity_id, state)
    await hass.async_block_till_done()


async def set_options(hass, manager, **options):
    hass.config_entries.async_update_entry(
        manager.entry, options={**manager.entry.options, **options}
    )
    await hass.async_block_till_done()


async def call(hass, service, **data):
    await hass.services.async_call("wled_taskmap", service, data, blocking=True)
    await hass.async_block_till_done()


async def tick(hass, freezer, **delta):
    freezer.tick(timedelta(**delta))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


class Connection:
    """Captures websocket replies."""

    def __init__(self):
        self.result = None
        self.error = None

    def send_result(self, _id, result):
        self.result = result

    def send_error(self, _id, code, _message):
        self.error = code


async def websocket(hass, handler, **msg):
    connection = Connection()
    # unwrap @async_response, which would run the handler in the background
    await_me = getattr(handler, "__wrapped__", handler)(
        hass, connection, {"id": 1, **msg}
    )
    if await_me is not None:
        await await_me
    await hass.async_block_till_done()
    return connection


# ---------- painting ----------


async def test_cleared_manual_alert_goes_out_while_a_rule_is_firing(
    hass, setup_entry, wled
):
    hass.states.async_set("sensor.x", "error")
    await setup_entry(mappings=[rule()])
    await call(hass, "set_alert", led=9, color="00FF00")
    assert wled.pixels[9] == "00FF00"
    await call(hass, "clear_alert", led=9)
    assert wled.pixels[9] == BACKGROUND
    assert wled.pixels[0] == "FF0000"


async def test_released_leds_are_left_alone(hass, setup_entry, wled):
    hass.states.async_set("sensor.x", "error")
    manager = await setup_entry(mappings=[rule()])
    await call(hass, "set_alert", led=9)
    await call(hass, "clear_alert", led=9)
    wled.pixels[9] = "ABCDEF"  # the user paints it
    await manager.push()
    assert wled.pixels[9] == "ABCDEF"


async def test_failed_write_is_cleaned_up_later(hass, setup_entry, wled):
    hass.states.async_set("sensor.x", "error")
    manager = await setup_entry(mappings=[rule()])
    await call(hass, "set_alert", led=9)
    wled.offline = True
    await call(hass, "clear_alert", led=9)
    wled.offline = False
    await manager.push()
    assert wled.pixels[9] == BACKGROUND


async def test_leds_painted_before_a_restart_are_turned_off(
    hass, setup_entry, wled, hass_storage
):
    manager = await setup_entry()
    key = manager._store.key
    hass_storage[key] = {"version": 1, "key": key, "data": {"leds": [4]}}
    await hass.config_entries.async_reload(manager.entry.entry_id)
    await hass.async_block_till_done()
    assert wled.pixels[4] == "000000"


@pytest.mark.parametrize(
    "ambient",
    [
        {"week": {"enabled": True, "start": 5, "per_day": 2}},
        {"mappings": [rule("static", "", [20]), rule()]},
        {},
    ],
)
async def test_new_alert_turns_the_strip_on(hass, setup_entry, wled, ambient):
    await setup_entry(**{"mappings": [rule()], **ambient})
    wled.on = False
    await set_state(hass, "sensor.x", "error")
    assert wled.on


async def test_strip_can_be_turned_off_during_an_alert(hass, setup_entry, wled):
    hass.states.async_set("sensor.x", "error")
    manager = await setup_entry(mappings=[rule(effect="blink")])
    assert wled.on
    wled.on = False
    await manager.push()
    assert not wled.on


async def test_stopping_during_a_write_leaves_no_blink_timer(hass, setup_entry, wled):
    hass.states.async_set("sensor.x", "error")
    manager = await setup_entry(mappings=[rule(effect="blink")])
    wled.gate = asyncio.Event()
    push = hass.async_create_task(manager.push())
    stop = hass.async_create_task(manager.async_stop())
    await asyncio.sleep(0)
    wled.gate.set()
    await asyncio.gather(push, stop)
    assert manager._unsub_blink is None
    writes = len(wled.posts)
    await manager.push()
    assert len(wled.posts) == writes


# ---------- editing without a reload ----------


async def test_editing_during_an_alert_keeps_the_background(hass, setup_entry, wled):
    hass.states.async_set("sensor.x", "error")
    manager = await setup_entry(mappings=[rule()])
    await set_options(hass, manager, intensity=50)
    assert wled.pixels[0] == "7F0000"
    assert hass.data["wled_taskmap"][manager.entry.entry_id] is manager
    await set_state(hass, "sensor.x", "ok")
    assert wled.pixels[0] == BACKGROUND


async def test_moving_a_rule_restores_its_old_leds(hass, setup_entry, wled):
    hass.states.async_set("sensor.x", "error")
    manager = await setup_entry(mappings=[rule(leds=[0])])
    await set_options(hass, manager, mappings=[rule(leds=[1])])
    assert wled.pixels[:2] == [BACKGROUND, "FF0000"]
    await set_options(hass, manager, mappings=[])
    assert wled.pixels[:2] == [BACKGROUND, BACKGROUND]


async def test_editing_keeps_delay_timers(hass, setup_entry, freezer):
    hass.states.async_set("sensor.x", "error")
    manager = await setup_entry(mappings=[rule(for_minutes=5)])
    await tick(hass, freezer, minutes=3)
    await set_options(
        hass, manager, intensity=50, mappings=[rule(for_minutes=5, color="00FF00")]
    )
    assert not manager.rule_alerts.get("one")
    await tick(hass, freezer, minutes=2, seconds=5)
    assert manager.rule_alerts["one"]


async def test_changing_the_trigger_restarts_the_delay(hass, setup_entry, freezer):
    hass.states.async_set("sensor.x", "error")
    manager = await setup_entry(mappings=[rule(for_minutes=5)])
    await tick(hass, freezer, minutes=3)
    await set_options(hass, manager, mappings=[rule(for_minutes=4)])
    await tick(hass, freezer, minutes=2, seconds=5)
    assert not manager.rule_alerts.get("one")
    await tick(hass, freezer, minutes=2)
    assert manager.rule_alerts["one"]


async def test_silence_survives_edits_and_reordering(hass, setup_entry, wled):
    hass.states.async_set("sensor.x", "error")
    manager = await setup_entry(mappings=[rule(), rule("two", "sensor.y", [1])])
    entry_id = manager.entry.entry_id
    reply = await websocket(hass, ws_ack_rule, entry_id=entry_id, rule_id="one")
    assert reply.result == {"acked": [0]}
    assert wled.pixels[0] == BACKGROUND
    await set_options(
        hass, manager, mappings=[rule("two", "sensor.y", [1]), rule(name="Renamed")]
    )
    config = await websocket(hass, ws_get_config)
    assert config.result["entries"][0]["acked"] == [1]
    assert wled.pixels[0] == BACKGROUND


async def test_edited_rules_watch_their_new_entity(hass, setup_entry, wled):
    manager = await setup_entry(mappings=[rule()])
    await set_options(hass, manager, mappings=[rule(entity_id="sensor.y")])
    await set_state(hass, "sensor.y", "error")
    assert wled.pixels[0] == "FF0000"


async def test_changing_segment_cleans_up_the_old_one(hass, setup_entry, wled):
    hass.states.async_set("sensor.x", "error")
    manager = await setup_entry(mappings=[rule()])
    wled.posts.clear()
    await set_options(hass, manager, segment=2)
    assert wled.posts[0]["seg"] == [{"id": 0, "i": [0, BACKGROUND]}]
    assert wled.posts[-1]["seg"] == [{"id": 2, "i": [0, "FF0000"]}]


async def test_week_board_can_be_switched_on_live(hass, setup_entry, wled, freezer):
    freezer.move_to(dt_util.parse_datetime("2026-12-14T23:30:00-08:00"))  # Monday
    manager = await setup_entry()
    await set_options(
        hass, manager, week={"enabled": True, "start": 0, "per_day": 1, "color": "00A6FF"}
    )
    assert wled.pixels[0] == "00A6FF"
    await tick(hass, freezer, hours=1)  # Tuesday: Monday dims
    assert wled.pixels[0] == "001826"


# ---------- rule identity ----------


async def test_sensors_follow_their_rule(hass, setup_entry):
    manager = await setup_entry(
        mappings=[
            rule("a", "sensor.a", name="A"),
            rule("b", "sensor.b", name="B"),
            rule("c", "sensor.c", name="C"),
        ]
    )
    await set_options(
        hass,
        manager,
        mappings=[
            rule("c", "sensor.c", name="C"),
            rule("b", "sensor.b", name="B"),
            rule("d", "sensor.d", name="D"),
        ],
    )
    assert {
        state.entity_id: state.attributes["watched_entity"]
        for state in hass.states.async_all("binary_sensor")
    } == {
        "binary_sensor.strip_alert_b": "sensor.b",
        "binary_sensor.strip_alert_c": "sensor.c",
        "binary_sensor.strip_alert_d": "sensor.d",
    }
    assert "binary_sensor.strip_alert_a" not in er.async_get(hass).entities
    await set_state(hass, "sensor.b", "error")
    assert hass.states.get("binary_sensor.strip_alert_b").state == "on"
    assert hass.states.get("binary_sensor.strip_alert_c").state == "off"


async def test_upgrade_keeps_existing_sensors(hass, setup_entry):
    """Rules saved before ids existed keep their entity, e.g. a custom name."""
    old_rule = {k: v for k, v in rule().items() if k != "id"}
    manager = await setup_entry(mappings=[rule()])
    entry = manager.entry
    registry = er.async_get(hass)
    await hass.config_entries.async_unload(entry.entry_id)
    registry.async_update_entity(
        "binary_sensor.strip_alert_sensor_x",
        new_unique_id=f"{entry.entry_id}_rule_0",
        new_entity_id="binary_sensor.my_printer",
    )
    hass.config_entries.async_update_entry(entry, options={"mappings": [old_rule]})
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    rule_id = entry.options["mappings"][0]["id"]
    assert rule_id
    assert (
        registry.async_get("binary_sensor.my_printer").unique_id
        == f"{entry.entry_id}_rule_{rule_id}"
    )
    assert hass.states.get("binary_sensor.my_printer").state == "off"


def test_rule_ids_are_kept_and_unique():
    rules = normalize_rules([rule("a"), rule("a"), rule(""), rule("<b>")])
    ids = [r["id"] for r in rules]
    assert ids[0] == "a"
    assert len(set(ids)) == 4
    assert "<b>" not in ids
    assert normalize_rules(rules) == rules


async def test_stale_save_is_refused(hass, setup_entry):
    manager = await setup_entry(mappings=[rule()])
    entry_id = manager.entry.entry_id
    stale = rules_revision(manager.rules)
    saved = await websocket(
        hass,
        ws_save_rules,
        entry_id=entry_id,
        revision=stale,
        rules=[rule(), rule("two")],
    )
    assert [r["id"] for r in saved.result["rules"]] == ["one", "two"]
    assert saved.result["revision"] == rules_revision(manager.rules) != stale

    refused = await websocket(
        hass, ws_save_rules, entry_id=entry_id, revision=stale, rules=[]
    )
    assert refused.error == "conflict"
    assert len(manager.rules) == 2

    # callers that don't send a revision keep working
    await websocket(hass, ws_save_rules, entry_id=entry_id, rules=[])
    assert manager.rules == []


# ---------- services ----------


async def test_services_pick_the_right_strip(hass, setup_entry, strips):
    first = await setup_entry("first")
    second = await setup_entry("second")

    await call(hass, "set_alert", led=1)
    assert (strips["first"].pixels[1], strips["second"].pixels[1]) == (
        "FF0000",
        BACKGROUND,
    )
    await hass.config_entries.async_reload(second.entry.entry_id)
    await call(hass, "set_alert", led=2)
    assert strips["first"].pixels[2] == "FF0000"

    await call(hass, "set_alert", led=3, entry_id=second.entry.entry_id)
    assert (strips["first"].pixels[3], strips["second"].pixels[3]) == (
        BACKGROUND,
        "FF0000",
    )
    await call(hass, "clear_alert", led=3, entry_id=second.entry.entry_id)
    assert strips["second"].pixels[3] == BACKGROUND
    await call(hass, "clear_all")
    assert strips["first"].pixels[1] == BACKGROUND

    await hass.config_entries.async_unload(first.entry.entry_id)
    with pytest.raises(ServiceValidationError):
        await call(hass, "set_alert", led=4)
    assert strips["first"].pixels[4] == BACKGROUND


# ---------- entities coming and going ----------


async def test_rename_updates_every_reference(hass, setup_entry):
    registry = er.async_get(hass)
    registry.async_get_or_create("schedule", "test", "1", suggested_object_id="work")
    manager = await setup_entry(
        mappings=[
            rule(cond_entity="schedule.work"),
            rule("two", "schedule.work"),
        ],
        pet={
            "enabled": True,
            "start": 10,
            "size": 3,
            "sources": ["schedule.work", "todo.home"],
        },
    )
    registry.async_update_entity("schedule.work", new_entity_id="schedule.job")
    await hass.async_block_till_done()
    assert manager.rules[0]["cond_entity"] == "schedule.job"
    assert manager.rules[0]["entity_id"] == "sensor.x"
    assert manager.rules[1]["entity_id"] == "schedule.job"
    assert manager.pet["sources"] == ["schedule.job", "todo.home"]


def missing_issues(hass):
    return [
        issue_id
        for (_, issue_id), issue in ir.async_get(hass).issues.items()
        if issue.translation_key == "missing_entity"
    ]


async def test_no_missing_entity_warning_during_startup(hass, setup_entry):
    hass.set_state(CoreState.starting)
    await setup_entry(mappings=[rule(), rule("two", "sensor.gone")])
    assert missing_issues(hass) == []
    hass.states.async_set("sensor.x", "ok")  # loads late
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    assert [i.rsplit("_", 1)[-1] for i in missing_issues(hass)] == ["sensor.gone"]


async def test_missing_entity_warning_clears(hass, setup_entry):
    manager = await setup_entry(mappings=[rule(), rule("two", "sensor.gone")])
    assert len(missing_issues(hass)) == 2
    await set_state(hass, "sensor.x", "ok")
    assert len(missing_issues(hass)) == 1
    await set_options(hass, manager, mappings=[rule()])
    assert missing_issues(hass) == []


# ---------- quiet hours ----------

NIGHT = {"quiet_mode": "strip_off", "quiet_start": "22:00", "quiet_end": "07:00"}


@pytest.mark.parametrize("was_on", [True, False])
async def test_restart_in_quiet_hours_remembers_power(
    hass, setup_entry, wled, freezer, was_on
):
    freezer.move_to(dt_util.parse_datetime("2026-12-14T21:59:00-08:00"))
    wled.on = was_on
    manager = await setup_entry(**NIGHT)
    await tick(hass, freezer, minutes=2)
    assert not wled.on
    await hass.config_entries.async_reload(manager.entry.entry_id)
    await hass.async_block_till_done()
    assert not wled.on
    freezer.move_to(dt_util.parse_datetime("2026-12-15T07:01:00-08:00"))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert wled.on is was_on


async def test_leaving_strip_off_mode_at_night_turns_it_back_on(
    hass, setup_entry, wled, freezer
):
    freezer.move_to(dt_util.parse_datetime("2026-12-14T23:00:00-08:00"))
    manager = await setup_entry(**NIGHT)
    assert not wled.on
    await set_options(hass, manager, quiet_mode="off")
    assert wled.on


# ---------- what gets reported ----------


async def test_sensor_counts_alerts_not_leds(hass, setup_entry):
    hass.states.async_set("sensor.x", "error")
    hass.states.async_set("sensor.level", "50")
    await setup_entry(
        mappings=[
            rule(leds=range(10)),
            rule("static", "", [12]),
            rule("bar", "sensor.level", [13, 14], effect="fill"),
        ]
    )
    await call(hass, "set_alert", led=20)
    state = hass.states.get("sensor.strip_active_alerts")
    assert state.state == "2"
    assert state.attributes["alerting_entities"] == ["sensor.x"]


async def test_live_view_matches_the_strip(hass, setup_entry, freezer):
    freezer.move_to(dt_util.parse_datetime("2026-12-14T12:00:00-08:00"))
    hass.states.async_set("sensor.x", "error")
    manager = await setup_entry(mappings=[rule()])

    async def live():
        return (await websocket(hass, ws_get_config)).result["entries"][0]["active"]

    assert await live() == {0: "FF0000"}
    await manager.set_paused(True)
    assert await live() == {}
    await manager.set_paused(False)
    await set_options(
        hass, manager, quiet_mode="hide", quiet_start="11:00", quiet_end="13:00"
    )
    assert await live() == {}


async def test_descending_fill(hass, setup_entry, wled):
    hass.states.async_set("sensor.x", "25")
    await setup_entry(
        mappings=[rule(leds=[0, 1, 2, 3], effect="fill", fill_min=100, fill_max=0)]
    )
    assert wled.pixels[:4] == ["FF0000"] * 3 + [BACKGROUND]


def test_empty_fill_range_is_widened():
    fixed = normalize_rule(rule(fill_min=5, fill_max=5))
    assert (fixed["fill_min"], fixed["fill_max"]) == (5, 6)


async def test_websocket_commands_end_to_end(hass, setup_entry, hass_ws_client):
    """Goes through the real connection, so message schemas are checked too."""
    hass.states.async_set("sensor.x", "error")
    manager = await setup_entry(mappings=[rule()])
    client = await hass_ws_client(hass)

    async def send(command, **data):
        await client.send_json_auto_id({"type": f"wled_taskmap/{command}", **data})
        return await client.receive_json()

    entry = (await send("get_config"))["result"]["entries"][0]
    target = {"entry_id": entry["entry_id"]}
    saved = await send(
        "save_rules", **target, revision=entry["revision"], rules=entry["rules"]
    )
    assert saved["result"]["rules"] == entry["rules"]
    conflict = await send("save_rules", **target, revision="old", rules=[])
    assert conflict["error"]["code"] == "conflict"
    assert (await send("ack_rule", **target, rule_id="one"))["result"] == {"acked": [0]}
    assert (await send("ack_rule", **target, index=0))["result"] == {"acked": []}
    assert (await send("ack_rule", **target))["error"]["code"] == "not_found"
    assert manager.rule_alerts["one"]


async def test_save_from_an_old_cached_card_keeps_sensors(hass, setup_entry):
    """Cards from before v0.20 send neither rule ids nor a revision."""
    manager = await setup_entry(
        mappings=[
            rule("a", "sensor.a"),
            rule("b", "sensor.b", [1]),
            rule("b2", "sensor.b", [2]),
            rule("c", "sensor.c", [3]),
        ]
    )
    registry = er.async_get(hass)
    registry.async_update_entity(
        "binary_sensor.strip_alert_sensor_c", new_entity_id="binary_sensor.my_printer"
    )

    def sent(rule_id, **changes):
        source = {**manager.rule_by_id(rule_id), **changes}
        return {k: v for k, v in source.items() if k != "id"}

    # reordered, "a" deleted, "c" moved to another LED, one rule added
    await websocket(
        hass,
        ws_save_rules,
        entry_id=manager.entry.entry_id,
        rules=[
            sent("c", leds=[7]),
            sent("b2", color="00FF00"),
            sent("b"),
            sent("b", entity_id="sensor.new"),
        ],
    )
    assert [r["id"] for r in manager.rules[:3]] == ["c", "b2", "b"]
    assert manager.rules[3]["id"] not in {"a", "b", "b2", "c"}
    assert (
        hass.states.get("binary_sensor.my_printer").attributes["watched_entity"]
        == "sensor.c"
    )
