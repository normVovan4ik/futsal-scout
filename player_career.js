/* Local career projection. The card, not an additional name search, selects the accounts. */
(() => {
  "use strict";
  const metricNames = {
    matches: "Сыграно", protocol_matches: "В протоколе", goals: "Голы", assists: "Передачи",
    yellow_cards: "ЖК", red_cards: "КК", mvp_count: "MVP"
  };
  const levelNames = {
    match: "Протокол", summary: "Сводка турнира", club: "Сводка клуба", account: "Сводка аккаунта"
  };
  const unknown = "нет данных";
  let view;
  let request;

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = "cr-" + className;
    if (text != null) node.textContent = text;
    return node;
  }

  function button(text, className, act) {
    const node = el("button", className, text);
    node.type = "button";
    node.addEventListener("click", act);
    return node;
  }

  function accountsFrom(player) {
    const accounts = player?.accounts ?? player?.sources_data?.accounts;
    const items = Array.isArray(accounts) ? accounts : player?.source_id ? [player]
      : Object.entries(player?.sources_data || {}).map(([source_id, row]) => ({ source_id, ...row }));
    return items.filter(row => row?.source_id && (row.player_id || row.account_id || row.player_url)
      && row.confirmed !== false && row.verified !== false).map(row => {
      const { avatar, ...account } = row;
      return account;
    });
  }

  function metricButtons(data, entries, area, compact = false) {
    const list = el("div", compact ? "inline-stats" : "stats");
    for (const [metric, name] of Object.entries(metricNames)) {
      const value = data.totals[metric];
      const partial = data.partial.includes(metric);
      const action = button(null, "stat", () => showEvidence(area, entries, metric, action));
      action.dataset.metric = metric;
      action.disabled = value == null;
      action.setAttribute("aria-expanded", "false");
      action.setAttribute("aria-controls", area.id);
      action.setAttribute("aria-label", name + ": " + (value ?? unknown) +
        (partial ? ", неполные данные" : "") + (value != null ? ". Открыть источники" : ""));
      action.append(el("span", "stat-name", name), el("strong", "stat-value",
        value != null ? value + (partial ? "*" : "") : unknown));
      list.append(action);
    }
    return list;
  }

  function sourceLink(ref) {
    if (!ref.source_url || !/^https?:\/\//i.test(ref.source_url)) return el("span", "sub", ref.source_name);
    const a = el("a", "source", ref.source_name + " ↗");
    a.href = ref.source_url;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    return a;
  }

  function matchLabel(row) {
    if (row.detail !== "match") return row.tournament_name || row.team || row.source_name;
    const score = row.home_score != null && row.away_score != null
      ? row.home_score + ":" + row.away_score : "–";
    return row.home_team && row.away_team ? [row.home_team, score, row.away_team].join(" ")
      : "Матч №" + row.match_id;
  }

  function evidenceEntry(row, metric) {
    const item = el("li", "event");
    const main = el("div", "event-main");
    const context = [levelNames[row.detail], row.date?.slice(0, 10), row.team,
      row.detail === "match" && row.tournament_name, row.format].filter(Boolean);
    main.append(el("span", "sub", context.join(" · ")), el("strong", "event-title", matchLabel(row)));
    if (row.stale) {
      const time = typeof row.updated_at === "number" ? new Date(row.updated_at * 1000)
        : row.updated_at ? new Date(row.updated_at) : null;
      const when = time && !Number.isNaN(time.getTime()) ? " от " + time.toLocaleDateString("ru-RU") : "";
      const reason = { request_error: "Сбой запроса", unpublished: "Нет публикации",
        parse_error: "Формат изменился" }[row.import_status] || "Обновление не удалось";
      main.append(el("span", "sub", reason + " · последняя успешная загрузка" + when));
    }
    const links = el("div", "links");
    for (const ref of row.references) {
      const node = sourceLink(ref);
      if (metric && !ref.fields.includes(metric)) node.append(" (дубль)");
      links.append(node);
    }
    main.append(links);
    const facts = el("div", "facts");
    const names = metric ? [metric] : Object.keys(metricNames);
    for (const key of names) {
      const value = row.values[key];
      if (value == null && !metric) continue;
      const excluded = row.excluded.includes(key);
      const label = metricNames[key] + ": " + (value ?? unknown);
      const fact = el("span", excluded ? "omitted" : "fact", label);
      if (excluded) fact.title = "Сводка для сравнения. Не прибавляется к итогу повторно.";
      facts.append(fact);
    }
    if (!facts.childElementCount) facts.append(el("span", "sub", unknown));
    if (!metric && row.excluded.some(key => row.values[key] != null)) {
      facts.append(el("small", "omitted-note", "Зачёркнутое не суммируется с детализацией"));
    }
    item.append(main, facts);
    return item;
  }

  function showEvidence(area, rows, metric, trigger) {
    const wasOpen = trigger.getAttribute("aria-expanded") === "true";
    area.parentElement.querySelectorAll('[aria-controls="' + area.id + '"]').forEach(b =>
      b.setAttribute("aria-expanded", "false"));
    area.replaceChildren();
    area.hidden = wasOpen;
    if (wasOpen) return;
    trigger.setAttribute("aria-expanded", "true");
    const selected = metric ? rows.filter(r => r.values[metric] != null && !r.excluded.includes(metric)) : rows;
    const heading = el("div", "bar");
    heading.append(el("strong", "event-title", metric ? metricNames[metric] + " · источники" : "Матчи и сводки"),
      button("Скрыть", "text-btn", () => { trigger.click(); trigger.focus(); }));
    const list = el("ul", "events");
    for (const row of selected) list.append(evidenceEntry(row, metric));
    area.append(heading, list);
    area.scrollIntoView({ block: "nearest" });
  }

  function evidence(id) {
    const area = el("div", "evidence");
    area.id = id;
    area.hidden = true;
    return area;
  }

  function contextSummary(row) {
    const keys = row.excluded.filter(k => row.values[k] != null);
    if (!keys.length || row.detail === "match") return null;
    const context = el("aside", "context");
    const head = el("div", "links");
    head.append(el("strong", "sub", levelNames[row.detail]), sourceLink(row));
    context.append(head, el("div", "context-values",
      keys.map(k => metricNames[k] + ": " + row.values[k]).join(" · ")),
      el("p", "sub", "Справочно. Эти показатели пересекаются с детализацией и не прибавлены к итогу."));
    return context;
  }

  function timeline(data) {
    const list = el("div", "timeline");
    let previous;
    data.groups.forEach((group, index) => {
      const rows = group.indices.map(i => data.items[i]);
      if (previous !== group.season) {
        list.append(el("h3", "season", group.season || "Сезон не указан"));
        previous = group.season;
      }
      const card = el("section", "club");
      const area = evidence("cr-group-" + index);
      const bar = el("div", "bar");
      const caption = el("div", "event-main");
      const name = group.team || "Клуб не указан";
      const league = group.tournament_name || (group.tournament_id ? "Турнир №" + group.tournament_id : "");
      const top = el("div", "club-top");
      top.append(el("h4", "club-name", name), el("span", "badge", group.format || "Формат не указан"));
      const info = [league, group.source_name, ...new Set(rows.map(row => levelNames[row.detail]))];
      caption.append(top, el("div", "sub", info.filter(Boolean).join(" · ")));
      const details = button("Подробнее", "text-btn", () => showEvidence(area, rows, null, details));
      details.setAttribute("aria-controls", area.id);
      details.setAttribute("aria-expanded", "false");
      bar.append(caption, details);
      card.append(bar);
      if (Object.values(group.totals).some(v => v != null)) {
        card.append(metricButtons(group, rows, area, true));
      } else if (!rows.some(r => r.excluded.some(k => r.values[k] != null))) {
        card.append(el("p", "note", unknown));
      }
      rows.forEach(row => {
        const context = contextSummary(row);
        if (context) card.append(context);
      });
      card.append(area);
      list.append(card);
    });
    return list;
  }

  function filter(field, name, first, items) {
    const label = el("label", "filter");
    label.append(el("span", "sub", name));
    const select = el("select", "select");
    select.name = field;
    select.id = "career-" + field;
    select.append(new Option(first, ""));
    for (const item of items) select.append(new Option(item?.name || item || unknown, item?.id || item || "__unknown__"));
    const chosen = view.filters[field] || "";
    // A correction can remove the last record for an active filter.
    if (chosen && !Array.from(select.options).some(item => item.value === chosen)) {
      select.append(new Option(chosen === "__unknown__" ? unknown : chosen, chosen));
    }
    select.value = chosen;
    select.addEventListener("change", () => {
      view.filters[field] = select.value;
      refresh(field);
    });
    label.append(select);
    return label;
  }

  function resetFilters() {
    view.filters = {};
    refresh();
  }

  function render(data) {
    const { filterBar, results } = view;
    filterBar.replaceChildren(
      filter("season", "Сезон", "Все сезоны", data.options.seasons),
      filter("source_id", "Источник", "Все лиги", data.options.sources),
      filter("format", "Формат", "Все форматы", data.options.formats),
      button("Сбросить", "text-btn", resetFilters)
    );
    results.replaceChildren();
    const warnings = data.import_warnings || [];
    const hasMatches = data.items.some(row => row.detail === "match");
    const active = Object.values(view.filters).some(Boolean);
    if (warnings.length || !hasMatches) {
      const info = el("aside", "notice");
      info.setAttribute("role", "status");
      if (warnings.length) {
        info.append(el("strong", "", warnings.some(w => w.errors) ?
          "Ошибка импорта. Показаны только сохранённые данные." :
          "Импорт лиги неполный. Показаны только сохранённые данные."));
        for (const warning of warnings) {
          info.append(el("p", "", warning.source_name + " · " + warning.reason));
        }
      }
      if (!data.items.length) {
        if (active) {
          info.append(el("p", "", "По этим фильтрам записей нет."),
            button("Показать все сезоны и лиги", "text-btn", resetFilters));
        } else if (view.profileStatus?.some(item => item.status === "pending") && view.polls < 3) {
          info.append(el("p", "", "Ждём ответ лиги. Сохранённых данных пока нет."));
        } else {
          info.append(el("p", "", "Для этого игрока нет сохранённых матчей или сводок. Выберите его турнир и загрузите протоколы."));
        }
      } else if (!hasMatches) {
        info.append(el("p", "", "Доступны сводки, но нет протоколов по выбранным условиям."));
      }
      if (!active || warnings.length) {
        const sid = view.filters.source_id || warnings[0]?.source_id || view.accounts[0].source_id;
        info.append(button("Открыть импорт турниров", "text-btn", () => window.FutsalImports.goTo(sid)));
      }
      results.append(info);
    }
    if (!data.items.length) return;
    const totals = el("section", "summary");
    const area = evidence("cr-total");
    totals.append(el("h3", "summary-title", "По доступным протоколам и сводкам"), metricButtons(data, data.items, area));
    const notes = ["Нажмите на показатель, чтобы увидеть его источники.",
      "Попадание в протокол не означает, что игрок вышел на площадку."];
    if (data.duplicates) notes.push("Повторных записей исключено: " + data.duplicates + ".");
    if (data.partial.length || data.groups.some(g => g.partial.length)) {
      notes.push("* Итог только по известным записям. Пересекающиеся официальные сводки показаны отдельно.");
    }
    totals.append(el("p", "note", notes.join(" ")), area);
    results.append(totals, el("h2", "timeline-title", "Сезоны и клубы"), timeline(data));
  }

  async function refresh(restoreFocus, refreshProfile = false, polling = false) {
    if (!view?.accounts.length) return;
    const current = view;
    clearTimeout(current.profilePoll);
    if (refreshProfile && !polling) current.polls = 0;
    request?.abort();
    const abort = new AbortController();
    request = abort;
    current.results.setAttribute("aria-busy", "true");
    current.status.textContent = "Собираем данные…";
    try {
      const base = typeof API_BASE === "string" ? API_BASE : "/api";
      const response = await fetch(base + "/career", {
        method: "POST", headers: { "Content-Type": "application/json" }, signal: abort.signal,
        body: JSON.stringify({ accounts: current.accounts, ...current.filters, refresh_profile: refreshProfile })
      });
      const data = await response.json();
      if (abort.signal.aborted || current !== view) return;
      if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Не удалось загрузить карьеру");
      if (data.profile_status) current.profileStatus = data.profile_status;
      render(data);
      const issues = [...new Set((current.profileStatus || []).filter(x => x.status !== "ok").map(x => {
        const label = { pending: current.polls < 3 ? "ещё загружается" : "ответ задерживается, нажмите «Обновить из лиг»",
          stale: "показана сохранённая сводка",
          unavailable: "сводка не получена", not_checked: "не запрошена в этой партии" }[x.status];
        return label ? x.source_name + " — " + label : "";
      }).filter(Boolean))];
      current.status.textContent = "Аккаунтов: " + data.account_count + (issues.length ? " · " + issues.join("; ") : "");
      if (current.profileStatus?.some(x => x.status === "pending") && current.polls < 3) {
        // A second pending response is not final. Bound retries, and never
        // let an old timer abort the next player or a newer filter request.
        current.profilePoll = setTimeout(() => {
          if (current === view && request === abort && current.mount.getClientRects().length) {
            current.polls++;
            refresh(undefined, true, true);
          }
        }, 9000);
      }
      if (restoreFocus) document.getElementById("career-" + restoreFocus)?.focus({ preventScroll: true });
    } catch (error) {
      if (abort.signal.aborted || current !== view) return;
      current.status.textContent = "";
      current.results.replaceChildren(el("p", "empty", "Не удалось прочитать карьеру. " + error.message),
        button("Повторить", "text-btn", () => refresh(restoreFocus, refreshProfile)));
    } finally {
      if (request === abort) current.results.removeAttribute("aria-busy");
    }
  }

  async function open(player) {
    const mount = document.getElementById("career-root");
    if (!mount) return;
    clearTimeout(view?.profilePoll);
    request?.abort();
    const shell = el("div", "shell");
    const bar = el("div", "bar");
    const back = button("← К карточке", "text-btn", () => window.switchTab("player-card"));
    const status = el("span", "sub");
    status.setAttribute("role", "status");
    bar.append(back, status);
    const heading = el("div", "bar");
    const identity = el("div", "event-main");
    identity.append(el("p", "eyebrow", "Карьера игрока"), el("h2", "title", player?.full_name || player?.name || "Игрок"));
    const accounts = accountsFrom(player);
    heading.append(identity);
    if (accounts.length) heading.append(button("Обновить из лиг", "text-btn", () => refresh(undefined, true)));
    const filters = el("div", "filters");
    const results = el("div", "results");
    shell.append(bar, heading, filters, results);
    mount.replaceChildren(shell);
    view = { mount, accounts, status, filterBar: filters, results, filters: {}, polls: 0 };
    if (!accounts.length) {
      filters.hidden = true;
      results.append(el("p", "empty", "Нет подтверждённых аккаунтов. Выберите игрока в поиске лиг. Тёзок нужно сверить вручную."),
        button("Перейти к поиску", "text-btn", () => {
          window.switchTab("player-card");
          document.getElementById("global-search-input")?.focus();
        }));
      return;
    }
    await refresh(undefined, true);
  }

  window.FutsalCareer = { open, refresh };
  window.addEventListener("futsal:imports-updated", () => {
    if (view?.mount.getClientRects().length) refresh();
  });
})();
