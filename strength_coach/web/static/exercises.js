/* Exercise catalogue, editor and e1RM override feature module. */
/* --- exercise catalogue -------------------------------------------------- */
const EXERCISE_KNOWN = [
  "display", "log_names", "pattern", "primary_muscles", "primary_compound",
  "loadable", "bodyweight_type", "time_based", "e1rm_applicable", "vbt_family",
  "main_lift", "high_fatigue_spinal", "erector_family", "direct_erector",
  "day_roles",
];

function patternSelectHtml(selected) {
  const patterns = (window.__exerciseCatalog?.patterns || []);
  const values = new Set(patterns.map(String));
  let options = patterns.map((value) =>
    `<option value="${esc(value)}"${String(selected ?? "") === String(value) ? " selected" : ""}>${esc(value)}</option>`
  ).join("");
  if (selected && !values.has(String(selected))) {
    options += `<option value="${esc(selected)}" selected>${esc(selected)} (legacy — not in current list)</option>`;
  }
  return `<option value="">choose…</option>${options}`;
}

function setPatternSelect(selector, selected) {
  const node = $(selector);
  if (!node) return;
  node.innerHTML = patternSelectHtml(selected);
  node.value = selected || "";
}

const VBT_NEW_VALUE = "__new__";

function vbtFamilyOptions(selected) {
  const families = (window.__exerciseCatalog?.vbt_families || []).map(String);
  const values = new Set(families);
  let markup = '<option value="">— none —</option>' + families.map((value) =>
    `<option value="${esc(value)}"${String(selected ?? "") === value ? " selected" : ""}>${esc(value)}</option>`
  ).join("");
  if (selected && !values.has(String(selected))) {
    markup += `<option value="${esc(selected)}" selected>${esc(selected)} (legacy — not in current list)</option>`;
  }
  markup += `<option value="${VBT_NEW_VALUE}">Add new family…</option>`;
  return markup;
}

function setVbtFamily(selectSelector, newSelector, wrapSelector, value) {
  const select = $(selectSelector);
  const wrap = $(wrapSelector);
  const input = $(newSelector);
  if (!select) return;
  select.innerHTML = vbtFamilyOptions(value);
  select.value = value || "";
  if (input) input.value = "";
  if (wrap) wrap.hidden = true;
}

function syncVbtFamily(selectSelector, newSelector, wrapSelector) {
  const select = $(selectSelector);
  const wrap = $(wrapSelector);
  const input = $(newSelector);
  if (!select || !wrap) return;
  const adding = select.value === VBT_NEW_VALUE;
  wrap.hidden = !adding;
  if (adding && input) input.focus();
}

function readVbtFamily(selectSelector, newSelector) {
  const select = $(selectSelector);
  const input = $(newSelector);
  if (!select) return "";
  if (select.value === VBT_NEW_VALUE) return input ? input.value.trim() : "";
  return select.value.trim();
}

function muscleChoicesHtml(selected) {
  const muscles = (window.__exerciseCatalog?.muscles || []);
  const chosen = new Set((selected || []).map(String));
  const values = new Set(muscles.map(String));
  let markup = muscles.map((value) => `<label class="choice">
    <input type="checkbox" data-muscle value="${esc(value)}"${chosen.has(String(value)) ? " checked" : ""}>
    <span>${esc(value)}</span></label>`).join("");
  for (const legacy of chosen) {
    if (!values.has(legacy)) {
      markup += `<label class="choice">
        <input type="checkbox" data-muscle value="${esc(legacy)}" checked>
        <span>${esc(legacy)} (legacy — not in current list)</span></label>`;
    }
  }
  return markup;
}

function setMuscleChoices(selector, selected) {
  const node = $(selector);
  if (node) node.innerHTML = muscleChoicesHtml(selected);
}

function selectedMusclesIn(selector) {
  return [...document.querySelectorAll(`${selector} [data-muscle]:checked`)]
    .map((input) => input.value);
}

const TAX_AXES = ["axial", "systemic", "skill", "rom"];

function sameTax(left, right) {
  return TAX_AXES.every((axis) =>
    Number(left?.[axis] || 0) === Number(right?.[axis] || 0));
}

function populateExerciseAddCatalogue() {
  const catalogue = window.__exerciseCatalog?.catalogue || {};
  const basisSelect = $("#exercise-add-load-basis");
  if (basisSelect) {
    const basis = catalogue.load_basis || [];
    const currentBasis = basisSelect.value;
    basisSelect.innerHTML = '<option value="">— none —</option>' + basis.map((name) =>
      `<option value="${esc(name)}">${esc(name)}</option>`).join("");
    if (currentBasis && !basis.includes(currentBasis)) {
      const legacy = document.createElement("option");
      legacy.value = currentBasis;
      legacy.textContent = currentBasis + " (legacy)";
      basisSelect.appendChild(legacy);
    }
    basisSelect.value = currentBasis || "";
  }
  const inferenceHost = $("#exercise-add-inference");
  if (inferenceHost && !inferenceHost.children.length) {
    populateExerciseInferenceChoices([]);
  }
  for (const select of document.querySelectorAll("#exercise-pool-memberships [data-pool-name]")) {
    const current = select.value;
    select.innerHTML = exercisePoolOptionHtml(current);
    select.value = current;
  }
}

function exercisePoolOptionHtml(selected) {
  const pools = (window.__exerciseCatalog?.catalogue?.pools || []).map(String);
  const chosen = String(selected || "");
  const values = new Set(pools);
  let markup = '<option value="">— none —</option>' + pools.map((name) =>
    `<option value="${esc(name)}"${name === chosen ? " selected" : ""}>${esc(name)}</option>`
  ).join("");
  if (chosen && !values.has(chosen)) {
    markup += `<option value="${esc(chosen)}" selected>${esc(chosen)} (legacy)</option>`;
  }
  return markup;
}

function addExercisePoolRow(pool, position) {
  const host = $("#exercise-pool-memberships");
  if (!host) return;
  const row = document.createElement("div");
  row.className = "form-row";
  row.dataset.poolRow = "true";
  row.innerHTML = `<label>Candidate pool <select data-pool-name>${exercisePoolOptionHtml(pool || "")}</select></label>
    <label>Position <input data-pool-position type="number" min="1" step="1" placeholder="append"></label>
    <button class="ghost" type="button" data-remove-pool-row>Remove</button>`;
  const positionInput = row.querySelector("[data-pool-position]");
  if (positionInput) positionInput.value = position == null ? "" : String(position);
  host.appendChild(row);
}

function renderExercisePoolRows(memberships) {
  const host = $("#exercise-pool-memberships");
  if (!host) return;
  host.innerHTML = "";
  const entries = Array.isArray(memberships)
    ? memberships
    : Object.entries(memberships || {}).map(([pool, position]) => ({ pool, position }));
  for (const entry of entries) addExercisePoolRow(entry.pool, entry.position);
  if (!entries.length) addExercisePoolRow("", "");
}

function readExercisePoolMemberships() {
  const rows = [...document.querySelectorAll("#exercise-pool-memberships [data-pool-row]")];
  const memberships = {};
  const duplicates = [];
  for (const row of rows) {
    const name = row.querySelector("[data-pool-name]")?.value || "";
    if (!name) continue;
    if (Object.prototype.hasOwnProperty.call(memberships, name)) {
      duplicates.push(name);
      continue;
    }
    const rawPosition = (row.querySelector("[data-pool-position]")?.value || "").trim();
    memberships[name] = rawPosition ? Number(rawPosition) : null;
  }
  return { memberships, duplicates: [...new Set(duplicates)] };
}

function samePoolMemberships(left, right) {
  const a = left || {};
  const b = right || {};
  const keys = Object.keys(a);
  if (keys.length !== Object.keys(b).length) return false;
  return keys.every((key) =>
    Object.prototype.hasOwnProperty.call(b, key) && (a[key] ?? null) === (b[key] ?? null));
}

