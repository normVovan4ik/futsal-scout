// Run with node --test test_match_staff.js. No browser, DB or network required.
"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");
const {
  comparator, plan, probabilities, opponentStrength, drawPoster, dossierHTML, keyOf
} = require("./match_staff.js");

// Exercise the actual existing arena formulas, without starting the browser application.
const src = fs.readFileSync(require("node:path").join(__dirname, "app.js"), "utf8");
const fns = ["calculateDetailedPlayerStats", "calculateTeamRatings"].map(name => {
  const fn = src.match(new RegExp("^function " + name + "\\([^]*?^\\}", "m"));
  assert.ok(fn, name + " missing from existing arena");
  return fn[0];
});
const ratings = vm.runInNewContext(fns.join("\n") + "\ncalculateTeamRatings");
const roles = ["GK", "FIX", "ALA", "ALA", "PIV"];
const players = Array.from({ length: 7 }, (_, i) => ({
  id: i + 1, name: "Игрок " + (i + 1), position: roles[i] || "PIV",
  goals: i === 5 ? 65 : i, assists: i === 5 ? 33 : i, matches: 20,
  yellow_cards: 1, red_cards: 0
}));
const pool = new Map(players.map(p => [keyOf(p), p]));
const neutral = opponentStrength(null, null, ratings);
function lineup(style = "press") {
  return {
    formation: "1-2-1", style, ids: players.slice(0, 5).map(keyOf),
    roles: roles.slice(), subs: []
  };
}
function run(compare, key, variant, seed = 88) {
  return compare(key, variant, pool, neutral, ratings, seed, 500);
}

test("repeating paired series yields identical results and common game seeds", () => {
  const a = lineup(), b = lineup("deep");
  const compare = comparator();
  const first = run(compare, "A", a), second = run(compare, "B", b);
  assert.deepEqual(first, run(comparator(), "A", a));
  assert.deepEqual(second, run(comparator(), "B", b));
  assert.deepEqual(first.samples.map(s => s.gameSeed), second.samples.map(s => s.gameSeed));
  assert.equal(first.wins + first.draws + first.losses, 500);
  assert.deepEqual(first, run(compare, "B", a));
  assert.notDeepEqual(first.samples, run(compare, "A", a, 89).samples);
});

test("changing one starter recomputes A, leaving B cached and unchanged", () => {
  const compare = comparator();
  const a = lineup(), b = lineup("deep");
  const oldA = run(compare, "A", a), oldB = run(compare, "B", b);
  a.ids[4] = keyOf(players[5]);
  assert.notEqual(oldA.scored, run(compare, "A", a).scored);
  assert.strictEqual(oldB, run(compare, "B", b));
  assert.equal(b.ids[4], keyOf(players[4]));
});

test("substitutions take effect at the selected minute; re-entry is valid", () => {
  const a = lineup(), b = lineup();
  b.subs = [
    { minute: 35, slot: 4, incoming: keyOf(players[4]) },
    { minute: 12, slot: 4, incoming: keyOf(players[5]) },
  ];
  const one = probabilities(a, pool, neutral, ratings);
  const two = probabilities(b, pool, neutral, ratings);
  assert.deepEqual(one.slice(0, 12), two.slice(0, 12));
  assert.notDeepEqual(one.slice(12, 35), two.slice(12, 35));
  assert.deepEqual(one.slice(35), two.slice(35));
  b.subs[1].incoming = keyOf(players[1]);
  assert.throws(() => plan(b, pool), /скамейки/);
  b.subs = [];
  b.ids[3] = b.ids[2];
  assert.throws(() => plan(b, pool), /два места/);
});

test("missing data is not a simulated played match; smaller samples are shrunk", () => {
  const a = lineup(), p = new Map(pool);
  p.set(a.ids[0], { ...p.get(a.ids[0]), matches_known: false });
  assert.throws(() => probabilities(a, p, neutral, ratings), /нет числа/);
  const form = opponentStrength({ coverage: { scored: 1 }, totals: { goals_for: 10, goals_against: 1 } }, null, ratings);
  assert.ok(form.attack > 3 && form.attack < 10);
  assert.ok(form.concession < 3 && form.concession > 1);
});

