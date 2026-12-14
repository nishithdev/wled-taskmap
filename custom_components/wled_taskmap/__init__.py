"""WLED Task Map - light up LEDs when tasks/entities need attention."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import uuid
from datetime import timedelta
from pathlib import Path

from homeassistant.util import dt as dt_util

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.components.frontend import add_extra_js_url
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CoreState, Event, HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store

from .const import (
    ATTR_COLOR,
    ATTR_ENTRY_ID,
    ATTR_LED,
    BLINK_INTERVAL,
    CARD_URL,
    CONF_ALERT_STATES,
    CONF_COLOR,
    CONF_COLOR2,
    CONF_COND_ENTITY,
    CONF_COND_STATE,
    CONF_EFFECT,
    CONF_ENABLED,
    CONF_ENTITY_ID,
    CONF_NAME_,
    CONF_NOTIFY,
    CONF_FILL_MAX,
    CONF_FILL_MIN,
    CONF_FOR_MINUTES,
    CONF_HOST,
    CONF_ID,
    CONF_LED,
    CONF_LED_COUNT,
    CONF_LEDS,
    CONF_INTENSITY,
    CONF_MAPPINGS,
    CONF_PET,
    CONF_QUIET_DIM,
    CONF_QUIET_END,
    CONF_QUIET_MODE,
    CONF_QUIET_START,
    CONF_SEGMENT,
    CONF_WEEK,
    DEFAULT_ALERT_STATES,
    DEFAULT_COLOR,
    DEFAULT_EFFECT,
    DEFAULT_SEGMENT,
    DIM_FACTOR,
    DOMAIN,
    EFFECTS,
    OFF_COLOR,
    PET_MOODS,
    WEEK_PAST_DIM,
    PULSE_LOW_FACTOR,
    QUIET_MODES,
    SERVICE_CLEAR_ALERT,
    SERVICE_CLEAR_ALL,
    SERVICE_SET_ALERT,
    SIGNAL_RULES,
    SIGNAL_UPDATE,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["binary_sensor", "button", "sensor", "switch"]

CLEAR_ALERT_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_LED): cv.positive_int,
        vol.Optional(ATTR_ENTRY_ID): cv.string,
    }
)
CLEAR_ALL_SCHEMA = vol.Schema({vol.Optional(ATTR_ENTRY_ID): cv.string})

_HEX_COLOR = re.compile(r"(?:[0-9A-F]{6}|[0-9A-F]{8})")  # RRGGBB or RRGGBBWW


def parse_color(value) -> str | None:
    """Return value as bare upper-case hex, or None if it isn't a hex color.

    Colors end up in WLED payloads and in the card's markup, so every entry
    point (rules, services, webhook, stored state) goes through this.
    """
    color = str(value or "").strip().removeprefix("#").upper()
    return color if _HEX_COLOR.fullmatch(color) else None


def _color_schema(value) -> str:
    color = parse_color(value)
    if color is None:
        raise vol.Invalid("expected a hex color such as FF0000")
    return color


SET_ALERT_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_LED): cv.positive_int,
        vol.Optional(ATTR_COLOR, default=DEFAULT_COLOR): _color_schema,
        vol.Optional(ATTR_ENTRY_ID): cv.string,
    }
)

COMPARATORS = (">=", "<=", "!=", ">", "<", "=")

DATA_CARD = f"{DOMAIN}_card"  # version and URL of the bundled card

_RULE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")

# Changing any of these restarts a rule's evaluation (timer, silence, state);
# other edits such as color or name leave a running alert alone.
TRIGGER_KEYS = (
    CONF_ENTITY_ID,
    CONF_ALERT_STATES,
    CONF_EFFECT,
    CONF_ENABLED,
    CONF_FOR_MINUTES,
    CONF_COND_ENTITY,
    CONF_COND_STATE,
)


def normalize_rule(rule: dict) -> dict:
    """Return a rule in current format, migrating legacy led/led_count."""
    if CONF_LEDS in rule:
        leds = sorted({int(x) for x in rule[CONF_LEDS]})
    else:
        start = int(rule.get(CONF_LED, 0))
        count = max(1, int(rule.get(CONF_LED_COUNT, 1)))
        leds = list(range(start, start + count))
    effect = rule.get(CONF_EFFECT, DEFAULT_EFFECT)
    if effect not in EFFECTS:
        effect = DEFAULT_EFFECT
    try:
        for_minutes = max(0.0, float(rule.get(CONF_FOR_MINUTES, 0) or 0))
    except (ValueError, TypeError):
        for_minutes = 0.0

    def _num(key, default):
        try:
            return float(rule.get(key, default))
        except (ValueError, TypeError):
            return default

    fill_min = _num(CONF_FILL_MIN, 0.0)
    fill_max = _num(CONF_FILL_MAX, 100.0)
    if fill_max == fill_min:  # max < min is fine: the bar fills as it drops
        fill_max = fill_min + 1.0
    color2 = str(rule.get(CONF_COLOR2, "") or "").upper()
    if color2 != "RAINBOW":
        color2 = parse_color(color2) or ""
    rule_id = str(rule.get(CONF_ID, "") or "")
    return {
        CONF_ID: rule_id if _RULE_ID.fullmatch(rule_id) else uuid.uuid4().hex,
        CONF_FILL_MIN: fill_min,
        CONF_FILL_MAX: fill_max,
        CONF_COLOR2: color2,
        CONF_ENABLED: bool(rule.get(CONF_ENABLED, True)),
        CONF_NAME_: str(rule.get(CONF_NAME_, "") or "")[:60],
        CONF_COND_ENTITY: str(rule.get(CONF_COND_ENTITY, "") or ""),
        CONF_COND_STATE: str(rule.get(CONF_COND_STATE, "") or ""),
        CONF_NOTIFY: str(rule.get(CONF_NOTIFY, "") or ""),
        CONF_ENTITY_ID: rule[CONF_ENTITY_ID],
        CONF_LEDS: leds,
        CONF_COLOR: parse_color(rule.get(CONF_COLOR)) or DEFAULT_COLOR,
        CONF_ALERT_STATES: rule.get(CONF_ALERT_STATES, DEFAULT_ALERT_STATES),
        CONF_EFFECT: effect,
        CONF_FOR_MINUTES: for_minutes,
    }


def normalize_rules(rules: list[dict]) -> list[dict]:
    """Normalize a rule list, making sure every rule has its own id."""
    result: list[dict] = []
    seen: set[str] = set()
    for raw in rules:
        rule = normalize_rule(raw)
        if rule[CONF_ID] in seen:
            rule[CONF_ID] = uuid.uuid4().hex
        seen.add(rule[CONF_ID])
        result.append(rule)
    return result


def adopt_rule_ids(rules: list[dict], current: list[dict]) -> list[dict]:
    """Match rules sent without ids to the rules they came from.

    Cards cached from before rules had ids drop them on every save. Without
    this, each save would replace all binary sensors with new ones.
    """

    def content(rule: dict) -> dict:
        return {k: v for k, v in normalize_rule(rule).items() if k != CONF_ID}

    result = [dict(rule) for rule in rules]
    used = {rule.get(CONF_ID) for rule in result}
    free = [rule for rule in current if rule[CONF_ID] not in used]
    # best match first: untouched rules, then edited ones
    for same in (
        lambda new, old: content(new) == content(old),
        lambda new, old: new[CONF_ENTITY_ID] == old[CONF_ENTITY_ID]
        and sorted(new[CONF_LEDS]) == old[CONF_LEDS],
        lambda new, old: new[CONF_ENTITY_ID] == old[CONF_ENTITY_ID],
    ):
        for rule in result:
            if rule.get(CONF_ID):
                continue
            match = next((old for old in free if same(rule, old)), None)
            if match:
                rule[CONF_ID] = match[CONF_ID]
                free.remove(match)
    return result


def rules_revision(rules: list[dict]) -> str:
    """Fingerprint of a rule list, used to detect concurrent edits."""
    return hashlib.sha256(json.dumps(rules, sort_keys=True).encode()).hexdigest()[:16]


def is_alert_rule(rule: dict) -> bool:
    """Whether a rule is an on/off alert, not a fill bar or a static light."""
    return rule[CONF_EFFECT] != "fill" and bool(rule[CONF_ENTITY_ID])


def _dim(color: str, factor: float) -> str:
    try:
        r, g, b = (int(color[i : i + 2], 16) for i in (0, 2, 4))
        return f"{int(r * factor):02X}{int(g * factor):02X}{int(b * factor):02X}"
    except (ValueError, IndexError):
        return color


def _lerp_color(c1: str, c2: str, t: float) -> str:
    """Blend two hex colors through hue space, so red->green passes through
    orange and yellow instead of muddy olive."""
    import colorsys

    try:
        a = [int(c1[i : i + 2], 16) / 255 for i in (0, 2, 4)]
        b = [int(c2[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    except (ValueError, IndexError):
        return c1
    h1, s1, v1 = colorsys.rgb_to_hsv(*a)
    h2, s2, v2 = colorsys.rgb_to_hsv(*b)
    if s1 < 0.05 or v1 < 0.05:  # gray/black endpoints: plain RGB blend
        r, g, bl = (a[i] + (b[i] - a[i]) * t for i in range(3))
    elif s2 < 0.05 or v2 < 0.05:
        r, g, bl = (a[i] + (b[i] - a[i]) * t for i in range(3))
    else:
        dh = h2 - h1  # take the shortest way around the hue wheel
        if dh > 0.5:
            dh -= 1.0
        elif dh < -0.5:
            dh += 1.0
        r, g, bl = colorsys.hsv_to_rgb(
            (h1 + dh * t) % 1.0, s1 + (s2 - s1) * t, v1 + (v2 - v1) * t
        )
    return f"{round(r * 255):02X}{round(g * 255):02X}{round(bl * 255):02X}"


def _rainbow(t: float) -> str:
    import colorsys

    r, g, b = colorsys.hsv_to_rgb(0.75 * t, 1.0, 1.0)  # red -> green -> blue/violet
    return f"{round(r * 255):02X}{round(g * 255):02X}{round(b * 255):02X}"


def _rule_color_at(rule: dict, pos: int, total: int) -> str:
    """Color for the LED at position pos of total in this rule's block."""
    color2 = rule.get(CONF_COLOR2, "")
    if not color2:
        return rule[CONF_COLOR]
    t = pos / (total - 1) if total > 1 else 0.0
    if color2 == "RAINBOW":
        return _rainbow(t)
    return _lerp_color(rule[CONF_COLOR], color2, t)