function inferenceChoicesHtml(selected) {
  const names = (window.__exerciseCatalog?.catalogue?.inference || []).map(String);
  const chosen = new Set((selected || []).map(String));
  return names.map((name) => `<label class="choice">
    <input type="checkbox" data-inference value="${esc(name)}"${chosen.has(name) ? " checked" : ""}>
    <span>${esc(name)}</span></label>`).join(
    "") || '<span class="muted">No list-valued inference groups.</span>';
}

function populateExerciseInferenceChoices(selected) {
  const host = $("#exercise-add-inference");
  if (host) host.innerHTML = inferenceChoicesHtml(selected);
}

function selectedInferenceIn(selector) {
  return [...document.querySelectorAll(`${selector} [data-inference]:checked`)]
    .map((input) => input.value);
}

function sameStringSet(left, right) {
  const a = new Set((left || []).map(String));
  const b = new Set((right || []).map(String));
  return a.size === b.size && [...a].every((value) => b.has(value));
}

let exerciseTrendsGeneration = 0;
let exerciseHistoryState = null;
let exerciseHistoryLoading = false;
const EXERCISE_HISTORY_PAGE_SIZE = 50;

function exerciseDefaultHistoryStart() {
  const date = new Date(today() + "T12:00:00");
  date.setDate(date.getDate() - 364);
  return formatLocalDate(date);
}

function exerciseHistoryUrl(exerciseId, state, offset, includeAnalytics) {
  const params = new URLSearchParams();
  params.set("exercise_id", exerciseId);
  params.set("limit", String(EXERCISE_HISTORY_PAGE_SIZE));
  params.set("offset", String(offset));
  if (state.start) params.set("start", state.start);
  if (state.end) params.set("end", state.end);
  if (includeAnalytics) params.set("include_analytics", "true");
  return "/api/exercise-history?" + params.toString();
}

function exerciseE1rmUrl(exerciseId, start, end) {
  const params = new URLSearchParams({ exercise_id: exerciseId, quality: "degraded" });
  if (start) params.set("from", start);
  if (end) params.set("to", end);
  return "/api/performance/e1rm?" + params.toString();
}

function exerciseMetricCell(value, suffix) {
  return value == null ? "<span class='muted'>not recorded</span>" : esc(value) + (suffix || "");
}

function renderExerciseE1rmHistory(data, exerciseId) {
  const target = $("#exercise-trend-e1rm");
  const summary = data.summary || {};
  const points = data.points || [];
  const rows = points.map((point) => `<tr><td>${esc(point.date)}</td><td>${fmt(point.kg)} kg</td>
    <td>${exerciseMetricCell(point.rolling_median_kg, " kg")}</td><td>${esc(point.n_window)}</td></tr>`).join("");
  const degraded = data.degraded || [];
  target.innerHTML = `<div class="cards compact-cards">
    <div class="card"><div class="label">Best eligible</div><div class="value">${summary.best ? fmt(summary.best.kg) + " kg" : "unknown"}</div><div class="sub">${esc(summary.best && summary.best.date || "no eligible observation")}</div></div>
    <div class="card"><div class="label">Latest eligible</div><div class="value">${summary.latest ? fmt(summary.latest.kg) + " kg" : "unknown"}</div><div class="sub">${esc(summary.latest && summary.latest.date || "no eligible observation")}</div></div>
    <div class="card"><div class="label">Eligible observations</div><div class="value">${Number(summary.n || 0)}</div><div class="sub">${esc(summary.status || "unavailable")}</div></div></div>` +
    (points.length ? performanceSvg(points, exerciseId + " eligible e1RM") : "<p class='empty'>No eligible e1RM observations in this range.</p>") +
    (rows ? `<details class="exercise-data-table"><summary>Exact eligible daily observations (${points.length})</summary>
      <div class="table-scroll"><table><thead><tr><th>Date</th><th>Raw e1RM</th><th>Trailing median</th><th>Window n</th></tr></thead><tbody>${rows}</tbody></table></div></details>` : "") +
    ((data.breaks || []).length ? `<p class="muted">Series breaks: ${data.breaks.map((item) => esc(item.date + " — " + item.reason)).join("; ")}</p>` : "") +
    (degraded.length ? `<details class="exercise-data-table"><summary>Degraded observations excluded from the eligible trend (${degraded.length})</summary>
      <div class="table-scroll"><table><thead><tr><th>Date</th><th>e1RM</th><th>Quality</th></tr></thead><tbody>${degraded.map((point) => `<tr><td>${esc(point.date)}</td><td>${fmt(point.kg)} kg</td><td>${esc(point.quality)}</td></tr>`).join("")}</tbody></table></div></details>` : "") +
    `<p class="muted">${esc(data.basis || "raw_formula_epley_rir")} · decay/calibration not applied · equipment changes are not stored.</p>`;
}

function renderExerciseHistoryRecords() {
  const state = exerciseHistoryState;
  const host = $("#exercise-detail-records");
  const more = $("#exercise-history-more");
  const pageStatus = $("#exercise-history-page-status");
  if (!state || !host) return;
  if (!state.sessions.length) {
    host.innerHTML = "<p class='empty'>No completed working-set records in this selected date range.</p>";
  } else {
    host.innerHTML = state.sessions.map((session) => {
      const sets = (session.sets || []).map((set) => `<tr><td>${esc(set.set_index)}</td>
        <td>${exerciseMetricCell(set.load_kg, " kg")} · ${esc(set.load_basis || "unspecified basis")}</td>
        <td>${exerciseMetricCell(set.reps, " " + (set.reps_unit || "unit"))}</td>
        <td>${exerciseMetricCell(set.rir, " RIR")}</td>
        <td>${exerciseMetricCell(set.tonnage_kg, " kg")}</td></tr>`).join("");
      return `<details class="exercise-session-record"><summary>${esc(session.occurred_on)} · ${esc(session.session_type || "session")} · ${(session.sets || []).length} working sets · <code>${esc(session.session_id)}</code></summary>
        <div class="table-scroll"><table><thead><tr><th>Set</th><th>Recorded load</th><th>Recorded reps/unit</th><th>RIR</th><th>Stored physical tonnage</th></tr></thead><tbody>${sets}</tbody></table></div></details>`;
    }).join("");
  }
  if (more) {
    more.hidden = !state.hasMore;
    more.disabled = exerciseHistoryLoading;
    more.textContent = exerciseHistoryLoading ? "Loading…" : "Load 50 older sessions";
  }
  if (pageStatus) pageStatus.textContent = state.total === 0 ? "0 sessions in selected range."
    : `Showing ${state.sessions.length} of ${state.total} sessions. Analytics above cover the complete selected date range.`;
}

function compareExerciseSessions(a, b) {
  const dateOrder = String(b.occurred_on).localeCompare(String(a.occurred_on));
  return dateOrder || String(b.session_id).localeCompare(String(a.session_id));
}