test("poster includes all five, the correct substitution, and assigned roles", () => {
  const labels = [], noop = () => {};
  const ctx = { fillRect: noop, strokeRect: noop, beginPath: noop, stroke: noop, arc: noop,
    fillText(value, x, y, width) {
      assert.ok(x >= 0 && x <= 1080 && y >= 0 && y <= 1450 && width > 0);
      labels.push(value);
    }
  };
  const canvas = { getContext: () => ctx };
  const v = lineup();
  v.subs = [{ minute: 20, slot: 4, incoming: keyOf(players[5]) }];
  const formation = { slots: roles.map((pos, i) => ({ x: 50, y: 15 + i * 15, pos })) };
  drawPoster(canvas, v, pool, formation, "A", "Клуб 67", false);
  assert.equal(canvas.width, 1080);
  assert.equal(canvas.height, 1450);
  assert.ok(labels.includes("Против: Клуб 67"));
  assert.ok(labels.includes("20′"));
  assert.ok(labels.includes("Игрок 5") && labels.includes("Игрок 6"));
  assert.equal(labels.filter(label => label === "Игрок").length, 5);
  assert.ok(labels.includes("1   Вратарь") && labels.includes("5   Столп"));
});

test("untrusted protocol data is escaped and unsafe links are dropped", () => {
  const html = dossierHTML({
    coverage: { matches: 1, scored: 1, players: 0, rosters: 0 },
    totals: { wins: 1, losses: 0, draws: 0, goals_for: 2, goals_against: 1 },
    results: [{ date: null, protocol_url: "javascript:alert(1)", opponent: "<img src=x>" }],
    leaders: [], notes: []
  });
  assert.doesNotMatch(html, /<img|javascript:/);
  assert.match(html, /&lt;img/);
});

test("a changed coverage flag invalidates an already cached series", () => {
  const compare = comparator(), a = lineup(), copy = new Map(pool);
  compare("A", a, copy, neutral, ratings, 67, 500);
  copy.set(a.ids[0], { ...copy.get(a.ids[0]), matches_known: false });
  assert.throws(() => compare("A", a, copy, neutral, ratings, 67, 500), /нет числа/);
});

test("confirmed accounts cannot play twice via different favorite IDs, including substitutions", () => {
  const a = lineup(), copy = new Map(pool);
  const account = { source_id: "ffge", player_id: 42 };
  copy.set(a.ids[1], { ...copy.get(a.ids[1]), sources_data: { accounts: [account] } });
  const duplicate = { ...players[5], accounts: [{ source_id: "ffge", account_id: "042" }] };
  copy.set(keyOf(duplicate), duplicate);
  a.subs.push({ minute: 12, slot: 2, incoming: keyOf(duplicate) });
  assert.throws(() => plan(a, copy), /два места/);
  a.subs = [];
  a.ids[3] = keyOf(duplicate);
  assert.throws(() => plan(a, copy), /два места/);
  duplicate.accounts[0].source_id = "ekabyte";
  assert.doesNotThrow(() => plan(a, copy));
});

test("changing B only keeps A intact with a real dossier and repeated seed", () => {
  const comp = comparator();
  const strength = opponentStrength({ coverage: { scored: 2 }, totals: { goals_for: 3, goals_against: 1 } }, null, ratings);
  const a = lineup(), b = lineup("deep");
  const play = (key, side) => comp(key, side, pool, strength, ratings, 67, 500);
  const baseA = play("A", a), baseB = play("B", b);
  assert.deepEqual(baseB, play("B", b));
  b.ids[4] = keyOf(players[5]);
  const newB = play("B", b);
  assert.strictEqual(baseA, play("A", a));
  assert.notEqual(baseB.scored, newB.scored);
  assert.deepEqual(baseA.samples.map(r => r.gameSeed), newB.samples.map(r => r.gameSeed));
});
