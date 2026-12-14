const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");

const CARD = fs.readFileSync(
  path.join(__dirname, "../../custom_components/wled_taskmap/www/wled-taskmap-card.js"), "utf8");
const IMG = "<img src=x onerror=alert(1)>";
const BREAKOUT = `000">${IMG}`;

let nextId = 0;
const rule = (over = {}) => ({
  id: `r${nextId++}`, entity_id: "sensor.x", leds: [0], color: "FF0000", alert_states: "error",
  effect: "solid", color2: "", ...over,
});
const settle = () => new Promise((resolve) => setImmediate(resolve));

// Mimics the backend: one config entry, with revision checks on save
class Server {
  constructor(entry = {}) {
    this.entry = { entry_id: "e", host: "h", led_count: 10, rules: [], active: {}, alerting: [], acked: [], revision: 0, ...entry };
    this.ready = true;
    this.calls = [];
    this.failSaves = false;
  }
  // another client saves rules
  edit(rules) { this.entry.rules = rules; this.entry.revision++; }
  async call(msg) {
    msg = structuredClone(msg); // sent as JSON in reality
    this.calls.push(msg);
    if (msg.type.endsWith("get_config")) return { entries: this.ready ? [structuredClone(this.entry)] : [], version: this.version };
    if (msg.type.endsWith("save_rules")) {
      if (this.failSaves) throw { code: "unknown_error", message: "boom" };
      if (msg.revision !== this.entry.revision) throw { code: "conflict", message: "changed" };
      this.edit(msg.rules.map((r) => ({ ...r, id: r.id || `r${nextId++}` })));
      return { ok: true, rules: structuredClone(this.entry.rules), revision: this.entry.revision };
    }
    return {};
  }
}

async function mount({ scripts = [CARD], entry, server = new Server(entry), state = "55", attributes = {} } = {}) {
  const { window } = new JSDOM("<body></body>", { runScripts: "outside-only", url: "http://ha.test/" });
  scripts.forEach((script) => window.eval(script));
  const card = window.document.createElement("wled-taskmap-card");
  card.setConfig({});
  window.document.body.append(card);
  const hass = {
    states: { "sensor.x": { state, attributes } },
    services: {},
    callWS: (msg) => server.call(msg),
  };
  card.hass = hass;
  await settle();
  const $ = (sel) => card.shadowRoot.querySelector(sel);
  const $$ = (sel) => [...card.shadowRoot.querySelectorAll(sel)];
  const openForm = () => {
    $(".add").click();
    card._form.entity = "sensor.x";
    card._render();
  };
  // Home Assistant pushes a new hass object, at least 5s after the last poll
  const update = async () => { card._lastPoll = 0; card.hass = { ...hass }; await settle(); };
  const fire = (el, type) => el.dispatchEvent(new window.Event(type, { bubbles: true }));
  return { window, card, server, calls: server.calls, $, $$, openForm, update, fire };
}

test("a numeric condition can be added and saved", async () => {
  const { card, calls, $, openForm } = await mount();
  openForm();
  $(".cmpop").value = "<";
  $(".cmpval").value = "20";
  $(".addcmp").click();
  assert.ok(card._form.states.has("<20"));

  card._selected.add(1);
  await card._submitForm();
  const saved = calls.find((c) => c.type === "wled_taskmap/save_rules");
  assert.equal(saved.rules[0].alert_states, "unavailable,error,<20");
});

test("non-state chips don't add a bogus state", async () => {
  const { card, $, openForm } = await mount({ state: "ok" });
  openForm();
  $('[data-effect="blink"]').click();
  assert.equal(card._form.effect, "blink");
  assert.deepEqual([...card._form.states], ["unavailable", "error"]);
});

test("state chips still toggle", async () => {
  const { card, $, openForm } = await mount({ state: "ok" });
  openForm();
  $('[data-state="unknown"]').click();
  assert.equal(card._form.states.has("unknown"), true);
  $('[data-state="unknown"]').click();
  assert.equal(card._form.states.has("unknown"), false);
});