async function loadExerciseHistoryPage(generation) {
  const state = exerciseHistoryState;
  if (!state || generation !== exerciseTrendsGeneration || exerciseHistoryLoading) return;
  exerciseHistoryLoading = true;
  const more = $("#exercise-history-more");
  if (more) more.disabled = true;
  const status = $("#exercise-history-status");
  if (status) status.textContent = `Loading session records ${state.offset + 1}–${Math.min(state.offset + EXERCISE_HISTORY_PAGE_SIZE, state.total || EXERCISE_HISTORY_PAGE_SIZE)}…`;
  try {
    const firstPage = state.offset === 0;
    const page = await api(exerciseHistoryUrl(state.exerciseId, state, state.offset, firstPage));
    if (generation !== exerciseTrendsGeneration || window.__exerciseDetailsId !== state.exerciseId) return;
    if (!Array.isArray(page.sessions) || !Number.isInteger(Number(page.total)) || typeof page.has_more !== "boolean") {
      throw new Error("Exercise-history API returned an invalid pagination response.");
    }
    if (page.start !== state.start && (page.start || state.start) || page.end !== state.end && (page.end || state.end)) {
      throw new Error("Exercise-history API returned a different date range; retry the selection.");
    }
    if (state.total != null && Number(page.total) !== state.total) {
      throw new Error("History changed while pages were loading; reapply the date range to retry safely.");
    }
    if (firstPage) {
      if (!page.analytics || Number(page.analytics.session_count) !== Number(page.total)) {
        throw new Error("Complete-range analytics are unavailable or inconsistent with the session count.");
      }
      state.analytics = page.analytics;
      state.total = Number(page.total);
      state.includedExercises = page.included_exercises || [];
      $("#exercise-detail-dose").innerHTML = exerciseHistoryAnalyticsCharts(
        state.analytics, state.display
      );
      const equivalents = state.includedExercises.filter((item) => item.id !== state.exerciseId);
      if (equivalents.length) $("#exercise-detail-dose").insertAdjacentHTML("beforeend",
        `<p class="muted">Declared history equivalents included: ${equivalents.map((item) => esc(item.display || item.id)).join(", ")}.</p>`);
    }
    if (page.sessions.length === 0 && page.has_more) {
      throw new Error("The API returned an empty page while reporting more history. Results are incomplete; retry or narrow the range.");
    }
    if (state.offset + page.sessions.length > Number(page.total) ||
        page.has_more !== (state.offset + page.sessions.length < Number(page.total))) {
      throw new Error("Exercise-history pagination totals are inconsistent; results are marked incomplete.");
    }
    const seen = new Set(state.sessions.map((session) => session.session_id));
    if (page.sessions.some((session) => !session.session_id || seen.has(session.session_id))) {
      throw new Error("Duplicate or missing session id detected across history pages; refresh the range before using the table.");
    }
    const combined = state.sessions.concat(page.sessions);
    if (combined.some((session, index) => index > 0 && compareExerciseSessions(combined[index - 1], session) > 0)) {
      throw new Error("History page ordering changed between requests; refresh the selected range.");
    }
    state.sessions = combined;
    state.offset += page.sessions.length;
    state.hasMore = page.has_more;
    state.complete = !page.has_more && state.sessions.length === state.total;
    renderExerciseHistoryRecords();
    if (status) status.textContent = state.complete
      ? `Complete: ${state.total} session records and all date-range analytics loaded.`
      : `Loaded ${state.sessions.length} of ${state.total} session records; complete-range charts are already loaded.`;
  } catch (error) {
    if (generation !== exerciseTrendsGeneration) return;
    if (status) status.textContent = "History records incomplete: " + error.message;
    const pageStatus = $("#exercise-history-page-status");
    if (pageStatus) pageStatus.textContent = "Retry loading this page or reapply the date range. Complete-range analytics are separate.";
  } finally {
    if (generation === exerciseTrendsGeneration) {
      exerciseHistoryLoading = false;
      renderExerciseHistoryRecords();
    }
  }
}

function openExerciseDetails(row) {
  const isNew = !row;
  const props = row ? JSON.parse(JSON.stringify(row.props || {})) : {
    display: "", log_names: [], pattern: "", primary_muscles: [],
    primary_compound: false, loadable: true, bodyweight_type: false,
    time_based: false, e1rm_applicable: true,
  };
  window.__exerciseDetailsId = row ? row.id : "";
  window.__exerciseDetailsRow = row || null;
  exerciseHistoryState = null;
  exerciseHistoryLoading = false;
  exerciseTrendsGeneration++;
  $("#exercise-details-title").textContent = row
    ? row.id + " · " + (row.display || "") : "Add exercise";
  $("#exercise-detail-profile").textContent = row
    ? `${row.display || row.id} · immutable id ${row.id} · source ${row.source || "unknown"} · pattern ${row.pattern || props.pattern || "unspecified"} · primary muscles ${(props.primary_muscles || []).join(", ") || "unspecified"}`
    : "Save the new exercise before loading historical analytics.";
  $("#exercise-detail-id").value = row ? row.id : "";
  $("#exercise-detail-id").readOnly = !isNew;
  $("#exercise-detail-display").value = props.display || (row && row.display) || "";
  setPatternSelect("#exercise-detail-pattern", props.pattern || (row && row.pattern) || "");
  setVbtFamily("#exercise-detail-vbt", "#exercise-detail-vbt-new",
    "#exercise-detail-vbt-new-wrap", props.vbt_family || "");
  $("#exercise-detail-spinal-cost").value = props.spinal_cost == null ? "" : props.spinal_cost;
  $("#exercise-detail-log-names").value = (props.log_names || []).join("\n");
  $("#exercise-detail-note").value = (row && row.note) || "";
  setMuscleChoices("#exercise-detail-muscles", props.primary_muscles || []);
  $("#exercise-detail-compound").checked = !!props.primary_compound;
  $("#exercise-detail-loadable").checked = props.loadable !== false;
  $("#exercise-detail-bodyweight").checked = !!props.bodyweight_type;
  $("#exercise-detail-timed").checked = !!props.time_based;
  $("#exercise-detail-e1rm").checked = props.e1rm_applicable !== undefined
    ? !!props.e1rm_applicable
    : (props.loadable !== false && !props.time_based && !props.bodyweight_type);
  $("#exercise-detail-main").checked = !!props.main_lift;
  $("#exercise-detail-spinal").checked = !!props.high_fatigue_spinal;
  $("#exercise-detail-erector").checked = !!props.erector_family;
  $("#exercise-detail-direct-erector").checked = !!props.direct_erector;
  const catalogueFields = $("#exercise-catalogue-fields");
  if (catalogueFields) {
    catalogueFields.hidden = false;
    const current = (row && row.catalogue) || {};
    const currentPools = current.pools || [];
    const currentTax = current.tax || {};
    const basisSelect = $("#exercise-add-load-basis");
    basisSelect.disabled = false;
    populateExerciseAddCatalogue();
    populateExerciseInferenceChoices(isNew ? [] : (current.inference || []));
    renderExercisePoolRows(isNew ? [] : currentPools);
    for (const axis of TAX_AXES) {
      const value = currentTax[axis];
      $(`#exercise-add-tax-${axis}`).value = value == null ? "" : String(value);
    }
    if (current.load_basis
        && ![...basisSelect.options].some((option) => option.value === current.load_basis)) {
      const legacyBasis = document.createElement("option");
      legacyBasis.value = current.load_basis;
      legacyBasis.textContent = current.load_basis + " (legacy)";
      basisSelect.appendChild(legacyBasis);
    }
    basisSelect.value = current.load_basis || "";
    if (isNew) {
      basisSelect.value = "";
      for (const axis of TAX_AXES) $(`#exercise-add-tax-${axis}`).value = "";
    }
  }
  $("#exercise-detail-day-roles").value = (props.day_roles || []).join(", ");
  const extra = { ...props };
  EXERCISE_KNOWN.forEach((key) => delete extra[key]);
  delete extra.spinal_cost;
  delete extra.day_roles;
  $("#exercise-detail-extra").value = Object.keys(extra).length
    ? JSON.stringify(extra, null, 2) : "{}";
  $("#exercise-details-msg").textContent = row ? "source: " + row.source : "New taxonomy entity";
  const demands = (row && row.demands) || { rated: 0, dimensions: {} };
  const meta = window.__exerciseCatalog?.demand_catalogue || {};
  const scope = (meta.in_scope || []).length || 4;
  $("#exercise-detail-demands").innerHTML = Object.entries(demands.dimensions)
    .map(([dimension, claim]) => `<tr><td><code>${esc(dimension)}</code></td><td>${esc(claim.level)}</td><td>${esc(claim.confidence || "—")}</td><td class="muted">${esc(claim.reason || "—")}</td><td class="muted">${esc((claim.evidence || []).join(", ") || "—")}</td></tr>`)
    .join("");
  $("#exercise-detail-demands-note").textContent = `${demands.rated}/${scope} in-scope dimensions rated · catalogue ${meta.digest || "none"} · reviewed ${meta.reviewed_on || "never"}` + (meta.overlay ? " · local overlay active" : "");
  const demandDimensionSelect = $("#exercise-demand-dimension");
  // Keep the dimension being edited across the re-render that follows a save, but never carry
  // one exercise's dimension over to another.
  const sameExercise = demandDimensionSelect.dataset.exerciseId === (row ? row.id : "");
  const previousDimension = sameExercise ? demandDimensionSelect.value : "";
  const demandDimensions = Object.keys(demands.dimensions);
  const optionDimensions = demandDimensions.length
    ? demandDimensions
    : (meta.in_scope || ["axial_spinal", "trunk_stability", "technical", "local_muscular"]);
  demandDimensionSelect.innerHTML = optionDimensions
    .map((dimension) => `<option>${esc(dimension)}</option>`).join("");
  if (previousDimension && optionDimensions.includes(previousDimension)) {
    demandDimensionSelect.value = previousDimension;
  }
  demandDimensionSelect.dataset.exerciseId = row ? row.id : "";
  // Only ids the reviewed file already defines can be cited, so the form offers exactly those.
  // A <select multiple> renders as "0 items" on iOS Safari whatever is ticked, so evidence is a
  // checkbox list (the same .choice-list pattern the muscle picker uses).
  const evidence = meta.evidence || [];
  const evidenceBox = $("#exercise-demand-evidence");
  evidenceBox.innerHTML = evidence.length
    ? evidence.map((entry) => `<label class="choice" title="${esc(entry.citation)}"><input type="checkbox" value="${esc(entry.id)}"${isNew ? " disabled" : ""}> <span><code>${esc(entry.id)}</code> — ${esc(entry.citation)}</span></label>`).join("")
    : '<span class="muted">No evidence ids in the reviewed catalogue.</span>';
  // Show the saved claim, including its evidence, instead of an empty form: a saved citation
  // that is not preselected reads as lost and would be dropped by the next provisional edit.
  evidenceBox._claims = demands.dimensions || {};
  syncDemandForm();
  $("#exercise-demand-msg").textContent = isNew
    ? "Save the exercise before adding a local demand rating."
    : "Writes config/exercises/demands.local.yaml; the reviewed file is untouched.";
  $("#exercise-demand-save").disabled = isNew;
  $("#exercise-demand-clear").disabled = isNew;
  $("#exercise-demand-dimension").disabled = isNew;
  const start = $("#exercise-history-start");
  const end = $("#exercise-history-end");
  start.value = exerciseDefaultHistoryStart();
  end.value = today();
  start.disabled = isNew;
  end.disabled = isNew;
  $("#exercise-history-range-form").querySelector("button[type='submit']").disabled = isNew;
  $("#exercise-history-all").disabled = isNew;
  $("#exercise-history-more").hidden = true;
  $("#exercise-history-page-status").textContent = "";
  $("#exercise-history-status").textContent = isNew ? "Save this exercise before viewing history." : "Ready to load the selected date range.";
  $("#exercise-detail-e1rm").innerHTML = row
    ? "<p class='empty'>Loading strength observations…</p>" : "<p class='empty'>Save the exercise before viewing its trend.</p>";
  $("#exercise-detail-dose").innerHTML = row
    ? "<p class='empty'>Loading complete-range analytics…</p>" : "<p class='empty'>Save the exercise before viewing analytics.</p>";
  $("#exercise-detail-records").innerHTML = "<p class='empty'>No historical records loaded.</p>";
  $("#exercise-details-msg").textContent = "";
  if (!(window.__exerciseCatalog && (window.__exerciseCatalog.patterns || []).length)) {
    // The pattern select is built from the catalogue. Without it the required field is empty,
    // the browser blocks the submit, and the save looks like it did nothing.
    loadExerciseCatalog().then(function () {
      setPatternSelect("#exercise-detail-pattern", props.pattern || "");
    });
  }
  $("#exercise-details-dialog").showModal();
  if (row) loadExerciseTrends(row);
}