def _match_condition(token: str, value: str) -> bool:
    """Match one condition token: a state string or a numeric comparison."""
    token = token.strip()
    for op in COMPARATORS:
        if token.startswith(op):
            try:
                threshold = float(token[len(op) :].strip())
                num = float(value)
            except (ValueError, TypeError):
                return False
            return {
                ">": num > threshold,
                "<": num < threshold,
                ">=": num >= threshold,
                "<=": num <= threshold,
                "=": num == threshold,
                "!=": num != threshold,
            }[op]
    return value.lower() == token.lower()


class TaskMapManager:
    """Watches entities and drives individual WLED LEDs."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.host: str = entry.data[CONF_HOST]
        self.title: str = entry.title
        self.segment: int = self._configured_segment
        self.rules: list[dict] = normalize_rules(entry.options.get(CONF_MAPPINGS, []))
        self.led_count: int = 30
        # Per-rule state is keyed by rule id, so it survives edits and reorders
        self.rule_alerts: dict[str, bool] = {}
        self.manual_alerts: dict[int, str] = {}
        # snapshot of the strip (led -> hex) taken before we started painting
        self.snapshot: dict[int, str] | None = None
        # LEDs currently holding an alert color; persisted so reloads/restarts
        # can clean up LEDs that no current rule covers anymore
        self._painted: set[int] = set()
        self._store = Store(hass, 1, f"{DOMAIN}.painted_{entry.entry_id}")
        self._phase = True  # blink phase
        self._was_quiet: bool | None = None
        # Strip power before strip_off quiet hours began; None outside them.
        # Persisted, so a restart during the window doesn't lose it.
        self._strip_was_on: bool | None = None
        self._unsub_state = None
        self._unsub_blink = None
        self._unsub_minute = None
        self._unsub_registry = None
        self._offline = False  # avoid log spam while WLED is unreachable
        # LED pet
        self.pet: dict = entry.options.get(CONF_PET) or {}
        self.pet_mood = "content"
        self._pet_pos = 0.0
        self._pet_dir = 1
        self._pet_phase = 0
        self._pet_sleeping = False
        self._unsub_pet = None
        # What the strip was last powered on for (see _needs_power)
        self._had_active = False
        self._seen_alerts: set = set()
        self._stopped = False
        # rule id -> state string at acknowledgement; suppressed until it changes
        self.acked: dict[str, str] = {}
        self.offline_since: str | None = None
        self._last_uptime: int | None = None
        self._unsub_health = None
        # Week board
        self.week: dict = entry.options.get(CONF_WEEK) or {}
        # Global pause (switch entity); persisted across restarts
        self.paused = False
        self.webhook_id: str = ""
        # rule id -> cancel callback for a pending "for N minutes" timer
        self._pending: dict[str, callback] = {}
        # rule id -> last alert state written to the logbook
        self._last_logged: dict[str, bool] = {}
        # entity ids we currently have a "missing entity" Repairs issue for
        self._missing: set[str] = set()
        self._unsub_started = None
        self._lock = asyncio.Lock()

    @property
    def _configured_segment(self) -> int:
        return self.entry.options.get(
            CONF_SEGMENT, self.entry.data.get(CONF_SEGMENT, DEFAULT_SEGMENT)
        )

    # ---------- quiet hours ----------

    @property
    def intensity(self) -> float:
        """Global alert intensity factor 0.1-1.0."""
        try:
            pct = float(self.entry.options.get(CONF_INTENSITY, 100))
        except (ValueError, TypeError):
            pct = 100.0
        return max(0.1, min(1.0, pct / 100))

    @property
    def quiet_dim(self) -> float:
        """Dim factor during quiet-hours dim mode, 0.05-0.5."""
        try:
            pct = float(self.entry.options.get(CONF_QUIET_DIM, DIM_FACTOR * 100))
        except (ValueError, TypeError):
            pct = DIM_FACTOR * 100
        return max(0.05, min(0.5, pct / 100))

    @property
    def quiet_mode(self) -> str:
        mode = self.entry.options.get(CONF_QUIET_MODE, "off")
        return mode if mode in QUIET_MODES else "off"

    def _in_quiet(self) -> bool:
        if self.quiet_mode == "off":
            return False
        start = self.entry.options.get(CONF_QUIET_START) or ""
        end = self.entry.options.get(CONF_QUIET_END) or ""
        try:
            sh, sm = (int(x) for x in start.split(":"))
            eh, em = (int(x) for x in end.split(":"))
        except (ValueError, AttributeError):
            return False
        now = dt_util.now().time()  # HA-configured timezone, not server OS clock
        s = sh * 60 + sm
        e = eh * 60 + em
        n = now.hour * 60 + now.minute
        if s == e:
            return False
        if s < e:
            return s <= n < e
        return n >= s or n < e  # window crosses midnight

    # ---------- alert evaluation ----------

    def _is_alert(self, rule: dict, state) -> bool:
        if not rule[CONF_ENTITY_ID]:
            return True  # static rule: always lit while enabled
        if state is None:
            return False
        value = state.state
        if rule.get(CONF_EFFECT) == "fill":
            # Fill rules are "on" whenever the entity reports a number
            try:
                float(value)
                return True
            except (ValueError, TypeError):
                return False
        tokens = [
            t.strip()
            for t in rule.get(CONF_ALERT_STATES, DEFAULT_ALERT_STATES).split(",")
            if t.strip()
        ]
        if rule[CONF_ENTITY_ID].startswith("todo."):
            # Numeric tokens (e.g. ">3") override the default "any pending item"
            numeric = [t for t in tokens if t.startswith(COMPARATORS)]
            if numeric:
                return any(_match_condition(t, value) for t in numeric)
            try:
                return int(float(value)) > 0
            except (ValueError, TypeError):
                return value in ("unavailable", "unknown")
        return any(_match_condition(t, value) for t in tokens)

    def _cancel_pending(self, rule_id: str) -> None:
        if rule_id in self._pending:
            self._pending.pop(rule_id)()

    def _forget(self, rule_id: str) -> None:
        """Drop all runtime state of a rule that was removed or redefined."""
        self._cancel_pending(rule_id)
        self.rule_alerts.pop(rule_id, None)
        self.acked.pop(rule_id, None)
        self._last_logged.pop(rule_id, None)

    def _cond_ok(self, rule: dict) -> bool:
        """Optional per-rule condition: active only while entity is in state."""
        cond_entity = rule.get(CONF_COND_ENTITY, "")
        if not cond_entity:
            return True
        state = self.hass.states.get(cond_entity)
        if state is None:
            return False
        wanted = rule.get(CONF_COND_STATE, "") or "on"
        return state.state.lower() == wanted.lower()

    def _evaluate(self, rule: dict) -> None:
        """Bring one rule's alert state in line with its entity."""
        rule_id = rule[CONF_ID]
        if not rule[CONF_ENABLED]:
            self._cancel_pending(rule_id)
            self.rule_alerts[rule_id] = False
            return
        entity_id = rule[CONF_ENTITY_ID]
        state = self.hass.states.get(entity_id) if entity_id else None
        if not (self._is_alert(rule, state) and self._cond_ok(rule)):
            self.acked.pop(rule_id, None)
            self._cancel_pending(rule_id)
            self.rule_alerts[rule_id] = False
            return
        if rule_id in self.acked:
            if state is not None and state.state == self.acked[rule_id]:
                # acknowledged: stay quiet until the state changes
                self._cancel_pending(rule_id)
                self.rule_alerts[rule_id] = False
                return
            self.acked.pop(rule_id)  # state moved on: ack expires
        if self.rule_alerts.get(rule_id):
            return  # already alerting
        delay = rule[CONF_FOR_MINUTES] if entity_id else 0
        if delay <= 0:
            self.rule_alerts[rule_id] = True
        elif rule_id not in self._pending:
            self._pending[rule_id] = async_call_later(
                self.hass, delay * 60, self._make_delayed(rule_id)
            )

    def _make_delayed(self, rule_id: str):
        @callback
        def _fire(_now) -> None:
            self._pending.pop(rule_id, None)
            rule = self.rule_by_id(rule_id)
            if rule is None:
                return
            state = self.hass.states.get(rule[CONF_ENTITY_ID])
            if self._is_alert(rule, state):  # still true after the delay
                self.rule_alerts[rule_id] = True
                self.hass.async_create_task(self.push())

        return _fire

    def rule_by_id(self, rule_id: str) -> dict | None:
        return next((r for r in self.rules if r[CONF_ID] == rule_id), None)

    def refresh_all(self) -> None:
        for rule in self.rules:
            self._evaluate(rule)

    @property
    def active_alerts(self) -> dict[int, tuple[str, str]]:
        """Return led -> (color, effect) for everything currently alerting."""
        leds: dict[int, tuple[str, str]] = {}
        for rule in self.rules:
            if not self.rule_alerts.get(rule[CONF_ID]):
                continue
            if rule[CONF_EFFECT] == "fill":
                state = self.hass.states.get(rule[CONF_ENTITY_ID])
                try:
                    val = float(state.state) if state else None
                except (ValueError, TypeError):
                    val = None
                if val is None:
                    continue
                lo, hi = rule[CONF_FILL_MIN], rule[CONF_FILL_MAX]
                frac = max(0.0, min(1.0, (val - lo) / (hi - lo)))
                block = sorted(rule[CONF_LEDS])
                lit = round(frac * len(block))
                for pos, led in enumerate(block[:lit]):
                    leds[led] = (_rule_color_at(rule, pos, len(block)), "solid")
                continue
            block = sorted(rule[CONF_LEDS])
            for pos, led in enumerate(block):
                leds[led] = (
                    _rule_color_at(rule, pos, len(block)),
                    rule[CONF_EFFECT],
                )
        for led, color in self.manual_alerts.items():
            leds[led] = (color, "solid")
        return leds

    @property
    def mapped_leds(self) -> set[int]:
        """LEDs that a rule, manual alert or the week board currently uses."""
        leds: set[int] = set()
        for rule in self.rules:
            leds.update(rule[CONF_LEDS])
        leds.update(self.manual_alerts)
        leds.update(self.week_leds)
        return leds

    @property
    def firing_rules(self) -> list[dict]:
        """Alert rules that are firing (fill bars and static lights excluded)."""
        return [
            rule
            for rule in self.rules
            if is_alert_rule(rule) and self.rule_alerts.get(rule[CONF_ID])
        ]

    @property
    def alert_count(self) -> int:
        return len(self.firing_rules) + len(self.manual_alerts)

    @property
    def alerting_entities(self) -> list[str]:
        return sorted({rule[CONF_ENTITY_ID] for rule in self.firing_rules})

    def visible_leds(self) -> dict[int, tuple[str, str]]:
        """led -> (color, effect) for what the strip should be showing now.

        Colors are before intensity and night dimming.
        """
        if self._in_quiet() and self.quiet_mode in ("hide", "strip_off"):
            return {}
        # Global pause silences rules and manual alerts on the strip; the week
        # board and pet keep running, and binary sensors stay truthful about
        # the underlying states.
        active = {} if self.paused else self.active_alerts
        # week board sits underneath alerts: alerts on shared LEDs win
        for led, color in self._week_frame().items():
            active.setdefault(led, (color, "solid"))
        return active

    # ---------- WLED control ----------

    async def fetch_info(self) -> None:
        session = async_get_clientsession(self.hass)
        try:
            async with session.get(
                f"http://{self.host}/json/info", timeout=10
            ) as resp:
                info = await resp.json()
                self.led_count = int(info.get("leds", {}).get("count", 30))
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Could not fetch WLED info from %s: %s", self.host, err)

    async def _take_snapshot(self, leds: set[int]) -> None:
        """Remember what these LEDs showed before we start painting them.

        LEDs already in the snapshot keep their original color, so this can be
        called again when more LEDs come into use during an alert.
        """
        missing = leds - (self.snapshot or {}).keys()
        if self.snapshot is not None and not missing:
            return
        colors: list[str] = []
        session = async_get_clientsession(self.hass)
        try:
            async with session.get(
                f"http://{self.host}/json/live", timeout=10
            ) as resp:
                colors = (await resp.json()).get("leds", [])
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("No live snapshot from %s: %s", self.host, err)
        # LEDs we previously painted hold alert colors, not the user's
        # lighting — snapshot those as black, not as "background".
        self.snapshot = {
            **(self.snapshot or {}),
            **{
                led: (
                    colors[led]
                    if 0 <= led < len(colors) and led not in self._painted
                    else OFF_COLOR
                )
                for led in missing
            },
        }

    def _background(self, led: int) -> str:
        if self.snapshot and led in self.snapshot:
            return self.snapshot[led]
        return OFF_COLOR

    async def _send(self, i_array: list, turn_on: bool = False) -> bool:
        """Write LEDs to the strip; returns whether WLED accepted them."""
        if not i_array:
            return True
        payload: dict = {"seg": [{"id": self.segment, "i": i_array}]}
        if turn_on:
            payload["on"] = True
        session = async_get_clientsession(self.hass)
        try:
            async with session.post(
                f"http://{self.host}/json/state", json=payload, timeout=10
            ) as resp:
                if resp.status != 200:
                    _LOGGER.warning(
                        "WLED at %s returned HTTP %s", self.host, resp.status
                    )
                    return False
                if self._offline:
                    self._offline = False
                    self.offline_since = None
                    _LOGGER.info("WLED at %s is reachable again", self.host)
                return True
        except Exception as err:  # noqa: BLE001
            # Warn once, then stay quiet until the device recovers
            log = _LOGGER.debug if self._offline else _LOGGER.warning
            log("Could not reach WLED at %s: %s", self.host, err)
            if not self._offline:
                self.offline_since = dt_util.now().isoformat()
            self._offline = True
            return False

    def _needs_power(self, alerts: set) -> bool:
        """Whether this repaint should also switch the strip on.

        Only when something first appears or a new alert fires, so the user can
        still turn the strip off during an alert. Ambient content (week board,
        static lights, fill bars) must not keep a new alert from doing so.
        """
        return not self._had_active or bool(alerts - self._seen_alerts)

    async def push(self) -> None:
        """Reconcile the strip with the current alert state."""
        if self._stopped:
            return
        self._on_alert_transitions()
        async with self._lock:
            if self._stopped:
                return
            active = self.visible_leds()
            if active:
                await self._paint(active)
            else:
                await self._restore()
                self._had_active = False
                self._seen_alerts = set()
                self._manage_blink(False)

        async_dispatcher_send(self.hass, f"{SIGNAL_UPDATE}_{self.entry.entry_id}")

    async def _paint(self, active: dict[int, tuple[str, str]]) -> None:
        dim = self.quiet_dim if self._in_quiet() and self.quiet_mode == "dim" else 1.0
        mapped = self.mapped_leds
        await self._take_snapshot(mapped | set(active))
        # Include LEDs that were in use until now (cleared manual alert, edited
        # or deleted rule), so they go back to their background.
        leds = set(self.snapshot) | (self._painted - self.pet_leds)
        i_array: list = []
        for led in sorted(leds):
            if led in active:
                color, effect = active[led]
                if self.intensity < 1.0:
                    color = _dim(color, self.intensity)
                if dim < 1.0:
                    color = _dim(color, dim)
                if effect == "blink" and not self._phase:
                    color = self._background(led)
                elif effect == "pulse" and not self._phase:
                    color = _dim(color, PULSE_LOW_FACTOR)
            else:
                color = self._background(led)
            i_array.extend([led, color])

        alerts: set = set()
        if not self.paused:
            alerts = {r[CONF_ID] for r in self.firing_rules} | set(self.manual_alerts)
        if await self._send(i_array, turn_on=self._needs_power(alerts)):
            self._had_active = True
            self._seen_alerts = alerts
            # LEDs no longer in use are the user's again
            self.snapshot = {
                led: c for led, c in self.snapshot.items() if led in mapped
            }
            await self._update_painted(set(active) | self.pet_leds)
        else:
            await self._update_painted(self._painted | set(active))
        self._manage_blink(any(effect != "solid" for _, effect in active.values()))

    async def _restore(self) -> None:
        """Put back whatever the strip showed before we painted on it."""
        leds = set(self.snapshot or {}) | (self._painted - self.pet_leds)
        if await self._send(
            [v for led in sorted(leds) for v in (led, self._background(led))]
        ):
            self.snapshot = None
            await self._update_painted(self.pet_leds)

    async def _set_strip_power(self, on: bool) -> None:
        session = async_get_clientsession(self.hass)
        try:
            async with session.post(
                f"http://{self.host}/json/state", json={"on": on}, timeout=10
            ) as resp:
                if resp.status != 200:
                    _LOGGER.warning(
                        "WLED at %s returned HTTP %s", self.host, resp.status
                    )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not reach WLED at %s: %s", self.host, err)

    async def _get_strip_power(self) -> bool | None:
        """Return whether the strip is on, or None if it can't be reached."""
        session = async_get_clientsession(self.hass)
        try:
            async with session.get(
                f"http://{self.host}/json/state", timeout=10
            ) as resp:
                return bool((await resp.json()).get("on", True))
        except Exception:  # noqa: BLE001
            return None

    async def _sync_quiet_power(self) -> None:
        """Switch the strip off for strip_off quiet hours, and back afterwards."""
        async with self._lock:
            want_off = self.quiet_mode == "strip_off" and self._in_quiet()
            if want_off and self._strip_was_on is None:
                was_on = await self._get_strip_power()
                if was_on is None:
                    return  # unreachable: the next minute tick retries
                self._strip_was_on = was_on
                if was_on:
                    await self._set_strip_power(False)
            elif not want_off and self._strip_was_on is not None:
                if self._strip_was_on:
                    await self._set_strip_power(True)
                self._strip_was_on = None
            else:
                return
            await self._save_state()

    async def _save_state(self) -> None:
        await self._store.async_save(
            {
                "leds": sorted(self._painted),
                "manual": {str(k): v for k, v in self.manual_alerts.items()},
                "paused": self.paused,
                "strip_was_on": self._strip_was_on,
            }
        )

    async def set_paused(self, paused: bool) -> None:
        self.paused = paused
        await self._save_state()
        await self.push()

    async def _update_painted(self, painted: set[int]) -> None:
        if painted != self._painted:
            self._painted = painted
            await self._save_state()

    async def resync(self) -> None:
        """Fully repaint the strip (e.g. after the WLED device rebooted)."""
        if self._stopped:
            return
        async with self._lock:
            # The strip now shows its boot state: that IS the new background.
            self.snapshot = None
            await self._update_painted(set())
        self.refresh_all()
        await self.push()
        if self.pet_enabled:
            await self._pet_tick()

    async def _health_check(self) -> None:
        """Detect reboots (uptime reset) and reconnects; resync when found."""
        session = async_get_clientsession(self.hass)
        try:
            async with session.get(
                f"http://{self.host}/json/info", timeout=10
            ) as resp:
                info = await resp.json()
        except Exception:  # noqa: BLE001
            if not self._offline:
                self.offline_since = dt_util.now().isoformat()
                _LOGGER.warning("Could not reach WLED at %s", self.host)
            self._offline = True
            return
        uptime = int(info.get("uptime", 0))
        self.led_count = int(info.get("leds", {}).get("count", self.led_count))
        rebooted = self._last_uptime is not None and uptime < self._last_uptime
        reconnected = self._offline
        self._last_uptime = uptime
        if self._offline:
            self._offline = False
            self.offline_since = None
            _LOGGER.info("WLED at %s is reachable again", self.host)
        if rebooted or reconnected:
            _LOGGER.info(
                "WLED at %s %s — resyncing LEDs",
                self.host,
                "rebooted" if rebooted else "reconnected",
            )
            await self.resync()

    async def flash(self, leds: list[int], color: str, times: int = 3) -> None:
        """Briefly flash specific LEDs so the user can locate them."""
        strip_off_quiet = self._in_quiet() and self.quiet_mode == "strip_off"
        was_on = await self._get_strip_power() if strip_off_quiet else True
        async with self._lock:
            await self._take_snapshot(self.mapped_leds | set(leds))
        for _ in range(times):
            await self._send(
                [v for led in leds for v in (led, color)], turn_on=True
            )
            await asyncio.sleep(0.35)
            await self._send(
                [v for led in leds for v in (led, self._background(led))]
            )
            await asyncio.sleep(0.2)
        await self.push()
        if strip_off_quiet and was_on is False:
            await self._set_strip_power(False)  # back to quiet-hours darkness

    # ---------- week board ----------

    @property
    def week_enabled(self) -> bool:
        return bool(self.week.get("enabled")) and int(self.week.get("per_day", 5)) >= 1

    @property
    def week_leds(self) -> set[int]:
        if not self.week_enabled:
            return set()
        start = int(self.week.get("start", 0))
        per = int(self.week.get("per_day", 5))
        return set(range(start, start + per * 7))

    def _week_frame(self) -> dict[int, str]:
        """led -> color for the week board: past days dim, today fills, rest off."""
        if not self.week_enabled:
            return {}
        w = self.week
        per = int(w.get("per_day", 5))
        start = int(w.get("start", 0))
        color = parse_color(w.get("color")) or "00A6FF"
        color2 = parse_color(w.get("color2")) or ""
        grad_rule = {CONF_COLOR: color, CONF_COLOR2: color2}
        now = dt_util.now()
        today = now.weekday()  # Mon=0
        if w.get("week_start", "mon") == "sun":
            today = (today + 1) % 7

        def to_minutes(value: str, default: int) -> int:
            try:
                h, m = value.split(":")
                return int(h) * 60 + int(m)
            except (ValueError, AttributeError):
                return default

        day_start = to_minutes(w.get("day_start", "07:00"), 7 * 60)
        day_end = to_minutes(w.get("day_end", "23:00"), 23 * 60)
        if day_end <= day_start:
            day_end = day_start + 60
        now_m = now.hour * 60 + now.minute
        frac = max(0.0, min(1.0, (now_m - day_start) / (day_end - day_start)))
        # Continuous fill: whole LEDs are full, the leading LED fades in with
        # the fractional progress. Before the day window starts, nothing is lit.
        exact = frac * per
        full = int(exact)
        partial = exact - full

        frame: dict[int, str] = {}
        for day in range(7):
            for pos in range(per):
                led = start + day * per + pos
                px = _rule_color_at(grad_rule, pos, per)
                if day < today:
                    frame[led] = _dim(px, WEEK_PAST_DIM)
                elif day == today:
                    if pos < full:
                        frame[led] = px
                    elif pos == full and partial > 0.01:
                        frame[led] = _dim(px, max(0.05, partial))
                    else:
                        frame[led] = OFF_COLOR
                else:
                    frame[led] = OFF_COLOR
        return frame

    # ---------- LED pet ----------

    @property
    def pet_enabled(self) -> bool:
        return bool(self.pet.get("enabled")) and int(self.pet.get("size", 0)) >= 2

    @property
    def pet_leds(self) -> set[int]:
        if not self.pet_enabled:
            return set()
        start = int(self.pet.get("start", 0))
        return set(range(start, start + int(self.pet.get("size", 3))))

    def _pet_score(self) -> int:
        score = 0
        for entity_id in self.pet.get("sources", []):
            state = self.hass.states.get(entity_id)
            if state is None or state.state in ("unavailable", "unknown"):
                score += 2
            elif entity_id.startswith("todo."):
                try:
                    score += min(int(float(state.state)), 5)
                except (ValueError, TypeError):
                    score += 2
            elif state.state.lower() in ("on", "error", "problem", "open", "failed"):
                score += 3
        return score

    def _compute_mood(self) -> str:
        score = self._pet_score()
        if score == 0:
            return "happy"
        if score <= 2:
            return "content"
        if score <= 5:
            return "grumpy"
        return "sad"

    async def _pet_tick(self) -> None:
        import math

        if self._stopped or not self.pet_enabled:
            return
        quiet = self._in_quiet()
        if quiet and self.quiet_mode in ("hide", "strip_off"):
            # pet sleeps during quiet hours: blank its pixels once
            if not self._pet_sleeping:
                self._pet_sleeping = True
                async with self._lock:
                    await self._send(
                        [v for led in sorted(self.pet_leds) for v in (led, OFF_COLOR)]
                    )
            return
        self._pet_sleeping = False
        mood = self._compute_mood()
        if mood != self.pet_mood:
            self.pet_mood = mood
            self._log_pet_mood(mood)
            async_dispatcher_send(
                self.hass, f"{SIGNAL_UPDATE}_{self.entry.entry_id}"
            )
        (base, lo, depth, move_every) = PET_MOODS[mood]
        size = int(self.pet.get("size", 3))
        start = int(self.pet.get("start", 0))
        self._pet_phase += 1
        breath = (math.sin(self._pet_phase / 2.5) + 1) / 2
        bright = (lo + depth * breath) * self.intensity
        if quiet and self.quiet_mode == "dim":
            bright *= self.quiet_dim
        # movement: bounce within the home block (sad pet sits in the corner)
        if move_every and self._pet_phase % move_every == 0:
            self._pet_pos += self._pet_dir
            if self._pet_pos >= size - 2 or self._pet_pos <= 0:
                self._pet_dir *= -1
                self._pet_pos = max(0, min(size - 2, self._pet_pos))
        if mood == "sad":
            self._pet_pos = 0
        body = {int(self._pet_pos), int(self._pet_pos) + 1}
        color = "".join(f"{round(c * bright):02X}" for c in base)
        tail = "".join(f"{round(c * bright * 0.25):02X}" for c in base)
        i_array: list = []
        for offset in range(size):
            if offset in body:
                px = color
            elif offset + self._pet_dir in body and mood == "happy":
                px = tail  # little glow trail when happy
            else:
                px = OFF_COLOR
            i_array.extend([start + offset, px])
        # Never force the strip's power on: the pet rides along with whatever
        # power state the user (or an alert) has set.
        async with self._lock:
            await self._send(i_array)
        if not self.pet_leds <= self._painted:
            await self._update_painted(self._painted | self.pet_leds)

    def _log_pet_mood(self, mood: str) -> None:
        try:
            from homeassistant.components.logbook import async_log_entry
        except ImportError:
            return
        if "logbook" not in self.hass.config.components:
            return
        messages = {
            "happy": "is bouncing around happily — everything's done 🌱",
            "content": "is relaxing — just a couple of things pending",
            "grumpy": "is getting grumpy — chores are piling up",
            "sad": "is sulking in the corner — too much is overdue",
        }
        async_log_entry(self.hass, "LED pet", messages[mood], DOMAIN, None)

    def _manage_pet(self) -> None:
        if self.pet_enabled and self._unsub_pet is None:

            @callback
            def _tick(_now) -> None:
                self.hass.async_create_task(self._pet_tick())

            self._unsub_pet = async_track_time_interval(
                self.hass, _tick, timedelta(seconds=1)
            )
        elif not self.pet_enabled and self._unsub_pet is not None:
            self._unsub_pet()
            self._unsub_pet = None

    # ---------- timers ----------

    def _manage_blink(self, needed: bool) -> None:
        if needed and self._unsub_blink is None and not self._stopped:

            @callback
            def _tick(_now) -> None:
                self._phase = not self._phase
                self.hass.async_create_task(self.push())

            self._unsub_blink = async_track_time_interval(
                self.hass, _tick, timedelta(seconds=BLINK_INTERVAL)
            )
        elif not needed and self._unsub_blink is not None:
            self._unsub_blink()
            self._unsub_blink = None
            self._phase = True

    # ---------- logbook ----------

    def _on_alert_transitions(self) -> None:
        """Logbook entries + optional notifications on rule fire/clear."""
        try:
            from homeassistant.components.logbook import async_log_entry
        except ImportError:
            async_log_entry = None
        logbook_ok = (
            async_log_entry is not None
            and "logbook" in self.hass.config.components
        )
        for rule in self.rules:
            if not is_alert_rule(rule):
                continue  # fill bars / static rules: logging would be noise
            rule_id = rule[CONF_ID]
            now = bool(self.rule_alerts.get(rule_id))
            before = self._last_logged.get(rule_id)
            if before is None or before == now:
                self._last_logged[rule_id] = now
                continue
            self._last_logged[rule_id] = now
            entity_id = rule[CONF_ENTITY_ID]
            state = self.hass.states.get(entity_id)
            name = rule.get(CONF_NAME_) or (
                state.attributes.get("friendly_name") if state else None
            ) or entity_id
            leds = rule[CONF_LEDS]
            leds_txt = (
                f"LED {leds[0]}" if len(leds) == 1 else f"LEDs {leds[0]}-{leds[-1]}"
            )
            if now:
                message = (
                    f"lit {leds_txt} ({state.state if state else 'unknown'})"
                )
            else:
                message = f"cleared {leds_txt}"
            if logbook_ok:
                async_log_entry(self.hass, name, message, DOMAIN, entity_id)
            if now and rule.get(CONF_NOTIFY):
                self.hass.async_create_task(
                    self.hass.services.async_call(
                        "notify",
                        rule[CONF_NOTIFY].removeprefix("notify."),
                        {"title": "LED alert", "message": f"{name} {message}"},
                    )
                )

    # ---------- repairs & renames ----------

    @callback
    def _check_missing_entities(self, _hass: HomeAssistant | None = None) -> None:
        """Keep Repairs issues in step with rules whose entity doesn't exist.

        Does nothing while Home Assistant is starting: entities that aren't in
        the registry (e.g. YAML ones) may simply not have loaded yet.
        """
        if self.hass.state is not CoreState.running:
            return
        registry = er.async_get(self.hass)
        missing = {
            rule[CONF_ENTITY_ID]
            for rule in self.rules
            if rule[CONF_ENTITY_ID]
            and self.hass.states.get(rule[CONF_ENTITY_ID]) is None
            and registry.async_get(rule[CONF_ENTITY_ID]) is None
        }
        for entity_id in missing - self._missing:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self._issue_id(entity_id),
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="missing_entity",
                translation_placeholders={
                    "entity_id": entity_id,
                    "host": self.host,
                },
            )
        self._clear_missing(self._missing - missing)
        self._missing = missing

    def _issue_id(self, entity_id: str) -> str:
        return f"missing_{self.entry.entry_id}_{entity_id}"

    def _clear_missing(self, entity_ids: set[str]) -> None:
        for entity_id in entity_ids:
            ir.async_delete_issue(self.hass, DOMAIN, self._issue_id(entity_id))

    def _setup_rename_listener(self) -> None:
        """Rewrite rules automatically when a watched entity is renamed."""

        @callback
        def _registry_updated(event: Event) -> None:
            if event.data.get("action") == "remove":
                # A watched entity was deleted: surface a Repairs issue now
                if any(
                    r[CONF_ENTITY_ID] == event.data.get("entity_id")
                    for r in self.rules
                ):
                    self._check_missing_entities()
                return
            if event.data.get("action") != "update":
                return
            old = event.data.get("old_entity_id")
            new = event.data.get("entity_id")
            if not old or not new or old == new:
                return
            options = dict(self.entry.options)
            rules = [
                {
                    **r,
                    **{
                        key: new
                        for key in (CONF_ENTITY_ID, CONF_COND_ENTITY)
                        if r[key] == old
                    },
                }
                for r in self.rules
            ]
            if rules != self.rules:
                options[CONF_MAPPINGS] = rules
            sources = self.pet.get("sources", [])
            if old in sources:
                options[CONF_PET] = {
                    **self.pet,
                    "sources": [new if s == old else s for s in sources],
                }
            if options == self.entry.options:
                return
            _LOGGER.info("Watched entity renamed %s -> %s; updating", old, new)
            # applied by the update listener
            self.hass.config_entries.async_update_entry(self.entry, options=options)

        self._unsub_registry = self.hass.bus.async_listen(
            er.EVENT_ENTITY_REGISTRY_UPDATED, _registry_updated
        )

    # ---------- lifecycle ----------

    async def async_start(self) -> None:
        await self.fetch_info()
        data = await self._store.async_load() or {}
        self._painted = {int(x) for x in data.get("leds", [])}
        # manual (service-set) alerts survive restarts
        self.manual_alerts = {
            int(k): color
            for k, v in (data.get("manual") or {}).items()
            if (color := parse_color(v))
        }
        self.paused = bool(data.get("paused", False))
        self._strip_was_on = data.get("strip_was_on")
        self._unsub_started = async_at_started(
            self.hass, self._check_missing_entities
        )
        self._setup_rename_listener()
        self._watch_entities()

        @callback
        def _minute(_now) -> None:
            self.hass.async_create_task(self._minute_tick())

        self._unsub_minute = async_track_time_interval(
            self.hass, _minute, timedelta(seconds=60)
        )

        @callback
        def _health(_now) -> None:
            self.hass.async_create_task(self._health_check())

        self._unsub_health = async_track_time_interval(
            self.hass, _health, timedelta(seconds=30)
        )

        self.refresh_all()
        self._manage_pet()
        self._was_quiet = self._in_quiet()
        await self._sync_quiet_power()
        # Also turns off LEDs painted by a previous run (deleted rules,
        # restarts, disabled pet) that nothing covers anymore.
        await self.push()

    def _watch_entities(self) -> None:
        """(Re)subscribe to every entity the current rules depend on."""
        if self._unsub_state:
            self._unsub_state()
            self._unsub_state = None
        entity_ids = {
            rule[key]
            for rule in self.rules
            for key in (CONF_ENTITY_ID, CONF_COND_ENTITY)
            if rule[key]
        }
        if not entity_ids:
            return

        @callback
        def _state_changed(event: Event) -> None:
            changed = event.data["entity_id"]
            for rule in self.rules:
                if changed in (rule[CONF_ENTITY_ID], rule[CONF_COND_ENTITY]):
                    self._evaluate(rule)
            if changed in self._missing:
                self._check_missing_entities()
            self.hass.async_create_task(self.push())

        self._unsub_state = async_track_state_change_event(
            self.hass, sorted(entity_ids), _state_changed
        )

    async def _minute_tick(self) -> None:
        """Advance quiet hours and the week board."""
        if self._stopped:
            return
        quiet = self._in_quiet()
        changed = quiet != self._was_quiet
        self._was_quiet = quiet
        await self._sync_quiet_power()
        if changed or self.week_enabled:
            await self.push()

    async def async_apply_options(self) -> None:
        """Apply edited rules and settings without a reload.

        Reloading would lose the strip's background colors, running "for N
        minutes" timers and silenced alerts on every edit.
        """
        # No awaits in this part, so the card never sees half-applied rules
        before = {rule[CONF_ID]: rule for rule in self.rules}
        self.rules = normalize_rules(self.entry.options.get(CONF_MAPPINGS, []))
        after = {rule[CONF_ID]: rule for rule in self.rules}
        for rule_id, old in before.items():
            new = after.get(rule_id)
            if new is None or any(new[key] != old[key] for key in TRIGGER_KEYS):
                self._forget(rule_id)
        self.week = self.entry.options.get(CONF_WEEK) or {}
        self.pet = self.entry.options.get(CONF_PET) or {}
        self._pet_pos = 0.0
        self._pet_sleeping = False
        self._was_quiet = self._in_quiet()
        self._watch_entities()
        self.refresh_all()
        self._check_missing_entities()
        self._manage_pet()
        async_dispatcher_send(self.hass, f"{SIGNAL_RULES}_{self.entry.entry_id}")

        async with self._lock:
            if self._configured_segment != self.segment:
                # LED numbers are per segment: clean up the old one first
                await self._send(
                    [
                        v
                        for led in sorted(self._painted | set(self.snapshot or {}))
                        for v in (led, self._background(led))
                    ]
                )
                self.segment = self._configured_segment
                self.snapshot = None
                await self._update_painted(set())
        await self._sync_quiet_power()
        await self.push()

    async def async_stop(self) -> None:
        self._stopped = True
        for unsub in (
            self._unsub_started,
            self._unsub_state,
            self._unsub_blink,
            self._unsub_minute,
            self._unsub_registry,
            self._unsub_pet,
            self._unsub_health,
        ):
            if unsub:
                unsub()
        self._unsub_state = self._unsub_blink = self._unsub_pet = None
        self._unsub_minute = self._unsub_registry = None
        self._unsub_health = self._unsub_started = None
        for rule_id in list(self._pending):
            self._cancel_pending(rule_id)
        self._clear_missing(self._missing)
        self._missing = set()
        async with self._lock:
            pass  # let a write in progress finish before a new manager starts