const bad = {
  "live color": { active: { 3: BREAKOUT } },
  "rule color": { rules: [rule({ color: BREAKOUT })], alerting: [0] },
  "gradient color": { rules: [rule({ color2: BREAKOUT })] },
  "condition state": { rules: [rule({ cond_entity: `a.${IMG}`, cond_state: IMG })] },
  "rule numbers": { rules: [rule({ effect: "fill", fill_min: IMG, fill_max: IMG, leds: [IMG] })] },
  host: { host: IMG },
  settings: {
    intensity: BREAKOUT, segment: BREAKOUT, webhook_id: IMG,
    quiet: { mode: "dim", start: BREAKOUT, end: BREAKOUT, dim: BREAKOUT },
    week: { enabled: true, start: BREAKOUT, per_day: BREAKOUT, day_start: BREAKOUT, day_end: BREAKOUT, color: BREAKOUT, color2: BREAKOUT },
    pet: { enabled: true, start: BREAKOUT, size: BREAKOUT, sources: [BREAKOUT], mood: IMG },
  },
};
for (const [name, entry] of Object.entries(bad)) {
  test(`markup in ${name} is not rendered`, async () => {
    const { card, $, $$ } = await mount({ entry });
    card._showSettings = true;
    card._render();
    assert.ok($(".strip"));
    assert.equal($$("img").length, 0);
  });
}

test("markup in an entity state or unit is not rendered", async () => {
  for (const opts of [{ state: BREAKOUT }, { attributes: { unit_of_measurement: IMG } }, { state: "ok", attributes: { options: [BREAKOUT] } }]) {
    const { $, $$, openForm } = await mount(opts);
    openForm();
    assert.ok($(".form"));
    assert.equal($$("img").length, 0);
  }
});

test("the card recovers when it loads before the integration", async () => {
  const server = new Server();
  server.ready = false;
  const { $, update } = await mount({ server });
  assert.match($("ha-card").textContent, /No WLED Task Map device found/);
  server.ready = true;
  await update();
  assert.ok($(".strip"));
});

test("rules edited elsewhere show up", async () => {
  const { server, $$, update } = await mount({ entry: { rules: [rule()] } });
  server.edit([...server.entry.rules, rule({ name: "From my phone" })]);
  await update();
  assert.equal($$(".rule").length, 2);
});

test("saving from a stale card keeps rules edited elsewhere", async () => {
  const [a, b] = [rule({ name: "A" }), rule({ name: "B" })];
  const { server, $ } = await mount({ entry: { rules: [a, b] } });
  const added = rule({ name: "New" });
  server.edit([added, b, a]); // also reordered, so positions no longer match
  $('[data-pause="0"]').click(); // pause A
  await settle();
  assert.deepEqual(server.entry.rules.map((r) => [r.name, r.enabled !== false]),
    [["New", true], ["B", true], ["A", false]]);
});

test("an edit in an open form survives a concurrent change", async () => {
  const [a, b] = [rule({ name: "A" }), rule({ name: "B" })];
  const { card, server, $ } = await mount({ entry: { rules: [a, b] } });
  $('[data-edit="1"]').click();
  card._form.name = "B2";
  server.edit([b]); // A deleted elsewhere
  await card._submitForm();
  assert.deepEqual(server.entry.rules.map((r) => [r.id, r.name]), [[b.id, "B2"]]);
});

test("a failed save keeps the form open and says why", async () => {
  const { card, server, $, openForm } = await mount();
  openForm();
  card._selected.add(1);
  server.failSaves = true;
  await card._submitForm();
  assert.ok($(".form"));
  assert.match($(".flash").textContent, /boom/);
  assert.equal(card._rules.length, 0);
});

test("delete, undo, duplicate and reorder", async () => {
  const { card, server } = await mount({ entry: { rules: [rule({ name: "A" }), rule({ name: "B" })] } });
  const names = () => server.entry.rules.map((r) => r.name);
  const ids = server.entry.rules.map((r) => r.id);
  await card._move(0, 1);
  assert.deepEqual(names(), ["B", "A"]);
  await card._deleteRule(0);
  assert.deepEqual(names(), ["A"]);
  await card._undoDelete();
  assert.deepEqual(names(), ["B", "A"]);
  assert.deepEqual(server.entry.rules.map((r) => r.id), [ids[1], ids[0]]);
  await card._duplicate(0);
  assert.deepEqual(names(), ["B", "B (copy)", "A"]);
  assert.equal(new Set(server.entry.rules.map((r) => r.id)).size, 3);
});