async function loadExerciseTrends(row) {
  const id = row.id;
  const generation = ++exerciseTrendsGeneration;
  const start = $("#exercise-history-start").value || "";
  const end = $("#exercise-history-end").value || "";
  exerciseHistoryState = {exerciseId: id, display: row.display || id, start: start, end: end,
    offset: 0, total: null, sessions: [], hasMore: false, complete: false, analytics: null};
  $("#exercise-trend-e1rm").innerHTML = "<p class='empty'>Loading eligible strength observations…</p>";
  $("#exercise-vbt-chart").innerHTML = "<p class='empty'>Loading load–velocity profile…</p>";
  $("#exercise-detail-dose").innerHTML = "<p class='empty'>Loading complete-range Python analytics…</p>";
  $("#exercise-detail-records").innerHTML = "<p class='empty'>Loading session records…</p>";
  $("#exercise-history-status").textContent = "Loading selected date range…";
  try {
    if (row.props?.e1rm_applicable === false) {
      $("#exercise-trend-e1rm").innerHTML = "<p class='empty'>This exercise is not marked e1RM-applicable; eligible strength estimates are unavailable.</p>";
    } else {
      const e1rm = await api(exerciseE1rmUrl(id, start, end));
      if (generation !== exerciseTrendsGeneration || window.__exerciseDetailsId !== id) return;
      renderExerciseE1rmHistory(e1rm, id);
    }
  } catch (error) {
    if (generation === exerciseTrendsGeneration) $("#exercise-trend-e1rm").innerHTML = `<p class='warnbox'>Strength history unavailable: ${esc(error.message)}</p>`;
  }
  if (generation === exerciseTrendsGeneration) {
    await loadExerciseVbt(row, $("#exercise-vbt-reps").value || null);
    await loadExerciseHistoryPage(generation);
  }
}