# ---------- websocket API (used by the Lovelace card) ----------


def _acked_indexes(manager: TaskMapManager) -> list[int]:
    return [
        idx for idx, rule in enumerate(manager.rules) if rule[CONF_ID] in manager.acked
    ]


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/get_config"})
@callback
def ws_get_config(hass, connection, msg) -> None:
    entries = []
    for entry_id, manager in hass.data.get(DOMAIN, {}).items():
        live = {
            led: color
            for led, (color, _effect) in manager.visible_leds().items()
            if color != OFF_COLOR
        }
        entries.append(
            {
                "entry_id": entry_id,
                "host": manager.host,
                "segment": manager.segment,
                "led_count": manager.led_count,
                "rules": manager.rules,
                "revision": rules_revision(manager.rules),
                "active": live,
                "quiet": {
                    "start": manager.entry.options.get(CONF_QUIET_START, ""),
                    "end": manager.entry.options.get(CONF_QUIET_END, ""),
                    "mode": manager.quiet_mode,
                    "dim": round(manager.quiet_dim * 100),
                },
                "intensity": round(manager.intensity * 100),
                "pet": {**manager.pet, "mood": manager.pet_mood},
                "week": dict(manager.week),
                "alerting": [
                    idx
                    for idx, rule in enumerate(manager.rules)
                    if manager.rule_alerts.get(rule[CONF_ID])
                ],
                "acked": _acked_indexes(manager),
                "offline": manager._offline,
                "offline_since": manager.offline_since,
                "paused": manager.paused,
                "webhook_id": manager.webhook_id,
            }
        )
    version = hass.data.get(DATA_CARD, {}).get("version")
    connection.send_result(msg["id"], {"entries": entries, "version": version})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/save_rules",
        vol.Required("entry_id"): str,
        # revision the edit was based on; a mismatch is refused as a conflict
        vol.Optional("revision"): str,
        vol.Required("rules"): [
            {
                vol.Optional(CONF_ID, default=""): str,
                vol.Required(CONF_ENTITY_ID): str,
                vol.Required(CONF_LEDS): [int],
                vol.Required(CONF_COLOR): str,
                vol.Required(CONF_ALERT_STATES): str,
                vol.Optional(CONF_EFFECT, default=DEFAULT_EFFECT): vol.In(EFFECTS),
                vol.Optional(CONF_FOR_MINUTES, default=0): vol.Coerce(float),
                vol.Optional(CONF_FILL_MIN, default=0): vol.Coerce(float),
                vol.Optional(CONF_FILL_MAX, default=100): vol.Coerce(float),
                vol.Optional(CONF_COLOR2, default=""): str,
                vol.Optional(CONF_ENABLED, default=True): bool,
                vol.Optional(CONF_NAME_, default=""): str,
                vol.Optional(CONF_COND_ENTITY, default=""): str,
                vol.Optional(CONF_COND_STATE, default=""): str,
                vol.Optional(CONF_NOTIFY, default=""): str,
            }
        ],
    }
)
@websocket_api.async_response
async def ws_save_rules(hass, connection, msg) -> None:
    entry = hass.config_entries.async_get_entry(msg["entry_id"])
    if entry is None:
        connection.send_error(msg["id"], "not_found", "Config entry not found")
        return
    current = normalize_rules(entry.options.get(CONF_MAPPINGS, []))
    if "revision" in msg and msg["revision"] != rules_revision(current):
        connection.send_error(
            msg["id"], "conflict", "The rules were changed somewhere else"
        )
        return
    rules = msg["rules"]
    if "revision" not in msg:
        rules = adopt_rule_ids(rules, current)
    rules = normalize_rules(rules)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_MAPPINGS: rules}
    )
    connection.send_result(
        msg["id"], {"ok": True, "rules": rules, "revision": rules_revision(rules)}
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/save_settings",
        vol.Required("entry_id"): str,
        vol.Required(CONF_QUIET_START): str,
        vol.Required(CONF_QUIET_END): str,
        vol.Required(CONF_QUIET_MODE): vol.In(QUIET_MODES),
        vol.Optional(CONF_SEGMENT): vol.Coerce(int),
        vol.Optional(CONF_QUIET_DIM): vol.All(vol.Coerce(int), vol.Range(min=5, max=50)),
        vol.Optional(CONF_INTENSITY): vol.All(vol.Coerce(int), vol.Range(min=10, max=100)),
    }
)
@websocket_api.async_response
async def ws_save_settings(hass, connection, msg) -> None:
    entry = hass.config_entries.async_get_entry(msg["entry_id"])
    if entry is None:
        connection.send_error(msg["id"], "not_found", "Config entry not found")
        return
    options = {
        **entry.options,
        CONF_QUIET_START: msg[CONF_QUIET_START],
        CONF_QUIET_END: msg[CONF_QUIET_END],
        CONF_QUIET_MODE: msg[CONF_QUIET_MODE],
    }
    for key in (CONF_SEGMENT, CONF_QUIET_DIM, CONF_INTENSITY):
        if key in msg:
            options[key] = msg[key]
    hass.config_entries.async_update_entry(entry, options=options)
    connection.send_result(msg["id"], {"ok": True})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/set_paused",
        vol.Required("entry_id"): str,
        vol.Required("paused"): bool,
    }
)
@websocket_api.async_response
async def ws_set_paused(hass, connection, msg) -> None:
    manager = hass.data.get(DOMAIN, {}).get(msg["entry_id"])
    if manager is None:
        connection.send_error(msg["id"], "not_found", "Device not found")
        return
    await manager.set_paused(msg["paused"])
    async_dispatcher_send(hass, f"{SIGNAL_UPDATE}_{msg['entry_id']}")
    connection.send_result(msg["id"], {"paused": manager.paused})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/save_week",
        vol.Required("entry_id"): str,
        vol.Required("enabled"): bool,
        vol.Required("start"): vol.Coerce(int),
        vol.Required("per_day"): vol.All(vol.Coerce(int), vol.Range(min=1, max=50)),
        vol.Required("week_start"): vol.In(["mon", "sun"]),
        vol.Required("day_start"): str,
        vol.Required("day_end"): str,
        vol.Required("color"): str,
        vol.Optional("color2", default=""): str,
    }
)
@websocket_api.async_response
async def ws_save_week(hass, connection, msg) -> None:
    entry = hass.config_entries.async_get_entry(msg["entry_id"])
    if entry is None:
        connection.send_error(msg["id"], "not_found", "Config entry not found")
        return
    week = {
        k: msg[k]
        for k in (
            "enabled", "start", "per_day", "week_start",
            "day_start", "day_end", "color", "color2",
        )
    }
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_WEEK: week}
    )
    connection.send_result(msg["id"], {"ok": True})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/resync",
        vol.Required("entry_id"): str,
    }
)
@websocket_api.async_response
async def ws_resync(hass, connection, msg) -> None:
    manager = hass.data.get(DOMAIN, {}).get(msg["entry_id"])
    if manager is None:
        connection.send_error(msg["id"], "not_found", "Device not found")
        return
    await manager.resync()
    connection.send_result(msg["id"], {"ok": True})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/ack_rule",
        vol.Required("entry_id"): str,
        vol.Exclusive("index", "rule"): vol.Coerce(int),
        vol.Exclusive("rule_id", "rule"): str,
    }
)
@websocket_api.async_response
async def ws_ack_rule(hass, connection, msg) -> None:
    """Toggle acknowledgement of a currently-alerting rule."""
    manager = hass.data.get(DOMAIN, {}).get(msg["entry_id"])
    rule = None
    if manager is not None:
        if "rule_id" in msg:
            rule = manager.rule_by_id(msg["rule_id"])
        elif 0 <= msg.get("index", -1) < len(manager.rules):
            rule = manager.rules[msg["index"]]
    if rule is None:
        connection.send_error(msg["id"], "not_found", "Rule not found")
        return
    if rule[CONF_ID] in manager.acked:
        manager.acked.pop(rule[CONF_ID])
    else:
        state = manager.hass.states.get(rule[CONF_ENTITY_ID])
        manager.acked[rule[CONF_ID]] = state.state if state else ""
    manager._evaluate(rule)
    await manager.push()
    connection.send_result(msg["id"], {"acked": _acked_indexes(manager)})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/save_pet",
        vol.Required("entry_id"): str,
        vol.Required("enabled"): bool,
        vol.Required("start"): vol.Coerce(int),
        vol.Required("size"): vol.All(vol.Coerce(int), vol.Range(min=2, max=20)),
        vol.Required("sources"): [str],
    }
)
@websocket_api.async_response
async def ws_save_pet(hass, connection, msg) -> None:
    entry = hass.config_entries.async_get_entry(msg["entry_id"])
    if entry is None:
        connection.send_error(msg["id"], "not_found", "Config entry not found")
        return
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            CONF_PET: {
                "enabled": msg["enabled"],
                "start": msg["start"],
                "size": msg["size"],
                "sources": msg["sources"],
            },
        },
    )
    connection.send_result(msg["id"], {"ok": True})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/test_rule",
        vol.Required("entry_id"): str,
        vol.Required(CONF_LEDS): [int],
        vol.Required(CONF_COLOR): _color_schema,
    }
)
@websocket_api.async_response
async def ws_test_rule(hass, connection, msg) -> None:
    manager = hass.data.get(DOMAIN, {}).get(msg["entry_id"])
    if manager is None:
        connection.send_error(msg["id"], "not_found", "Device not found")
        return
    await manager.flash(
        [int(x) for x in msg[CONF_LEDS]], msg[CONF_COLOR]
    )
    connection.send_result(msg["id"], {"ok": True})


