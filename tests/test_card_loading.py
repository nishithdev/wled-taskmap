"""How dashboards are told to load the card."""
from types import SimpleNamespace

import pytest
from homeassistant.helpers import issue_registry as ir

from custom_components.wled_taskmap import _async_load_card

PATH = "/wled_taskmap/wled-taskmap-card.js"
OTHER = {"id": "other", "type": "module", "url": "/hacsfiles/other-card.js"}


def store_resources(hass_storage, *items):
    hass_storage["lovelace_resources"] = {
        "version": 1,
        "key": "lovelace_resources",
        "data": {"items": list(items)},
    }


def urls(hass):
    return [item["url"] for item in hass.data["lovelace"].resources.async_items()]


async def test_card_is_added_next_to_existing_resources(
    hass, hass_storage, setup_entry, hass_ws_client
):
    store_resources(hass_storage, OTHER)
    await setup_entry()
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "lovelace/resources"})
    other, card = (await client.receive_json())["result"]
    assert other == OTHER
    assert card["type"] == "module"
    assert card["url"].startswith(f"{PATH}?v=")
    setup_entry.extra_js.assert_not_called()


async def test_outdated_resources_are_replaced(hass, hass_storage, setup_entry):
    store_resources(
        hass_storage,
        {"id": "mine", "type": "module", "url": f"{PATH}?v=0.1.0"},
        OTHER,
        {"id": "again", "type": "module", "url": PATH},
    )
    await setup_entry()
    card, other = hass.data["lovelace"].resources.async_items()
    assert card["id"] == "mine"
    assert card["url"] not in (PATH, f"{PATH}?v=0.1.0")
    assert other == OTHER


async def test_second_strip_and_reload_add_nothing(hass, setup_entry):
    manager = await setup_entry("first")
    before = urls(hass)
    await setup_entry("second")
    await hass.config_entries.async_reload(manager.entry.entry_id)
    assert urls(hass) == before
    assert len(before) == 1


async def test_removing_the_last_strip_removes_the_card(
    hass, hass_storage, setup_entry
):
    store_resources(hass_storage, OTHER)
    first = await setup_entry("first")
    second = await setup_entry("second")
    await hass.config_entries.async_remove(first.entry.entry_id)
    assert len(urls(hass)) == 2
    await hass.config_entries.async_remove(second.entry.entry_id)
    assert urls(hass) == [OTHER["url"]]
    await setup_entry("third")  # without a restart
    assert len(urls(hass)) == 2


@pytest.mark.parametrize("as_dict", [True, False])
async def test_both_lovelace_data_formats(hass, setup_entry, as_dict):
    """Home Assistant before 2025.2 kept a plain dict."""
    await setup_entry()
    resources = hass.data["lovelace"].resources
    for item in list(resources.async_items()):
        await resources.async_delete_item(item["id"])
    original = hass.data["lovelace"]
    hass.data["lovelace"] = (
        {"resources": resources} if as_dict else SimpleNamespace(resources=resources)
    )
    assert await _async_load_card(hass)
    hass.data["lovelace"] = original
    assert len(urls(hass)) == 1


@pytest.mark.parametrize("yaml_mode", [True, False])
async def test_yaml_mode_falls_back_and_warns_after_an_update(
    hass, hass_storage, setup_entry, yaml_mode
):
    from homeassistant.setup import async_setup_component

    config = {"lovelace": {"mode": "yaml", "resources": []}} if yaml_mode else {}
    assert await async_setup_component(hass, "lovelace", config)
    hass_storage["wled_taskmap_card_version"] = {
        "version": 1,
        "key": "wled_taskmap_card_version",
        "data": {"version": "0.1.0"},
    }
    await setup_entry()
    issue = ir.async_get(hass).async_get_issue("wled_taskmap", "card_cache_stale")
    assert setup_entry.extra_js.called is yaml_mode
    assert (issue is not None) is yaml_mode
    if yaml_mode:
        assert setup_entry.extra_js.call_args.args[1].startswith(f"{PATH}?v=")
