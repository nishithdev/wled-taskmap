/* WLED Task Map card - visual LED rule builder.
   Add via dashboard: type "custom:wled-taskmap-card" (appears in the card picker). */

// Keep in step with "version" in manifest.json (checked by the tests)
const CARD_VERSION = "0.19.0";

const SUGGESTED_STATES = ["unavailable", "unknown", "error", "problem", "on", "off", "open", "failed", "idle"];

// Known possible states per domain (besides unavailable/unknown, which always apply)
const DOMAIN_STATES = {
  light: ["on", "off"],
  switch: ["on", "off"],
  binary_sensor: ["on", "off"],
  input_boolean: ["on", "off"],
  automation: ["on", "off"],
  script: ["on", "off"],
  fan: ["on", "off"],
  cover: ["open", "closed", "opening", "closing"],
  lock: ["locked", "unlocked", "locking", "unlocking", "jammed"],
  person: ["home", "not_home"],
  device_tracker: ["home", "not_home"],
  sun: ["above_horizon", "below_horizon"],
  media_player: ["playing", "paused", "idle", "off", "on", "standby", "buffering"],
  vacuum: ["cleaning", "docked", "paused", "idle", "returning", "error"],
  climate: ["off", "heat", "cool", "heat_cool", "auto", "dry", "fan_only"],
  timer: ["idle", "active", "paused"],
  update: ["on", "off"],
  alarm_control_panel: ["disarmed", "armed_home", "armed_away", "armed_night", "pending", "triggered"],
  water_heater: ["off", "eco", "electric", "performance", "high_demand", "heat_pump", "gas"],
  calendar: ["on", "off"],
  weather: ["clear-night", "cloudy", "fog", "hail", "lightning", "partlycloudy", "pouring", "rainy", "snowy", "sunny", "windy"],
  printer: ["idle", "printing", "error"],
};

// Escapes user-controlled text (entity friendly_name, rule names) before it's
// interpolated into innerHTML template strings, so a crafted name can't inject
// markup/script into the dashboard.
function esc(value) {
  return String(value).replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
}