# ---------- setup ----------


async def _async_setup_shared(hass: HomeAssistant) -> None:
    """One-time setup: card asset + websocket commands."""
    if hass.data.get(f"{DOMAIN}_shared"):
        return
    hass.data[f"{DOMAIN}_shared"] = True

    card_path = Path(__file__).parent / "www" / "wled-taskmap-card.js"
    try:
        from homeassistant.components.http import StaticPathConfig

        await hass.http.async_register_static_paths(
            [StaticPathConfig(CARD_URL, str(card_path), True)]
        )
    except ImportError:
        hass.http.register_static_path(CARD_URL, str(card_path), True)
    try:
        from homeassistant.loader import async_get_integration

        version = str((await async_get_integration(hass, DOMAIN)).version)
    except Exception:  # noqa: BLE001
        version = "0"
    # A new URL for every new card, so browsers never reuse a cached old one.
    # The content hash covers changes that come without a version bump.
    content = await hass.async_add_executor_job(card_path.read_bytes)
    digest = hashlib.sha256(content).hexdigest()[:8]
    hass.data[DATA_CARD] = {
        "version": version,
        "url": f"{CARD_URL}?v={version}-{digest}",
    }
    in_resources = await _async_load_card(hass)
    await _async_check_card_cache(hass, version, warn=not in_resources)

    websocket_api.async_register_command(hass, ws_get_config)
    websocket_api.async_register_command(hass, ws_save_rules)
    websocket_api.async_register_command(hass, ws_save_settings)
    websocket_api.async_register_command(hass, ws_save_pet)
    websocket_api.async_register_command(hass, ws_ack_rule)
    websocket_api.async_register_command(hass, ws_resync)
    websocket_api.async_register_command(hass, ws_save_week)
    websocket_api.async_register_command(hass, ws_set_paused)
    websocket_api.async_register_command(hass, ws_test_rule)


