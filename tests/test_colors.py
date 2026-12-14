"""Only real hex colors may be stored, sent to WLED, or served to the card."""
import pytest
import voluptuous as vol

from custom_components.wled_taskmap import (
    _handle_webhook,
    normalize_rule,
    parse_color,
)

MARKUP = '000"><img src=x onerror=alert(1)>'


class Request:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("FF0000", "FF0000"),
        ("#ff6600", "FF6600"),
        ("ff660080", "FF660080"),  # RGBW
        (MARKUP, None),
        ("FF0000\n<b>", None),
        ("red", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_color(value, expected):
    assert parse_color(value) == expected


def test_rule_with_bad_colors_falls_back():
    rule = normalize_rule(
        {"entity_id": "sensor.x", "leds": [0], "color": MARKUP, "color2": MARKUP}
    )
    assert rule["color"] == "FF0000"
    assert rule["color2"] == ""


def test_rule_keeps_valid_colors():
    rule = normalize_rule(
        {"entity_id": "sensor.x", "leds": [0], "color": "#00ff00", "color2": "rainbow"}
    )
    assert rule["color"] == "00FF00"
    assert rule["color2"] == "RAINBOW"


async def test_webhook_rejects_bad_color(hass, setup_entry, wled):
    manager = await setup_entry()
    await _handle_webhook(
        hass, manager.webhook_id, Request({"led": 4, "color": MARKUP})
    )
    assert manager.manual_alerts == {}
    assert wled.posts == []


async def test_webhook_accepts_good_color(hass, setup_entry, wled):
    manager = await setup_entry()
    await _handle_webhook(
        hass, manager.webhook_id, Request({"led": 4, "color": "#ff6600"})
    )
    assert manager.manual_alerts == {4: "FF6600"}
    assert wled.posts[-1]["seg"][0]["i"] == [4, "FF6600"]


async def test_service_validates_color(hass, setup_entry):
    manager = await setup_entry()
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            "wled_taskmap", "set_alert", {"led": 1, "color": MARKUP}, blocking=True
        )
    assert manager.manual_alerts == {}
    await hass.services.async_call(
        "wled_taskmap", "set_alert", {"led": 1, "color": "#00ff00"}, blocking=True
    )
    assert manager.manual_alerts == {1: "00FF00"}


async def test_bad_color_saved_by_older_version_is_dropped(
    hass, setup_entry, hass_storage
):
    manager = await setup_entry()
    key = manager._store.key
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {"leds": [], "manual": {"2": MARKUP, "3": "0000FF"}},
    }
    await hass.config_entries.async_reload(manager.entry.entry_id)
    await hass.async_block_till_done()
    reloaded = hass.data["wled_taskmap"][manager.entry.entry_id]
    assert reloaded.manual_alerts == {3: "0000FF"}


async def test_week_board_ignores_bad_colors(setup_entry):
    manager = await setup_entry(
        week={"enabled": True, "start": 0, "per_day": 1, "color": MARKUP, "color2": MARKUP}
    )
    assert all(parse_color(color) for color in manager._week_frame().values())
