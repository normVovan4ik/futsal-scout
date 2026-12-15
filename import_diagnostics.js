/* Opening reads SQLite only. Selecting a tournament or pressing import starts the public request. */
(() => {
  "use strict";
  const API = (typeof API_BASE !== "undefined" ? API_BASE : "/api") + "/imports";
  const root = () => document.getElementById("imports-root");
  const fieldNames = {
    name: "Игрок", team: "Клуб", played: "Играл", in_protocol: "В протоколе",
    goals: "Голы", assists: "Передачи", yellow_cards: "ЖК", red_cards: "КК",
    home_team: "Хозяева", away_team: "Гости", home_score: "Голы хозяев",
    away_score: "Голы гостей", date: "Дата", format: "Формат", season: "Сезон",
    tournament_name: "Турнир", canonical_match_id: "Связь матчей"
  };
  let data, source, tournament, filter = "all", count = 24, loading = false, requestId = 0;
  let notice = "", problem = false;
  const selected = () => data?.sources.find(s => s.source_id === source);
  const active = () => selected()?.tournaments.find(t => t.tournament_id === tournament);
  const escape = value => String(value ?? "").replace(/[&<>"']/g, c => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
  const display = value => value == null ? "нет данных" : value === true ? "да" : value === false ? "нет" : escape(value);
  const stamp = value => value == null ? "нет данных" :
    new Date(value * 1000).toLocaleString("ru-RU", { year: "2-digit", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", timeZone: "Asia/Yekaterinburg" });
  const link = (url, label) => /^https:\/\//i.test(url || "") ? '<a href="' + escape(url) + '" target="_blank" rel="noopener noreferrer">' + escape(label) + ' ↗</a>' : escape(label);
  const button = (action, title, attr = "", variant = "") =>
    '<button type="button" class="ids-btn ' + variant + '" data-import="' + action + '" ' +
    attr + (loading ? " disabled" : "") + '>' + escape(title) + '</button>';
  function pill(status, isCached = false) {
    const kind = status === "ok" ? "good" : ["unpublished", "pending", "unknown"].includes(status) ? "calm" : "warn";
    return '<span class="ids-pill ids-' + kind + '">' + escape(data.labels[status] || "Причина неизвестна") +
      (isCached && status !== "ok" ? " · сохранённая версия" : "") + "</span>";
  }
  function dates(entry) {
    return '<span class="ids-note">Успешно: ' + stamp(entry.last_success) + "</span>" +
      (entry.checked_at && entry.last_success !== entry.checked_at
        ? '<span class="ids-note">Проверка: ' + stamp(entry.checked_at) + "</span>" : "");
  }
  function renderRow(match) {
    const title = match.home_team && match.away_team ?
      escape(match.home_team) + ' <strong>' + display(match.home_score) + ':' + display(match.away_score) +
      '</strong> ' + escape(match.away_team) : "Матч #" + escape(match.match_id);
    return '<li class="ids-row"><div><div class="ids-opponents">' + title + '</div><div class="ids-meta">' +
      (match.date ? escape(match.date) + " · " : "") + link(match.protocol_url, "Протокол №" + match.match_id) +
      (match.players != null ? " · Игроков: " + match.players : "") +
      (match.in_calendar === false ? " · Вне текущего календаря" : "") + '</div></div><div>' +
      pill(match.status, match.stale ?? (match.loaded && match.status !== "partial")) + (match.detail ? '<span class="ids-note">' + escape(match.detail) + '</span>' : '') +
      '</div><div>' + dates(match) + '</div>' +
      button("match", "Перепроверить", 'data-id="' + escape(match.match_id) + '" aria-label="Перепроверить матч №' + escape(match.match_id) + '"') +
      '</li>';
  }
  function journal() {
    const entries = data.history.filter(row => row.source_id === source && row.tournament_id === tournament);
    return '<details class="ids-history" ' + (entries.length ? "open" : "") + '><summary>Журнал исправлений · ' + entries.length +
      '</summary><p class="ids-note">По турниру среди последних 200 изменений. Повтор без изменений запись не создаёт.</p>' +
      entries.map(row => '<section><b>Матч №' + escape(row.match_id) + '</b> · ' + stamp(row.changed_at) +
        '<ul>' + row.changes.map(change => '<li>' + (change.player_id ? escape(change.name || "Игрок") +
          ' <span class="ids-note">#' + escape(change.player_id) + '</span> · ' : "") +
          escape(fieldNames[change.field] || change.field) + ': <del>' + display(change.before) + '</del> → <ins>' +
          display(change.after) + '</ins></li>').join("") + '</ul></section>').join("") + '</details>';
  }
  function draw() {
    if (!root() || !data) return;
    const src = selected() || data.sources[0];
    source = src.source_id;
    // An ID entered by hand may not exist in the last SQLite snapshot yet.
    // Never display a different tournament's totals or journal in its place.
    const tour = tournament ? active() : src.tournaments.find(t => t.next != null) || src.tournaments[0];
    if (!tournament) tournament = tour?.tournament_id;
    const games = (tour?.matches || []).filter(m => filter === "all" ||
      (filter === "attention" ? m.status !== "ok" : m.status === filter));
    const cards = data.sources.map(s => '<button type="button" data-import="source" data-id="' +
      escape(s.source_id) + '" aria-pressed="' + (s.source_id === source) + '"' +
      '><b>' + escape(s.name) + '</b><span class="ids-sub">' + s.loaded + ' протоколов' +
      (s.need_attention ? ' · <em>' + s.need_attention + ' к проверке</em>' : "") +
      '</span><span class="ids-note">Протоколы: ' + stamp(s.last_protocol_success) + '</span></button>').join("");
    const pendingOption = tournament && !tour ?
      '<option selected value="' + escape(tournament) + '">Турнир №' + escape(tournament) + '</option>' : "";
    const options = pendingOption + src.tournaments.map(t => '<option value="' + escape(t.tournament_id) + '"' +
      (t.tournament_id === tournament ? ' selected' : '') + '>' + escape(t.tournament_name) + ' · №' +
      escape(t.tournament_id) + '</option>').join("");
    const sourcePanel = '<div class="ids-controls"><div class="ids-grow"><label for="ids-tourney">Турнир</label>' +
      '<select id="ids-tourney"' + (!options ? " disabled" : "") + '>' +
      (options || '<option>Список пуст</option>') + '</select></div>' +
      button("check", tour?.next != null ? "Продолжить импорт" : tour?.success_at ?
        "Перепроверить турнир" : "Загрузить календарь и протоколы", tournament ? "" : "disabled", "ids-primary") +
      (tour?.next != null ? button("restart", "Начать заново") : "") +
      button("discover", "Обновить список") + '</div>' +
      '<p class="ids-help">Выбор другого турнира запускает импорт. «Обновить список» загружает только названия турниров. ' +
      '«Обновить экран» читает базу без обращения к лиге.</p>' +
      (src.catalog_checked_at ? '<div class="ids-catalog">Список турниров: ' +
        pill(src.catalog_status, src.catalog_success_at) + ' · последняя загрузка: ' + stamp(src.catalog_success_at) +
        (src.catalog_detail ? ' · ' + escape(src.catalog_detail) : '') + '</div>' : '') +
      '<details class="ids-manual"><summary>Нет нужного турнира? Ввести ID</summary>' +
      '<form id="ids-tournament-form"><label for="ids-manual-id">Число из ссылки на турнир</label>' +
      '<input id="ids-manual-id" inputmode="numeric" pattern="[0-9]{1,16}" maxlength="16" required>' +
      '<button type="submit" class="ids-btn"' + (loading ? " disabled" : "") + '>Проверить по ID</button>' +
      link(src.source_url, "Турниры лиги") + '</form></details>';
    let body = '<p class="ids-empty">' + (tournament ?
      (loading ? "Ждём первый ответ по турниру №" + escape(tournament) + "." :
        "Нет сохранённых данных по этому ID. Проверьте номер или повторите загрузку.") :
      "Турниров нет. Обновите список лиги или введите ID из ссылки на турнир.") + '</p>';
    if (tour) {
      const filters = [
        ["all", "Все матчи"], ["attention", "Нужна проверка"], ["unpublished", "Нет публикации"],
        ["pending", "Не проверено"], ["partial", "Частично"], ["request_error", "Сбой запроса"],
        ["parse_error", "Сбой разбора"], ["empty_protocol", "Пустой протокол"],
        ["unknown", "Причина неизвестна"]
      ];
      const progress = tour.completed > 0 ? 100 * tour.loaded / tour.completed : 0;
      body = '<div class="ids-overview"><div><div class="ids-kicker">ПРОТОКОЛЫ / ЗАВЕРШЁННЫЕ МАТЧИ</div>' +
        '<div class="ids-figure">' + tour.loaded + ' <span>/ ' + (tour.completed ?? "нет данных") + '</span></div>' +
        '<div class="ids-track"><div style="width:' + Math.min(100, progress) + '%"></div></div>' +
        '<div class="ids-note">' + (tour.completed == null ? 'Календарь пока не сопоставлен.' :
          'Без протокола: ' + Math.max(tour.completed - tour.loaded, 0)) + ' · Сохранённых после сбоя: ' +
        tour.stale + '</div><div class="ids-note">Последний сохранённый протокол: ' + stamp(tour.last_protocol_success) + '</div>' +
        (tour.next != null ? '<div class="ids-note">Обработано в этой очереди: ' + tour.next + ' из ' + (tour.total ?? tour.completed) + '.</div>' : '') +
        '</div><div><div class="ids-kicker">КАЛЕНДАРЬ</div>' + pill(tour.status, tour.success_at) +
        (tour.future ? '<div class="ids-note">Матчей без подтверждённого счёта: ' + tour.future + '. Не входят в расчёт.</div>' : '') +
        (tour.detail ? '<div class="ids-note">' + escape(tour.detail) + '</div>' : '') +
        '<div class="ids-note">Успешно: ' + stamp(tour.success_at) + '</div>' +
        (tour.checked_at !== tour.success_at ? '<div class="ids-note">Проверка: ' + stamp(tour.checked_at) + '</div>' : '') +
        link(tour.calendar_url, "Календарь") + '</div><div><div class="ids-kicker">ДАННЫЕ ЛИГИ</div>' +
        '<div>Строк в сводке турнира: ' + display(tour.summary_rows) + '</div><div class="ids-note">Сводка: ' +
        stamp(tour.summary_at) + '</div><div class="ids-note">Последний поиск: ' + stamp(src.search_at) +
        '</div></div></div><div class="ids-subhead"><h3>Протоколы <span>' + games.length + '</span></h3>' +
        '<label>Показать <select id="ids-filter">' + filters.map(([id, label]) => '<option value="' + id + '"' +
          (filter === id ? " selected" : "") + '>' + label + '</option>').join("") +
        '</select></label></div>' + (games.length ? '<ul class="ids-list">' + games.slice(0, count).map(renderRow).join("") + '</ul>' +
          (games.length > count ? button("more", "Ещё матчи") : "") :
          '<p class="ids-empty">' + (tour.matches.length ? 'По фильтру нет матчей. Выберите «Все матчи».' :
            tour.completed === 0 ? 'В доступном календаре пока нет завершённых матчей.' :
              'Нет сохранённых протоколов. Загрузите календарь и протоколы кнопкой над таблицей.') + '</p>') + journal();
    }
    root().innerHTML = '<section class="ids-shell"><div class="ids-head"><div><h2>Состояние импорта</h2>' +
      '<p>Сверка календарей и сохранённых протоколов · время Екб</p></div>' +
      button("refresh", "Обновить экран") + '</div><div class="ids-sources">' + cards + '</div>' +
      '<section class="ids-box">' + sourcePanel + '<div class="ids-feedback' + (problem ? ' ids-error' : '') +
      '" role="status" aria-live="polite">' + escape(notice) + '</div>' + body + '</section></section>';
  }
  async function query(payload) {
    const res = await fetch(API + (payload ? "/recheck" : ""), payload ? {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload)
    } : { cache: "no-store" });
    const json = await res.json();
    if (!res.ok) throw new Error(typeof json.detail === "string" ? json.detail : "Ошибка сервера");
    return json;
  }
  async function open() {
    if (!root() || loading) return;
    const id = ++requestId;
    if (!data) root().innerHTML = '<p class="ids-empty" role="status">Читаем локальные данные…</p>';
    try {
      const snapshot = await query();
      if (id !== requestId) return;
      data = snapshot;
      if (!source) source = (data.sources.find(s => s.tournaments.some(t => t.next != null)) ||
        data.sources.find(s => s.loaded || s.need_attention))?.source_id;
      notice = "";
      problem = false;
      draw();
    } catch (error) {
      if (id !== requestId) return;
      notice = "Не удалось открыть локальную базу. " + error.message;
      problem = true;
      if (data) draw();
      else root().innerHTML = '<div class="ids-empty" role="alert">' + escape(notice) + " " + button("refresh", "Повторить") + '</div>';
    }
  }
  async function check(payload) {
    if (loading) return;
    const id = ++requestId;
    loading = true;
    if (payload.tournament_id) tournament = String(payload.tournament_id);
    const single = payload.match_id != null;
    const full = !single && !payload.catalog;
    if (full) payload.batch_size = 4;
    notice = payload.catalog ? "Загружаем названия турниров…" : single ? "Проверяем протокол…" :
      "Загружаем календарь и протоколы. Уже сохранённые данные останутся доступны.";
    problem = false;
    draw();
    let done = 0, changed = 0, failures = 0, saved = 0, ignored = 0, warnings = 0, detail = "";
    const summary = () => "За эту проверку: " + done + " · сохранено: " + saved +
      " · новых или исправленных: " + changed + " · без обновления: " + failures +
      (warnings ? " · неполных протоколов: " + warnings : "") +
      (ignored ? " · запоздавших ответов: " + ignored : "");
    async function readProgress() {
      const snapshot = await query();
      if (id === requestId) data = snapshot;
    }
    try {
      let result;
      do {
        result = await query(payload);
        if (id !== requestId) return;
        if (payload.catalog) {
          if (result.status !== "ok") throw Error(result.detail || data.labels[result.status] || "Список не получен.");
          notice = "Турниров в списке: " + result.count + ". Протоколы ещё не загружались в этой проверке.";
          break;
        }
        done += result.checked || 0;
        changed += result.changed || 0;
        saved += result.saved || 0;
        ignored += result.ignored || 0;
        failures += result.failures || 0;
        warnings += result.warnings || 0;
        if (result.status !== "ok") detail = result.detail || data.labels[result.status] || "";
        if (!["ok", "empty"].includes(result.status) || result.calendar_status === "partial" ||
          failures || warnings || ignored) problem = true;
        const partial = result.calendar_status === "partial" ? "Календарь неполный. " : "";
        const progress = full && result.total != null ?
          "Обработано в очереди: " + (result.processed ?? done) + " из " + result.total + ". " : "";
        const current = full && result.loaded != null ? "Сейчас в базе: " + result.loaded + ". " : "";
        notice = partial + progress + current + summary();
        if (detail) notice += ". " + detail;
        if (result.blocked) {
          notice += ". Запросы к лиге остановлены.";
          problem = true;
          break;
        }
        if (!full || result.next == null) break;
        if (result.next <= (payload.offset ?? -1) || result.revision == null) {
          throw Error("Сервер не подтвердил продвижение по календарю.");
        }
        payload.offset = result.next;
        payload.revision = result.revision;
        delete payload.restart;
        await readProgress();
        if (id !== requestId) return;
        draw();
      } while (true);
    } catch (err) {
      if (id !== requestId) return;
      notice = "Обновление не завершено. " + err.message + (done ? " " + summary() : "");
      problem = true;
    }
    if (id !== requestId) return;
    try {
      await readProgress();
    } catch {
      if (id !== requestId) return;
      notice += " Не удалось обновить экран. Показаны предыдущие данные.";
      problem = true;
    }
    if (id !== requestId) return;
    loading = false;
    draw();
    if (!payload.catalog) window.dispatchEvent(new CustomEvent("futsal:imports-updated", {
      detail: { source_id: payload.source_id, tournament_id: payload.tournament_id, changed }
    }));
  }
  function select(sid, tid) {
    // The server may finish writing the current batch. Stop scheduling its
    // following batches and ignore late success, errors and SQLite snapshots.
    requestId++;
    loading = false;
    source = sid;
    tournament = tid;
    filter = "all";
    count = 24;
    notice = "";
    problem = false;
  }
  document.addEventListener("click", event => {
    const target = event.target.closest("#imports-root [data-import]");
    if (!target) return;
    const action = target.dataset.import;
    if (loading && action !== "source") return;
    if (action === "refresh") return open();
    if (action === "source") {
      if (target.dataset.id === source) return;
      select(target.dataset.id);
      draw();
      return open();
    } else if (action === "more") {
      count += 24;
      draw();
    } else if (action === "discover") check({ source_id: source, catalog: true });
    else if (action === "match" || action === "check" || action === "restart") {
      check({ source_id: source, tournament_id: tournament, match_id: target.dataset.id,
        restart: action === "restart" || undefined });
    }
  });
  document.addEventListener("change", e => {
    if (!["ids-tourney", "ids-filter"].includes(e.target.id)) return;
    if (e.target.id === "ids-tourney") {
      if (e.target.value === tournament) return;
      select(source, e.target.value);
      return check({ source_id: source, tournament_id: tournament });
    } else filter = e.target.value;
    count = 24;
    draw();
    document.getElementById(e.target.id)?.focus({ preventScroll: true });
  });
  document.addEventListener("submit", e => {
    if (e.target.id !== "ids-tournament-form") return;
    e.preventDefault();
    const id = document.getElementById("ids-manual-id").value.trim();
    if (/^\d{1,16}$/.test(id)) {
      filter = "all";
      count = 24;
      check({ source_id: source, tournament_id: id });
    }
  });
  function goTo(sid) {
    if (source !== sid && (sid || !loading)) {
      select(sid || undefined);
      draw();
    }
    window.switchTab("imports");
  }
  window.FutsalImports = { open, goTo };
})();