// Colors are interpolated into style attributes. Anything that isn't plain
// RRGGBB (or RRGGBBWW) hex is replaced, never passed through.
function hexColor(value, fallback = "000000") {
  const hex = String(value ?? "").replace(/^#/, "");
  return "#" + (/^([0-9a-f]{6}|[0-9a-f]{8})$/i.test(hex) ? hex : fallback);
}

// parseFloat that keeps 0, unlike `parseFloat(v) || fallback`
function num(value, fallback) {
  const n = parseFloat(value);
  return Number.isNaN(n) ? fallback : n;
}

// Whether version a is older than b, e.g. "0.9.1" < "0.19.0"
function isOlder(a, b) {
  const [x, y] = [a, b].map((v) => String(v).split(".").map((n) => parseInt(n, 10) || 0));
  for (let i = 0; i < 3; i++) if ((x[i] || 0) !== (y[i] || 0)) return (x[i] || 0) < (y[i] || 0);
  return false;
}

class WledTaskmapCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._selected = new Set();
    this._rules = [];
    this._editing = null; // id of the rule being edited, or null
    this._formOpen = false;
    this._form = { entity: "", states: new Set(), color: "#FF0000", effect: "solid" };
    this._quiet = { start: "", end: "", mode: "off" };
    this._segment = 0;
    this._pet = { enabled: false, start: 0, size: 3, sources: [] };
    this._week = { enabled: false, start: 0, per_day: 5, week_start: "mon", day_start: "07:00", day_end: "23:00", color: "00A6FF", color2: "FFB300" };
    this._showSettings = false;
    this._dragging = false;
    this._dragMode = true;
    this._loaded = false;
  }

  setConfig(config) { this._config = config || {}; }
  static getStubConfig() { return {}; }
  getCardSize() { return 5; }

  set hass(hass) {
    this._hass = hass;
    if (!this._loaded) { this._loaded = true; this._load(); return; }
    // light live refresh: every ~5s pull alert/connection state. Without an
    // entry, keep looking for one: after a Home Assistant restart the card can
    // load before the integration has finished setting up.
    const now = Date.now();
    if (!this._lastPoll || now - this._lastPoll > 5000) {
      this._lastPoll = now;
      if (this._entry) this._poll(); else this._load();
    }
  }

  // True while the user is in a field that a re-render would reset
  _busy() {
    return !!this.shadowRoot.activeElement?.matches("input, select");
  }

  async _fetchEntry() {
    const data = await this._hass.callWS({ type: "wled_taskmap/get_config" });
    this._serverVersion = data.version;
    return (data.entries || []).find((e) => e.entry_id === this._entry.entry_id);
  }

  async _poll() {
    try {
      const seq = this._saveSeq;
      const fresh = await this._fetchEntry();
      // Skipped updates are picked up by the next poll
      if (!fresh || seq !== this._saveSeq || this._formOpen || this._busy()) return;
      const key = JSON.stringify([fresh.active, fresh.alerting, fresh.acked, fresh.offline, fresh.pet?.mood, fresh.paused, fresh.revision, fresh.led_count, this._serverVersion]);
      if (key !== this._liveKey) {
        this._liveKey = key;
        Object.assign(this._entry, {
          active: fresh.active, alerting: fresh.alerting, acked: fresh.acked,
          offline: fresh.offline, offline_since: fresh.offline_since,
          paused: fresh.paused, webhook_id: fresh.webhook_id,
          revision: fresh.revision, led_count: fresh.led_count,
        });
        this._rules = fresh.rules || [];
        if (this._pet) this._pet.mood = fresh.pet?.mood;
        this._render();
      }
    } catch (e) { /* transient */ }
  }

  async _ack(i) {
    const res = await this._hass.callWS({
      type: "wled_taskmap/ack_rule", entry_id: this._entry.entry_id, rule_id: this._rules[i].id,
    });
    this._entry.acked = res.acked;
    this._render();
  }

  async _togglePause(i) {
    const id = this._rules[i].id;
    await this._edit((rules) => rules.map((r) => (r.id === id ? { ...r, enabled: r.enabled === false } : r)));
  }

  async _duplicate(i) {
    const id = this._rules[i].id;
    await this._edit((rules) => {
      const at = rules.findIndex((r) => r.id === id);
      if (at < 0) return rules;
      const copy = { ...rules[at], id: "", name: rules[at].name ? rules[at].name + " (copy)" : "" };
      rules.splice(at + 1, 0, copy);
      return rules;
    });
  }

  async _move(from, to) {
    if (to < 0 || to >= this._rules.length || from === to) return;
    const id = this._rules[from].id, targetId = this._rules[to].id;
    await this._edit((rules) => {
      const src = rules.findIndex((r) => r.id === id), dst = rules.findIndex((r) => r.id === targetId);
      if (src < 0 || dst < 0) return rules;
      const [r] = rules.splice(src, 1);
      rules.splice(dst, 0, r);
      return rules;
    });
  }

  async _load() {
    try {
      const data = await this._hass.callWS({ type: "wled_taskmap/get_config" });
      this._serverVersion = data.version;
      const entries = data.entries || [];
      this._entry = this._config.entry_id
        ? entries.find((e) => e.entry_id === this._config.entry_id)
        : entries[0];
      if (this._entry) {
        this._rules = JSON.parse(JSON.stringify(this._entry.rules || []));
        this._quiet = Object.assign({ start: "", end: "", mode: "off", dim: 25 }, this._entry.quiet || {});
        this._intensity = this._entry.intensity ?? 100;
        this._segment = this._entry.segment ?? 0;
        this._pet = Object.assign({ enabled: false, start: 0, size: 3, sources: [] }, this._entry.pet || {});
        this._week = Object.assign(this._week, this._entry.week || {});
      }
      this._render();
    } catch (e) {
      this.shadowRoot.innerHTML = `<ha-card><div style="padding:16px">WLED Task Map: ${esc(e.message || e)}</div></ha-card>`;
    }
  }

  // Save rules: `change` gets the current list and returns the new one. If the
  // rules were edited elsewhere meanwhile, it is re-applied to the latest list,
  // so `change` should find rules by id, not by position.
  async _save(change) {
    this._saveSeq++;
    try {
      for (let attempt = 0; ; attempt++) {
        try {
          const res = await this._hass.callWS({
            type: "wled_taskmap/save_rules",
            entry_id: this._entry.entry_id,
            revision: this._entry.revision,
            rules: change(JSON.parse(JSON.stringify(this._rules))).map((r) => ({
              id: r.id || "",
              entity_id: r.entity_id,
              leds: r.leds,
              color: r.color.replace("#", "").toUpperCase(),
              alert_states: r.alert_states,
              effect: r.effect || "solid",
              for_minutes: r.for_minutes || 0,
              fill_min: r.fill_min ?? 0,
              fill_max: r.fill_max ?? 100,
              color2: r.color2 || "",
              enabled: r.enabled !== false,
              name: r.name || "",
              cond_entity: r.cond_entity || "",
              cond_state: r.cond_state || "",
              notify: r.notify || "",
            })),
          });
          this._rules = res.rules;
          this._entry.revision = res.revision;
          this._lastPoll = 0; // alert states follow on the next update
          return;
        } catch (e) {
          if (e.code !== "conflict" || attempt) throw e;
          const fresh = await this._fetchEntry();
          if (!fresh) throw e;
          this._rules = fresh.rules;
          this._entry.revision = fresh.revision;
        }
      }
    } finally {
      this._saveSeq++;
    }
  }

  // _save + re-render; reports failures and returns whether it worked
  async _edit(change) {
    let error = null;
    try { await this._save(change); } catch (e) { error = e; }
    this._render();
    if (error) this._flash("Could not save: " + (error.message || error));
    return !error;
  }

  async _saveQuiet() {
    await this._hass.callWS({
      type: "wled_taskmap/save_settings",
      entry_id: this._entry.entry_id,
      quiet_start: this._quiet.start || "",
      quiet_end: this._quiet.end || "",
      quiet_mode: this._quiet.mode || "off",
      segment: parseInt(this._segment, 10) || 0,
      quiet_dim: Math.min(50, Math.max(5, parseInt(this._quiet.dim, 10) || 25)),
      intensity: Math.min(100, Math.max(10, parseInt(this._intensity, 10) || 100)),
    });
  }

  async _testRule(i) {
    const r = this._rules[i];
    await this._hass.callWS({
      type: "wled_taskmap/test_rule",
      entry_id: this._entry.entry_id,
      leds: r.leds,
      color: r.color,
    });
  }

  async _savePet() {
    await this._hass.callWS({
      type: "wled_taskmap/save_pet",
      entry_id: this._entry.entry_id,
      enabled: !!this._pet.enabled,
      start: parseInt(this._pet.start, 10) || 0,
      size: Math.max(2, parseInt(this._pet.size, 10) || 3),
      sources: this._pet.sources || [],
    });
  }

  async _saveWeek() {
    await this._hass.callWS({
      type: "wled_taskmap/save_week",
      entry_id: this._entry.entry_id,
      enabled: !!this._week.enabled,
      start: parseInt(this._week.start, 10) || 0,
      per_day: Math.max(1, parseInt(this._week.per_day, 10) || 5),
      week_start: this._week.week_start === "sun" ? "sun" : "mon",
      day_start: this._week.day_start || "07:00",
      day_end: this._week.day_end || "23:00",
      color: (this._week.color || "00A6FF").replace("#", "").toUpperCase(),
      color2: (this._week.color2 || "").replace("#", "").toUpperCase(),
    });
  }

  _exportConfig() {
    const data = {
      wled_taskmap_export: 1,
      rules: this._rules,
      quiet: this._quiet,
      intensity: this._intensity,
      segment: this._segment,
      week: this._week,
      pet: this._pet,
    };
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "wled-taskmap-backup.json";
    a.click();
    URL.revokeObjectURL(a.href);
  }

  async _importConfig(file) {
    try {
      const data = JSON.parse(await file.text());
      if (!data.wled_taskmap_export || !Array.isArray(data.rules)) {
        return this._flash("Not a WLED Task Map backup file");
      }
      await this._save(() => data.rules);
      if (data.quiet) { this._quiet = data.quiet; }
      if (data.intensity != null) this._intensity = data.intensity;
      if (data.segment != null) this._segment = data.segment;
      await this._saveQuiet();
      if (data.week) { this._week = data.week; await this._saveWeek(); }
      if (data.pet) { this._pet = data.pet; await this._savePet(); }
      this._render();
      this._flash(`Imported ${data.rules.length} rule(s) and settings`);
    } catch (e) {
      this._flash("Import failed: " + (e.message || e));
    }
  }

  // Shown when this page still runs an older card than the integration, e.g. a
  // dashboard that stayed open during an update
  _updateHtml() {
    if (!this._serverVersion || !isOlder(CARD_VERSION, this._serverVersion)) return "";
    let tried = false;
    try { tried = sessionStorage.getItem("wled-taskmap-reload") === this._serverVersion; } catch (e) { /* storage blocked */ }
    return `<div class="banner undo"><ha-icon icon="mdi:update"></ha-icon> ${tried
      ? "Still showing the old card. Clear your browser's or the companion app's cache, then reopen it."
      : "This card was updated."} <button class="chip reloadbtn">Reload</button></div>`;
  }

  _reload() {
    try { sessionStorage.setItem("wled-taskmap-reload", this._serverVersion); } catch (e) { /* storage blocked */ }
    location.reload();
  }

  _moreInfo(entityId) {
    const ev = new CustomEvent("hass-more-info", {
      bubbles: true, composed: true, detail: { entityId },
    });
    this.dispatchEvent(ev);
  }

  // ---------- interactions ----------

  _toggleLed(i) {
    if (this._selected.has(i)) this._selected.delete(i); else this._selected.add(i);
    this._render();
  }

  _openForm(editIndex = null) {
    this._formOpen = true;
    this._editing = editIndex === null ? null : this._rules[editIndex].id;
    if (editIndex !== null) {
      const r = this._rules[editIndex];
      this._selected = new Set(r.leds);
      this._form = {
        entity: r.entity_id,
        states: new Set(r.alert_states.split(",").map((s) => s.trim()).filter(Boolean)),
        color: hexColor(r.color, "FF0000"),
        effect: r.effect || "solid",
        forMin: r.for_minutes || 0,
        fillMin: r.fill_min ?? 0,
        fillMax: r.fill_max ?? 100,
        colorStyle: r.color2 === "RAINBOW" ? "rainbow" : r.color2 ? "gradient" : "single",
        color2: r.color2 && r.color2 !== "RAINBOW" ? hexColor(r.color2, "00C853") : "#00C853",
        name: r.name || "",
        enabled: r.enabled !== false,
        static: !r.entity_id,
        condEntity: r.cond_entity || "",
        condState: r.cond_state || "",
        notify: r.notify || "",
      };
    } else {
      this._form = { entity: "", states: new Set(["unavailable", "error"]), color: "#FF0000", effect: "solid", forMin: 0, fillMin: 0, fillMax: 100, colorStyle: "single", color2: "#00C853", name: "", enabled: true, static: false, condEntity: "", condState: "", notify: "" };
    }
    this._render();
  }

  _openStarter(preset) {
    this._openForm(null);
    Object.assign(this._form, preset);
    this._render();
  }

  _closeForm() {
    this._formOpen = false;
    this._editing = null;
    this._selected.clear();
    this._render();
  }

  async _submitForm() {
    const leds = [...this._selected].sort((a, b) => a - b);
    const isStatic = !!this._form.static;
    const entity = isStatic ? "" : this._form.entity.trim();
    if (!isStatic && (!entity || !this._hass.states[entity])) return this._flash("Pick a valid entity");
    if (!leds.length) return this._flash("Tap some LEDs on the strip first");
    const isTodo = entity.startsWith("todo.");
    const isFill = this._form.effect === "fill";
    if (isStatic && isFill) return this._flash("Fill needs a sensor — pick another effect");
    const cond = (this._form.condEntity || "").trim();
    if (cond && !this._hass.states[cond]) return this._flash("The 'only while' entity doesn't exist");
    if (!isStatic && !isTodo && !isFill && !this._form.states.size) return this._flash("Pick at least one state");
    const id = this._editing;
    const rule = {
      id: id || "",
      entity_id: entity,
      leds,
      color: this._form.color.replace("#", "").toUpperCase(),
      alert_states: [...this._form.states].join(","),
      effect: this._form.effect || "solid",
      for_minutes: Math.max(0, parseFloat(this._form.forMin) || 0),
      fill_min: num(this._form.fillMin, 0),
      fill_max: num(this._form.fillMax, 100),
      color2: this._form.colorStyle === "rainbow" ? "RAINBOW"
        : this._form.colorStyle === "gradient" ? this._form.color2.replace("#", "").toUpperCase() : "",
      name: (this._form.name || "").trim(),
      enabled: this._form.enabled !== false,
      cond_entity: (this._form.condEntity || "").trim(),
      cond_state: (this._form.condState || "").trim(),
      notify: (this._form.notify || "").trim().replace(/^notify\./, ""),
    };
    const saved = await this._edit((rules) => {
      const at = rules.findIndex((r) => r.id === id);
      if (id !== null && at >= 0) rules[at] = rule; else rules.push(rule);
      return rules;
    });
    if (saved) this._closeForm(); // otherwise keep the form so nothing is lost
  }

  async _deleteRule(i) {
    const rule = this._rules[i];
    if (!await this._edit((rules) => rules.filter((r) => r.id !== rule.id))) return;
    clearTimeout(this._undoTimer);
    this._undo = { rule, index: i };
    this._render();
    const expire = () => {
      if (this._busy()) { this._undoTimer = setTimeout(expire, 1000); return; }
      this._undo = null;
      this._render();
    };
    this._undoTimer = setTimeout(expire, 6000);
  }

  async _undoDelete() {
    if (!this._undo) return;
    clearTimeout(this._undoTimer);
    const { rule, index } = this._undo;
    this._undo = null;
    await this._edit((rules) => {
      rules.splice(Math.min(index, rules.length), 0, rule);
      return rules;
    });
  }

  _flash(msg) {
    const el = this.shadowRoot.querySelector(".flash");
    if (el) { el.textContent = msg; el.style.opacity = 1; setTimeout(() => (el.style.opacity = 0), 2500); }
  }

  _entityStateSuggestions() {
    const entity = this._form.entity.trim();
    const st = this._hass.states[entity];
    const set = new Set();
    if (st) {
      // Entity-specific possible states, most relevant first
      const domain = entity.split(".")[0];
      const attrs = st.attributes || {};
      // Enum sensors / select / input_select expose their full option list
      (attrs.options || []).forEach((o) => set.add(String(o)));
      if (domain === "climate") (attrs.hvac_modes || []).forEach((m) => set.add(String(m)));
      (DOMAIN_STATES[domain] || []).forEach((s) => set.add(s));
      set.add(st.state); // whatever it reports right now
      set.add("unavailable");
      set.add("unknown");
    } else {
      SUGGESTED_STATES.forEach((s) => set.add(s));
    }
    this._form.states.forEach((s) => set.add(s));
    return [...set];
  }

  // ---------- rendering ----------

  _starterHtml() {
    const states = this._hass.states;
    const ids = Object.keys(states);
    const battery = ids.find((e) => states[e].attributes?.device_class === "battery"
      && /phone|pixel|iphone|galaxy/i.test(states[e].attributes?.friendly_name || e))
      || ids.find((e) => states[e].attributes?.device_class === "battery");
    const todo = ids.find((e) => e.startsWith("todo."));
    const opts = [];
    if (battery) opts.push(`<button class="chip starter" data-starter="battery" data-ent="${esc(battery)}"><ha-icon icon="mdi:battery-70"></ha-icon> Battery gauge for ${esc(states[battery].attributes?.friendly_name || battery)}</button>`);
    if (todo) opts.push(`<button class="chip starter" data-starter="todo" data-ent="${esc(todo)}"><ha-icon icon="mdi:format-list-checks"></ha-icon> Light up when ${esc(states[todo].attributes?.friendly_name || todo)} has items</button>`);
    opts.push(`<button class="chip starter" data-starter="unavailable"><ha-icon icon="mdi:alert-outline"></ha-icon> Alert when a device goes unavailable</button>`);
    return `<div class="empty">No alerts yet — try one of these, or tap “Add alert”:</div>
      <div class="chips" style="margin:4px 0 8px">${opts.join("")}</div>`;
  }

  static _hsv2hex(h, s, v) {
    const f = (n) => { const k = (n + h * 6) % 6; return v - v * s * Math.max(0, Math.min(k, 4 - k, 1)); };
    return "#" + [f(5), f(3), f(1)].map((x) => Math.round(x * 255).toString(16).padStart(2, "0")).join("");
  }

  static _hex2hsv(hex) {
    const r = parseInt(hex.slice(1, 3), 16) / 255, g = parseInt(hex.slice(3, 5), 16) / 255, b = parseInt(hex.slice(5, 7), 16) / 255;
    const mx = Math.max(r, g, b), mn = Math.min(r, g, b), d = mx - mn;
    let h = 0;
    if (d) h = mx === r ? ((g - b) / d % 6) / 6 : mx === g ? ((b - r) / d + 2) / 6 : ((r - g) / d + 4) / 6;
    if (h < 0) h += 1;
    return [h, mx ? d / mx : 0, mx];
  }

  _previewColor(i) {
    // Gradient/rainbow-aware color for selected LED i (matches backend hue blending)
    const sel = [...this._selected].sort((a, b) => a - b);
    const pos = sel.indexOf(i), n = sel.length;
    const t = n > 1 ? pos / (n - 1) : 0;
    if (this._form.colorStyle === "rainbow") return WledTaskmapCard._hsv2hex(0.75 * t, 1, 1);
    if (this._form.colorStyle === "gradient") {
      const [h1, s1, v1] = WledTaskmapCard._hex2hsv(this._form.color);
      const [h2, s2, v2] = WledTaskmapCard._hex2hsv(this._form.color2);
      let dh = h2 - h1;
      if (dh > 0.5) dh -= 1; else if (dh < -0.5) dh += 1;
      return WledTaskmapCard._hsv2hex(((h1 + dh * t) % 1 + 1) % 1, s1 + (s2 - s1) * t, v1 + (v2 - v1) * t);
    }
    return this._form.color;
  }

  static _ruleColorAt(rule, i) {
    const block = [...rule.leds].sort((a, b) => a - b);
    const pos = block.indexOf(i), n = block.length;
    const t = n > 1 ? pos / (n - 1) : 0;
    if (rule.color2 === "RAINBOW") return WledTaskmapCard._hsv2hex(0.75 * t, 1, 1);
    if (rule.color2) {
      const [h1, s1, v1] = WledTaskmapCard._hex2hsv(hexColor(rule.color));
      const [h2, s2, v2] = WledTaskmapCard._hex2hsv(hexColor(rule.color2));
      let dh = h2 - h1;
      if (dh > 0.5) dh -= 1; else if (dh < -0.5) dh += 1;
      return WledTaskmapCard._hsv2hex(((h1 + dh * t) % 1 + 1) % 1, s1 + (s2 - s1) * t, v1 + (v2 - v1) * t);
    }
    return hexColor(rule.color);
  }

  // Recolor the selected LEDs in place. A full render would replace the color
  // input and close the browser's picker while the user is still choosing.
  _recolorSelection() {
    this.shadowRoot.querySelectorAll(".led.sel").forEach((led) => {
      const color = this._previewColor(+led.dataset.i);
      led.style.background = color;
      led.style.boxShadow = `0 0 6px ${color}`;
    });
  }

  _ledColor(i) {
    if (this._selected.has(i)) return null; // selection style wins
    for (let r = this._rules.length - 1; r >= 0; r--) {
      if (this._rules[r].leds.includes(i)) return WledTaskmapCard._ruleColorAt(this._rules[r], i);
    }
    return null;
  }

  _render() {
    if (!this._entry) {
      this.shadowRoot.innerHTML =
        `<ha-card><div style="padding:16px">No WLED Task Map device found. Add the integration first (Settings → Devices &amp; Services).</div></ha-card>`;
      return;
    }
    const n = this._entry.led_count || 30;
    const isFill = this._form.effect === "fill";
    const entId = this._form.entity.trim();
    const editingTodo = !isFill && entId.startsWith("todo.");
    const entState = this._hass.states[entId];
    // Numeric sensor (battery %, temperature...) without a fixed option list
    const isNumeric = !isFill && !editingTodo && !!entState
      && !(entState.attributes || {}).options
      && entState.state !== "" && !isNaN(parseFloat(entState.state)) && isFinite(entState.state);

    const live = this._entry.active || {};
    // day markers under the first LED of each week-board block
    const dayLbl = {};
    if (this._week?.enabled) {
      const letters = this._week.week_start === "sun"
        ? ["S", "M", "T", "W", "T", "F", "S"] : ["M", "T", "W", "T", "F", "S", "S"];
      const per = Math.max(1, parseInt(this._week.per_day, 10) || 5);
      const wstart = parseInt(this._week.start, 10) || 0;
      for (let d = 0; d < 7; d++) dayLbl[wstart + d * per] = letters[d];
    }
    const leds = Array.from({ length: n }, (_, i) => {
      const ruleColor = this._ledColor(i);
      const sel = this._selected.has(i);
      const pc = sel ? this._previewColor(i) : null;
      const liveColor = !this._formOpen && live[i] ? hexColor(live[i]) : null;
      const style = sel
        ? `background:${pc};box-shadow:0 0 6px ${pc};border-color:var(--primary-text-color)`
        : liveColor
        ? `background:${liveColor};box-shadow:0 0 8px ${liveColor}`
        : ruleColor
        ? `background:${ruleColor};opacity:.45`
        : "";
      return `<div class="led ${sel ? "sel" : ""}" data-i="${i}" ${dayLbl[i] ? `data-lbl="${dayLbl[i]}"` : ""} style="${style}" title="LED ${i}${liveColor ? " (lit now)" : ""}"></div>`;
    }).join("");

    const alerting = new Set(this._entry.alerting || []);
    const acked = new Set(this._entry.acked || []);
    const rules = this._rules.map((r, i) => {
      const paused = r.enabled === false;
      const isStatic = !r.entity_id;
      const name = r.name || (isStatic ? "Static light" : this._hass.states[r.entity_id]?.attributes?.friendly_name || r.entity_id);
      const when = isStatic
        ? "always lit"
        : r.effect === "fill"
        ? `fills ${esc(r.fill_min ?? 0)}–${esc(r.fill_max ?? 100)}`
        : r.entity_id.startsWith("todo.")
        ? "has pending items"
        : `is ${esc(r.alert_states.split(",").join(" / "))}`;
      const ledsTxt = r.leds.length > 6 ? `${r.leds.length} LEDs` : `LED ${esc(r.leds.join(", "))}`;
      const fx = (r.effect === "blink" ? " · blinks" : r.effect === "pulse" ? " · pulses" : r.effect === "fill" ? " · fill bar" : "")
        + (r.color2 === "RAINBOW" ? " · rainbow" : r.color2 ? " · gradient" : "")
        + (r.for_minutes > 0 ? ` · after ${esc(r.for_minutes)}m` : "")
        + (r.cond_entity ? ` · while ${esc(r.cond_entity.split(".").pop())} is ${esc(r.cond_state || "on")}` : "")
        + (r.notify ? " · notifies" : "")
        + (paused ? " · paused" : acked.has(i) ? " · silenced" : "");
      const ackBtn = !paused && !isStatic && (alerting.has(i) || acked.has(i))
        ? `<button class="icon" data-ack="${i}" title="${acked.has(i) ? "Un-silence" : "Silence until the state changes"}">${acked.has(i) ? '<ha-icon icon="mdi:bell-off-outline"></ha-icon>' : '<ha-icon icon="mdi:bell-ring-outline"></ha-icon>'}</button>`
        : "";
      return `<div class="rule ${paused ? "paused" : ""}" draggable="true" data-idx="${i}">
        <div class="rmain">
          <span class="drag" title="Drag to reorder (later rules win on shared LEDs)"><ha-icon icon="mdi:drag-vertical"></ha-icon></span>
          <span class="dot" style="background:${hexColor(r.color)}${alerting.has(i) && !paused ? ";box-shadow:0 0 6px " + hexColor(r.color) : ""}"></span>
          <span class="rtext" ${isStatic ? "" : `data-info="${esc(r.entity_id)}"`} title="${isStatic ? "" : "Show entity details"}"><b>${esc(name)}</b> ${when} → ${ledsTxt}${fx}</span>
        </div>
        <div class="ractions">
          ${ackBtn}
          <button class="icon" data-pause="${i}" title="${paused ? "Resume this alert" : "Pause this alert"}">${paused ? '<ha-icon icon="mdi:play"></ha-icon>' : '<ha-icon icon="mdi:pause"></ha-icon>'}</button>
          <button class="icon" data-dup="${i}" title="Duplicate"><ha-icon icon="mdi:content-copy"></ha-icon></button>
          <button class="icon" data-test="${i}" title="Flash these LEDs on the strip"><ha-icon icon="mdi:flashlight"></ha-icon></button>
          <button class="icon" data-edit="${i}" title="Edit"><ha-icon icon="mdi:pencil-outline"></ha-icon></button>
          <button class="icon" data-del="${i}" title="Delete"><ha-icon icon="mdi:delete-outline"></ha-icon></button>
        </div>
      </div>`;
    }).join("") || (this._formOpen ? "" : this._starterHtml());

    const stateChips = this._formOpen && !editingTodo
      ? this._entityStateSuggestions().map((s) =>
          `<button class="chip ${this._form.states.has(s) ? "on" : ""}" data-state="${esc(s)}">${esc(s)}</button>`
        ).join("")
      : "";

    const entityOptions = this._formOpen
      ? Object.keys(this._hass.states).sort().map((e) => `<option value="${esc(e)}">`).join("")
      : "";

    const form = this._formOpen ? `
      <div class="form">
        <div class="step"><span class="num">1</span> Tap the LEDs on the strip above that should light up <span class="count">(${this._selected.size} selected)</span></div>
        <div class="step"><span class="num">2</span> When this entity…
          <button class="chip ${this._form.static ? "on" : ""}" style="margin-left:8px" data-static title="No entity: these LEDs are simply always lit in the chosen color">no entity — always lit</button></div>
        ${this._form.static ? `<div class="hint">Static light: these LEDs are always lit in the chosen color. Pause ⏸ the rule to turn them off.</div>`
          : `<input class="entity" list="entities" placeholder="Start typing… e.g. sensor.printer" value="${esc(this._form.entity)}">
        <datalist id="entities">${entityOptions}</datalist>`}
        ${this._form.static ? "" : isFill
          ? `<div class="step"><span class="num">3</span> Fill the LEDs as its value goes from
             <input type="number" class="fillmin" value="${esc(this._form.fillMin)}" style="width:64px"> to
             <input type="number" class="fillmax" value="${esc(this._form.fillMax)}" style="width:64px"></div>
             <div class="hint">Progress bar: at the first value no LEDs are lit, at the second all selected LEDs are. E.g. 0 to 100 for a print-progress sensor.</div>`
          : editingTodo
          ? `<div class="hint">To-do list: lights up whenever it has pending items.</div>`
          : isNumeric
          ? `<div class="step"><span class="num">3</span> What should the LEDs show?</div>
             <div class="chips"><button class="chip tobar">Show its level as a ${this._form.colorStyle !== "single" ? this._form.colorStyle + " " : ""}bar (no conditions needed)</button></div>
             <div class="hint" style="margin:8px 0 4px">…or alert only when its value is:</div>
             <div class="chips">
               <select class="cmpop">
                 <option value="<">below</option><option value=">">above</option>
                 <option value="<=">at most</option><option value=">=">at least</option>
                 <option value="=">exactly</option><option value="!=">not</option>
               </select>
               <input type="number" class="cmpval" placeholder="${esc(entState.state)}" style="width:80px">
               <button class="chip addcmp">add</button>
               ${["unavailable","unknown"].map((s) =>
                 `<button class="chip ${this._form.states.has(s) ? "on" : ""}" data-state="${esc(s)}">${esc(s)}</button>`).join("")}
             </div>
             <div class="chips" style="margin-top:6px">${[...this._form.states].filter((s)=>!["unavailable","unknown"].includes(s)).map((s) =>
               `<button class="chip on" data-state="${esc(s)}">${esc(s)} ×</button>`).join("")}</div>
             <div class="hint">Current value: <b>${esc(entState.state)}</b>${entState.attributes.unit_of_measurement ? " " + esc(entState.attributes.unit_of_measurement) : ""}. E.g. battery: “below 20” to alert when low.</div>`
          : `<div class="step"><span class="num">3</span> …is in one of these states</div><div class="chips">${stateChips}
             <input class="newstate" placeholder="other…" size="8"></div>
             <div class="hint">Number sensor? Type a comparison instead, e.g. <b>&gt;80</b> or <b>&lt;20</b></div>`}
        <div class="step"><span class="num">${this._form.static || editingTodo ? 3 : 4}</span> Light them in this color
          <select class="colorstyle">
            <option value="single" ${this._form.colorStyle === "single" ? "selected" : ""}>single</option>
            <option value="gradient" ${this._form.colorStyle === "gradient" ? "selected" : ""}>gradient</option>
            <option value="rainbow" ${this._form.colorStyle === "rainbow" ? "selected" : ""}>rainbow</option>
          </select>
          ${this._form.colorStyle !== "rainbow" ? `<input type="color" class="color" value="${esc(this._form.color)}">` : ""}
          ${this._form.colorStyle === "gradient" ? `→ <input type="color" class="color2" value="${esc(this._form.color2)}">` : ""}
          <span class="chips" style="display:inline-flex;margin-left:10px">
            ${["solid","blink","pulse","fill"].map((e) =>
              `<button class="chip ${this._form.effect === e ? "on" : ""}" data-effect="${e}">${e}</button>`).join("")}
          </span></div>
        <div class="step"><ha-icon icon="mdi:tag-outline"></ha-icon> Name (optional)
          <input class="rulename" placeholder="e.g. Printer health" value="${esc(this._form.name || "")}" style="width:200px;background:var(--card-background-color);color:var(--primary-text-color);border:1px solid var(--divider-color);border-radius:6px;padding:5px 6px"></div>
        <div class="step"><ha-icon icon="mdi:filter-outline"></ha-icon> Only while (optional)
          <input class="condent" list="entities" placeholder="e.g. person.nishith or schedule.work" value="${esc(this._form.condEntity || "")}" style="width:210px;background:var(--card-background-color);color:var(--primary-text-color);border:1px solid var(--divider-color);border-radius:6px;padding:5px 6px">
          is <input class="condst" placeholder="on" value="${esc(this._form.condState || "")}" size="8" style="background:var(--card-background-color);color:var(--primary-text-color);border:1px solid var(--divider-color);border-radius:6px;padding:5px 6px"></div>
        <div class="step"><ha-icon icon="mdi:cellphone"></ha-icon> Also notify (optional)
          <input class="notifysvc" list="notifysvcs" placeholder="e.g. mobile_app_phone" value="${esc(this._form.notify || "")}" style="width:210px;background:var(--card-background-color);color:var(--primary-text-color);border:1px solid var(--divider-color);border-radius:6px;padding:5px 6px">
          <datalist id="notifysvcs">${Object.keys(this._hass.services?.notify || {}).map((s) => `<option value="${esc(s)}">`).join("")}</datalist></div>
        <div class="step"><ha-icon icon="mdi:timer-outline"></ha-icon> Only alert after
          <input type="number" class="formin" min="0" step="0.5" value="${esc(this._form.forMin)}" style="width:60px"> minutes in that state
          <span class="hint" style="display:inline">(0 = immediately; avoids flickering from devices that briefly drop off)</span></div>
        <div class="actions">
          <button class="primary save">${this._editing !== null ? "Save changes" : "Add alert"}</button>
          <button class="cancel">Cancel</button>
        </div>
      </div>` : `<button class="primary add"><ha-icon icon="mdi:plus"></ha-icon> Add alert</button>`;

    this.shadowRoot.innerHTML = `
      <style>
        ha-card{padding:20px 20px 16px;border-radius:16px}
        h2{margin:0 0 2px;font-size:1.05em;font-weight:600;letter-spacing:-.01em}
        ha-icon{--mdc-icon-size:17px}
        .sub{color:var(--secondary-text-color);font-size:.8em;margin-bottom:14px;display:flex;align-items:center;gap:8px;flex-wrap:wrap}
        .strip{display:flex;flex-wrap:wrap;gap:5px;padding:12px;border-radius:12px;background:var(--secondary-background-color);user-select:none}
        .led{width:16px;height:16px;border-radius:50%;background:color-mix(in srgb,var(--divider-color) 75%,transparent);border:2px solid transparent;cursor:pointer;box-sizing:border-box;transition:transform .12s ease}
        .led:hover{transform:scale(1.2)}
        .strip.haslbl{padding-bottom:20px}
        .strip.haslbl .led{position:relative;margin-bottom:13px}
        .led[data-lbl]::after{content:attr(data-lbl);position:absolute;top:120%;left:50%;transform:translateX(-50%);font-size:9px;font-weight:600;letter-spacing:.02em;color:var(--secondary-text-color)}
        .rule{display:flex;flex-wrap:wrap;align-items:center;gap:2px 8px;padding:10px 2px;border-bottom:1px solid color-mix(in srgb,var(--divider-color) 55%,transparent)}
        .rmain{display:flex;align-items:center;gap:10px;flex:1 1 240px;min-width:0}
        .ractions{display:flex;align-items:center;gap:0;margin-left:auto;flex:0 0 auto}
        .rule.paused{opacity:.4}
        .rule.dragover{border-top:2px solid var(--primary-color)}
        .drag{cursor:grab;color:color-mix(in srgb,var(--secondary-text-color) 55%,transparent);user-select:none;display:inline-flex}
        .dot{width:12px;height:12px;border-radius:50%;flex-shrink:0}
        .rtext{flex:1;font-size:.88em;color:var(--secondary-text-color);min-width:0;cursor:pointer;line-height:1.45}
        .rtext b{font-weight:600;color:var(--primary-text-color)}
        .rtext:hover b{text-decoration:underline}
        .icon{width:31px;height:31px;border-radius:9px;display:inline-flex;align-items:center;justify-content:center;background:none;border:none;color:var(--secondary-text-color);cursor:pointer;padding:0;transition:background .12s,color .12s}
        .icon:hover{background:color-mix(in srgb,var(--primary-text-color) 8%,transparent);color:var(--primary-text-color)}
        .icon ha-icon{--mdc-icon-size:17px}
        .empty{color:var(--secondary-text-color);padding:14px 2px 6px;font-size:.88em}
        .form{margin-top:14px;padding:16px;border-radius:14px;background:var(--secondary-background-color)}
        .step{margin:12px 0 7px;font-size:.9em;display:flex;align-items:center;gap:8px;flex-wrap:wrap}
        .step ha-icon{--mdc-icon-size:16px;color:var(--secondary-text-color)}
        .num{display:inline-flex;width:19px;height:19px;border-radius:50%;background:color-mix(in srgb,var(--primary-color) 18%,transparent);color:var(--primary-color);font-size:.72em;font-weight:700;align-items:center;justify-content:center;flex-shrink:0}
        .count{color:var(--secondary-text-color)}
        .form input:not([type=color]):not([type=range]):not([type=checkbox]),.form select,.quiet input:not([type=color]):not([type=range]):not([type=checkbox]),.quiet select{background:var(--card-background-color);color:var(--primary-text-color);border:1px solid color-mix(in srgb,var(--divider-color) 80%,transparent);border-radius:8px;padding:6px 8px;font-size:.88em;outline:none}
        .form input:focus,.quiet input:focus,.form select:focus{border-color:var(--primary-color)}
        .entity{width:100%;box-sizing:border-box}
        .chips{display:flex;flex-wrap:wrap;gap:6px;align-items:center}
        .chip{border:none;background:color-mix(in srgb,var(--primary-text-color) 7%,transparent);color:var(--primary-text-color);border-radius:15px;padding:6px 12px;cursor:pointer;font-size:.82em;transition:background .12s}
        .chip:hover{background:color-mix(in srgb,var(--primary-text-color) 12%,transparent)}
        .chip.on{background:color-mix(in srgb,var(--primary-color) 20%,transparent);color:var(--primary-color);font-weight:600}
        .newstate{background:none;border:1px dashed color-mix(in srgb,var(--divider-color) 90%,transparent);border-radius:15px;padding:6px 12px;color:var(--primary-text-color);font-size:.82em}
        .cmpop,.cmpval,.colorstyle{background:var(--card-background-color);color:var(--primary-text-color);border:1px solid color-mix(in srgb,var(--divider-color) 80%,transparent);border-radius:8px;padding:6px 8px;font-size:.88em}
        .addcmp{border:1px dashed color-mix(in srgb,var(--divider-color) 90%,transparent);background:none}
        input[type=color]{width:34px;height:26px;border:none;background:none;cursor:pointer;padding:0;vertical-align:middle;border-radius:6px}
        .color{margin-left:6px;width:44px;height:28px}
        .actions{margin-top:16px;display:flex;gap:10px}
        button.primary{background:var(--primary-color);color:#fff;border:none;border-radius:20px;padding:9px 18px;cursor:pointer;font-size:.9em;font-weight:600;display:inline-flex;align-items:center;gap:6px;transition:filter .12s,transform .06s}
        button.primary:hover{filter:brightness(1.08)}
        button.primary:active{transform:scale(.97)}
        button.cancel{background:none;border:1px solid color-mix(in srgb,var(--divider-color) 90%,transparent);border-radius:20px;padding:9px 18px;cursor:pointer;color:var(--primary-text-color);font-size:.9em}
        button.add{margin-top:14px}
        .hint{color:var(--secondary-text-color);font-size:.8em;margin:6px 0;line-height:1.5}
        .flash{color:var(--error-color);font-size:.82em;margin-top:6px;opacity:0;transition:opacity .3s}
        .quiet{margin-top:12px;padding-top:12px;border-top:1px solid color-mix(in srgb,var(--divider-color) 55%,transparent);font-size:.85em;color:var(--secondary-text-color);display:flex;align-items:center;gap:8px;flex-wrap:wrap}
        .quiet>ha-icon{--mdc-icon-size:16px}
        .banner{background:color-mix(in srgb,var(--error-color,#ff453a) 12%,transparent);color:var(--error-color,#ff453a);border-radius:12px;padding:10px 14px;margin:8px 0;font-size:.85em;display:flex;align-items:center;gap:10px}
        .banner ha-icon{--mdc-icon-size:17px;flex-shrink:0}
        .banner.undo{background:color-mix(in srgb,var(--primary-color) 10%,transparent);color:var(--primary-text-color)}
        .starter{border:1px dashed color-mix(in srgb,var(--divider-color) 90%,transparent);background:none;display:inline-flex;align-items:center;gap:6px}
        .starter ha-icon{--mdc-icon-size:15px}
        .resync{display:inline-flex;align-items:center;gap:4px;color:var(--secondary-text-color);font-size:1em;border:none;background:color-mix(in srgb,var(--primary-text-color) 6%,transparent);border-radius:12px;padding:3px 10px;cursor:pointer}
        .resync ha-icon{--mdc-icon-size:13px}
        .settingsbtn{display:inline-flex;align-items:center;gap:5px;margin-top:14px;background:none;border:none;color:var(--secondary-text-color);cursor:pointer;font-size:.85em;padding:4px 0;font-weight:500}
        .settingsbtn:hover{color:var(--primary-text-color)}
        .settingsbtn ha-icon{--mdc-icon-size:15px}
      </style>
      <ha-card>
        <h2>LED Alerts</h2>
        ${this._updateHtml()}
        ${this._entry.offline ? `<div class="banner"><ha-icon icon="mdi:alert-circle-outline"></ha-icon> WLED unreachable${this._entry.offline_since ? " since " + new Date(this._entry.offline_since).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"}) : ""} — check power/network</div>` : ""}
        ${this._undo ? `<div class="banner undo">Rule deleted <button class="chip undobtn">Undo</button></div>` : ""}
        ${this._entry.paused ? `<div class="banner undo"><ha-icon icon="mdi:pause-circle-outline"></ha-icon> All alerts are paused (switch) <button class="chip resumebtn">Resume</button></div>` : ""}
        <div class="sub">${esc(this._entry.host)} · ${n} LEDs${this._formOpen ? " · tap or drag across the strip to choose LEDs" : ""}
          ${!this._formOpen ? `<button class="icon resync" title="Repaint all LEDs on the strip now (e.g. after the strip was power-cycled)"><ha-icon icon="mdi:sync"></ha-icon> Sync</button>` : ""}</div>
        <div class="strip ${this._week?.enabled ? "haslbl" : ""}">${leds}</div>
        <div class="rules">${rules}</div>
        ${form}
        <button class="settingsbtn" title="Quiet hours, brightness, week board, pet and more"><ha-icon icon="mdi:tune"></ha-icon> ${this._showSettings ? "Hide extras" : "Extras"}</button>
        ${!this._showSettings ? "" : `
        <div class="quiet">
          <ha-icon icon="mdi:calendar-week"></ha-icon> Week board
          <label style="display:inline-flex;align-items:center;gap:4px"><input type="checkbox" class="weekon" ${this._week?.enabled ? "checked" : ""}> enabled</label>
          <span style="${this._week?.enabled ? "" : "display:none"}">
            start LED <input type="number" class="wstart" min="0" max="1024" value="${esc(this._week?.start ?? 0)}" style="width:54px">
            per day <input type="number" class="wper" min="1" max="50" value="${esc(this._week?.per_day ?? 5)}" style="width:44px">
            begins <select class="wfirst">
              <option value="mon" ${(this._week?.week_start || "mon") === "mon" ? "selected" : ""}>Monday</option>
              <option value="sun" ${this._week?.week_start === "sun" ? "selected" : ""}>Sunday</option>
            </select>
            day <input type="time" class="wds" value="${esc(this._week?.day_start || "07:00")}">–<input type="time" class="wde" value="${esc(this._week?.day_end || "23:00")}">
            <input type="color" class="wc1" value="${hexColor(this._week?.color, "00A6FF")}" title="Morning color">→<input type="color" class="wc2" value="${hexColor(this._week?.color2, "FFB300")}" title="Evening color">
          </span>
        </div>
        ${this._week?.enabled ? `<div class="hint" style="margin:2px 0 6px">Today's block fills through the day; past days stay dim; the rest of the week is off. Alerts on the same LEDs take priority.</div>` : ""}
        <div class="quiet">
          <ha-icon icon="mdi:weather-night"></ha-icon> Quiet hours
          <select class="qmode">
            <option value="off" ${this._quiet.mode === "off" ? "selected" : ""}>Off</option>
            <option value="dim" ${this._quiet.mode === "dim" ? "selected" : ""}>Dim alerts</option>
            <option value="hide" ${this._quiet.mode === "hide" ? "selected" : ""}>Hide alerts</option>
            <option value="strip_off" ${this._quiet.mode === "strip_off" ? "selected" : ""}>Turn strip off</option>
          </select>
          <span class="qtimes" style="${this._quiet.mode === "off" ? "display:none" : ""}">
            from <input type="time" class="qstart" value="${esc(this._quiet.start)}">
            to <input type="time" class="qend" value="${esc(this._quiet.end)}">
            ${this._quiet.mode === "dim" ? `<span title="How dim alerts get at night">night level
              <input type="range" class="qdim" min="5" max="50" value="${esc(this._quiet.dim ?? 25)}" style="width:70px;vertical-align:middle"> ${esc(this._quiet.dim ?? 25)}%</span>` : ""}
          </span>
          <span title="Overall brightness of all alert colors"><ha-icon icon="mdi:brightness-6"></ha-icon> Intensity
            <input type="range" class="intensity" min="10" max="100" value="${esc(this._intensity ?? 100)}" style="width:80px;vertical-align:middle"> ${esc(this._intensity ?? 100)}%</span>
          <span style="margin-left:auto" title="WLED segment ID (leave 0 unless you use segments)">segment
            <input type="number" class="segment" min="0" max="31" value="${esc(this._segment ?? 0)}" style="width:48px"></span>
        </div>
        <div class="quiet">
          <ha-icon icon="mdi:paw"></ha-icon> LED pet
          <label style="display:inline-flex;align-items:center;gap:4px"><input type="checkbox" class="peton" ${this._pet?.enabled ? "checked" : ""}> enabled</label>
          <span class="petcfg" style="${this._pet?.enabled ? "" : "display:none"}">
            home: LED <input type="number" class="petstart" min="0" max="1024" value="${esc(this._pet?.start ?? 0)}" style="width:54px">
            size <input type="number" class="petsize" min="2" max="20" value="${esc(this._pet?.size ?? 3)}" style="width:44px">
            ${this._pet?.mood ? `· mood: <b>${esc({happy:"happy",content:"content",grumpy:"grumpy",sad:"sulking"}[this._pet.mood] || this._pet.mood)}</b>` : ""}
          </span>
        </div>
        ${this._pet?.enabled ? `<div class="quiet" style="border-top:none;margin-top:2px;padding-top:0">
          it watches:
          ${(this._pet.sources || []).map((s) => `<button class="chip on" data-petsrc="${esc(s)}">${esc(s)} ×</button>`).join("")}
          <input class="petsrcadd" list="petentities" placeholder="add a to-do list or sensor…" style="min-width:180px">
          <datalist id="petentities">${Object.keys(this._hass.states).sort().map((e) => `<option value="${esc(e)}">`).join("")}</datalist>
        </div>` : ""}
        <div class="quiet">
          <ha-icon icon="mdi:content-save-outline"></ha-icon> Backup
          <button class="chip exportbtn" title="Download all rules and settings as a JSON file">Export</button>
          <button class="chip importbtn" title="Restore rules and settings from a backup file (replaces current rules)">Import</button>
          <input type="file" class="importfile" accept=".json,application/json" style="display:none">
        </div>
        ${this._entry.webhook_id ? `<div class="quiet" style="border-top:none;margin-top:2px;padding-top:0">
          <ha-icon icon="mdi:webhook"></ha-icon> Webhook: <code style="font-size:.85em;user-select:all">POST /api/webhook/${esc(this._entry.webhook_id)}</code>
          <span class="hint" style="display:inline">body: {"led": 5, "color": "FF6600"} or {"led": 5, "action": "clear"}</span>
        </div>` : ""}`}
        <div class="flash"></div>
      </ha-card>`;

    this._bind();
  }

  _bind() {
    const root = this.shadowRoot;
    const strip = root.querySelector(".strip");
    if (strip && this._formOpen) {
      strip.addEventListener("pointerdown", (e) => {
        const t = e.target.closest(".led"); if (!t) return;
        const i = +t.dataset.i;
        this._dragging = true;
        this._dragMode = !this._selected.has(i);
        this._dragMode ? this._selected.add(i) : this._selected.delete(i);
        this._render();
      });
      strip.addEventListener("pointerover", (e) => {
        if (!this._dragging) return;
        const t = e.target.closest(".led"); if (!t) return;
        const i = +t.dataset.i;
        this._dragMode ? this._selected.add(i) : this._selected.delete(i);
        t.style.background = this._dragMode ? this._form.color : "";
        t.classList.toggle("sel", this._dragMode);
      });
      const end = () => { if (this._dragging) { this._dragging = false; this._render(); } };
      strip.addEventListener("pointerup", end);
      strip.addEventListener("pointerleave", end);
    }
    root.querySelector(".add")?.addEventListener("click", () => this._openForm());
    root.querySelector(".resync")?.addEventListener("click", async () => {
      await this._hass.callWS({ type: "wled_taskmap/resync", entry_id: this._entry.entry_id });
      this._flash("Strip repainted");
    });
    root.querySelector("[data-static]")?.addEventListener("click", () => {
      this._form.static = !this._form.static;
      if (this._form.static && this._form.effect === "fill") this._form.effect = "solid";
      this._render();
    });
    root.querySelector(".cancel")?.addEventListener("click", () => this._closeForm());
    root.querySelector(".save")?.addEventListener("click", () => this._submitForm());
    root.querySelectorAll("[data-edit]").forEach((b) =>
      b.addEventListener("click", () => this._openForm(+b.dataset.edit)));
    root.querySelectorAll("[data-del]").forEach((b) =>
      b.addEventListener("click", () => this._deleteRule(+b.dataset.del)));
    root.querySelectorAll("[data-test]").forEach((b) =>
      b.addEventListener("click", () => this._testRule(+b.dataset.test)));
    root.querySelectorAll("[data-ack]").forEach((b) =>
      b.addEventListener("click", () => this._ack(+b.dataset.ack)));
    root.querySelectorAll("[data-pause]").forEach((b) =>
      b.addEventListener("click", () => this._togglePause(+b.dataset.pause)));
    root.querySelectorAll("[data-dup]").forEach((b) =>
      b.addEventListener("click", () => this._duplicate(+b.dataset.dup)));
    root.querySelector(".reloadbtn")?.addEventListener("click", () => this._reload());
    root.querySelector(".undobtn")?.addEventListener("click", () => this._undoDelete());
    root.querySelectorAll("[data-starter]").forEach((b) =>
      b.addEventListener("click", () => {
        const ent = b.dataset.ent || "";
        if (b.dataset.starter === "battery") this._openStarter({ entity: ent, effect: "fill", colorStyle: "gradient", color: "#FF0000", color2: "#00C853", fillMin: 0, fillMax: 100, name: "Battery gauge" });
        else if (b.dataset.starter === "todo") this._openStarter({ entity: ent, color: "#FF9F0A", name: "" });
        else this._openStarter({ states: new Set(["unavailable"]), color: "#FF0000", name: "" });
      }));
    // drag to reorder
    let dragFrom = null;
    root.querySelectorAll(".rule[draggable]").forEach((row) => {
      row.addEventListener("dragstart", () => { dragFrom = +row.dataset.idx; });
      row.addEventListener("dragover", (e) => { e.preventDefault(); row.classList.add("dragover"); });
      row.addEventListener("dragleave", () => row.classList.remove("dragover"));
      row.addEventListener("drop", (e) => {
        e.preventDefault(); row.classList.remove("dragover");
        if (dragFrom !== null) this._move(dragFrom, +row.dataset.idx);
        dragFrom = null;
      });
    });
    const rname = root.querySelector(".rulename");
    rname?.addEventListener("input", () => { this._form.name = rname.value; });
    const condent = root.querySelector(".condent");
    condent?.addEventListener("input", () => { this._form.condEntity = condent.value; });
    const condst = root.querySelector(".condst");
    condst?.addEventListener("input", () => { this._form.condState = condst.value; });
    const nsvc = root.querySelector(".notifysvc");
    nsvc?.addEventListener("input", () => { this._form.notify = nsvc.value; });
    root.querySelector(".resumebtn")?.addEventListener("click", async () => {
      const res = await this._hass.callWS({ type: "wled_taskmap/set_paused", entry_id: this._entry.entry_id, paused: false });
      this._entry.paused = res.paused;
      this._render();
    });
    root.querySelectorAll("[data-info]").forEach((el) =>
      el.addEventListener("click", () => this._moreInfo(el.dataset.info)));
    root.querySelectorAll("[data-effect]").forEach((b) =>
      b.addEventListener("click", () => { this._form.effect = b.dataset.effect; this._render(); }));
    root.querySelector(".settingsbtn")?.addEventListener("click", () => {
      this._showSettings = !this._showSettings; this._render();
    });
    root.querySelector(".exportbtn")?.addEventListener("click", () => this._exportConfig());
    const importFile = root.querySelector(".importfile");
    root.querySelector(".importbtn")?.addEventListener("click", () => importFile?.click());
    importFile?.addEventListener("change", () => {
      if (importFile.files?.[0]) this._importConfig(importFile.files[0]);
    });
    const weekon = root.querySelector(".weekon");
    weekon?.addEventListener("change", async () => { this._week.enabled = weekon.checked; await this._saveWeek(); this._render(); });
    [["wstart","start"],["wper","per_day"],["wfirst","week_start"],["wds","day_start"],["wde","day_end"],["wc1","color"],["wc2","color2"]].forEach(([cls, key]) => {
      const inp = root.querySelector("." + cls);
      inp?.addEventListener("change", async () => { this._week[key] = inp.value; await this._saveWeek(); });
    });
    const qmode = root.querySelector(".qmode");
    qmode?.addEventListener("change", async () => {
      this._quiet.mode = qmode.value;
      await this._saveQuiet(); this._render();
    });
    const qdim = root.querySelector(".qdim");
    qdim?.addEventListener("change", async () => { this._quiet.dim = qdim.value; await this._saveQuiet(); this._render(); });
    const inten = root.querySelector(".intensity");
    inten?.addEventListener("change", async () => { this._intensity = inten.value; await this._saveQuiet(); this._render(); });
    const seg = root.querySelector(".segment");
    seg?.addEventListener("change", async () => {
      this._segment = seg.value;
      await this._saveQuiet();
    });
    const peton = root.querySelector(".peton");
    peton?.addEventListener("change", async () => { this._pet.enabled = peton.checked; await this._savePet(); this._render(); });
    ["petstart", "petsize"].forEach((cls) => {
      const inp = root.querySelector("." + cls);
      inp?.addEventListener("change", async () => {
        this._pet[cls === "petstart" ? "start" : "size"] = inp.value;
        await this._savePet();
      });
    });
    root.querySelectorAll("[data-petsrc]").forEach((b) =>
      b.addEventListener("click", async () => {
        this._pet.sources = (this._pet.sources || []).filter((s) => s !== b.dataset.petsrc);
        await this._savePet(); this._render();
      }));
    const psrc = root.querySelector(".petsrcadd");
    psrc?.addEventListener("change", async () => {
      const v = psrc.value.trim();
      if (v && this._hass.states[v] && !(this._pet.sources || []).includes(v)) {
        this._pet.sources = [...(this._pet.sources || []), v];
        await this._savePet(); this._render();
      }
    });
    ["qstart", "qend"].forEach((cls) => {
      const inp = root.querySelector("." + cls);
      inp?.addEventListener("change", async () => {
        this._quiet[cls === "qstart" ? "start" : "end"] = inp.value;
        await this._saveQuiet();
      });
    });
    const entity = root.querySelector(".entity");
    entity?.addEventListener("change", () => { this._form.entity = entity.value; this._render(); });
    entity?.addEventListener("input", () => { this._form.entity = entity.value; });
    root.querySelectorAll(".chip[data-state]").forEach((c) =>
      c.addEventListener("click", () => {
        const s = c.dataset.state;
        this._form.states.has(s) ? this._form.states.delete(s) : this._form.states.add(s);
        this._render();
      }));
    const tobar = root.querySelector(".tobar");
    tobar?.addEventListener("click", () => {
      this._form.effect = "fill";
      const st = this._hass.states[this._form.entity.trim()];
      const unit = st?.attributes?.unit_of_measurement;
      const val = parseFloat(st?.state);
      if (unit === "%" || (!isNaN(val) && val >= 0 && val <= 100)) {
        this._form.fillMin = 0; this._form.fillMax = 100;
      }
      this._render();
    });
    const addcmp = root.querySelector(".addcmp");
    addcmp?.addEventListener("click", () => {
      const op = root.querySelector(".cmpop").value;
      const val = root.querySelector(".cmpval").value.trim();
      if (val === "" || isNaN(parseFloat(val))) return this._flash("Enter a number first");
      this._form.states.add(op + val);
      this._render();
    });
    const ns = root.querySelector(".newstate");
    ns?.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && ns.value.trim()) { this._form.states.add(ns.value.trim()); this._render(); }
    });
    const color = root.querySelector(".color");
    color?.addEventListener("input", () => { this._form.color = color.value; this._recolorSelection(); });
    const color2 = root.querySelector(".color2");
    color2?.addEventListener("input", () => { this._form.color2 = color2.value; this._recolorSelection(); });
    const cstyle = root.querySelector(".colorstyle");
    cstyle?.addEventListener("change", () => { this._form.colorStyle = cstyle.value; this._render(); });
    const formin = root.querySelector(".formin");
    formin?.addEventListener("change", () => { this._form.forMin = formin.value; });
    const fmin = root.querySelector(".fillmin");
    fmin?.addEventListener("change", () => { this._form.fillMin = fmin.value; });
    const fmax = root.querySelector(".fillmax");
    fmax?.addEventListener("change", () => { this._form.fillMax = fmax.value; });
  }
}

// On the prototype rather than in the constructor, see below
WledTaskmapCard.prototype._saveSeq = 0; // changes whenever a save starts or ends
WledTaskmapCard.version = CARD_VERSION;

const defined = customElements.get("wled-taskmap-card");
if (!defined) {
  customElements.define("wled-taskmap-card", WledTaskmapCard);
} else if (isOlder(defined.version || "0", CARD_VERSION)) {
  // A cached page loaded an older card first. Elements can't be redefined, so
  // give the old class the new behavior. Its constructor stays the old one: new
  // instance fields need a default on the prototype.
  for (const [from, to] of [[WledTaskmapCard.prototype, defined.prototype], [WledTaskmapCard, defined]]) {
    const { constructor, prototype, length, name, ...members } = Object.getOwnPropertyDescriptors(from);
    Object.defineProperties(to, members);
  }
}
window.customCards = window.customCards || [];
if (!window.customCards.some((card) => card.type === "wled-taskmap-card")) {
  window.customCards.push({
    type: "wled-taskmap-card",
    name: "WLED Task Map",
    description: "Visually map entities and tasks to LEDs: tap pixels, pick an entity, state and color.",
  });
}
