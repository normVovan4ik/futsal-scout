// UI regressions run directly against the browser modules, with no league or SQLite access.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { dossierHTML } = require("./match_staff.js");

const script = name => fs.readFileSync(require.resolve("./" + name + ".js"), "utf8");
const reply = data => ({ ok: true, json: async () => data });
const turn = () => new Promise(resolve => setImmediate(resolve));

function imports() {
  const root = {}, handlers = {}, events = [], calls = [];
  const window = { dispatchEvent: e => events.push(e.detail.tournament_id) };
  const document = {
    getElementById: id => id === "ids-manual-id" ? { value: "998833" } : root,
    addEventListener: (name, handler) => { handlers[name] = handler; }
  };
  const source = "ffge";
  const snapshot = {
    sources: [{ source_id: source, loaded: 6, tournaments: ["1", "2", "3"].map(id => ({
      tournament_id: id, tournament_name: "Кубок " + id, loaded: Number(id), completed: 8, matches: [], stale: 0
    })) }],
    labels: {}, history: ["1", "2", "3"].map(id => ({
      source_id: source, tournament_id: id, match_id: "90" + id, changes: []
    }))
  };
  const fetch = (url, args) => {
    if (!args.body && !calls.length) return Promise.resolve(reply(snapshot));
    return new Promise((resolve, reject) => calls.push({
      id: args.body ? JSON.parse(args.body).tournament_id : "read",
      done: data => resolve(reply(data || snapshot)), fail: reject
    }));
  };
  vm.runInNewContext(script("import_diagnostics"), {
    window, document, fetch, CustomEvent: class { constructor(_, init) { this.detail = init.detail; } }
  });
  return {
    root, events, calls, open: window.FutsalImports.open,
    choose: value => handlers.change({ target: { id: "ids-tourney", value } }),
    manual: () => handlers.submit({ target: { id: "ids-tournament-form" }, preventDefault() {} })
  };
}

test("the last tournament owns selection, totals, status and journal even if the previous import replies late", async () => {
  for (const stage of ["post", "error", "progress", "snapshot"]) {
    const ui = imports();
    await ui.open();
    const first = ui.choose("2");
    assert.doesNotMatch(ui.root.innerHTML, /id="ids-tourney" disabled/);
    if (stage === "progress" || stage === "snapshot") {
      ui.calls[0].done({ status: "ok", next: stage === "progress" ? 4 : null, revision: 9 });
      await turn();
    }
    const stale = ui.calls.at(-1);
    const last = ui.choose("3");
    assert.equal(ui.calls.at(-1).id, "3");
    ui.calls.at(-1).done({ status: "ok", checked: 3, saved: 3, changed: 2 });
    await turn();
    assert.equal(ui.calls.at(-1).id, "read");
    ui.calls.at(-1).done();
    await last;
    const html = ui.root.innerHTML, count = ui.calls.length;
    assert.match(html, /value="3" selected/);
    assert.match(html, /ids-figure">3 <span>\/ 8/);
    assert.match(html, /сохранено: 3/);
    assert.match(html, /Матч №903/);
    assert.doesNotMatch(html, /Матч №902/);
    if (stage === "error") stale.fail(Error("late"));
    else stale.done(stage === "post" ? { status: "ok", next: 4, revision: 8 } : undefined);
    await first;
    assert.equal(ui.calls.length, count);
    assert.equal(ui.root.innerHTML, html);
    assert.deepEqual(ui.events, ["3"]);
  }
});

test("manual ID does not borrow the previous tournament's results", async () => {
  const ui = imports();
  await ui.open();
  ui.manual();
  assert.equal(ui.calls[0].id, "998833");
  assert.match(ui.root.innerHTML, /selected value="998833"/);
  assert.doesNotMatch(ui.root.innerHTML, /ids-figure|Матч №901/);
  ui.calls[0].fail(Error("нет связи"));
  await turn();
  ui.calls[1].done();
  await turn();
  assert.match(ui.root.innerHTML, /нет связи/);
  assert.doesNotMatch(ui.root.innerHTML, /ids-figure|Матч №901/);
});

test("no dossier is not a real zero; empty date range offers a direct reset", () => {
  assert.match(dossierHTML(null), /Демо/);
  const empty = { coverage: { matches: 0 }, notes: ["В выбранном периоде нет протоколов."] };
  assert.match(dossierHTML({ ...empty, since: "2027-01-01" }), /data-act="clear-period"/);
  assert.match(dossierHTML(empty), /data-act="imports"/);
  assert.doesNotMatch(dossierHTML(empty), /ms-facts|Реальные данные/);
});

function career() {
  class Element {
    constructor(text = "", value = "") {
      this.children = [];
      this.value = value;
      this.textContent = text;
    }
    append(...nodes) { this.children.push(...nodes); }
    replaceChildren(...nodes) { this.children = nodes; }
    get options() { return this.children; }
    getClientRects() { return [true]; }
    addEventListener() {}
    setAttribute() {}
    removeAttribute() {}
  }
  const root = new Element(), timers = new Set(), bodies = [];
  const document = { getElementById: () => root, createElement: () => new Element() };
  const window = { addEventListener() {} };
  const fetch = async (_, args) => {
    bodies.push(JSON.parse(args.body));
    return reply({
      items: [], options: { seasons: [], sources: [], formats: [] }, account_count: 1,
      profile_status: [{ source_id: "ffge", source_name: "ФФГЕ", status: "pending" }]
    });
  };
  vm.runInNewContext(script("player_career"), {
    document, window, fetch, Option: Element, AbortController,
    setTimeout: fn => { timers.add(fn); return fn; }, clearTimeout: fn => timers.delete(fn)
  });
  return { open: window.FutsalCareer.open, timers, bodies };
}

test("career accepts saved accounts, excludes unverified namesakes and bounds pending retries", async () => {
  const ui = career();
  await ui.open({ sources_data: { accounts: [
    { source_id: "ffge", player_id: "11" }, { source_id: "ffge", player_id: "22", verified: false }
  ] } });
  assert.deepEqual(ui.bodies[0].accounts, [{ source_id: "ffge", player_id: "11" }]);
  for (let i = 0; i < 3; i++) {
    assert.equal(ui.timers.size, 1);
    const [timer] = ui.timers;
    ui.timers.delete(timer);
    timer();
    await turn();
  }
  assert.equal(ui.bodies.length, 4);
  assert.equal(ui.timers.size, 0);
  await ui.open({ source_id: "ffge", player_id: "33" });
  const [late] = ui.timers;
  await ui.open({ source_id: "ffge", player_id: "44" });
  late();
  await turn();
  assert.equal(ui.bodies.length, 6);
  assert.equal(ui.timers.size, 1);
});
