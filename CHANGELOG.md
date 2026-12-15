# Changelog

## 0.20.0 (unreleased)

### ⚠️ Breaking changes: check these before updating

Your rules, settings and existing alert sensors carry over automatically. You only need to act if one of these applies to you.

**1. You have more than one strip and use `set_alert`, `clear_alert` or `clear_all`**

These actions used to go to whichever strip loaded last, which could change after a restart. They now go to the **first strip you added**.

*What to do:* choose the strip in each automation. In the automation editor, open the action and pick it under **Strip**. In YAML this is `entry_id`:

```yaml
action: wled_taskmap.set_alert
data:
  entry_id: 01ABC...   # filled in when you pick the strip in the editor
  led: 5
  color: "FF6600"
```

**2. You use the Active Alerts sensor in an automation or template**

It used to count lit LEDs. It now counts alerts, so one rule on 10 LEDs reads `1` instead of `10`. Fill bars and static lights no longer count.

*What to do:* lower any threshold that was based on LEDs. "Above 0" still works, unless you relied on it for a fill bar or static light.

**3. You call `set_alert` or the webhook with a color that isn't hex**

Names such as `red` never worked properly. `set_alert` now stops with an error, and the webhook ignores the request and logs a warning.

*What to do:* use `RRGGBB`, and keep the quotes in YAML: `color: "FF0000"`.

**4. You use a rule's binary sensor in an automation**

Sensors used to follow a rule's position in the list, so deleting or reordering rules could leave a sensor watching the wrong one. From now on each sensor stays with its rule and is removed when the rule is deleted. Leftover sensors from rules you deleted earlier are removed when you update.

*What to do:* open each alert sensor you use and check that its `watched_entity` attribute is the one you expect. If it was already mixed up, point your automation at the right sensor.

### When updating

- **Avoid updating during "turn strip off" quiet hours.** If you do, the strip stays off the next morning, once. Turn it on by hand.
- **Reload your dashboards afterwards.** If the companion app still shows the old card, reset its frontend cache once: Settings → Companion App → Debugging. Later updates shouldn't need this, unless you manage dashboard resources in YAML.
- **Going back to an older version** creates new alert sensors, so make a Home Assistant backup first.

### Fixed

- The companion app and browsers pick up new versions of the card. It is now registered as a dashboard resource, and a dashboard left open during an update shows a Reload button.
- Numeric conditions such as "below 20" can be added again.
- Security: colors, entity states and imported backups can no longer inject code into the dashboard. Updating is recommended for everyone.
- Clearing a manual alert turns its LED off even while another alert is active.
- New alerts turn the strip on even when the week board or static lights are in use.
- The card recovers by itself if it was opened while Home Assistant was starting.
- Editing rules on two devices no longer loses changes.
- Editing a rule or setting no longer resets other alerts' timers, silences or background colors.
- Renaming an entity also updates "only while" conditions and the pet's watch list.
- Fill bars can end at 0 or run downward.
- Restarting during quiet hours no longer turns on a strip that was off.
- Missing-entity warnings no longer appear by mistake at startup, and clear once fixed.
- The card's live view respects pause and quiet hours.
- Live updates no longer clear a field you are typing in.