function saveExerciseDetails(event) {
  event.preventDefault();
  const id = $("#exercise-detail-id").value.trim();
  window.__exerciseDetailsId = id;
  if (!id) {
    // Never fail silently: a blank id used to return here with no request and no message.
    $("#exercise-details-msg").textContent =
      "An exercise id is required: lowercase letters, digits and underscores (for example side_plank).";
    $("#exercise-detail-id").focus();
    return;
  }
  let extra;
  try {
    extra = JSON.parse($("#exercise-detail-extra").value.trim() || "{}");
  } catch (error) {
    $("#exercise-details-msg").textContent = "Additional properties must be valid JSON.";
    return;
  }
  if (!extra || Array.isArray(extra) || typeof extra !== "object") {
    $("#exercise-details-msg").textContent = "Additional properties must be a JSON object.";
    return;
  }
  const props = Object.assign({}, extra, {
    display: $("#exercise-detail-display").value.trim(),
    log_names: $("#exercise-detail-log-names").value.split("\n").filter((line) => line.length > 0),
    pattern: $("#exercise-detail-pattern").value.trim(),
    primary_muscles: selectedMusclesIn("#exercise-detail-muscles"),
    primary_compound: $("#exercise-detail-compound").checked,
    loadable: $("#exercise-detail-loadable").checked,
    bodyweight_type: $("#exercise-detail-bodyweight").checked,
    time_based: $("#exercise-detail-timed").checked,
    e1rm_applicable: $("#exercise-detail-e1rm").checked,
    main_lift: $("#exercise-detail-main").checked,
    high_fatigue_spinal: $("#exercise-detail-spinal").checked,
    erector_family: $("#exercise-detail-erector").checked,
    direct_erector: $("#exercise-detail-direct-erector").checked,
  });
  props.spinal_cost = $("#exercise-detail-spinal-cost").value === ""
    ? null : Number($("#exercise-detail-spinal-cost").value);
  const detailVbt = readVbtFamily("#exercise-detail-vbt", "#exercise-detail-vbt-new");
  if ($("#exercise-detail-vbt").value === VBT_NEW_VALUE && !detailVbt) {
    $("#exercise-details-msg").textContent = "Enter a name for the new VBT family, or choose an existing one.";
    $("#exercise-detail-vbt-new").focus();
    return;
  }
  props.vbt_family = detailVbt || null;
  if ($("#exercise-detail-spinal-cost").value !== "") {
    props.spinal_cost = Number($("#exercise-detail-spinal-cost").value);
  } else {
    props.spinal_cost = null;
  }
  // day_roles are derived from the session templates by the server; never send or
  // reconstruct them here.
  delete props.day_roles;
  const isNew = !window.__exerciseDetailsRow;
  const rowCatalogue = isNew ? {} : (window.__exerciseDetailsRow.catalogue || {});
  const tax = {};
  for (const axis of TAX_AXES) {
    const raw = $(`#exercise-add-tax-${axis}`)?.value || "";
    if (raw) tax[axis] = Number(raw);
  }
  const taxCount = Object.keys(tax).length;
  const { memberships: poolMemberships, duplicates: duplicatePools }
    = readExercisePoolMemberships();
  const poolCount = Object.keys(poolMemberships).length;
  const loadBasis = $("#exercise-add-load-basis")?.value || "";
  const inference = selectedInferenceIn("#exercise-add-inference");
  if (duplicatePools.length) {
    $("#exercise-details-msg").textContent =
      "Each candidate pool can appear once: " + duplicatePools.join(", ");
    return;
  }
  if (taxCount > 0 && taxCount !== 4) {
    $("#exercise-details-msg").textContent =
      "Fill all four tax ordinals or leave all four blank.";
    $("#exercise-add-tax-axial").focus();
    return;
  }
  if (isNew && poolCount && taxCount !== 4) {
    $("#exercise-details-msg").textContent =
      "All four tax ordinals are required when adding to a candidate pool.";
    $("#exercise-add-tax-axial").focus();
    return;
  }
  const catalogue = {};
  const currentPoolMap = {};
  for (const entry of rowCatalogue.pools || []) currentPoolMap[entry.pool] = entry.position;
  if (isNew) {
    if (poolCount || loadBasis || taxCount || inference.length) {
      catalogue.tax = taxCount ? tax : null;
      catalogue.pools = poolMemberships;
      catalogue.load_basis = loadBasis || null;
      if (inference.length) catalogue.inference = inference;
    }
  } else {
    if (!sameTax(taxCount ? tax : null, rowCatalogue.tax || null)) {
      catalogue.tax = taxCount ? tax : null;
    }
    if (!samePoolMemberships(poolMemberships, currentPoolMap)) {
      catalogue.pools = poolMemberships;
    }
    const existingBasis = rowCatalogue.load_basis || "";
    if ((loadBasis || "") !== existingBasis) {
      catalogue.load_basis = loadBasis || null;
    }
    if (!sameStringSet(inference, rowCatalogue.inference || [])) {
      catalogue.inference = inference;
    }
  }
  const payload = { id, props, note: $("#exercise-detail-note").value };
  if (Object.keys(catalogue).length) {
    payload.catalogue = catalogue;
  }
  $("#exercise-details-msg").textContent = "Saving…";
  api("/api/exercises", {
    method: "POST",
    body: JSON.stringify(payload),
  })
    .then((data) => {
      window.__exerciseCatalog = data;
      $("#exercise-details-dialog").close();
      notify("Exercise saved.");
      loadExerciseCatalog();
      loadExercises();
    })
    .catch((error) => applyFieldErrors(error, $("#exercise-details-msg"), {
      id: "#exercise-detail-id",
      display: "#exercise-detail-display",
      pattern: "#exercise-detail-pattern",
      primary_muscles: "#exercise-detail-muscles input",
      log_names: "#exercise-detail-log-names",
      vbt_family: "#exercise-detail-vbt",
      spinal_cost: "#exercise-detail-spinal-cost",
      note: "#exercise-detail-note",
      props: "#exercise-detail-extra",
      catalogue: "#exercise-pool-memberships",
      "catalogue-pool": "#exercise-pool-memberships",
      "catalogue-tax": "#exercise-add-tax-axial",
      "catalogue-load-basis": "#exercise-add-load-basis",
      "catalogue-inference": "#exercise-add-inference",
    }));
}

$("#exercise-details-cancel").addEventListener("click", () => $("#exercise-details-dialog").close());
$("#exercise-details-form").addEventListener("submit", saveExerciseDetails);
// Native validation blocks the submit before the handler runs, so a missing ID, display name
// or pattern used to look like "nothing happened". Say it inside the dialog instead.
$("#exercise-details-form").addEventListener("invalid", function (event) {
  const field = event.target;
  const label = field.closest("label");
  const name = label ? label.textContent.trim().split(/\s+/)[0] : "A field";
  $("#exercise-details-msg").textContent = name + " is required or invalid.";
}, true);
function renderExerciseCatalog() {
  const data = window.__exerciseCatalog;
  if (!data) return;
  const query = ($("#exercise-search").value || "").toLowerCase();
  const pattern = $("#exercise-filter").value;
  const rows = data.entities.filter((row) => {
    if (pattern && row.pattern !== pattern) return false;
    const haystack = [row.id, row.display, row.pattern,
      ...(row.props.log_names || [])].join(" ").toLowerCase();
    return !query || haystack.includes(query);
  });
  if (!rows.length) {
    $("#exercise-catalog").innerHTML = "<p class='empty'>No exercises match.</p>";
    return;
  }
  const body = rows.map((row) => {
    const p = row.props || {};
    const flags = [
      p.primary_compound ? "compound" : "",
      p.bodyweight_type ? "bodyweight" : "",
      p.time_based ? "timed" : "",
      p.e1rm_applicable === false ? "no e1rm" : "",
      p.main_lift ? "main lift" : "",
      p.high_fatigue_spinal ? "high spinal" : "",
    ].filter(Boolean).map((f) => `<span class="pill">${esc(f)}</span>`).join("");
    const names = (p.log_names || []).map((n) => `<code>${esc(n)}</code>`).join(", ");
    const scope = (window.__exerciseCatalog?.demand_catalogue?.in_scope || []).length || 4;
    const demands = row.demands
      ? `<span title="${esc(Object.entries(row.demands.dimensions)
            .map(([dim, claim]) => dim + ": " + claim.level).join(", "))}">${row.demands.rated}/${scope}</span>`
      : "—";
    return `<tr>
      <td><strong>${esc(row.display)}</strong><div class="muted"><code>${esc(row.id)}</code>
        · ${esc(row.source)}</div></td>
      <td><code>${esc(row.pattern || "—")}</code></td>
      <td>${(p.primary_muscles || []).map((m) => `<span class="pill">${esc(m)}</span>`).join("") || "—"}</td>
      <td>${flags || "—"}</td>
      <td>${names || "—"}</td>
      <td>${demands}</td>
      <td><div class="row-actions">
        <button class="ghost" data-details-exercise="${esc(row.id)}">Open</button>
        <button class="ghost" data-e1rm-exercise="${esc(row.id)}" title="Append an e1RM override for this lift">e1RM</button>
        <details><summary class="muted">all fields</summary>
        <pre class="props">${esc(JSON.stringify(p, null, 2))}</pre></details>
      </div></td>
    </tr>`;
  }).join("");
  $("#exercise-catalog").innerHTML = `<div class="table-scroll"><table class="exercise-table">
    <thead><tr><th>Exercise</th><th>Pattern</th><th>Primary muscles</th><th>Flags</th>
    <th>Log names</th><th>Demands</th><th></th></tr></thead><tbody>${body}</tbody></table></div>`;
  document.querySelectorAll("[data-details-exercise]").forEach((button) => {
    button.addEventListener("click", () => {
      const row = window.__exerciseCatalog.entities.find((e) => e.id === button.dataset.detailsExercise);
      if (row) openExerciseDetails(row);
    });
  });
  document.querySelectorAll("[data-e1rm-exercise]").forEach((button) => {
    button.addEventListener("click", () => openExerciseE1rm(button.dataset.e1rmExercise));
  });
}

