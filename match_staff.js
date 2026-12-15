// Paired, reproducible 5×5 planning. No global lineup or arena state is changed.
(function staff(window) {
  "use strict";
  const ROLES = { GK: "Вратарь", FIX: "Фиксо", ALA: "Бровка", PIV: "Столп" };
  const STYLES = { press: "Высокий прессинг", control: "Контроль мяча", deep: "Низкий блок" };
  const clamp = (x, lo, hi) => Math.max(lo, Math.min(x, hi));
  const keyOf = p => !p ? "" : p.id != null ? `fav:${p.id}` :
    p.player_id != null && p.source_id ? `${p.source_id}:${p.player_id}` :
      JSON.stringify([p.name, p.team || "", p.position || p.pos || ""]);
  // A manually merged favorite and a single-source favorite may have
  // different row IDs but still represent the same confirmed player.
  function identities(p) {
    const accounts = p.accounts || p.sources_data?.accounts || [p];
    if (!Array.isArray(accounts)) return [];
    return [...new Set(accounts.filter(a => a?.source_id && a.confirmed !== false && a.verified !== false &&
      (a.account_id || a.player_id)).map(a => a.source_id + ":" + String(a.account_id || a.player_id).replace(/^0+/, "")))];
  }

  function validateFive(ids, pool) {
    const seen = new Set();
    for (const id of ids) {
      for (const account of identities(pool.get(id))) {
        if (seen.has(account)) throw Error("Один подтверждённый аккаунт не может занимать два места.");
        seen.add(account);
      }
    }
  }

  const describe = p => ({
    id: keyOf(p), identities: identities(p), name: p.name, position: p.position || p.pos,
    matches: p.matches ?? p.total_matches, matches_known: p.matches_known, goals: p.goals ?? p.total_goals,
    assists: p.assists ?? p.total_assists, yellow_cards: p.yellow_cards ?? p.yc,
    red_cards: p.red_cards ?? p.rc, mvp_count: p.mvp_count ?? p.mvp
  });

  // Deterministic, private PRNG, with the same draw at every minute/side of
  // each paired game. Nothing in the interactive arena or Math.random is patched.
  function generator(seed) {
    let state = seed >>> 0;
    return () => {
      state = (state + 0x6d2b79f5) >>> 0;
      let n = Math.imul(state ^ (state >>> 15), state | 1);
      n ^= n + Math.imul(n ^ (n >>> 7), n | 61);
      return ((n ^ (n >>> 14)) >>> 0) / 4294967296;
    };
  }

  function plan(variant, pool) {
    const ids = variant.ids.slice();
    if (ids.length !== 5 || ids.some(id => !pool.has(id))) throw Error("Выбери пятерых игроков.");
    if (new Set(ids).size !== 5) throw Error("Один игрок не может занимать два места.");
    if (variant.roles.length !== 5 || variant.roles.some(r => !ROLES[r]) ||
      variant.roles.filter(r => r === "GK").length !== 1) throw Error("Нужен ровно один вратарь.");
    validateFive(ids, pool);
    const initial = ids.map(id => pool.get(id));
    const subs = [];
    const minutes = new Set();
    const ordered = [...variant.subs].sort((a, b) => a.minute - b.minute);
    for (const sub of ordered) {
      if (!Number.isInteger(sub.minute) || sub.minute < 1 || sub.minute > 49) throw Error("Замены возможны с 1-й по 49-ю минуту.");
      const label = `${sub.minute}:${sub.slot}`;
      if (minutes.has(label) || !Number.isInteger(sub.slot) || sub.slot < 0 || sub.slot > 4) throw Error("Проверь позицию и минуту замены.");
      minutes.add(label);
      if (!pool.has(sub.incoming) || ids.includes(sub.incoming)) throw Error(`На ${sub.minute}-й минуте нужен игрок со скамейки.`);
      subs.push({ ...sub, outgoing: ids[sub.slot], role: variant.roles[sub.slot] });
      ids[sub.slot] = sub.incoming;
      validateFive(ids, pool);
    }
    return { initial, subs };
  }

  function opponentStrength(dossier, preset, ratings) {
    const counted = dossier?.coverage?.scored || 0;
    if (counted) {
      // Shrink short samples towards a neutral prior (four games, three goals).
      return {
        attack: clamp((dossier.totals.goals_for + 12) / (counted + 4), 0.5, 8),
        concession: clamp((dossier.totals.goals_against + 12) / (counted + 4), 0.5, 8),
        label: `По последним данным: ${counted} со счётом. Для малых выборок добавлен вес 4 условных матчей по 3:3.`
      };
    }
    if (preset?.players?.length === 5) {
      const r = ratings(preset);
      return {
        attack: clamp(3 + (r.att - 75) / 17, 1, 6),
        concession: clamp(3 + (80 - (r.def + r.gk) / 2) / 15, 1, 6),
        label: "Модель по составу из каталога, не по реальным результатам."
      };
    }
    return { attack: 3, concession: 3, label: "Нет счёта матчей. Условный соперник, базовая результативность 3:3." };
  }

  function probabilities(variant, pool, opponent, ratings) {
    const { initial, subs } = plan(variant, pool);
    let ix = 0;
    const positions = initial.slice();
    const values = [];
    // Match the arena's two 25-minute halves; recompute arena ratings only
    // after a substitution, not for each seed.
    let current;
    for (let minute = 0; minute < 50; minute++) {
      let changed = minute === 0;
      while (ix < subs.length && subs[ix].minute === minute) {
        const sub = subs[ix++];
        positions[sub.slot] = pool.get(sub.incoming);
        changed = true;
      }
      if (changed) {
        const players = positions.map((p, i) => ({ ...describe(p), position: variant.roles[i] }));
        const bad = positions.find(p => !(Number(p.matches ?? p.total_matches) > 0) || p.matches_known === false);
        if (bad) throw Error(`${bad.name}: нет числа сыгранных матчей. Замени игрока или оставь план для экспорта.`);
        const r = ratings({ players });
        const offRole = positions.filter((p, i) => (p.position || p.pos) && (p.position || p.pos) !== variant.roles[i]).length;
        const power = variant.formation === "5-0";
        const front = variant.roles.filter(r => r === "PIV").length;
        const back = variant.roles.filter(r => r === "FIX").length;
        const shift = power ? 0.6 : (front - back) * 0.14;
        const style = variant.style === "press" ? 0.4 : variant.style === "deep" ? -0.35 : 0;
        current = [
          opponent.concession + (r.att * 0.52 + r.pass * 0.24 + r.ovr * 0.24 - 75) / 14 + shift + style - offRole * 0.13,
          opponent.attack + (80 - (r.def * 0.47 + r.gk * 0.33 + r.ovr * 0.20)) / 14 + shift + style * 0.75 + offRole * 0.13
        ];
      }
      const pressure = variant.style === "press" ? ((minute % 25) < 12 ? 0.16 : -0.16) : 0;
      values.push([clamp(current[0] + pressure, 0.4, 10) / 50, clamp(current[1] - pressure, 0.4, 10) / 50]);
    }
    return values;
  }

  function series(chances, seed, count) {
    const start = generator(seed);
    const result = { wins: 0, draws: 0, losses: 0, scored: 0, conceded: 0, count, seed, samples: [] };
    for (let match = 0; match < count; match++) {
      const gameSeed = Math.floor(start() * 4294967296);
      const roll = generator(gameSeed);
      let home = 0, away = 0;
      for (const [attack, defence] of chances) {
        home += Number(roll() < attack);
        away += Number(roll() < defence);
      }
      result.scored += home;
      result.conceded += away;
      result[home > away ? "wins" : home === away ? "draws" : "losses"]++;
      if (match < 5) result.samples.push({ gameSeed, home, away });
    }
    result.points = (3 * result.wins + result.draws) / count;
    return result;
  }

  function comparator() {
    const cache = new Map();
    return (key, variant, pool, opponent, ratings, seed, count) => {
      if (!Number.isSafeInteger(seed) || seed < 0 || seed > 4294967295 ||
        !Number.isSafeInteger(count) || count < 1 || count > 2000) throw Error("Проверь размер серии и номер набора.");
      const selected = [...variant.ids, ...variant.subs.map(s => s.incoming)].map(id => pool.has(id) ? describe(pool.get(id)) : null);
      const signature = JSON.stringify([variant, selected, opponent, seed, count]);
      const hit = cache.get(key);
      if (hit && hit.signature === signature) return hit.value;
      const value = series(probabilities(variant, pool, opponent, ratings), seed, count);
      cache.set(key, { signature, value });
      return value;
    };
  }

  // Draw directly: no remote avatars, hidden DOM, screenshot service or tainted canvas.
  function drawPoster(canvas, variant, pool, formation, letter, opponent, example) {
    const { initial, subs } = plan(variant, pool);
    canvas.width = 1080;
    canvas.height = 1450;
    const ctx = canvas.getContext("2d");
    if (!ctx) throw Error("Не удалось открыть холст для экспорта.");
    const amber = "#ffca62", mint = "#63e6bd", ink = "#0b1426", white = "#f5f8ff", muted = "#b4c7d8";
    function rect(x, y, w, h, color) {
      ctx.fillStyle = color;
      ctx.fillRect(x, y, w, h);
    }
    function text(value, x, y, size, width, color = white, align = "left", weight = 700) {
      ctx.font = `${weight} ${size}px Arial, sans-serif`;
      ctx.textAlign = align;
      ctx.fillStyle = color;
      ctx.fillText(String(value), x, y, width);
    }
    rect(0, 0, 1080, 1450, ink);
    rect(0, 0, 1080, 12, letter === "A" ? amber : mint);
    text(`FUTSAL SCOUT   /   5×5   /   ${example ? "ПРИМЕР" : "ПЛАН НА МАТЧ"}`, 62, 75, 25, 905, muted);
    text(`Вариант ${letter}  ·  ${STYLES[variant.style]}`, 62, 145, 55, 950);
    text(`Против: ${opponent}`, 62, 202, 30, 670, mint);
    text(variant.formation, 1018, 202, 35, 240, amber, "right");
    rect(58, 242, 964, 676, "#12403d");
    for (let j = 0; j < 8; j += 2) rect(58 + j * 120.5, 242, 120.5, 676, "#134942");
    ctx.lineWidth = 4;
    ctx.strokeStyle = "#487a73";
    ctx.strokeRect(73, 257, 934, 646);
    ctx.strokeRect(377, 257, 326, 82);
    ctx.strokeRect(377, 821, 326, 82);
    ctx.beginPath();
    ctx.arc(540, 580, 88, 0, Math.PI * 2);
    ctx.stroke();
    rect(73, 578, 934, 4, "#487a73");
    initial.forEach((p, i) => {
      const slot = formation.slots[i], x = 58 + slot.x * 9.64, y = 242 + slot.y * 6.76;
      const color = variant.roles[i] === "GK" ? amber : mint;
      rect(x - 130, y - 58, 260, 119, ink);
      rect(x - 130, y - 58, 260, 5, color);
      text(`${i + 1}   ${ROLES[variant.roles[i]]}`, x, y - 20, 22, 240, color, "center");
      const words = p.name.trim().split(/\s+/);
      text(words[0], x, y + (words.length === 1 ? 26 : 14), 27, 240, white, "center");
      text(words.slice(1).join(" "), x, y + 43, 22, 240, muted, "center", 500);
    });
    text("ПЛАН ЗАМЕН", 62, 987, 26, 780, amber);
    if (!subs.length) text("Без запланированных замен", 62, 1050, 32, 920, white);
    subs.forEach((s, i) => {
      const y = 1044 + i * 60;
      rect(60, y - 39, 960, 53, "#16263a");
      text(`${s.minute}′`, 79, y, 28, 60, mint);
      text(pool.get(s.outgoing).name, 165, y, 26, 318);
      text("→", 510, y, 29, 38, amber);
      text(pool.get(s.incoming).name, 565, y, 26, 320);
      text(s.role, 1001, y, 21, 94, muted, "right");
    });
    text("FUTSAL SCOUT   /   ЕКАТЕРИНБУРГ", 62, 1401, 22, 925, muted);
    return canvas;
  }

  function savePoster(...args) {
    const canvas = drawPoster(document.createElement("canvas"), ...args);
    canvas.toBlob(blob => {
      if (!blob) {
        notice("Браузер не смог сохранить PNG.");
        return;
      }
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = `futsal-5x5-${args[3]}.png`;
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 30000);
    }, "image/png");
  }

  const esc = s => String(s ?? "").replace(/[<>&"']/g, c =>
    ({ "<": "&lt;", ">": "&gt;", "&": "&amp;", '"': "&quot;", "'": "&#39;" }[c]));
  const option = (id, label, selected) =>
    `<option value="${esc(id)}"${id === selected ? " selected" : ""}>${esc(label)}</option>`;
  const choices = (obj, selected) => Object.entries(obj).map(([key, label]) => option(key, label, selected)).join("");
  const number = n => Number(n).toLocaleString("ru-RU", { maximumFractionDigits: 2 });
  const fmtDate = date => date ? date.split("-").reverse().join(".") : "Без даты";
  const shown = n => n == null ? "нет данных" : number(n);
  const link = row => {
    let url;
    try { url = new URL(row.protocol_url); } catch { return ""; }
    if (url.protocol !== "https:" || url.username || url.password ||
        !["ffge.nagradion.ru", "liga5x5.ru", "ligastart.ru", "xn--80aacoxc4d.xn--p1ai"].includes(url.hostname.replace(/^www\./, ""))) return "";
    return `<a href="${esc(url.href)}" rel="noreferrer noopener" target="_blank">Протокол ↗</a>`;
  };

  function dossierHTML(data) {
    if (!data) return `<p class="ms-eyebrow">Демо · соперник из каталога</p>
      <p class="ms-muted">Для сравнения используем модель состава, а не результаты реальных матчей.</p>`;
    const { coverage: c, totals: t, leaders, results, notes } = data;
    if (!c.matches) return `<p class="ms-notes">${notes.map(esc).join(" ")}</p>
      ${data.since || data.until ? '<button type="button" class="ms-link" data-act="clear-period">Сбросить даты</button>' :
        `<button type="button" class="ms-link" data-act="imports" data-source="${esc(data.source_id)}">Проверить импорт турнира</button>`}`;
    return `<p class="ms-eyebrow">Реальные данные · сохранённые протоколы 5×5</p>
    <div class="ms-facts">
      <div><strong>${c.matches}</strong>протоколов</div>
      <div><strong>${c.scored}</strong>со счётом</div>
      <div><strong>${c.rosters}</strong>с составом</div>
      <div><strong>${c.players}</strong>игроков</div>
      <div><strong>${c.scored ? `${t.wins} / ${t.draws} / ${t.losses}` : "—"}</strong>В / Н / П</div>
      <div><strong>${c.scored ? `${t.goals_for} : ${t.goals_against}` : "—"}</strong>мячи</div>
    </div>
    <div class="ms-columns">
      <section><h4>Последние результаты</h4>
      <p class="ms-muted">Сначала голы выбранной команды</p>
      ${results.map(r => `<div class="ms-match">
        <span><b>${esc(r.opponent || "Соперник не указан")}</b><small>${fmtDate(r.date)} · ${esc(r.tournament || "Турнир не указан")}</small></span>
        <strong>${r.goals_for == null || r.goals_against == null ? "—" : `${r.goals_for} : ${r.goals_against}`}</strong>
        ${link(r)}</div>`).join("") || '<p class="ms-muted">Нет данных</p>'}</section>
      <section><h4>Лидеры по голам</h4><p class="ms-muted">Известные голы и передачи, по ID игрока</p>
      ${leaders.map(p => `<div class="ms-leader"><b>${esc(p.name)}</b><span>${shown(p.goals)} гол. · ${shown(p.assists)} пас.</span></div>`).join("") || '<p class="ms-muted">Нет данных о результативных действиях.</p>'}
      </section>
    </div>
    ${notes.length ? `<p class="ms-notes">${notes.map(esc).join(" ")}</p>` : ""}`;
  }
  let state = null;
  const $ = id => document.getElementById(`ms-${id}`);
  const host = () => document.getElementById("staff-root");
  const opponentsKey = item => JSON.stringify([item.source_id || "", item.team, !!item.catalogue]);

  async function api(path) {
    const base = typeof API_BASE === "string" ? API_BASE : "/api";
    const res = await fetch(base + path, { cache: "no-store" });
    if (!res.ok) {
      const info = await res.json().catch(() => null);
      throw Error(typeof info?.detail === "string" ? info.detail : "Ошибка " + res.status);
    }
    return res.json();
  }

  function notice(message) {
    $("notice").textContent = message;
  }

  function profile(player) {
    // No images in the simulation or poster: the roster may contain large local files.
    const { avatar, ...entry } = player;
    return entry;
  }

  function setupSquads(s, example = false, old = null) {
    const base = example ? Object.values(s.teams).slice(0, 2).flatMap((t, team) =>
      t.players.map((p, i) => ({ ...p, team: t.name, id: `demo:${team}:${i}` }))) : s.own;
    s.example = example;
    s.pool = new Map(base.filter(p => p?.name).map(p => [keyOf(p), profile(p)]));
    const fromField = example ? [] : s.lineup;
    const ids = Array.from({ length: 5 }, (_, i) => keyOf(fromField[i]));
    for (let i = 0; i < 5; i++) {
      if (ids[i] && ids.indexOf(ids[i]) === i) continue;
      ids[i] = [...s.pool.keys()].find(id => !ids.includes(id)) || "";
    }
    const variant = (formation, style) => ({
      formation, style, ids: ids.slice(), roles: s.formations[formation].slots.map(slot => slot.pos), subs: []
    });
    s.squads = { A: variant(s.formation, "press"), B: variant(s.formations["2-2"] ? "2-2" : s.formation, "deep") };
    if (old && old.example === example) {
      for (const key of ["A", "B"]) {
        const draft = old.squads[key];
        if (draft.ids.every(id => s.pool.has(id)) && draft.subs.every(sub => s.pool.has(sub.incoming))) {
          s.squads[key] = draft;
        }
      }
    }
    s.autorun = false;
    s.compare = comparator();
  }

  function playerOptions(s, id) {
    return option("", "Выбрать игрока", id) + Array.from(s.pool, ([key, p]) =>
      option(key, `${p.name}${p.team ? " · " + p.team : ""}`, id)).join("");
  }

  function renderCard(s, key) {
    const v = s.squads[key];
    const formation = s.formations[v.formation];
    const card = $("squad-" + key);
    card.innerHTML = `
      <div class="ms-title"><h3>Вариант ${key}</h3>
      ${key === "B" ? '<button type="button" data-act="copy" class="ms-link">Скопировать A</button>' : ""}</div>
      <div class="ms-pair">
        <label>Расстановка<select data-field="formation">
          ${Object.entries(s.formations).map(([code, f]) => option(code, f.name, v.formation)).join("")}
        </select></label>
        <label>План игры<select data-field="style">${choices(STYLES, v.style)}</select></label>
      </div>
      <div class="ms-court" aria-label="Расстановка ${key}">
        ${formation.slots.map(({ x, y }, i) => {
          const player = s.pool.get(v.ids[i]);
          return `<div style="left:${Number(x)}%;top:${Number(y)}%">
            <strong>${esc(v.roles[i])}</strong><span title="${esc(player?.name)}">${esc(player?.name || "Свободно")}</span></div>`;
        }).join("")}
      </div>
      ${v.ids.map((id, i) => `<div class="ms-slot">
        <span>${i + 1}</span>
        <select aria-label="${key} · Игрок ${i + 1}" data-field="player" data-index="${i}">${playerOptions(s, id)}</select>
        <select aria-label="${key} · Роль ${i + 1}" data-field="role" data-index="${i}">${choices(ROLES, v.roles[i])}</select>
      </div>`).join("")}
      <div class="ms-title ms-subtitle"><h4>План замен</h4>
        <button class="ms-link" type="button" data-act="add" ${v.subs.length >= 5 || s.pool.size < 6 ? "disabled" : ""}>+ Замена</button>
      </div>
      ${v.subs.length ? `<div class="ms-subrow ms-hint"><span>Мин.</span><span>Место</span><span>Кто выходит</span></div>` :
        `<p class="ms-muted">${s.pool.size < 6 ? "Для замен добавь шестого игрока в избранное." : "Без плановых замен. Можно добавить до пяти."}</p>`}
      ${v.subs.map((sub, i) => `<div class="ms-subrow">
        <input type="number" min="1" max="49" aria-label="Минута замены ${i + 1}" data-field="minute" data-index="${i}" value="${sub.minute}">
        <select data-field="slot" data-index="${i}" aria-label="Позиция ${i + 1}">${v.roles.map((r, pos) => option(pos, `${pos + 1} · ${r}`, sub.slot)).join("")}</select>
        <select data-field="incoming" data-index="${i}" aria-label="Замена ${i + 1}">${playerOptions(s, sub.incoming)}</select>
        <button type="button" class="ms-link" data-act="remove" data-index="${i}" aria-label="Удалить замену ${i + 1}">×</button></div>`).join("")}
      <button type="button" class="ms-secondary" data-act="save">Скачать PNG · ${key}</button>`;
  }

  function refreshSquads(s) {
    $("roster").textContent = s.example ? "Демо · обе пятёрки собраны из учебного каталога, не из избранного." :
      `Кандидаты из пятёрки и избранного: ${s.pool.size}. ${s.pool.size < 5 ? "Заполни пятёрку или открой пример." : "Пустые места дополнены из избранного."}`;
    $("example").hidden = !s.example && Object.keys(s.teams).length < 2;
    $("example").textContent = s.example ? "Вернуть моих игроков" : "Попробовать на примере";
    $("lineup").hidden = s.example;
    for (const key of ["A", "B"]) renderCard(s, key);
    $("results").innerHTML = "";
    notice("");
  }

  function comparisonHTML(a, b, example) {
    const diff = a.points - b.points;
    const headline = Math.abs(diff) < 0.005 ? "По средним очкам варианты равны" :
      `Вариант ${diff > 0 ? "A" : "B"}: +${number(Math.abs(diff))} очка за игру`;
    return `<p class="ms-eyebrow">Результат модели · ${example ? "демонстрационный состав" : "моя пятёрка"}</p>
      <h4>${headline}</h4>
      <div class="ms-columns">${[a, b].map((r, i) =>
        `<div class="ms-score"><div class="ms-title"><b>Вариант ${i ? "B" : "A"}</b>
          <strong>${number(r.wins / r.count * 100)}% побед</strong></div>
          <div class="ms-bar" aria-hidden="true">
            <i style="width:${100 * r.wins / r.count}%"></i><i style="width:${100 * r.draws / r.count}%"></i>
          </div>
          <p>${r.wins} побед · ${r.draws} ничьих · ${r.losses} поражений</p>
          <p>За игру: ${number(r.scored / r.count)} забито · ${number(r.conceded / r.count)} пропущено</p>
          <p>Средние очки: <b>${number(r.points)}</b></p>
          <small>Первые игры: ${r.samples.map(g => `${g.home}:${g.away}`).join(" · ")}</small>
        </div>`).join("")}</div>
      <p class="ms-muted">По ${a.count} игр · набор ${a.seed} · одни и те же случайные числа для каждой пары.</p>`;
  }

  function compare(s) {
    if (s.busy || !s.opponent) return;
    try {
      const seedInput = $("seed");
      const seed = seedInput.value.trim() ? Number(seedInput.value) : NaN;
      const count = Number($("count").value);
      const ab = ["A", "B"].map(key => {
        try {
          return s.compare(key, s.squads[key], s.pool, s.opponent, s.ratings, seed, count);
        } catch (err) {
          throw Error(`${key}: ${err.message}`);
        }
      });
      $("results").innerHTML = comparisonHTML(...ab, s.example);
      notice("");
      s.autorun = true;
    } catch (err) {
      $("results").innerHTML = "";
      notice(err.message);
    }
  }

  function renderOpponents(s) {
    const groups = [false, true].map(catalogue => {
      const options = s.opponents.filter(item => !!item.catalogue === catalogue).map(t =>
        option(opponentsKey(t), `${t.team} · ${t.source_name}`, s.selected));
      if (!options.length) return "";
      return `<optgroup label="${catalogue ? "Каталог · только модель" : "Из протоколов 5×5"}">${options.join("")}</optgroup>`;
    });
    $("opponent").innerHTML = groups.join("");
    const selected = $("opponent").value;
    if (selected !== s.selected) s.tournament = "";
    s.selected = selected;
    renderTournaments(s);
  }

  function renderTournaments(s) {
    const team = s.opponents.find(t => opponentsKey(t) === s.selected);
    const tours = team?.tournaments || [];
    if (!tours.some(t => t.id === s.tournament)) s.tournament = "";
    $("tournament").innerHTML = option("", tours.length ? "Все турниры" : "Нет турниров", s.tournament) +
      tours.map(t => option(t.id, `${t.name} · №${t.id}`, s.tournament)).join("");
    $("tournament").disabled = !tours.length;
    $("since").disabled = $("until").disabled = !team || !!team.catalogue;
  }

  function showImportState(s, warnings) {
    const text = [];
    if (s.unavailable) text.push("Не удалось прочитать локальные протоколы. Доступен только учебный каталог.");
    else if (!s.hasClubs) text.push("Нет команд из протоколов 5×5. В импорте выбери турнир 5×5 и загрузи календарь и протоколы.");
    for (const warning of warnings || []) {
      text.push(warning.source_name + " · " + warning.reason + ".");
    }
    $("offline").textContent = text.join(" ");
    $("imports").hidden = !text.length;
    $("imports").dataset.source = warnings?.[0]?.source_id || "";
  }

  async function getDossier(s) {
    const item = s.opponents.find(t => opponentsKey(t) === s.selected);
    const stamp = ++s.request;
    s.opponent = null;
    s.busy = true;
    $("results").innerHTML = "";
    $("basis").textContent = "";
    $("run").disabled = true;
    $("dossier").textContent = "Собираем результаты…";
    notice("");
    try {
      if (!item) throw Error("Нет доступных команд. Проверь импорт.");
      const since = !item.catalogue && $("since").value, until = !item.catalogue && $("until").value;
      if (since && until && since > until) throw Error("Начало периода позже его окончания.");
      const query = new URLSearchParams({ team: item.team, source_id: item.source_id || "" });
      if (s.tournament) query.set("tournament_id", s.tournament);
      if (since) query.set("since", since);
      if (until) query.set("until", until);
      const data = item.catalogue ? null : await api(`/staff/dossier?${query}`);
      if (state !== s || stamp !== s.request) return;
      showImportState(s, data?.import_warnings || s.warnings);
      const opponent = opponentStrength(data, item.preset, s.ratings);
      $("dossier").innerHTML = dossierHTML(data);
      $("basis").textContent = `${item.team}. ${opponent.label}`;
      s.opponent = opponent;
      $("run").disabled = false;
    } catch (err) {
      if (state !== s || stamp !== s.request) return;
      $("dossier").textContent = `Досье недоступно. ${err.message}`;
    } finally {
      if (state === s && stamp === s.request) {
        s.busy = false;
        if (s.autorun) compare(s);
      }
    }
  }

  async function reload(s) {
    const revision = ++s.revision;
    s.request++;
    s.busy = true;
    $("run").disabled = true;
    $("results").replaceChildren();
    $("basis").textContent = "";
    $("opponent").disabled = $("tournament").disabled = true;
    $("dossier").textContent = "Загружаем команды…";
    let clubs = [];
    try {
      const data = await api("/staff/teams");
      if (state !== s || revision !== s.revision) return;
      clubs = data.teams;
      s.unavailable = false;
      s.warnings = data.import_warnings || [];
    } catch {
      if (state !== s || revision !== s.revision) return;
      s.unavailable = true;
      s.warnings = [];
    }
    // Do not stay on an automatically chosen demo after the first real import.
    if (!s.hasClubs && clubs.length && !s.chosen) s.selected = "";
    s.hasClubs = clubs.length > 0;
    showImportState(s, s.warnings);
    $("opponent").disabled = false;
    s.opponents = [...clubs, ...Object.values(s.teams).map(preset => ({
      team: preset.name, source_name: "каталог", catalogue: true, preset
    }))];
    renderOpponents(s);
    await getDossier(s);
  }
  function wire(s) {
    host().onchange = event => {
      const node = event.target;
      const section = node.closest("[data-squad]");
      if (!section) {
        if (["ms-opponent", "ms-tournament", "ms-since", "ms-until"].includes(node.id)) {
          if ($("opponent").disabled) return;
          if (node.id === "ms-opponent") {
            s.chosen = true;
            s.selected = $("opponent").value;
            s.tournament = "";
            renderTournaments(s);
          } else if (node.id === "ms-tournament") s.tournament = node.value;
          getDossier(s);
        } else if (s.autorun) compare(s);
        return;
      }
      const key = section.dataset.squad, variant = s.squads[key];
      const field = node.dataset.field, i = Number(node.dataset.index);
      const value = node.value;
      if (field === "player") {
        const old = variant.ids.indexOf(value);
        if (value && old !== -1) variant.ids[old] = variant.ids[i];
        variant.ids[i] = value;
      } else if (field === "role") {
        if (value === "GK") {
          const old = variant.roles.indexOf("GK");
          if (old !== -1) variant.roles[old] = variant.roles[i];
        }
        variant.roles[i] = value;
      } else if (field === "formation") {
        variant.formation = value;
        variant.roles = s.formations[value].slots.map(slot => slot.pos);
      } else if (field === "style") variant.style = value;
      else if (field === "minute" || field === "slot" || field === "incoming") {
        variant.subs[i][field] = field === "incoming" ? value : Number(value);
      }
      notice("");
      if (field !== "minute") renderCard(s, key);
      if (s.autorun) compare(s);
    };
    host().onclick = event => {
      const target = event.target.closest("button");
      if (!target || target.disabled) return;
      const key = target.closest("[data-squad]")?.dataset.squad;
      const variant = s.squads[key];
      const item = s.opponents.find(t => opponentsKey(t) === s.selected);
      const command = target.dataset.act;
      notice("");
      if (command === "imports") return window.FutsalImports.goTo(target.dataset.source);
      if (command === "clear-period") {
        $("since").value = $("until").value = "";
        return getDossier(s);
      }
      if (command === "run") return compare(s);
      if (command === "reload") return reload(s);
      if (command === "lineup" || command === "example") {
        setupSquads(s, command === "example" && !s.example);
        return refreshSquads(s);
      }
      if (command === "save") {
        if (!item) return notice("Сначала выбери соперника.");
        try {
          savePoster(variant, s.pool, s.formations[variant.formation], key, item.team, s.example);
        } catch (err) { notice(err.message); }
        return;
      }
      if (command === "add") {
        const current = variant.ids.slice();
        const minute = Math.min(49, Math.max(0, ...variant.subs.map(r => r.minute)) + 10);
        [...variant.subs].sort((a, b) => a.minute - b.minute).forEach(sub => { current[sub.slot] = sub.incoming; });
        const incoming = [...s.pool.keys()].find(id => !current.includes(id)) || "";
        variant.subs.push({ minute, slot: 1 + variant.subs.length % 4, incoming });
      } else if (command === "remove") variant.subs.splice(Number(target.dataset.index), 1);
      else if (command === "copy") s.squads.B = JSON.parse(JSON.stringify(s.squads.A));
      else return;
      renderCard(s, key);
      if (s.autorun) compare(s);
    };
  }

  async function open({ lineup, formation, formations, players, teams, ratings }) {
    const old = state;
    const oldValues = ["since", "until", "count", "seed"].map(key => $(key)?.value);
    const s = state = {
      request: 0, revision: 0, busy: true, selected: old?.selected || "", tournament: old?.tournament || "",
      lineup: lineup || [], formation: formation || "1-2-1", formations, teams: teams || {},
      ratings, opponents: [], opponent: null, own: [], squads: {}, pool: new Map(),
      chosen: !!old?.chosen, hasClubs: !!old?.hasClubs, ready: false
    };
    // Old handlers must not act on a newly mounted pane while favorites load.
    host().onchange = host().onclick = null;
    host().innerHTML = `
      <section class="ms-pane">
        <div class="ms-title"><div><p class="ms-eyebrow">01 · Данные протоколов</p><h2>Досье соперника</h2></div>
          <button class="ms-link" type="button" data-act="reload">Обновить досье</button></div>
        <div class="ms-filters"><label>Соперник · 5×5<select id="ms-opponent"></select></label>
          <label>Турнир<select id="ms-tournament" disabled></select></label>
          <label>С даты<input id="ms-since" type="date"></label><label>По дату<input id="ms-until" type="date"></label></div>
        <p id="ms-offline" class="ms-notes" role="status"></p>
        <button type="button" hidden class="ms-link" id="ms-imports" data-act="imports">Открыть импорт турниров</button>
        <div id="ms-dossier" aria-live="polite">Загружаем команды…</div>
      </section>
      <div class="ms-title ms-heading"><div><p class="ms-eyebrow">02 · Предматчевый штаб</p><h2>Две пятёрки</h2></div>
        <button class="ms-link" type="button" data-act="lineup" id="ms-lineup">Сбросить к моей пятёрке</button>
        <button class="ms-link" type="button" data-act="example" id="ms-example" hidden>Попробовать на примере</button></div>
      <p class="ms-muted" id="ms-roster"></p>
      <div class="ms-columns">
        <section class="ms-pane" id="ms-squad-A" data-squad="A"></section>
        <section class="ms-pane" id="ms-squad-B" data-squad="B"></section>
      </div>
      <section class="ms-pane ms-sim">
        <p class="ms-eyebrow">03 · Моделирование, не результаты матчей</p>
        <h2>Серия против одного соперника</h2>
        <p id="ms-basis" class="ms-muted"></p>
        <div class="ms-settings">
          <label>Матчей на вариант<select id="ms-count">${[100, 500, 1000, 2000].map(n => option(n, n, 500)).join("")}</select></label>
          <label>Номер набора (seed)<input id="ms-seed" type="number" min="0" max="4294967295" step="1" value="67"></label>
          <button class="ms-primary" type="button" id="ms-run" data-act="run" disabled>Сравнить A и B</button>
        </div>
        <p role="alert" id="ms-notice"></p>
        <div id="ms-results" aria-live="polite"></div>
        <details><summary>Откуда берутся цифры</summary>
          <p>Берём рейтинги «Битвы 5×5». В каждом из двух таймов по 25 минут модель сравнивает атаку, пасы, оборону и вратаря с силой соперника. Учитываем позиции, смену ролей, тактику и запланированные замены. Прессинг прибавляет в начале тайма и утомляет к концу. Для каждого варианта используем одинаковую последовательность случайных чисел.</p>
          <p>События, которых нет в карточке, не дают бонусов к рейтингу. Нужен хотя бы один сыгранный матч у каждого участника. Веса модели условны, это способ сравнить составы, а не прогноз результата.</p>
        </details>
      </section>`;
    ["since", "until", "count", "seed"].forEach((key, i) => {
      if (oldValues[i] != null) $(key).value = oldValues[i];
    });
    let bench = Array.isArray(players) ? players : [];
    try {
      const stored = await api("/favorites");
      if (Array.isArray(stored)) bench = stored;
    } catch { /* retain the lineup constructor's last available bench */ }
    if (state !== s) return;
    s.own = [...s.lineup, ...bench];
    setupSquads(s, !!old?.example, old);
    refreshSquads(s);
    wire(s);
    s.ready = true;
    await reload(s);
  }

  if (typeof module === "object" && module.exports) {
    module.exports = { plan, series, comparator, probabilities, opponentStrength, drawPoster, dossierHTML, keyOf };
  } else {
    window.FutsalStaff = { open, refresh() { if (state?.ready && host()?.getClientRects().length) return reload(state); } };
    window.addEventListener("futsal:imports-updated", window.FutsalStaff.refresh);
  }
})(typeof window === "undefined" ? null : window);