def _dashboard_resources(hass: HomeAssistant):
    """Return the editable dashboard resource list, or None in YAML mode."""
    lovelace = hass.data.get("lovelace")
    if isinstance(lovelace, dict):  # before Home Assistant 2025.2
        resources = lovelace.get("resources")
    else:
        resources = getattr(lovelace, "resources", None)
    return resources if hasattr(resources, "async_create_item") else None


def _card_resources(resources) -> list[dict]:
    return [
        item
        for item in resources.async_items()
        if item.get("url", "").partition("?")[0] == CARD_URL
    ]


async def _async_load_card(hass: HomeAssistant) -> bool:
    """Have dashboards load the card; returns whether it's a dashboard resource.

    Dashboards fetch their resources over the websocket, so even a page that the
    companion app cached long ago gets the current card. Extra JS URLs are part
    of the page itself, so they are only the fallback for YAML-managed resources.
    """
    url = hass.data[DATA_CARD]["url"]
    resources = _dashboard_resources(hass)
    if resources is not None:
        try:
            # Loads the stored list if needed. Adding to a list that isn't
            # loaded yet would overwrite the user's other resources.
            await resources.async_get_info()
            wanted = {"res_type": "module", "url": url}
            current, *duplicates = _card_resources(resources) or [None]
            if current is None:
                await resources.async_create_item(wanted)
            elif current["url"] != url:
                await resources.async_update_item(current["id"], wanted)
            for item in duplicates:
                await resources.async_delete_item(item["id"])
            return True
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not add the card to dashboard resources: %s", err)
    add_extra_js_url(hass, url)
    return False