test("a fill range may end at 0", async () => {
  const { card, server, openForm } = await mount();
  openForm();
  Object.assign(card._form, { effect: "fill", fillMin: "-90", fillMax: "0" });
  card._selected.add(1);
  await card._submitForm();
  assert.deepEqual([server.entry.rules[0].fill_min, server.entry.rules[0].fill_max], [-90, 0]);
});

test("live updates wait while a field is being edited", async () => {
  const { server, $, update } = await mount();
  $(".settingsbtn").click();
  $(".segment").focus();
  $(".segment").value = "7";
  server.entry.active = { 3: "00FF00" };
  await update();
  assert.equal($(".segment").value, "7");
  $(".segment").blur();
  await update();
  assert.match($('.led[data-i="3"]').title, /lit now/);
});

test("picking a color recolors the strip without replacing the input", async () => {
  const { card, $, openForm, fire } = await mount();
  openForm();
  card._selected.add(2);
  card._render();
  const input = $(".color");
  input.value = "#00ff00";
  fire(input, "input");
  assert.ok(input.isConnected);
  assert.equal(card._form.color, "#00ff00");
  assert.equal($('.led[data-i="2"]').style.background, "rgb(0, 255, 0)");
});

const MANIFEST = JSON.parse(fs.readFileSync(
  path.join(__dirname, "../../custom_components/wled_taskmap/manifest.json"), "utf8"));
const withVersion = (version) => CARD.replace(/const CARD_VERSION = ".*";/, `const CARD_VERSION = "${version}";`);

test("the card's version matches the manifest", () => {
  assert.equal(CARD.match(/const CARD_VERSION = "(.*)";/)[1], MANIFEST.version);
});

test("an outdated card offers a reload, a current or newer one doesn't", async () => {
  for (const [card, backend, outdated] of [
    ["0.9.1", "0.19.0", true], ["0.19.0", "0.19.1", true], ["0.19.0", "1.0.0", true],
    ["0.19.0", "0.19.0", false], ["0.20.0", "0.19.0", false], ["0.19.0", undefined, false],
  ]) {
    const server = new Server();
    server.version = backend;
    const { $ } = await mount({ server, scripts: [withVersion(card)] });
    assert.equal(!!$(".reloadbtn"), outdated, `card ${card}, integration ${backend}`);
  }
});

test("an open dashboard notices an update, and gives advice if reloading didn't help", async () => {
  const server = new Server();
  server.version = "0.19.0";
  const { window, card, $, update } = await mount({ server, scripts: [withVersion("0.19.0")] });
  assert.equal($(".reloadbtn"), null);
  server.version = "0.20.0";
  await update();
  assert.match($(".banner").textContent, /was updated/);
  window.sessionStorage.setItem("wled-taskmap-reload", "0.20.0"); // set by the button
  card._render();
  assert.match($(".banner").textContent, /Clear your browser's/);
});

test("the new card takes over from an older one that a cached page loaded first", async () => {
  const OLD = fs.readFileSync(path.join(__dirname, "fixtures/card-0.19.0.js"), "utf8");
  const { window, card, server, $, openForm, update } = await mount({ scripts: [OLD, CARD] });
  assert.equal(window.customCards.length, 1);
  openForm();
  $(".cmpop").value = "<";
  $(".cmpval").value = "20";
  $(".addcmp").click(); // broken in 0.19.0
  card._selected.add(1);
  await card._submitForm();
  assert.equal(server.entry.rules[0].alert_states, "unavailable,error,<20");
  server.edit([...server.entry.rules, rule()]);
  await update();
  assert.equal(card._rules.length, 2);
});

test("loading the card twice is harmless", async () => {
  const { $ } = await mount({ scripts: [CARD, CARD] });
  assert.ok($(".strip"));
});
