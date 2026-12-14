"""Per-rule binary sensors for WLED Task Map."""
from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_EFFECT,
    CONF_ENTITY_ID,
    CONF_ID,
    CONF_LEDS,
    CONF_NAME_,
    DOMAIN,
    SIGNAL_RULES,
    SIGNAL_UPDATE,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    manager = hass.data[DOMAIN][entry.entry_id]
    registry = er.async_get(hass)
    prefix = f"{entry.entry_id}_rule_"
    known: set[str] = set()

    @callback
    def _sync() -> None:
        """Match entities to rules: one per alert rule, none left behind."""
        # fill bars and static lights aren't on/off alerts
        wanted = {
            rule[CONF_ID]
            for rule in manager.rules
            if rule[CONF_EFFECT] != "fill" and rule[CONF_ENTITY_ID]
        }
        for reg_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
            if (
                reg_entry.unique_id.startswith(prefix)
                and reg_entry.unique_id.removeprefix(prefix) not in wanted
            ):
                registry.async_remove(reg_entry.entity_id)  # also removes the entity
        new = wanted - known
        known.clear()
        known.update(wanted)
        async_add_entities(
            RuleBinarySensor(manager, entry, rule[CONF_ID])
            for rule in manager.rules
            if rule[CONF_ID] in new
        )

    _sync()
    entry.async_on_unload(
        async_dispatcher_connect(hass, f"{SIGNAL_RULES}_{entry.entry_id}", _sync)
    )


class RuleBinarySensor(BinarySensorEntity):
    """On while its LED alert rule is firing."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_should_poll = False

    def __init__(self, manager, entry: ConfigEntry, rule_id: str) -> None:
        self._manager = manager
        self._entry = entry
        self._rule_id = rule_id
        self._attr_unique_id = f"{entry.entry_id}_rule_{rule_id}"

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{SIGNAL_UPDATE}_{self._entry.entry_id}",
                self._handle_update,
            )
        )

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()

    @property
    def name(self) -> str:
        rule = self._manager.rule_by_id(self._rule_id) or {}
        label = rule.get(CONF_NAME_) or rule.get(CONF_ENTITY_ID, "")
        return f"{self._entry.title} Alert: {label}"

    @property
    def is_on(self) -> bool:
        return bool(self._manager.rule_alerts.get(self._rule_id))

    @property
    def extra_state_attributes(self) -> dict:
        rule = self._manager.rule_by_id(self._rule_id)
        if rule is None:
            return {}
        return {
            "watched_entity": rule[CONF_ENTITY_ID],
            "leds": rule[CONF_LEDS],
            "acknowledged": self._rule_id in self._manager.acked,
        }
