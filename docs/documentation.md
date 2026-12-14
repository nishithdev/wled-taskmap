# WLED Task Map — Full Documentation

For first-time setup, follow the step-by-step guide in the [README](../README.md). This page is the complete reference.

## Contents

1. [How it works](#how-it-works)
2. [The card](#the-card)
3. [Rule model](#rule-model)
4. [State matching details](#state-matching-details)
5. [Services](#services)
6. [Sensor](#sensor)
7. [WebSocket API](#websocket-api)
8. [Multiple WLED devices](#multiple-wled-devices)
9. [Troubleshooting](#troubleshooting)
10. [Uninstalling](#uninstalling)

## How it works

The integration keeps a set of *rules* (entity → LEDs → trigger states → color). It subscribes to state changes of every watched entity. On any change it recomputes which rules are alerting and pushes the result to your WLED device over its local JSON API (`POST /json/state`) using WLED's individual-LED addressing — alerting rules get their color, non-alerting mapped LEDs are set to black. LEDs that no rule touches are never written to, so the rest of the strip behaves normally.

There is no cloud involved; everything is local HTTP between Home Assistant and the WLED device.

## The card

The **WLED Task Map** card is bundled with the integration and registered automatically as a dashboard resource — you do not need to add it yourself. After an update, dashboards pick up the new card the next time they load; one that was open all along shows a **Reload** button. Add it from the dashboard card picker ("WLED Task Map").

Card YAML (optional):

```yaml
type: custom:wled-taskmap-card
# only needed with multiple WLED Task Map devices:
entry_id: <config entry id>
```

In the card you can:

- See the strip as one dot per LED (count is read live from the device).
- **Add alert**: tap/drag LEDs → pick entity (autocomplete) → tap trigger states (chips are entity-aware: enum/select options, climate HVAC modes, domain defaults, current state) → pick color → save.
- **Edit** ✏️ or **delete** 🗑 any rule. Edits pre-select the rule's LEDs on the strip.
- Saves apply instantly, without interrupting other alerts, silences or "only after" timers.

## Rule model

Rules are stored in the config entry options:

```json
{
  "entity_id": "sensor.printer_status",
  "leds": [2, 3, 4],
  "color": "FF3B30",
  "alert_states": "error,unavailable"
}
```

- `leds` — any set of 0-based LED indices (not necessarily contiguous).
- `color` — RRGGBB hex, no `#`.
- `alert_states` — comma-separated, case-insensitive.
- Rules from versions before 0.4.0 (`led` + `led_count`) are migrated automatically.
- `id` — assigned automatically; ties the rule to its binary sensor, so edits and reordering don't mix them up.
- If two rules light the same LED, the rule lower in the list wins.

## State matching details

- Comparison is against the entity's **state string**, lowercased (`on`, `error`, `below_horizon`…).
- **Numeric thresholds**: a condition starting with `>`, `<`, `>=`, `<=`, `=`, or `!=` is compared numerically — e.g. `>80` alerts when a temperature sensor exceeds 80. Mix freely with state strings: `unavailable,>80`.
- **To-do lists** (`todo.*`) alert whenever the list has at least one pending item. Add a numeric condition (e.g. `>3`) to change the threshold.
- Attribute-based conditions are not supported directly — create a [template binary sensor](https://www.home-assistant.io/integrations/template/) and watch that.

## Effects

Each rule has an effect:

- **solid** (default)
- **blink** — on/off every second, for critical alerts
- **pulse** — full/dim breathing
- **fill** — a live progress bar: the rule's LEDs fill proportionally to the entity's numeric value, scaled between the rule's *from* and *to* values (e.g. 0→100 for a print-progress sensor, 0→10 for a to-do list count). Set *from* higher than *to* for a bar that fills as the value drops. States are ignored for fill rules; they track the value whenever it's numeric, and fill rules are not written to the Logbook.

Blink/pulse are driven by Home Assistant, so they work per-LED even though WLED effects are per-segment.

## Color styles

Next to the color picker, choose how the rule's LED block is colored:

- **single** — every LED in the rule uses the one color.
- **gradient** — pick two colors; LEDs blend from the first to the second across the block. Blending follows the hue wheel, so red → green passes through orange and yellow (a battery fill from red to green reads like a real gauge).
- **rainbow** — a full hue sweep (red → yellow → green → blue → violet) across the block; no color pickers needed.

Color styles combine with any effect. With **fill**, the gradient spans the whole block and the bar reveals it as the value rises — e.g. a 10-LED battery bar shows red at 10%, red-through-yellow at 50%, and the full red→green ramp at 100%. The card previews the exact colors on the strip as you select LEDs.

## Brightness

Two sliders in the card's settings row control how bright alerts are, independent of WLED's own brightness:

- **☀️ Intensity** (10–100%) — scales every alert color, the pet, and static lights. Turn it down if a bare strip blinds you; keep it at 100% behind a diffuser.
- **Night level** (5–50%, shown when quiet hours mode is *Dim alerts*) — how dim alerts get during the quiet window. Combine 100% intensity by day with a 10% night level for bright-by-day, glow-by-night.

Note: WLED's global brightness still multiplies on top — alerts can't exceed the strip's own brightness ceiling.

## Quiet hours

At the bottom of the card, choose what happens between two times (windows may cross midnight):

- **Dim alerts** — alert LEDs at 25% brightness
- **Hide alerts** — alert LEDs off; the rest of the strip is untouched
- **Turn strip off** — powers the whole WLED strip off for the night and back on when the window ends (only if it was on when quiet hours began)

Alerts reappear at full brightness when the window ends. Quiet hours are evaluated in Home Assistant's configured timezone.

## Strip state restore

Before painting its first alert, the integration snapshots what the mapped LEDs were showing (via WLED's live view) and restores those exact colors when all alerts clear — so alerts no longer leave black pixels behind on a strip running an effect or preset.

## Auto-discovery

WLED devices on your network are discovered automatically (zeroconf) — they appear in Settings → Devices & Services as "Discovered", one click to add. Manual setup by IP still works.

## Flap protection ("only after N minutes")

Each rule has an optional delay: the condition must hold continuously for N minutes before the LED lights. Use it for devices that briefly drop off WiFi — e.g. `unavailable` for 5 minutes. If the entity recovers within the window, nothing lights. Clearing is always immediate.

## Repairs and entity renames

- If a watched entity is **renamed**, rules, their "only while" conditions and the pet's watch list update automatically.
- If a watched entity is **deleted**, a warning appears in Settings → Repairs pointing at the dead rule so you can edit or remove it in the card.

## Alert history (Logbook)

Every alert fire and clear is written to the Home Assistant Logbook: *"3D Printer lit LEDs 3-5 (error)"*, *"3D Printer cleared LEDs 3-5"*. To answer "what lit LED 5 last night?", open **Logbook** and filter by the watched entity — or look at the entity's history directly. Entries appear under the watched entity, so they also show in its more-info dialog.

## The LED pet 🐾

An optional tamagotchi that lives in a small block of LEDs and reflects household upkeep. Enable it in the card's settings rows: pick its home (start LED + size, minimum 2) and the entities it "watches" — to-do lists and problem sensors.

Its mood is computed from the watched entities (each pending to-do item, problem state, or unavailable device adds to a neglect score):

| Mood | Looks like | When |
|---|---|---|
| happy 🌱 | bright green, bounces around its home with a glow trail | everything done, no problems |
| content 😌 | soft blue, slow breathing, ambles occasionally | 1–2 things pending |
| grumpy 😾 | dim orange, barely moves | chores piling up |
| sulking 😞 | dim grey, sits motionless in the corner | lots overdue or broken |

Mood changes are written to the Logbook ("LED pet is getting grumpy — chores are piling up") and exposed as `pet_mood` on the Active Alerts sensor, so you can automate on it (notify when the pet starts sulking). The pet sleeps during quiet hours (hidden/strip-off modes) and dims in dim mode. Give it LEDs that no alert rule uses.

## Week board 📅

An ambient weekly calendar on the strip, configured under **⚙ Extras** in the card: pick a start LED, LEDs per day (e.g. 5 × 7 days = 35), Monday or Sunday first, and your day window (default 07:00–23:00). Today's block fills continuously through the day with a gradient between your two colors (default cool blue → warm amber): whole LEDs light fully and the leading LED slowly fades in as its share of the day passes, so the board visibly creeps rather than jumping one LED at a time. Before the day window opens, today is dark. Past days stay fully lit but dim; future days are off. Pairs well with physical labels (sticky notes) next to each day's block. Alert rules mapped to the same LEDs take priority over the board, and everything survives power cycles via resync.

## Static lights (no entity)

When adding an alert, tap **💡 no entity — always lit** in step 2 to make a plain static rule: the selected LEDs simply stay in the chosen color (or gradient/rainbow, with blink/pulse if you like) with no sensor behind them. Useful for zone separators, decorative accents, or "this part of the strip is just a lamp." Pause ⏸ the rule to turn it off.

## Power-cycle resync

The integration checks the device every 30 seconds. If the strip was power-cycled (WLED's uptime reset) or comes back after being unreachable, all alerts, fills, static lights, and the pet are repainted automatically — no more blank strip after flipping the power switch. There's also a manual **↻ sync** button in the card header.

## Backup, export & import

Under **⚙ Extras → 💾 Backup**: **Export** downloads every rule and setting (quiet hours, brightness, segment, week board, pet) as a JSON file; **Import** restores it — rules are replaced, settings applied. Use it as a backup before big changes, to copy a setup between WLED devices, or to share your layout with others.

Manual alerts set via `wled_taskmap.set_alert` now survive Home Assistant restarts.

## Managing alerts day to day

Each rule row in the card has: **⠿ drag handle** (reorder — later rules win on shared LEDs), **🔔/🔕 silence** (shown while alerting: mutes that alert until the entity's state changes again), **⏸/▶ pause** (disable without deleting; row dims), **⧉ duplicate**, **🔦 test flash**, **✏️ edit**, **🗑 delete** (with a 6-second Undo banner). Rules can have an optional custom name shown instead of the entity ID.

The strip dots mirror what's physically lit, refreshed every ~5 seconds, and a banner appears at the top when the WLED device is unreachable. An empty card offers one-tap starter templates (battery gauge, to-do indicator, unavailable-device alert) built from your own entities.

## Locating LEDs

Tap 🔦 on any rule to flash its LEDs three times on the physical strip. Tap a rule's text to open the watched entity's more-info dialog.

## Services

| Service | Fields | Description |
|---|---|---|
| `wled_taskmap.set_alert` | `led` (int), `color` (hex, default `FF0000`) | Light a single LED manually. Survives until cleared. |
| `wled_taskmap.clear_alert` | `led` (int) | Clear one manual alert. |
| `wled_taskmap.clear_all` | — | Clear all manual alerts. |

All three also accept an optional `entry_id` to choose the strip when you have several; without it they use the first strip you added.

Manual alerts layer on top of rule-driven alerts and survive Home Assistant restarts. Use them for things that aren't entities: automation failure handlers, webhooks, CI pipelines.

```yaml
action:
  - service: wled_taskmap.set_alert
    data: {led: 5, color: "FF6600"}
```

## Entities

Each device provides:

- **`switch.<name>_pause_alerts`** — flip on to silence all rule and manual alerts on the strip (the week board and pet keep running, and binary sensors stay truthful). Persisted across restarts; the card shows a banner with a Resume button while paused. Use it in automations: "pause LED alerts when the movie starts."
- **`binary_sensor.<name>_alert_<rule>`** — one per alert rule (fill bars and static lights excluded): `on` while that rule fires, with `watched_entity`, `leds`, and `acknowledged` attributes. Gives every alert a history graph and lets other automations chain off it. Each entity stays with its rule when rules are reordered or edited, and is removed when the rule is deleted.
- **`button.<name>_resync`** — repaints the whole strip, same as the card's ↻ sync.
- **`sensor.<name>_active_alerts`** — see below.

## Per-rule conditions ("only while")

Each rule can be gated by another entity: *only while `person.nishith` is `home`*, or *only while `schedule.work_hours` is `on`* (create a [Schedule helper](https://www.home-assistant.io/integrations/schedule/) for time windows). Set it in the rule form under 🚦; the state defaults to `on`. The rule instantly re-evaluates when the gating entity changes.

## Notifications

Give a rule a notify service (📱 field, e.g. `mobile_app_pixel`) and it sends a push notification when the alert fires — "Printer health lit LEDs 3-5 (error)". Clearing doesn't notify.

## Webhook

Each device registers a webhook (URL shown under ⚙ Extras → 🪝): external tools light LEDs with a plain POST — no HA entity needed:

```bash
curl -X POST https://your-ha/api/webhook/wled_taskmap_<entry_id> \
  -H "Content-Type: application/json" -d '{"led": 5, "color": "FF6600"}'
```

Body fields: `led` (int), `color` (hex, optional), `action` — `set` (default), `clear`, or `clear_all`. These behave exactly like the `set_alert`/`clear_alert` services and persist across restarts. Anyone who can reach the URL can trigger it, so treat it like a secret.

## Sensor

Each device adds `sensor.<name>_active_alerts`:

- **State** — number of active alerts: firing alert rules plus manual alerts, however many LEDs each uses. Fill bars and static lights don't count.
- `alerting_entities` — which watched entities are alerting.
- `manual_leds` — LEDs lit via `set_alert`.
- `watched` — all rules (entity + LEDs).

Useful for notifications, e.g. *"notify me when active alerts > 0 for 10 minutes"*.

## WebSocket API

Used by the card; available to other frontends:

- `wled_taskmap/get_config` → `{entries: [{entry_id, host, segment, led_count, rules, revision, active}]}`
- `wled_taskmap/save_rules` `{entry_id, rules: [...], revision?}` → replaces all rules for that entry and returns the saved `rules` and new `revision`. Pass the `revision` you read to get a `conflict` error instead of overwriting someone else's edit.

## Multiple WLED devices

Add the integration once per WLED device (each with its own IP). Add one card per device, setting `entry_id` in the card YAML to bind it to a specific device. Services use the first strip you added unless you pass `entry_id`.

## Troubleshooting

**The card is outdated after an update, or the app says "Custom element doesn't exist".** Reload the page. If you manage dashboard resources in YAML (`resource_mode: yaml`), the card can't register itself there and the companion app may keep an old copy: add the resource yourself, and change the number after `?v=` whenever you update:

```yaml
lovelace:
  resource_mode: yaml
  resources:
    - url: /wled_taskmap/wled-taskmap-card.js?v=1
      type: module
```

**The card isn't in the card picker.** Hard-refresh the browser (Ctrl/Cmd+Shift+R). In the companion app: close and reopen, or Settings → Companion App → Debugging → Reset frontend cache.

**"No WLED Task Map device found" in the card.** The integration isn't set up yet — Settings → Devices & Services → Add Integration → WLED Task Map.

**"Could not reach the WLED device" during setup.** Verify the IP (WLED app or router), that the strip is powered, and that HA and WLED are on the same network/VLAN.

**LEDs don't light when a rule should fire.** Check the entity's actual state string in Developer Tools → States — it must exactly match a trigger state (e.g. Bambu printers report `RUNNING`, not `printing`; matching is case-insensitive but spelling matters). Also confirm the strip is on — the integration turns it on when an alert fires, but a strip with brightness 0 stays dark.

**LEDs lit that I didn't expect.** A watched entity is probably `unavailable` (device offline) — that's usually the alert working as intended.

**Wrong LEDs light up.** If you use WLED segments, LED indices in rules are relative to the configured segment (default segment 0 = whole strip).

**Errors in logs.** Search Settings → System → Logs for `wled_taskmap` and open an issue with the traceback: https://github.com/nishithdev/wled-taskmap/issues

## Uninstalling

1. Remove the device(s): Settings → Devices & Services → WLED Task Map → delete. Removing the last one also removes the card from your dashboard resources.
2. Remove the card(s) from dashboards.
3. Uninstall via HACS, restart HA.

Mapped LEDs may stay dark until you power-cycle the strip or set a WLED preset.