function ensureCatalogueOption(select, value) {
  if (!select || !value) return;
  if ([...select.options].some((option) => option.value === value)) return;
  const option = document.createElement("option");
  option.value = value;
  option.textContent = value;
  select.appendChild(option);
}

function renderCatalogueSlots() {
  const host = $("#catalogue-slot-list");
  if (!host) return;
  const mappings = window.__exerciseCatalog?.catalogue?.slots || [];
  if (!mappings.length) {
    host.innerHTML = "<p class='empty'>No slot mappings.</p>";
    return;
  }
  host.innerHTML = `<div class="table-scroll"><table>
    <thead><tr><th>Session</th><th>Slot</th><th>Candidate pool</th><th></th></tr></thead>
    <tbody>${mappings.map((item) => `<tr>
      <td><code>${esc(item.session)}</code></td>
      <td><code>${esc(item.slot)}</code></td>
      <td><code>${esc(item.pool)}</code></td>
      <td><div class="row-actions"><button class="ghost" type="button" data-catalogue-slot-edit="${esc(item.session)}|${esc(item.slot)}">Edit</button></div></td>
    </tr>`).join("")}</tbody></table></div>`;
}

function renderCataloguePairs() {
  const host = $("#catalogue-pair-list");
  if (!host) return;
  const pairs = window.__exerciseCatalog?.catalogue?.comparability_pairs || [];
  if (!pairs.length) {
    host.innerHTML = "<p class='empty'>No comparability pairs.</p>";
    return;
  }
  const body = pairs.map((item) => {
    const [first, second] = (item.pair || []).map(String);
    return `<tr>
      <td><span class="pill">${esc(item.class)}</span></td>
      <td><code>${esc(first)}</code> ↔ <code>${esc(second)}</code></td>
      <td><div class="row-actions"><button class="ghost" type="button" data-catalogue-pair-edit="${esc(item.class)}|${esc(first)}|${esc(second)}">Edit</button></div></td>
    </tr>`;
  }).join("");
  host.innerHTML = `<div class="table-scroll"><table>
    <thead><tr><th>Class</th><th>Pair</th><th></th></tr></thead>
    <tbody>${body}</tbody></table></div>`;
}

let cataloguePoolOrder = [];
let cataloguePoolOrderPool = "";

function populateCatalogueEditors() {
  const data = window.__exerciseCatalog;
  if (!data) return;
  const catalogue = data.catalogue || {};
  const entities = data.entities || [];
  const sessionSelect = $("#catalogue-slot-session");
  if (sessionSelect) {
    const current = sessionSelect.value;
    const sessions = (catalogue.slot_sessions || []).map(String);
    sessionSelect.innerHTML = sessions.map((name) =>
      `<option value="${esc(name)}">${esc(name)}</option>`).join("");
    if (current && sessions.includes(current)) sessionSelect.value = current;
  }
  const slotNames = $("#catalogue-slot-names");
  if (slotNames) {
    const names = [...new Set((catalogue.slots || []).map((entry) => String(entry.slot)))].sort();
    slotNames.innerHTML = names.map((name) => `<option value="${esc(name)}"></option>`).join("");
  }
  const poolSelect = $("#catalogue-slot-pool");
  if (poolSelect) {
    const current = poolSelect.value;
    const pools = (catalogue.pools || []).map(String);
    poolSelect.innerHTML = '<option value="">— choose —</option>' + pools.map((name) =>
      `<option value="${esc(name)}">${esc(name)}</option>`).join("");
    if (current && pools.includes(current)) poolSelect.value = current;
  }
  const poolOrderSelect = $("#catalogue-pool-select");
  const poolMembers = catalogue.pool_members || {};
  if (poolOrderSelect) {
    const current = poolOrderSelect.value;
    const names = Object.keys(poolMembers);
    poolOrderSelect.innerHTML = names.map((name) =>
      `<option value="${esc(name)}">${esc(name)}</option>`).join("");
    if (current && names.includes(current)) poolOrderSelect.value = current;
  }
  const classSelect = $("#catalogue-pair-class");
  if (classSelect) {
    const current = classSelect.value;
    const classes = (catalogue.comparability_classes || ["A", "B", "C"]).map(String);
    classSelect.innerHTML = '<option value="">— choose —</option>' + classes.map((name) =>
      `<option value="${esc(name)}">${esc(name)}</option>`).join("");
    if (current && classes.includes(current)) classSelect.value = current;
  }
  for (const selector of ["#catalogue-pair-first", "#catalogue-pair-second"]) {
    const select = $(selector);
    if (!select) continue;
    const current = select.value;
    select.innerHTML = '<option value="">— choose —</option>' + entities.map((row) =>
      `<option value="${esc(row.id)}">${esc(row.display || row.id)} (${esc(row.id)})</option>`
    ).join("");
    if (current && entities.some((row) => row.id === current)) select.value = current;
  }
  renderCatalogueSlots();
  renderCataloguePairs();
  loadCataloguePoolOrder();
}

function loadCataloguePoolOrder() {
  const select = $("#catalogue-pool-select");
  const members = window.__exerciseCatalog?.catalogue?.pool_members || {};
  cataloguePoolOrderPool = select ? select.value : "";
  cataloguePoolOrder = (members[cataloguePoolOrderPool] || []).map(String);
  renderCataloguePoolOrder();
}

function cataloguePoolRows(explicit, expanded) {
  const explicitIds = (explicit || []).map(String);
  const ordered = Array.isArray(expanded) && expanded.length
    ? expanded.map(String)
    : explicitIds;
  return ordered.map((exerciseId, index) => {
    const explicitIndex = explicitIds.indexOf(exerciseId);
    return {
      exerciseId,
      position: index + 1,
      explicitIndex,
      movable: explicitIndex >= 0,
    };
  });
}

function renderCataloguePoolOrder() {
  const host = $("#catalogue-pool-order");
  if (!host) return;
  const saveButton = $("#catalogue-pool-save-order");
  if (!cataloguePoolOrderPool) {
    host.innerHTML = "<p class='empty'>Choose a candidate pool.</p>";
    if (saveButton) saveButton.disabled = true;
    return;
  }
  const catalogue = window.__exerciseCatalog?.catalogue || {};
  const families = catalogue.pool_families?.[cataloguePoolOrderPool] || [];
  const expanded = catalogue.pool_expanded?.[cataloguePoolOrderPool] || [];
  const rows = cataloguePoolRows(cataloguePoolOrder, expanded);
  if (!rows.length) {
    host.innerHTML = "<p class='empty'>This candidate pool has no candidates.</p>";
    if (saveButton) saveButton.disabled = true;
    return;
  }
  const last = cataloguePoolOrder.length - 1;
  const body = rows.map((row) => {
    const upDisabled = !row.movable || row.explicitIndex === 0;
    const downDisabled = !row.movable || row.explicitIndex === last;
    const source = row.movable
      ? "explicit"
      : "<span class='badge'>family · auto</span>";
    const title = row.movable
      ? ""
      : ' title="Family-derived candidates follow the explicit entries in pattern, then exercise-id order"';
    return `<tr>
      <td>${row.position}</td>
      <td><code>${esc(row.exerciseId)}</code></td>
      <td>${source}</td>
      <td><div class="row-actions">
        <button class="ghost" type="button" data-catalogue-pool-move="up" data-index="${row.explicitIndex}"${upDisabled ? " disabled" : ""}${title}>↑</button>
        <button class="ghost" type="button" data-catalogue-pool-move="down" data-index="${row.explicitIndex}"${downDisabled ? " disabled" : ""}${title}>↓</button>
      </div></td>
    </tr>`;
  }).join("");
  const familyNote = families.length
    ? `<p class="muted"><strong>Family-derived candidates</strong> from ${esc(families.join(", "))} appear automatically after the explicit entries, ordered by pattern then exercise id. They are not reorderable here; add an exercise explicitly in the exercise dialog to place it, or remove the family in <code>config/catalogue.v1.yaml</code> to stop automatic inclusion.</p>`
    : "";
  host.innerHTML = `<div class="table-scroll"><table>
    <thead><tr><th>#</th><th>Exercise</th><th>Source</th><th></th></tr></thead>
    <tbody>${body}</tbody></table></div>${familyNote}`;
  if (saveButton) saveButton.disabled = !cataloguePoolOrder.length;
}