async def _async_check_card_cache(
    hass: HomeAssistant, version: str, warn: bool
) -> None:
    """Warn companion-app users once when the card changed in YAML mode.

    There the card's URL is part of the page, which the companion app caches
    more aggressively than a browser tab. A Repairs issue is delivered over the
    API/websocket, so it reaches those devices even though the card itself won't
    load until the user clears the app's cache.
    """
    store = Store(hass, 1, f"{DOMAIN}_card_version")
    last_version = (await store.async_load()) or {}
    if warn and last_version.get("version") not in (None, version):
        ir.async_create_issue(
            hass,
            DOMAIN,
            "card_cache_stale",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="card_cache_stale",
        )
    await store.async_save({"version": version})


async def _handle_webhook(hass, webhook_id: str, request) -> None:
    """POST {led, color?, action: set|clear|clear_all} lights LEDs externally."""
    manager = None
    for mgr in hass.data.get(DOMAIN, {}).values():
        if mgr.webhook_id == webhook_id:
            manager = mgr
            break
    if manager is None:
        return
    try:
        data = await request.json()
    except ValueError:
        return
    action = str(data.get("action", "set"))
    if action == "clear_all":
        manager.manual_alerts.clear()
    else:
        try:
            led = int(data["led"])
        except (KeyError, ValueError, TypeError):
            return
        if action == "clear":
            manager.manual_alerts.pop(led, None)
        else:
            color = parse_color(data.get("color", DEFAULT_COLOR))
            if color is None:
                _LOGGER.warning("Ignoring webhook alert with an invalid color")
                return
            manager.manual_alerts[led] = color
    await manager._save_state()
    await manager.push()


CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


def _service_manager(hass: HomeAssistant, call: ServiceCall) -> TaskMapManager:
    """Resolve which strip a service call is for.

    Without an entry_id that's the first configured strip, whatever order the
    strips happened to load in.
    """
    entry_id = call.data.get(ATTR_ENTRY_ID)
    if entry_id is None:
        entries = hass.config_entries.async_entries(DOMAIN)
        entry_id = entries[0].entry_id if entries else None
    manager = hass.data.get(DOMAIN, {}).get(entry_id)
    if manager is None:
        raise ServiceValidationError(
            f"WLED Task Map strip {entry_id or ''} is not set up or not loaded"
        )
    return manager


def _async_register_services(hass: HomeAssistant) -> None:
    async def handle_set_alert(call: ServiceCall) -> None:
        manager = _service_manager(hass, call)
        manager.manual_alerts[call.data[ATTR_LED]] = call.data[ATTR_COLOR]
        await manager._save_state()
        await manager.push()

    async def handle_clear_alert(call: ServiceCall) -> None:
        manager = _service_manager(hass, call)
        manager.manual_alerts.pop(call.data[ATTR_LED], None)
        await manager._save_state()
        await manager.push()

    async def handle_clear_all(call: ServiceCall) -> None:
        manager = _service_manager(hass, call)
        manager.manual_alerts.clear()
        await manager._save_state()
        await manager.push()

    hass.services.async_register(
        DOMAIN, SERVICE_SET_ALERT, handle_set_alert, schema=SET_ALERT_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_CLEAR_ALERT, handle_clear_alert, schema=CLEAR_ALERT_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_CLEAR_ALL, handle_clear_all, schema=CLEAR_ALL_SCHEMA
    )


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register the card and services as soon as the integration loads.

    Doing this here instead of only in async_setup_entry closes the window where
    the frontend serves index.html (which bakes in the extra JS URLs) before the
    config entry has finished setting up -- a page loaded in that window never
    fetches the card and shows "Configuration error" until a full reload.
    """
    await _async_setup_shared(hass)
    _async_register_services(hass)
    return True


def _async_migrate_rule_ids(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Give rules saved by older versions an id, keeping their entities."""
    stored = entry.options.get(CONF_MAPPINGS, [])
    if all(rule.get(CONF_ID) for rule in stored):
        return
    rules = normalize_rules(stored)
    registry = er.async_get(hass)
    for idx, (old, new) in enumerate(zip(stored, rules)):
        if old.get(CONF_ID):
            continue
        # entities used to be identified by the rule's position in the list
        entity_id = registry.async_get_entity_id(
            "binary_sensor", DOMAIN, f"{entry.entry_id}_rule_{idx}"
        )
        if entity_id:
            registry.async_update_entity(
                entity_id, new_unique_id=f"{entry.entry_id}_rule_{new[CONF_ID]}"
            )
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_MAPPINGS: rules}
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    _async_migrate_rule_ids(hass, entry)
    # Again here: removing the last strip also removes the card
    await _async_load_card(hass)

    manager = TaskMapManager(hass, entry)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = manager
    await manager.async_start()

    from homeassistant.components import webhook

    manager.webhook_id = f"{DOMAIN}_{entry.entry_id}"
    try:
        webhook.async_register(
            hass,
            DOMAIN,
            f"WLED Task Map ({manager.host})",
            manager.webhook_id,
            _handle_webhook,
        )
    except ValueError:
        pass  # already registered (reload)
    entry.async_on_unload(
        lambda: webhook.async_unregister(hass, manager.webhook_id)
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_update_listener))
    return True


async def _update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    manager: TaskMapManager | None = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if manager is None:
        return
    if entry.data[CONF_HOST] != manager.host or entry.title != manager.title:
        await hass.config_entries.async_reload(entry.entry_id)
    else:
        await manager.async_apply_options()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    manager: TaskMapManager = hass.data[DOMAIN].pop(entry.entry_id)
    await manager.async_stop()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the card from dashboard resources along with the last strip."""
    others = hass.config_entries.async_entries(DOMAIN)
    if any(other.entry_id != entry.entry_id for other in others):
        return
    resources = _dashboard_resources(hass)
    if resources is None:
        return
    await resources.async_get_info()
    for item in _card_resources(resources):
        await resources.async_delete_item(item["id"])