async function saveCataloguePoolOrder() {
  const pool = cataloguePoolOrderPool || $("#catalogue-pool-select")?.value || "";
  const msg = $("#catalogue-pool-order-msg");
  if (!pool) {
    if (msg) msg.textContent = "Choose a candidate pool.";
    return;
  }
  if (msg) msg.textContent = "Saving…";
  try {
    await api("/api/catalogue/pools/order", {
      method: "POST",
      body: JSON.stringify({ pool, members: cataloguePoolOrder }),
    });
    await loadExerciseCatalog();
    if (msg) msg.textContent = "Pool order saved.";
    notify("Selection catalogue updated.");
  } catch (error) {
    if (msg) msg.innerHTML = `<span class="warnbox">${esc(error.message)}</span>`;
  }
}

function loadCatalogueSlotIntoForm(session, slot) {
  const sessionSelect = $("#catalogue-slot-session");
  ensureCatalogueOption(sessionSelect, session);
  if (sessionSelect) sessionSelect.value = session;
  const nameInput = $("#catalogue-slot-name");
  if (nameInput) nameInput.value = slot;
  const mapping = (window.__exerciseCatalog?.catalogue?.slots || []).find((entry) =>
    entry.session === session && entry.slot === slot);
  const poolSelect = $("#catalogue-slot-pool");
  if (poolSelect && mapping) {
    ensureCatalogueOption(poolSelect, mapping.pool);
    poolSelect.value = mapping.pool;
  }
  const msg = $("#catalogue-slot-msg");
  if (msg) msg.textContent = `Editing ${session}/${slot}`;
}

function loadCataloguePairIntoForm(klass, first, second) {
  const classSelect = $("#catalogue-pair-class");
  ensureCatalogueOption(classSelect, klass);
  if (classSelect) classSelect.value = klass;
  for (const [selector, value] of [
    ["#catalogue-pair-first", first], ["#catalogue-pair-second", second],
  ]) {
    const select = $(selector);
    ensureCatalogueOption(select, value);
    if (select) select.value = value;
  }
  const msg = $("#catalogue-pair-msg");
  if (msg) msg.textContent = `Editing ${first} ↔ ${second} in class ${klass}`;
}

async function saveCatalogueSlot(remove) {
  const session = $("#catalogue-slot-session")?.value || "";
  const slot = ($("#catalogue-slot-name")?.value || "").trim();
  const pool = $("#catalogue-slot-pool")?.value || "";
  const msg = $("#catalogue-slot-msg");
  if (!session || !slot) {
    if (msg) msg.textContent = "Choose a session and enter a slot.";
    return;
  }
  if (!remove && !pool) {
    if (msg) msg.textContent = "Choose a candidate pool, or use Remove mapping.";
    return;
  }
  if (msg) msg.textContent = remove ? "Removing…" : "Saving…";
  try {
    await api("/api/catalogue/slots", {
      method: "POST",
      body: JSON.stringify({ session, slot, pool: remove ? null : pool }),
    });
    await loadExerciseCatalog();
    if (msg) msg.textContent = remove ? "Slot mapping removed." : "Slot mapping saved.";
    notify("Selection catalogue updated.");
  } catch (error) {
    if (msg) msg.innerHTML = `<span class="warnbox">${esc(error.message)}</span>`;
  }
}

async function saveCataloguePair(remove) {
  const klass = $("#catalogue-pair-class")?.value || "";
  const first = $("#catalogue-pair-first")?.value || "";
  const second = $("#catalogue-pair-second")?.value || "";
  const msg = $("#catalogue-pair-msg");
  if (!klass || !first || !second) {
    if (msg) msg.textContent = "Choose a class and two exercises.";
    return;
  }
  if (first === second) {
    if (msg) msg.textContent = "Choose two different exercises.";
    return;
  }
  if (msg) msg.textContent = remove ? "Removing…" : "Saving…";
  try {
    await api("/api/catalogue/comparability", {
      method: "POST",
      body: JSON.stringify({ class: klass, pair: [first, second], remove }),
    });
    await loadExerciseCatalog();
    if (msg) msg.textContent = remove ? "Comparability pair removed." : "Comparability pair saved.";
    notify("Selection catalogue updated.");
  } catch (error) {
    if (msg) msg.innerHTML = `<span class="warnbox">${esc(error.message)}</span>`;
  }
}

function exerciseE1rmOverrideUrl(exerciseId) {
  return "/api/state/e1rm?exercise_id=" + encodeURIComponent(exerciseId);
}

function renderExerciseE1rmCurrent(exerciseId, ledger) {
  const forLift = (ledger || []).filter((row) => row.exercise_id === exerciseId);
  const entered = forLift.filter((row) => row.kind === "override");
  const active = forLift.find((row) => row.kind === "override" && row.status === "active");
  $("#exercise-e1rm-current").textContent = active
    ? `active override ${active.e1rm_kg} kg from ${active.effective_from} (${entered.length} recorded)`
    : entered.length
      ? `${entered.length} recorded, none in force today`
      : "no override — the load uses the formula estimate";
}

async function openExerciseE1rm(exerciseId) {
  const dialog = $("#exercise-e1rm-dialog");
  $("#exercise-e1rm-id").value = exerciseId;
  $("#exercise-e1rm-kg").value = "";
  $("#exercise-e1rm-date").value = today();
  $("#exercise-e1rm-reason").value = "";
  $("#exercise-e1rm-msg").textContent = "";
  $("#exercise-e1rm-current").textContent = "Loading…";
  if (!dialog.open) {
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
  }
  try {
    // Only this lift's override rows, not the full state (which builds the calibration).
    const data = await api(exerciseE1rmOverrideUrl(exerciseId));
    renderExerciseE1rmCurrent(exerciseId, data.e1rm_overrides);
  } catch (error) {
    $("#exercise-e1rm-current").textContent = error.message;
  }
}

function demandClaims() {
  return $("#exercise-demand-evidence")?._claims || {};
}

function syncDemandEvidenceCount() {
  const box = $("#exercise-demand-evidence");
  const count = box
    ? box.querySelectorAll('input[type="checkbox"]:checked').length : 0;
  const label = $("#exercise-demand-evidence-count");
  if (label) label.textContent = count + " selected";
}

function syncDemandForm() {
  const dimension = $("#exercise-demand-dimension").value;
  const claim = demandClaims()[dimension] || {};
  $("#exercise-demand-level").value = claim.level || "unknown";
  $("#exercise-demand-confidence").value = claim.confidence || "provisional";
  $("#exercise-demand-reason").value = claim.reason || "";
  const ids = new Set(claim.evidence || []);
  const box = $("#exercise-demand-evidence");
  if (box) {
    box.querySelectorAll('input[type="checkbox"]').forEach((input) => {
      input.checked = ids.has(input.value);
    });
  }
  syncDemandEvidenceCount();
}

async function saveDemandRating(clear) {
  const exerciseId = window.__exerciseDetailsId;
  if (!exerciseId) return;
  const payload = {
    exercise_id: exerciseId,
    dimension: $("#exercise-demand-dimension").value,
    clear: !!clear,
    level: $("#exercise-demand-level").value,
    confidence: $("#exercise-demand-confidence").value,
    reason: $("#exercise-demand-reason").value,
    evidence: [...$("#exercise-demand-evidence").querySelectorAll('input[type="checkbox"]:checked')]
      .map((input) => input.value),
  };
  try {
    const data = await api("/api/exercises/demands", {
      method: "POST", body: JSON.stringify(payload),
    });
    const catalogue = window.__exerciseCatalog;
    if (catalogue) {
      catalogue.demand_catalogue.digest = data.digest;
      catalogue.demand_catalogue.overlay = data.overlay;
      const row = catalogue.entities.find((item) => item.id === exerciseId);
      if (row) {
        row.demands = data.demands;
        openExerciseDetails(row);
      }
    }
    loadExerciseCatalog();
    $("#exercise-demand-msg").textContent =
      (clear ? "local rating cleared · " : "rating saved locally · ")
      + "catalogue " + data.digest;
  } catch (error) {
    $("#exercise-demand-msg").innerHTML = `<span class="warnbox">${esc(error.message)}</span>`;
  }
}

$("#exercise-demand-save").addEventListener("click", () => saveDemandRating(false));
$("#exercise-demand-clear").addEventListener("click", () => saveDemandRating(true));
$("#exercise-demand-dimension").addEventListener("change", syncDemandForm);
$("#exercise-demand-evidence").addEventListener("change", syncDemandEvidenceCount);

$("#exercise-e1rm-close").addEventListener("click", () => {
  const dialog = $("#exercise-e1rm-dialog");
  if (typeof dialog.close === "function") dialog.close();
  else dialog.removeAttribute("open");
});

$("#exercise-e1rm-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const exerciseId = $("#exercise-e1rm-id").value;
  const kg = $("#exercise-e1rm-kg").value;
  $("#exercise-e1rm-msg").textContent = "Saving…";
  try {
    const data = await api("/api/state/e1rm", {
      method: "POST",
      body: JSON.stringify({
        exercise_id: exerciseId,
        e1rm_kg: kg,
        effective_from: $("#exercise-e1rm-date").value || null,
        reason: $("#exercise-e1rm-reason").value || null,
      }),
    });
    renderExerciseE1rmCurrent(exerciseId, data.e1rm_overrides);
    $("#exercise-e1rm-msg").textContent = `Saved ${kg} kg for ${exerciseId}.`;
    $("#exercise-e1rm-kg").value = "";
    notify("e1RM override appended.");
  } catch (error) {
    $("#exercise-e1rm-msg").innerHTML = `<span class="warnbox">${esc(error.message)}</span>`;
  }
});

async function loadExerciseCatalog() {
  try {
    const data = await api("/api/exercises/catalog");
    window.__exerciseCatalog = data;
    populateExerciseAddCatalogue();
    const select = $("#exercise-filter");
    const current = select.value;
    select.innerHTML = "<option value=''>all patterns</option>" +
      data.patterns.map((p) => `<option value="${esc(p)}">${esc(p)}</option>`).join("");
    select.value = current;
    if (typeof populateThrottlePatterns === "function") populateThrottlePatterns(data.patterns);
    renderExerciseCatalog();
    populateCatalogueEditors();
    loadTemplateStatus().catch(() => {});
  } catch (error) {
    $("#exercise-catalog").innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
}

$("#exercise-detail-vbt").addEventListener("change", function () {
  syncVbtFamily("#exercise-detail-vbt", "#exercise-detail-vbt-new", "#exercise-detail-vbt-new-wrap");
});
$("#exercise-history-range-form").addEventListener("submit", function (event) {
  event.preventDefault();
  const row = window.__exerciseDetailsRow;
  if (row) loadExerciseTrends(row);
});
$("#exercise-history-all").addEventListener("click", function () {
  $("#exercise-history-start").value = "";
  $("#exercise-history-end").value = "";
  const row = window.__exerciseDetailsRow;
  if (row) loadExerciseTrends(row);
});
$("#exercise-history-more").addEventListener("click", function () {
  if (!exerciseHistoryState || !exerciseHistoryState.hasMore) return;
  loadExerciseHistoryPage(exerciseTrendsGeneration);
});
$("#exercise-search").addEventListener("input", renderExerciseCatalog);
$("#exercise-filter").addEventListener("change", renderExerciseCatalog);
$("#exercise-refresh").addEventListener("click", loadExerciseCatalog);
$("#exercise-add").addEventListener("click", () => openExerciseDetails(null));
$("#exercise-pool-memberships").addEventListener("click", (event) => {
  const button = event.target.closest("[data-remove-pool-row]");
  if (!button) return;
  const row = button.closest("[data-pool-row]");
  if (row) row.remove();
});
$("#exercise-add-pool-row").addEventListener("click", () => addExercisePoolRow("", ""));
$("#catalogue-pool-select").addEventListener("change", loadCataloguePoolOrder);
$("#catalogue-pool-order").addEventListener("click", (event) => {
  const button = event.target.closest("[data-catalogue-pool-move]");
  if (!button) return;
  const index = Number(button.dataset.index);
  const target = button.dataset.cataloguePoolMove === "up" ? index - 1 : index + 1;
  if (!Number.isInteger(index) || target < 0 || target >= cataloguePoolOrder.length) return;
  const [item] = cataloguePoolOrder.splice(index, 1);
  cataloguePoolOrder.splice(target, 0, item);
  renderCataloguePoolOrder();
  const msg = $("#catalogue-pool-order-msg");
  if (msg) msg.textContent = "Unsaved order.";
});
$("#catalogue-pool-save-order").addEventListener("click", saveCataloguePoolOrder);
$("#catalogue-slot-list").addEventListener("click", (event) => {
  const button = event.target.closest("[data-catalogue-slot-edit]");
  if (!button) return;
  const [session, slot] = button.dataset.catalogueSlotEdit.split("|");
  loadCatalogueSlotIntoForm(session, slot);
});
$("#catalogue-slot-save").addEventListener("click", () => saveCatalogueSlot(false));
$("#catalogue-slot-remove").addEventListener("click", () => saveCatalogueSlot(true));
$("#catalogue-pair-list").addEventListener("click", (event) => {
  const button = event.target.closest("[data-catalogue-pair-edit]");
  if (!button) return;
  const [klass, first, second] = button.dataset.cataloguePairEdit.split("|");
  loadCataloguePairIntoForm(klass, first, second);
});
$("#catalogue-pair-save").addEventListener("click", () => saveCataloguePair(false));
$("#catalogue-pair-remove").addEventListener("click", () => saveCataloguePair(true));

let patternRows = [];
async function loadPatterns() {
  const host = $("#pattern-list");
  if (!host) return;
  try {
    const data = await api("/api/patterns");
    patternRows = data.patterns || [];
    host.innerHTML = "<table><thead><tr><th>Pattern</th><th>Family <span class='muted'>read-only</span></th><th>Enabled</th><th>Reachable</th></tr></thead><tbody>" +
      patternRows.map((row) => `<tr><td>${esc(row.pattern)}</td>` +
        `<td><code>${esc(row.family)}</code></td>` +
        `<td><input type="checkbox" data-pattern-enabled="${esc(row.pattern)}"${row.enabled ? " checked" : ""}></td>` +
        `<td>${row.reachable ? "yes" : "<strong>unreachable</strong>"}</td></tr>`).join("") +
      "</tbody></table>" +
      ((data.unreachable || []).length
        ? `<p class="warnbox">Unreachable patterns: ${esc(data.unreachable.join(", "))}</p>` : "");
  } catch (error) {
    host.innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
}
async function savePatterns() {
  const msg = $("#patterns-msg");
  const updates = {};
  for (const row of patternRows) {
    updates[row.pattern] = {
      family: row.family,
      enabled: Boolean(document.querySelector(`[data-pattern-enabled="${row.pattern}"]`)?.checked),
    };
  }
  try {
    await api("/api/patterns", {method: "POST", body: JSON.stringify({patterns: updates})});
    if (msg) msg.textContent = "Saved.";
    loadPatterns();
  } catch (error) {
    if (msg) msg.textContent = error.message;
  }
}
$("#patterns-save")?.addEventListener("click", savePatterns);
