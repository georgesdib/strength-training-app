/* Local UI over the strength-coach HTTP API. No framework, no external assets. */
/* Dynamic rows carry data-* values; never build executable inline handlers. */
document.addEventListener("click", (event) => {
  const element = event.target instanceof Element
    ? event.target.closest("[data-action]") : null;
  if (!element) return;
  const action = element.dataset.action;
  if (action === "review-complete") completeReview(element.dataset.taskKey);
  else if (action === "review-snooze") snoozeReview(element.dataset.taskKey);
  else if (action === "open-review") openReview(element.dataset.session);
  else if (action === "comp-e1rm") recordCompensationE1rm(element.dataset.exerciseId);
  else if (action === "scheduled-deload-decision") {
    applyScheduledDeloadDecision(element.dataset.decision);
  }
  else if (action === "deload-decide") decideStandingDeload(element.dataset);
  else if (action === "deload-postpone") postponeStandingDeload(element.dataset);
  else if (action === "open-workout-start") openWorkoutStart();
  else if (action === "clear-paired-device") clearPairedDevice(element.dataset);
  else if (action === "save-scheduler-time") saveSchedulerTime(element);
  else if (action === "run-scheduler-job") runSchedulerJob(element);
  else if (action === "discard-phone-plan") discardPhonePlan(element.dataset);
  else if (action === "accept-phone-plan-proposal") acceptPhonePlanProposal(element.dataset);
  else if (action === "discard-phone-plan-proposal") discardPhonePlanProposal(element.dataset);
  else if (action === "illness") recordIllness(element.dataset.event);
  else if (action === "discard-cached-prescription") {
    clearCachedPrescription();
    window.__lastPrescription = null;
    window.__prescriptionFromCache = false;
    $("#prescribe-result").innerHTML = "";
    unlockPreview(window.__workflowReadinessData);
  }
});


const VIEW_LOADERS = {
  review: () => fillSessionSelect(),
  exercises: () => loadExerciseCatalog(),
  cardio: () => loadRecordedActivity(cardioWeeks()),
  measures: () => loadMeasurements(),
  prescribe: () => loadContinuity(),
  "prescribe-volume": () => { loadVolume(); loadVolumeBudget(); },
  "prescribe-fatigue": () => {
    loadExposure(); loadResidual();
  },
  legacy: () => { loadProspective(8, null); loadShadowReview(); loadFatigue(); loadRegime(); loadFormEvaluation(); loadHrRecovery(); },
  workout: () => {
    loadDropWindow();
    loadThrottlePatterns();
    updateWorkflowStep();
    restoreCachedPrescription();
    loadSharedWorkoutPlan();
    loadPhonePlans();
    syncPrescribeTopSet();
    syncSessionTargetBlocker();
  },
  docs: (options) => loadDocs(options.doc, options.anchor, options.category),
  programme: () => restoreProgramme(),
  logs: () => loadLogs(),
  state: () => {
    loadState();
  },
  "state-symptoms": () => {
    loadState();
    loadSymptomHistory(false);
    loadIllnessHistory();
  },
  "state-limits": () => {
    loadState();
  },
  "state-profile": () => {
    loadState();
  },
  "state-metrics": () => {
    loadState();
    loadTestCadence();
  },
  "state-events": () => {
    loadState();
  },
  "state-vbt": () => {
    loadVbtPanel();
  },
  settings: () => loadSettings(),
  "paired-devices": () => loadPairedDevices(),
  scheduler: () => loadSchedulerJobs(),
  "settings-ios": () => loadSettings(),
  "settings-training": () => loadSettings(),
  "settings-resolver": () => loadSettings(),
  "settings-reports": () => loadSettings(),
  "settings-profile": () => loadSettings(),
  "settings-panels": () => loadPanelsIndex(),
  explain: () => { loadExplainStatus(); loadExplainSettings(); },
  history: () => loadHistory(),
  progress: () => loadProgressOverview(),
  outcomes: () => loadOutcomes(),
  performance: () => { loadPerformance(); loadRepVelocityProgress(); },
  longevity: () => loadLongevity(),
};

async function loadPanelsIndex() {
  const box = $("#panels-index");
  if (!box) return;
  box.innerHTML = "<p class='empty'>Loading panels…</p>";
  try {
    const data = await api("/api/panels");
    const groups = data.groups || [];
    if (!groups.length) {
      box.innerHTML = "<p class='empty'>No panels indexed.</p>";
      return;
    }
    const byView = {};
    const known = {};
    groups.forEach(function (group) {
      (group.views || []).forEach(function (view) {
        byView[view.view] = view;
        (view.panels || []).forEach(function (panel) {
          known[view.view + "|" + panel.title.toLowerCase()] = true;
        });
      });
    });
    // The server index sees the static page; headings client script renders are collected
    // from the live page the same way the search palette finds them.
    if (typeof window.collectPanelSurfaces === "function") {
      window.collectPanelSurfaces().forEach(function (surface) {
        const view = byView[surface.view];
        if (!view) return;
        const key = surface.view + "|" + surface.title.toLowerCase();
        if (known[key]) return;
        known[key] = true;
        view.panels.push({ title: surface.title, target: surface.target, body: "" });
      });
    }
    const count = groups.reduce(function (total, group) {
      return total + (group.views || []).reduce(function (sum, view) {
        return sum + (view.panels || []).length;
      }, 0);
    }, 0);
    box.innerHTML = "<p class='muted'>" + count + " panels.</p><ul class='list'>" +
      groups.map(function (group) {
        return "<li><strong>" + esc(group.label) + "</strong><ul class='list'>" +
          (group.views || []).map(function (view) {
            return "<li><strong>" + esc(view.label) + "</strong><ul class='list'>" +
              (view.panels || []).map(function (panel) {
                const body = panel.body
                  ? " <span class='muted'>— " + esc(panel.body) + "</span>" : "";
                const href = panel.target
                  ? "#" + view.view + "?panel=" + encodeURIComponent(panel.target)
                  : "#" + view.view;
                return "<li><a href='" + esc(href) + "'>" + esc(panel.title) + "</a>" + body + "</li>";
              }).join("") + "</ul></li>";
          }).join("") + "</ul></li>";
      }).join("") + "</ul>";
  } catch (error) {
    box.innerHTML = "<p class='warnbox'>" + esc(error.message) + "</p>";
  }
}

function setView(name, options = {}) {
  // Docs categories are sibling nav buttons but stay inside view-docs; the
  // active category comes from the route, then loadDocs syncs it again after
  // the manifest response names the document's category.
  const docsCategory = name === "docs" ? options.category : null;
  document.querySelectorAll("#nav button").forEach((b) => {
    const active = b.dataset.docsCategory
      ? docsCategory != null && b.dataset.docsCategory === docsCategory
      : b.dataset.view === name;
    b.classList.toggle("active", active);
    if (active) b.setAttribute("aria-current", "page");
    else b.removeAttribute("aria-current");
  });
  document.querySelectorAll(".view").forEach((v) => {
    v.classList.toggle("active", v.id === "view-" + name);
  });
  const activeButton = [...document.querySelectorAll("#nav button")]
    .find((button) => {
      if (button.dataset.docsCategory) {
        return docsCategory != null && button.dataset.docsCategory === docsCategory;
      }
      return button.dataset.view === name;
    }) || (name === "docs" ? document.querySelector("#docs-nav-group button") : null);
  const activeGroup = activeButton?.closest(".nav-group");
  document.querySelectorAll("#nav .nav-group").forEach((group) => {
    group.open = group === activeGroup;
    const summary = group.querySelector(":scope > summary");
    if (!summary) return;
    if (group === activeGroup) summary.setAttribute("aria-current", "location");
    else summary.removeAttribute("aria-current");
  });
  document.querySelectorAll(".subnav [data-view-link]").forEach((link) => {
    const active = link.dataset.viewLink === name;
    link.classList.toggle("active", active);
    if (active) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
  // A nested submenu opens to show the active page, and keeps a visible marker when its
  // parent group is collapsed.
  document.querySelectorAll("#nav .nav-subgroup").forEach((subgroup) => {
    const active = activeButton ? subgroup.contains(activeButton) : false;
    if (active) subgroup.open = true;
    const summary = subgroup.querySelector(":scope > summary");
    if (!summary) return;
    if (active) summary.setAttribute("aria-current", "location");
    else summary.removeAttribute("aria-current");
  });
  const loader = VIEW_LOADERS[name];
  if (loader) loader(options);
  if (!options.fromHash && location.hash !== "#" + name) {
    history.replaceState(null, "", "#" + name);
  }
}

window.openSymptomForSession = function (sessionId, date) {
  window.__pendingSymptomAttribution = { sessionId: sessionId, date: date };
  setView("state-symptoms");
};

document.querySelectorAll("#nav button").forEach((button) => {
  button.addEventListener("click", () => setView(button.dataset.view));
});
document.querySelectorAll("[data-view-link]").forEach((link) => {
  link.addEventListener("click", (event) => {
    event.preventDefault();
    setView(link.dataset.viewLink);
  });
});
// Docs links are hash routes; handle them directly so a stale hash or a listener-order
// problem cannot leave the docs view on its default page.
document.addEventListener("click", (event) => {
  const anchor = event.target?.closest?.(
    'a[href^="#docs?doc="], a[href^="#docs?category="]');
  if (!anchor) return;
  event.preventDefault();
  const href = anchor.getAttribute("href") || "";
  const params = new URLSearchParams(href.slice(href.indexOf("?") + 1));
  setView("docs", {
    doc: params.get("doc"),
    anchor: params.get("anchor"),
    category: params.get("category"),
    fromHash: true,
  });
  history.replaceState(null, "", href);
});
/* Collapsible left menu. The menu is modal on every viewport: focus moves into it,
   the page behind it is inert, Tab is trapped, and Escape returns focus to the toggle. */
let sidebarReturnFocus = null;

function sidebarFocusables() {
  const sidebar = document.querySelector("#sidebar");
  if (!sidebar) return [];
  return [...sidebar.querySelectorAll('button, summary, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])')]
    .filter((node) => !node.disabled && !node.hidden && (!node.closest("details:not([open])") || node.matches("summary")));
}

function setSidebar(open) {
  const sidebar = document.querySelector("#sidebar");
  const backdrop = document.querySelector("#sidebar-backdrop");
  const toggle = document.querySelector("#menu-toggle");
  const main = document.querySelector("main");
  if (!sidebar || !backdrop || !toggle) return;
  if (open && sidebar.hidden) {
    sidebarReturnFocus = document.activeElement;
    sidebar.hidden = false;
    backdrop.hidden = false;
    sidebar.setAttribute("aria-modal", "true");
    sidebar.setAttribute("role", "dialog");
    if (main) main.inert = true;
    toggle.setAttribute("aria-expanded", "true");
    document.body.classList.add("menu-open");
    const close = document.querySelector("#sidebar-close");
    if (close) close.focus();
  } else if (!open && !sidebar.hidden) {
    sidebar.hidden = true;
    backdrop.hidden = true;
    sidebar.removeAttribute("aria-modal");
    sidebar.removeAttribute("role");
    if (main) main.inert = false;
    toggle.setAttribute("aria-expanded", "false");
    document.body.classList.remove("menu-open");
    const target = sidebarReturnFocus instanceof HTMLElement ? sidebarReturnFocus : toggle;
    sidebarReturnFocus = null;
    if (target && typeof target.focus === "function") target.focus();
  }
}
document.querySelector("#menu-toggle")?.addEventListener("click", () => setSidebar(true));
document.querySelector("#sidebar-close")?.addEventListener("click", () => setSidebar(false));
document.querySelector("#sidebar-backdrop")?.addEventListener("click", () => setSidebar(false));
document.querySelectorAll("#nav button").forEach((button) => {
  button.addEventListener("click", () => setSidebar(false));
});
document.addEventListener("keydown", (event) => {
  const sidebar = document.querySelector("#sidebar");
  if (!sidebar || sidebar.hidden) return;
  if (event.key === "Escape") {
    event.preventDefault();
    setSidebar(false);
    return;
  }
  if (event.key !== "Tab") return;
  const focusables = sidebarFocusables();
  if (!focusables.length) return;
  const first = focusables[0];
  const last = focusables[focusables.length - 1];
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault();
    first.focus();
  }
});

function routeFromHash() {
  const raw = location.hash.replace("#", "") || "dashboard";
  const [name, query] = raw.split("?");
  const params = new URLSearchParams(query || "");
  return {
    name,
    doc: params.get("doc"),
    anchor: params.get("anchor"),
    category: params.get("category"),
  };
}

function applyHashRoute() {
  const route = routeFromHash();
  if (document.getElementById("view-" + route.name)) {
    setView(route.name, {...route, fromHash: true});
  }
}
window.addEventListener("hashchange", applyHashRoute);

/* --- dashboard ---------------------------------------------------------- */
function renderLocalDeloads(rows) {
  // The programme banner says what a regional deload is doing; the dashboard card only says
  // which region. Nothing here decides policy — the rows come from Python.
  const target = document.getElementById("programme-deload-banner");
  if (!target) return;
  if (!rows || !rows.length) {
    target.innerHTML = "";
    return;
  }
  const attributed = rows.some((row) =>
    row.scope_source === "attributed" || row.scope_source === "mixed");
  const detail = rows.map((row) => {
    const exposures = (row.exposures || [])
      .map((entry) => entry.exposure_on + " level " + entry.level).join(", ");
    const scoped = row.scope_source === "attributed"
      ? " — scoped to " + (row.attribution || [])
          .map((entry) => entry.label + " (" + entry.confidence + ")").join(", ")
      : "";
    return esc(row.label) + " (" + esc(exposures) + ")" + esc(scoped);
  }).join("; ");
  const copy = attributed
    ? "Only the exercises you attributed are reduced; the rest of the region's work is " +
      "unchanged. A level 0 reading clears it; a stale reading keeps it and is flagged."
    : "Only the exercises mapped to that region are reduced. A level 0 reading clears it; " +
      "a stale reading keeps it and is flagged.";
  target.innerHTML = "<div class='warnbox'><strong>Local deload active: " + detail +
    "</strong><p class='muted'>" + esc(copy) + "</p></div>";
}

async function loadOverview() {
  try {
    const data = await api("/api/overview");
    window.__overview = data;
    loadDropWindow();
    $("#today-title").textContent = data.profile ? "Your training day" : "Set up athlete profile";
    $("#today-sub").textContent = "Block week " + (data.block_week ?? "unknown")
      + " · " + data.today;
    const activeWorkout = await api("/api/workout/active").catch(() => ({workout: null}));
    $("#today-session").textContent = todaySessionActionLabel(activeWorkout.workout);
    const signal = data.injury_signal;
    const cards = [
      ["Block week", data.block_week ?? "unknown", "erector ramp / DUP"],
      ["Injury signal", signal?.status ?? "unknown", signal?.summary ?? ""],
      ["Cardio (4 wk avg)", data.cardio?.average_weekly_minutes != null
        ? data.cardio.average_weekly_minutes + " min/wk" : "unknown",
        data.cardio ? "reference " + (data.cardio.reference_min ?? "unknown") + "-"
          + (data.cardio.reference_max ?? "unknown")
          + " · " + (data.cardio.sessions ?? "unknown") + " session(s)" : "no entry"],
    ];
    const locals = data.local_deloads || [];
    if (locals.length) {
      const attributed = locals.some((row) =>
        row.scope_source === "attributed" || row.scope_source === "mixed");
      cards.push(["Local deload", locals.map((row) => row.label).join(" · "),
        attributed
          ? "symptom-driven; scoped to your attributed lift(s) — a level 0 reading clears it"
          : "symptom-driven; mapped exercises reduced — a level 0 reading clears it"]);
    }
    const scheduledDeload = data.programme_header?.deload?.scheduled;
    let scheduledCard = "";
    if (scheduledDeload && scheduledDeload.pending) {
      const attrs = " data-event-id=\"" + esc(scheduledDeload.event_id) +
        "\" data-decision-id=\"" + esc(String(scheduledDeload.decision_id ?? "")) + "\"";
      const button = (decision, label) =>
        "<button type='button' data-action='deload-decide' data-decision='" + decision +
        "'" + attrs + ">" + label + "</button>";
      scheduledCard = "<div class='card'><div class='label'>Scheduled deload</div>" +
        "<div class='value'>due</div><div class='sub'>block week " +
        esc(String(data.block_week ?? "unknown")) + " \u00b7 window " +
        esc(scheduledDeload.window_starts_on) + " to " + esc(scheduledDeload.window_ends_on) +
        "</div><div class='grid-fields'>" +
        button("accept", "Accept deload") +
        button("defer", "Defer one prescription") +
        button("dismiss", "Dismiss for this block") +
        "</div>" +
        "<div class='grid-fields'><label>Postpone to <input type='date' " +
        "id='deload-postpone-date' value='" + postponeDefault() + "'></label>" +
        "<button type='button' data-action='deload-postpone'" + attrs +
        ">Postpone to this date</button></div>" +
        "</div>";
    } else if (scheduledDeload && scheduledDeload.decision === "deferred") {
      scheduledCard = "<div class='card'><div class='label'>Scheduled deload</div>" +
        "<div class='value'>deferred</div><div class='sub'>applies to your next prescription" +
        "</div></div>";
    }
    $("#cards").innerHTML = cards.map(([label, value, sub]) => `
      <div class="card"><div class="label">${esc(label)}</div>
      <div class="value">${esc(value)}</div><div class="sub">${esc(sub)}</div></div>`).join("") + scheduledCard;
    renderLocalDeloads(locals);
    renderProgrammeHeader(data.programme_header);
    renderRecent(data.sessions);
    renderTodayPriorities(data);
    fillSessionSelect();
    loadProgress();
    loadReviews();
    // The hero button reloads this whole page; the stamp is the only visible proof it ran.
    const stamp = $("#today-updated");
    if (stamp) stamp.textContent = "Updated " + new Date().toLocaleTimeString();
  } catch (error) {
    $("#today-title").textContent = "Could not load";
    $("#today-sub").textContent = error.message;
  }
}

function phonePlanExerciseHtml(item) {
  const reps = item.reps_low == null && item.reps_high == null
    ? "—"
    : (item.reps_low === item.reps_high
      ? String(item.reps_low)
      : String(item.reps_low) + "–" + String(item.reps_high));
  const effort = item.effort_model === "quality"
    ? (item.quality_stop || "quality stop")
    : (item.rir_target == null ? "no RIR target" : "RIR " + item.rir_target);
  const load = item.load_kg == null ? "load unknown" : fmt(item.load_kg) + " kg";
  const details = [];
  if (item.set_groups && item.set_groups.length) {
    details.push("<div class='phone-plan-detail'><strong>Set groups</strong>" +
      setGroupsHtml(item) + "</div>");
  }
  if (item.warmup && item.warmup.length) {
    details.push("<p class='muted'>Warm-up: " + item.warmup.map(function (entry) {
      return Math.round(Number(entry.percent || 0) * 100) + "% × " + esc(String(entry.reps)) +
        " @ " + (entry.load_kg == null ? "load unknown" : fmt(entry.load_kg) + " kg");
    }).join(" · ") + "</p>");
  }
  if (item.load_basis) {
    details.push("<p class='muted'>Load basis: " + esc(item.load_basis) +
      (item.rounding_increment_kg == null ? "" :
        " · rounding " + esc(String(item.rounding_increment_kg)) + " kg") + "</p>");
  }
  if (item.rest_s != null) {
    details.push("<p class='muted'>Rest: " + esc(String(item.rest_s)) + " s</p>");
  }
  if (item.e1rm_kg != null) {
    details.push("<p class='muted'>e1RM source: " + fmt(item.e1rm_kg) + " kg" +
      (item.e1rm_source_sets == null ? "" :
        " from " + esc(String(item.e1rm_source_sets)) + " set(s)") +
      (item.e1rm_ref ? " · " + esc(item.e1rm_ref) : "") + "</p>");
  }
  if (item.unknown_load_reason) {
    details.push("<p class='warnbox'>" + esc(item.unknown_load_reason) + "</p>");
  }
  if (item.substitution_for) {
    details.push("<p class='muted'>Substituted for " + esc(item.substitution_for) + "</p>");
  }
  if (item.essential) details.push("<p class='muted'>Essential slot</p>");
  if (item.refs && item.refs.length) {
    details.push("<p class='muted'>Rule refs: " + item.refs.map(function (ref) {
      return esc(ref);
    }).join(", ") + "</p>");
  }
  return "<details class='phone-plan-exercise'><summary><strong>" +
    esc(item.exercise_id || "—") + "</strong> · " +
    esc(item.sets == null ? "—" : String(item.sets)) + " sets · " + esc(reps) +
    " reps · " + esc(load) + " · " + esc(effort) + "</summary>" +
    (details.length ? details.join("") : "<p class='muted'>No additional details.</p>") +
    "</details>";
}

let phonePlanExerciseCatalogue = null;
let phonePlanChats = {};

function phonePlanNumberFrom(node) {
  if (!node) return null;
  const raw = String(node.value || "").trim();
  if (raw === "") return null;
  const value = Number(raw);
  return Number.isFinite(value) ? value : null;
}

function phonePlanAmendInput(label, field, value, kind) {
  let attrs = "type='number' step='0.5' min='0'";
  if (kind === "int") attrs = "type='number' step='1' min='1'";
  else if (kind === "rir") attrs = "type='number' step='1' min='0' max='10'";
  return "<label>" + esc(label) + "<input " + attrs + " data-field='" + field +
    "' value='" + (value == null ? "" : esc(String(value))) +
    "' data-original='" + (value == null ? "" : esc(String(value))) + "'></label>";
}

function phonePlanExerciseSelectHtml(currentId, dataAttr, placeholder) {
  const options = [];
  if (placeholder) options.push("<option value=''>" + esc(placeholder) + "</option>");
  const catalogue = phonePlanExerciseCatalogue || [];
  const known = catalogue.some(function (item) {
    return String(item.id || "") === String(currentId || "");
  });
  if (currentId && !known) {
    options.push("<option value='" + esc(currentId) + "' selected>" + esc(currentId) + "</option>");
  }
  catalogue.forEach(function (item) {
    const id = String(item.id || "");
    options.push("<option value='" + esc(id) + "'" +
      (id === String(currentId || "") ? " selected" : "") + ">" +
      esc(item.display || id) + "</option>");
  });
  return "<select " + dataAttr + ">" + options.join("") + "</select>";
}

function phonePlanAmendItemHtml(item, index) {
  const identity = item.order_index == null ? index : item.order_index;
  const groups = item.set_groups || [];
  const head = "<p><strong>" + esc(item.exercise_id || "—") + "</strong>" +
    (groups.length ? " <span class='muted'>set groups</span>" : "") + "</p>";
  const replace = "<div class='form-row'><label>Replace exercise" +
    phonePlanExerciseSelectHtml(item.exercise_id, "data-amend-replace-exercise", null) +
    "</label></div>";
  if (groups.length) {
    return "<div class='phone-plan-amend-item' data-plan-item-index='" + identity +
      "' data-exercise-id='" + esc(item.exercise_id || "") + "'>" + head + replace +
      groups.map(function (group, groupIndex) {
        return "<div class='form-row phone-plan-amend-group' data-plan-group-index='" +
          groupIndex + "'><span class='badge'>Group " + (groupIndex + 1) + "</span>" +
          phonePlanAmendInput("Sets", "sets", group.sets, "int") +
          phonePlanAmendInput("Reps low", "reps_low", group.reps_low, "int") +
          phonePlanAmendInput("Reps high", "reps_high", group.reps_high, "int") +
          phonePlanAmendInput("Load kg", "load_kg", group.load_kg, "number") +
          phonePlanAmendInput("RIR", "rir_target", group.rir_target, "rir") +
          "</div>";
      }).join("") + "</div>";
  }
  return "<div class='phone-plan-amend-item' data-plan-item-index='" + identity +
    "' data-exercise-id='" + esc(item.exercise_id || "") + "'>" + head + replace +
    "<div class='form-row'>" +
    phonePlanAmendInput("Sets", "sets", item.sets, "int") +
    phonePlanAmendInput("Reps low", "reps_low", item.reps_low, "int") +
    phonePlanAmendInput("Reps high", "reps_high", item.reps_high, "int") +
    phonePlanAmendInput("Load kg", "load_kg", item.load_kg, "number") +
    phonePlanAmendInput("RIR", "rir_target", item.rir_target, "rir") +
    "</div></div>";
}

function phonePlanInputNumber(container, field) {
  return phonePlanNumberFrom(container.querySelector("[data-field='" + field + "']"));
}

function phonePlanAddNumber(container, field) {
  return phonePlanNumberFrom(container.querySelector("[data-add-field='" + field + "']"));
}

function phonePlanFieldChanged(container, field) {
  const node = container.querySelector("[data-field='" + field + "']");
  if (!node) return false;
  return String(node.value || "").trim() !== String(node.dataset.original || "").trim();
}

function phonePlanAddItemHtml(items) {
  if (!items.length) return "";
  const afterOptions = items.map(function (item, index) {
    const identity = item.order_index == null ? index : item.order_index;
    return "<option value='" + identity + "'" +
      (index === items.length - 1 ? " selected" : "") + ">" +
      esc(item.exercise_id || ("item " + (index + 1))) + "</option>";
  }).join("");
  return "<details class='advanced'><summary>Add exercise</summary>" +
    "<div class='phone-plan-add-item'><div class='form-row'>" +
    "<label>After<select data-add-after>" + afterOptions + "</select></label>" +
    "<label>Exercise" + phonePlanExerciseSelectHtml("", "data-add-exercise", "Choose exercise") + "</label>" +
    "<label>Sets<input type='number' step='1' min='1' data-add-field='sets' value='3'></label>" +
    "<label>Reps low<input type='number' step='1' min='1' data-add-field='reps_low' value='8'></label>" +
    "<label>Reps high<input type='number' step='1' min='1' data-add-field='reps_high' value='12'></label>" +
    "<label>RIR<input type='number' step='1' min='0' max='10' data-add-field='rir_target' value='2'></label>" +
    "</div></div></details>";
}

function collectPhonePlanAmendment(form) {
  const operations = [];
  [...form.querySelectorAll(".phone-plan-amend-item")].forEach(function (itemEl) {
    const identity = Number(itemEl.dataset.planItemIndex);
    const originalExercise = itemEl.dataset.exerciseId || "";
    const replaceSelect = itemEl.querySelector("[data-amend-replace-exercise]");
    const groups = [...itemEl.querySelectorAll(".phone-plan-amend-group")];
    if (groups.length) {
      if (groups.some(function (groupEl) {
        return ["sets", "reps_low", "reps_high", "load_kg", "rir_target"].some(
          function (field) { return phonePlanFieldChanged(groupEl, field); });
      })) {
        operations.push({
          op: "edit",
          plan_item_index: identity,
          set_groups: groups.map(function (groupEl) {
            return {
              group_index: Number(groupEl.dataset.planGroupIndex),
              sets: phonePlanInputNumber(groupEl, "sets"),
              reps_low: phonePlanInputNumber(groupEl, "reps_low"),
              reps_high: phonePlanInputNumber(groupEl, "reps_high"),
              load_kg: phonePlanInputNumber(groupEl, "load_kg"),
              rir_target: phonePlanInputNumber(groupEl, "rir_target"),
            };
          }),
        });
      }
    } else if (["sets", "reps_low", "reps_high", "load_kg", "rir_target"].some(
        function (field) { return phonePlanFieldChanged(itemEl, field); })) {
      operations.push({
        op: "edit",
        plan_item_index: identity,
        sets: phonePlanInputNumber(itemEl, "sets"),
        reps_low: phonePlanInputNumber(itemEl, "reps_low"),
        reps_high: phonePlanInputNumber(itemEl, "reps_high"),
        load_kg: phonePlanInputNumber(itemEl, "load_kg"),
        rir_target: phonePlanInputNumber(itemEl, "rir_target"),
      });
    }
    if (replaceSelect && replaceSelect.value &&
        replaceSelect.value !== originalExercise) {
      operations.push({
        op: "substitute",
        plan_item_index: identity,
        exercise_id: replaceSelect.value,
      });
    }
  });
  const addExercise = form.querySelector("[data-add-exercise]");
  if (addExercise && addExercise.value) {
    const addBox = addExercise.closest(".phone-plan-add-item");
    const after = form.querySelector("[data-add-after]");
    operations.push({
      op: "add",
      after_plan_item_index: after ? Number(after.value) : null,
      exercise_id: addExercise.value,
      sets: phonePlanAddNumber(addBox, "sets"),
      reps_low: phonePlanAddNumber(addBox, "reps_low"),
      reps_high: phonePlanAddNumber(addBox, "reps_high"),
      rir_target: phonePlanAddNumber(addBox, "rir_target"),
    });
  }
  return { issued_plan_id: form.dataset.issuedPlanId, items: operations };
}

function wirePhonePlanAmendForms() {
  document.querySelectorAll(".phone-plan-amend").forEach(function (form) {
    form.addEventListener("submit", async function (event) {
      event.preventDefault();
      const msg = form.querySelector(".phone-plan-amend-msg");
      const payload = collectPhonePlanAmendment(form);
      if (!payload.items.length) {
        if (msg) msg.textContent = "No changes to amend.";
        return;
      }
      if (msg) msg.textContent = "Issuing amended plan…";
      try {
        const data = await api("/api/ios/plans/amend", {
          method: "POST",
          body: JSON.stringify(payload),
        });
        notify("Amended plan issued: " + String(data.issued_plan_id || "").slice(0, 8) + ".");
        await loadSharedWorkoutPlan();
        await loadPhonePlans();
      } catch (error) {
        if (msg) msg.innerHTML = "<span class='warnbox'>" + esc(error.message) + "</span>";
      }
    });
  });
}

function phonePlanChangeText(change) {
  const kind = String(change.kind || "change");
  if (kind === "substitution") {
    return "Replace " + (change.from_exercise || "?") + " with " +
      (change.to_exercise || "?");
  }
  if (kind === "addition") {
    return "Add " + (change.exercise_id || "?");
  }
  return "Edit " + (change.exercise_id || "item");
}

function phonePlanSuggestionHtml(plan) {
  if (plan.status !== "ready") return "";
  const issuedPlanId = String(plan.issued_plan_id || "");
  const state = phonePlanChats[issuedPlanId] || {
    messages: [], proposal: null, operations: [], warnings: [], error: "",
    consent: false,
  };
  const messages = (state.messages || []).map(function (message) {
    return "<p><strong>" + (message.role === "assistant" ? "Model" : "You") +
      ":</strong> " + esc(message.content || "") + "</p>";
  }).join("");
  const proposal = state.proposal;
  let proposalHtml = "";
  if (proposal) {
    const changes = (proposal.changes || []).map(function (change) {
      return "<li>" + esc(phonePlanChangeText(change)) + "</li>";
    }).join("");
    const warnings = (proposal.warnings || []).map(function (warning) {
      return "<li>" + esc(warning) + "</li>";
    }).join("");
    const previewItems = ((proposal.plan || {}).items || []).map(
      phonePlanExerciseHtml).join("");
    proposalHtml = "<div class='panel' style='margin-top:10px'>" +
      "<div class='panel-head'><h3>Proposed change</h3>" +
      "<span class='badge warn'>not applied</span></div>" +
      (changes ? "<ul class='list'>" + changes + "</ul>" : "") +
      (warnings ? "<div class='warnbox'><ul class='list'>" + warnings + "</ul></div>" : "") +
      "<div class='phone-plan-items'>" + previewItems + "</div>" +
      "<div class='form-row'><button class='primary' type='button'" +
      " data-action='accept-phone-plan-proposal' data-issued-plan-id='" +
      esc(issuedPlanId) + "'>Accept</button>" +
      "<button class='ghost' type='button' data-action='discard-phone-plan-proposal'" +
      " data-issued-plan-id='" + esc(issuedPlanId) + "'>Discard</button>" +
      "<span class='muted'>Accept issues a replacement plan; Discard keeps the current " +
      "plan.</span></div></div>";
  }
  const stateWarnings = !proposal && (state.warnings || []).length
    ? "<div class='warnbox'><ul class='list'>" +
      state.warnings.map(function (warning) {
        return "<li>" + esc(warning) + "</li>";
      }).join("") + "</ul></div>"
    : "";
  const errorBox = state.error
    ? "<p class='warnbox'>" + esc(state.error) + "</p>" : "";
  return "<details class='advanced phone-plan-suggestion'" +
    (((state.messages || []).length || proposal) ? " open" : "") + ">" +
    "<summary>Suggest with AI</summary>" +
    "<p class='section-help'><span>Ask the configured LLM for a proposal using the current " +
    "plan and applicable constraints. Nothing is applied until you accept; Discard leaves " +
    "the current plan unchanged.</span></p>" +
    "<div class='chat-log phone-plan-chat-log'>" +
    (messages || "<p class='muted'>No messages yet.</p>") + "</div>" +
    proposalHtml + stateWarnings + errorBox +
    "<form class='phone-plan-chat-form' data-issued-plan-id='" + esc(issuedPlanId) + "'>" +
    "<label class='grow'>Prompt<textarea rows='2' data-chat-prompt" +
    " placeholder='e.g. swap the main lift or reduce accessories'></textarea></label>" +
    "<label class='choice'><input type='checkbox' data-chat-consent" +
    (state.consent ? " checked" : "") + "> I consent to send this plan and its " +
    "constraint/suitability facts to the configured LLM.</label>" +
    "<div class='form-row'><button class='primary' type='submit'>Ask</button>" +
    "<span class='muted phone-plan-chat-msg' role='status' aria-live='polite'></span>" +
    "</div></form></details>";
}

function wirePhonePlanSuggestionForms() {
  document.querySelectorAll(".phone-plan-chat-form").forEach(function (form) {
    form.addEventListener("submit", async function (event) {
      event.preventDefault();
      const issuedPlanId = form.dataset.issuedPlanId || "";
      const promptNode = form.querySelector("[data-chat-prompt]");
      const consentNode = form.querySelector("[data-chat-consent]");
      const msg = form.querySelector(".phone-plan-chat-msg");
      const prompt = String(promptNode ? promptNode.value : "").trim();
      if (!prompt) {
        if (msg) msg.textContent = "Enter a prompt.";
        return;
      }
      if (!consentNode || !consentNode.checked) {
        if (msg) msg.textContent = "Consent is required before sending plan facts.";
        return;
      }
      const state = phonePlanChats[issuedPlanId] || {
        messages: [], proposal: null, operations: [], warnings: [], error: "",
        consent: true,
      };
      phonePlanChats[issuedPlanId] = state;
      const messages = (state.messages || []).concat([
        {role: "user", content: prompt},
      ]);
      state.consent = true;
      if (msg) msg.textContent = "Thinking…";
      try {
        const data = await api("/api/ios/plans/suggest", {
          method: "POST",
          body: JSON.stringify({
            issued_plan_id: issuedPlanId,
            messages: messages,
            health_consent: true,
          }),
        });
        state.messages = messages.concat([
          {role: "assistant", content: data.reply || ""},
        ]);
        state.operations = data.operations || [];
        state.proposal = data.proposal || null;
        state.warnings = data.warnings || [];
        state.error = data.proposal ? "" : (data.warnings || []).join(" ");
        await loadPhonePlans();
      } catch (error) {
        if (msg) msg.innerHTML = "<span class='warnbox'>" + esc(error.message) + "</span>";
      }
    });
  });
}

async function acceptPhonePlanProposal(dataset) {
  const issuedPlanId = dataset.issuedPlanId;
  const state = phonePlanChats[issuedPlanId];
  if (!issuedPlanId || !state || !state.operations || !state.operations.length) return;
  if (!window.confirm("Apply this proposed plan? It will issue a replacement plan for the phone.")) {
    return;
  }
  try {
    const data = await api("/api/ios/plans/amend", {
      method: "POST",
      body: JSON.stringify({issued_plan_id: issuedPlanId, items: state.operations}),
    });
    delete phonePlanChats[issuedPlanId];
    notify("Proposed plan accepted: " + String(data.issued_plan_id || "").slice(0, 8) + ".");
    await loadSharedWorkoutPlan();
    await loadPhonePlans();
  } catch (error) {
    notify(error.message, "error");
    await loadSharedWorkoutPlan();
    await loadPhonePlans();
  }
}

function discardPhonePlanProposal(dataset) {
  const issuedPlanId = dataset.issuedPlanId;
  const state = phonePlanChats[issuedPlanId];
  if (state) {
    state.proposal = null;
    state.operations = [];
    state.warnings = [];
    state.error = "";
  }
  loadPhonePlans();
}

async function loadPhonePlans() {
  const panel = $("#phone-plan-panel");
  const target = $("#phone-plan");
  if (!panel || !target) return;
  try {
    if (!phonePlanExerciseCatalogue) {
      try {
        phonePlanExerciseCatalogue = (await api("/api/exercises")) || [];
      } catch (error) {
        phonePlanExerciseCatalogue = [];
      }
    }
    const data = await api("/api/ios/plans");
    const plans = (data && data.plans) || [];
    panel.hidden = false;
    const meta = $("#phone-plan-meta");
    if (meta) meta.textContent = plans.length + " live plan" +
      (plans.length === 1 ? "" : "s") + " · shared with phones";
    if (!plans.length) {
      target.innerHTML = "<p class='empty'>No live phone plans.</p>";
      return;
    }
    target.innerHTML = plans.map(function (plan) {
      const stats = plan.stats || {};
      const items = plan.items || [];
      const warnings = plan.warnings || [];
      const origin = plan.amendment
        ? "amended"
        : (plan.plan_origin === "pregenerated" ? "pre-generated" : "requested");
      const lifecycle = plan.status === "ready"
        ? (plan.ready_at ? "ready " + plan.ready_at + " · " : "") +
          "expires " + (plan.plan_expires_at || "—")
        : "request deadline " + (plan.request_expires_at || "—");
      const stale = plan.validity === "stale"
        ? " <span class='badge warn'>inputs changed</span>" : "";
      const errorBox = plan.error
        ? "<div class='warnbox'><strong>" + esc(plan.error.code || "error") +
          "</strong> — " + esc(plan.error.message || "") + "</div>" : "";
      const waiting = plan.status === "queued" || plan.status === "building"
        ? "<p class='muted'>Plan is still being generated; no preview yet.</p>" : "";
      const pairingShort = plan.pairing_device_id
        ? String(plan.pairing_device_id).slice(0, 8) : "";
      const pairingLine = (plan.last_seen_at ? " · last seen " + plan.last_seen_at : "") +
        (plan.pairing_created_at ? " · paired " + plan.pairing_created_at : "");
      const cards = [
        ["Items", stats.item_count == null ? "—" : stats.item_count, ""],
        ["Planned sets", stats.planned_sets == null ? "—" : stats.planned_sets, ""],
        ["Unknown loads", stats.unknown_loads == null ? "—" : stats.unknown_loads, ""],
        ["Estimated", stats.estimated_minutes == null ? "—" : fmt(stats.estimated_minutes) + " min", ""],
      ].map(function (entry) {
        return "<div class='card'><div class='label'>" + esc(entry[0]) +
          "</div><div class='value'>" + esc(String(entry[1])) + "</div>" +
          (entry[2] ? "<div class='sub'>" + esc(entry[2]) + "</div>" : "") + "</div>";
      }).join("");
      const rows = items.map(phonePlanExerciseHtml).join("");
      const warningBox = warnings.length
        ? "<div class='warnbox'><strong>Warnings</strong><ul class='list'>" +
          warnings.map(function (warning) { return "<li>" + esc(warning) + "</li>"; }).join("") +
          "</ul></div>" : "";
      const amendBox = plan.status === "ready" && items.length
        ? "<details class='advanced phone-plan-amend-details'><summary>Amend this plan</summary>" +
          "<p class='section-help'><span>Issues a replacement plan with a new id. The phone " +
          "fetches it on its next check; if it starts the old plan offline, the start is " +
          "refused as superseded and the existing manual-workout recovery applies.</span></p>" +
          "<form class='phone-plan-amend' data-issued-plan-id='" +
          esc(plan.issued_plan_id || "") + "'>" +
          items.map(phonePlanAmendItemHtml).join("") +
          phonePlanAddItemHtml(items) +
          "<div class='form-row'><button class='primary' type='submit'>Issue amended plan</button>" +
          "<span class='muted phone-plan-amend-msg' role='status' aria-live='polite'></span>" +
          "</div></form></details>"
        : "";
      return "<div class='card' style='margin-bottom:12px'>" +
        "<p><strong>" + esc(plan.pairing_label || plan.pairing_device_id || "phone") +
        "</strong> " + (pairingShort ? "<code>" + esc(pairingShort) + "</code> " : "") +
        "<span class='badge'>" + esc(plan.status || "unknown") + "</span>" + stale +
        " <button class='ghost danger' type='button' data-action='discard-phone-plan'" +
        " data-issued-plan-id='" + esc(plan.issued_plan_id || "") + "'" +
        " data-plan-label='" + esc((plan.pairing_label || "phone") + " " +
          (plan.for_date || "")) + "'>Discard plan</button></p>" +
        "<p class='muted'>" + esc(plan.for_date || "—") + " · " +
        esc(plan.session_label || plan.session_type || "auto") + " · " + esc(origin) +
        " · created " + esc(plan.created_at || "—") + " · " + esc(lifecycle) +
        esc(pairingLine) + "</p>" +
        errorBox + waiting +
        (items.length
          ? "<div class='cards compact-cards'>" + cards + "</div>" +
            "<div class='phone-plan-items'>" + rows + "</div>"
          : "") +
        warningBox + amendBox + phonePlanSuggestionHtml(plan) + "</div>";
    }).join("");
    wirePhonePlanAmendForms();
    wirePhonePlanSuggestionForms();
  } catch (error) {
    target.innerHTML = "<p class='warnbox'>Phone plans unavailable: " + esc(error.message) + "</p>";
  }
}

async function discardPhonePlan(dataset) {
  const issuedPlanId = dataset.issuedPlanId;
  const label = dataset.planLabel || issuedPlanId;
  if (!issuedPlanId) return;
  if (!window.confirm("Discard the issued plan for " + label + "?\n\nThe phone will drop " +
      "it on its next check; an offline start of the old plan will be refused as superseded.")) {
    return;
  }
  try {
    await api("/api/ios/plans/discard", {
      method: "POST",
      body: JSON.stringify({ issued_plan_id: issuedPlanId }),
    });
    notify("Issued plan discarded.");
    await loadSharedWorkoutPlan();
    await loadPhonePlans();
  } catch (error) {
    notify(error.message, "error");
  }
}

function pairedDeviceRows(devices, includeActions) {
  return devices.map(function (device) {
    const status = device.revoked_at
      ? "<span class='badge warn'>cleared</span> <span class='muted'>" +
        esc(device.revoked_at) + "</span>"
      : "<span class='badge'>active</span>" + (includeActions
        ? " <button class='ghost danger' type='button' data-action='clear-paired-device'" +
          " data-device-id='" + esc(device.device_id || "") + "'" +
          " data-device-label='" + esc((device.label || "device") + " (" +
            (device.kind || "unknown") + ")") + "'>Clear</button>"
        : "");
    return "<tr><td>" + esc(device.label || "—") + "</td><td>" +
      esc(device.kind || "—") + "</td><td><code>" +
      esc(device.device_id || "—") + "</code></td><td>" +
      (device.parent_device_id
        ? "<code>" + esc(device.parent_device_id) + "</code>" : "—") +
      "</td><td>" + esc(device.created_at || "—") + "</td><td>" +
      esc(device.last_seen_at || "—") + "</td><td>" + status + "</td></tr>";
  }).join("");
}

function renderPairedDevices(devices) {
  const target = $("#paired-devices");
  const meta = $("#paired-devices-meta");
  if (!target) return;
  const rows = (devices || []).slice().sort(function (a, b) {
    const aRevoked = a.revoked_at ? 1 : 0;
    const bRevoked = b.revoked_at ? 1 : 0;
    if (aRevoked !== bRevoked) return aRevoked - bRevoked;
    return String(b.last_seen_at || b.created_at || "").localeCompare(
      String(a.last_seen_at || a.created_at || ""));
  });
  const active = rows.filter(function (device) { return !device.revoked_at; });
  const cleared = rows.filter(function (device) { return !!device.revoked_at; });
  if (meta) meta.textContent = active.length + " active · " + cleared.length + " cleared";
  const header = "<thead><tr><th>Label</th><th>Kind</th><th>Device id</th><th>Parent</th>" +
    "<th>Paired</th><th>Last seen</th><th>Status / action</th></tr></thead>";
  const activeRows = active.length
    ? "<div class='table-scroll'><table>" + header + "<tbody>" +
      pairedDeviceRows(active, true) + "</tbody></table></div>"
    : "<p class='empty'>No active pairings.</p>";
  const clearedRows = cleared.length
    ? "<details class='advanced'><summary>Cleared devices (" + cleared.length + ")</summary>" +
      "<div class='table-scroll'><table>" + header + "<tbody>" +
      pairedDeviceRows(cleared, false) + "</tbody></table></div></details>"
    : "";
  target.innerHTML = activeRows + clearedRows;
}

async function loadPairedDevices() {
  const target = $("#paired-devices");
  if (!target) return;
  target.innerHTML = "<p class='muted'>Loading paired devices…</p>";
  const msg = $("#paired-devices-msg");
  if (msg) msg.textContent = "";
  try {
    const data = await api("/api/ios/devices");
    renderPairedDevices(data.devices || []);
  } catch (error) {
    target.innerHTML = "<p class='warnbox'>Paired devices unavailable: " +
      esc(error.message) + "</p>";
  }
}

async function clearPairedDevice(dataset) {
  const deviceId = dataset.deviceId;
  const label = dataset.deviceLabel || deviceId;
  if (!deviceId) return;
  if (!window.confirm("Clear pairing for " + label + "?\n\nIts token will stop working " +
      "immediately. Clearing a phone also clears its active watch and retires its live plan.")) {
    return;
  }
  const msg = $("#paired-devices-msg");
  if (msg) msg.textContent = "Clearing…";
  try {
    const data = await api("/api/ios/devices/revoke", {
      method: "POST",
      body: JSON.stringify({ device_id: deviceId }),
    });
    renderPairedDevices(data.devices || []);
    if (msg) msg.textContent = "Cleared " + label + ".";
    notify("Pairing cleared.");
  } catch (error) {
    if (msg) msg.innerHTML = "<span class='warnbox'>" + esc(error.message) + "</span>";
  }
}

function schedulerRunLabel(job) {
  return job.quarantined || job.retry_at ? "Retry now" : "Run now";
}

function schedulerJobCardHtml(job) {
  const custom = job.custom_time
    ? "custom time; default " + job.default_time : "uses default time";
  const pending = job.pending_at
    ? "<p class='muted'>Queued trigger: " + esc(job.pending_at) + "</p>" : "";
  const retry = job.retry_at
    ? "<p class='muted'>Retry/backoff until: " + esc(job.retry_at) + "</p>" : "";
  const lease = job.lease_active
    ? "<p class='muted'>A worker currently holds the job lease.</p>" : "";
  const quarantined = job.quarantined
    ? "<p class='warnbox'>Quarantined after repeated failures; Retry now clears the gate " +
      "and queues it.</p>" : "";
  const error = job.last_error
    ? "<p class='warnbox'>Last error: " + esc(job.last_error) + "</p>" : "";
  return "<div class='card scheduler-job' data-job-key='" + esc(job.job_key) + "'>" +
    "<p><strong>" + esc(job.label) + "</strong> <span class='badge'>" +
    esc(job.status || "scheduled") + "</span> <code>" + esc(job.job_key) + "</code></p>" +
    "<p class='muted'>" + esc(job.description) + "</p>" +
    "<p class='muted'><strong>Triggers:</strong> " + esc(job.triggers) + "</p>" +
    "<p class='muted'>Next run: <strong>" + esc(job.next_run_local || "not scheduled") +
    "</strong> Europe/London · Last success: " +
    esc(job.last_success_local || "never") + " Europe/London</p>" +
    pending + retry + lease + quarantined + error +
    "<div class='form-row'>" +
    "<label>Daily time (Europe/London) <input class='scheduler-time-input' type='time' " +
    "value='" + esc(job.time_of_day) + "'></label>" +
    "<button class='primary' type='button' data-action='save-scheduler-time' " +
    "data-job-key='" + esc(job.job_key) + "'>Save time</button>" +
    "<span class='muted'>" + esc(custom) + "</span>" +
    "<button class='ghost' type='button' data-action='run-scheduler-job' " +
    "data-job-key='" + esc(job.job_key) + "'>" + esc(schedulerRunLabel(job)) + "</button>" +
    "</div></div>";
}

function renderSchedulerJobs(jobs) {
  const target = $("#scheduler-jobs");
  const meta = $("#scheduler-meta");
  if (!target) return;
  if (meta) meta.textContent = jobs.length + " app-owned job" + (jobs.length === 1 ? "" : "s");
  target.innerHTML = jobs.length
    ? jobs.map(schedulerJobCardHtml).join("")
    : "<p class='empty'>No scheduler jobs found.</p>";
}

async function loadSchedulerJobs() {
  const target = $("#scheduler-jobs");
  if (!target) return;
  target.innerHTML = "<p class='muted'>Loading scheduler jobs…</p>";
  const msg = $("#scheduler-msg");
  if (msg) msg.textContent = "";
  try {
    const data = await api("/api/scheduler/jobs");
    renderSchedulerJobs(data.jobs || []);
  } catch (error) {
    target.innerHTML = "<p class='warnbox'>Scheduler unavailable: " +
      esc(error.message) + "</p>";
  }
}

async function saveSchedulerTime(button) {
  const jobKey = button.dataset.jobKey;
  const card = button.closest(".scheduler-job");
  const input = card ? card.querySelector(".scheduler-time-input") : null;
  const msg = $("#scheduler-msg");
  if (!jobKey || !input || !input.value) {
    if (msg) msg.innerHTML = "<span class='warnbox'>Choose a time first.</span>";
    return;
  }
  if (msg) msg.textContent = "Saving time…";
  try {
    const data = await api("/api/scheduler/jobs/" + encodeURIComponent(jobKey) +
      "/schedule", {
        method: "POST",
        body: JSON.stringify({time: input.value}),
      });
    renderSchedulerJobs(data.jobs || []);
    if (msg) msg.textContent = "Saved " + jobKey + " for " + input.value +
      " Europe/London.";
    notify("Scheduler time saved.");
  } catch (error) {
    if (msg) msg.innerHTML = "<span class='warnbox'>" + esc(error.message) + "</span>";
  }
}

async function runSchedulerJob(button) {
  const jobKey = button.dataset.jobKey;
  const msg = $("#scheduler-msg");
  if (!jobKey) return;
  if (msg) msg.textContent = "Queuing immediate run…";
  try {
    const data = await api("/api/scheduler/jobs/" + encodeURIComponent(jobKey) +
      "/run", {method: "POST", body: JSON.stringify({})});
    renderSchedulerJobs(data.jobs || []);
    if (msg) msg.textContent = "Queued " + jobKey + "; the scheduler will run it shortly.";
    notify("Scheduler run queued.");
  } catch (error) {
    if (msg) msg.innerHTML = "<span class='warnbox'>" + esc(error.message) + "</span>";
  }
}

function renderProgrammeHeader(header) {
  const panel = $("#programme-panel");
  const target = $("#programme-header");
  if (!panel || !target) return;
  if (!header) {
    panel.hidden = true;
    return;
  }
  const rows = [];
  if (header.trained_week != null) rows.push(["Trained week", header.trained_week, ""]);
  if (header.dup) {
    const dup = header.dup;
    const schemes = [dup.main_scheme, dup.accessory_scheme].filter(Boolean).join(" / ");
    rows.push(["DUP", "week " + (dup.cycle_week ?? "?") + " of " + (dup.cycle_weeks ?? "?"), schemes]);
  }
  if (header.deload?.calendar_week != null) {
    rows.push(["Deload week (calendar)", header.deload.calendar_week, ""]);
  }
  if (header.deload?.status) {
    rows.push(["Deload", header.deload.status, header.deload.reason || ""]);
  }
  if (header.competition) {
    const days = header.competition.days_until;
    const parts = [
      header.competition.date,
      days == null ? "past" : (days === 0 ? "today" : days + " days"),
    ].filter(Boolean);
    if (header.competition.window && header.competition.window !== "none") {
      parts.push(header.competition.window);
    }
    rows.push(["Competition", parts.join(" · "), ""]);
  }
  panel.hidden = rows.length === 0;
  target.innerHTML = rows.map(([label, value, sub]) => `
    <div class="today-priority-row"><span>${esc(label)}</span><strong>${esc(String(value))}</strong>
    ${sub ? `<span class="muted">${esc(sub)}</span>` : ""}</div>`).join("");
}

async function refreshToday() {
  const button = $("#today-refresh");
  if (button) {
    button.disabled = true;
    button.textContent = "Refreshing…";
  }
  try {
    await loadOverview();
  } finally {
    if (button) {
      button.disabled = false;
      button.textContent = "Refresh";
    }
  }
}

function renderTodayPriorities(data) {
  const target = $("#today-priorities");
  if (!target) return;
  renderNudges(target);
  target.innerHTML = `<div class="today-priority-row">
      <div><strong>Post-workout report</strong>
        <p class="muted">Finish a workout to read the descriptive report; no review step follows.</p></div>
      <a class="button-link" href="#workout" data-view-link="workout">Open workout</a>
    </div>
    <div class="today-quick-links" aria-label="More today views">
      <a href="#programme" data-view-link="programme">Programme forecast</a>
      <a href="#history" data-view-link="history">Training history</a>
      <a href="#progress" data-view-link="progress">Progress dashboard</a>
    </div>`;
  target.querySelectorAll("[data-view-link]").forEach((link) => {
    link.addEventListener("click", (event) => {
      event.preventDefault();
      setView(link.dataset.viewLink);
    });
  });
  window.__todayDate = data.today || window.__todayDate;
  const box = $("#today-illness");
  if (box) {
    const illness = data.illness || {};
    box.innerHTML = illness.active
      ? `<strong>Active since ${esc(illness.started_on)} (day ${esc(illness.day_count)}).</strong>
         <button type="button" class="ghost" data-action="illness" data-event="end">I'm better</button>`
      : `<span class="muted">No active illness episode.</span>
         <button type="button" class="ghost" data-action="illness" data-event="start">I'm ill</button>`;
  }
}

function todaySessionActionLabel(workout) {
  return workout?.status === "in_progress" ? "Continue workout" : "Start today’s workout";
}

const todayRefresh = $("#today-refresh");
if (todayRefresh) todayRefresh.addEventListener("click", refreshToday);

function openTodaySession() {
  setView("workout");
  requestAnimationFrame(() => {
    const active = $("#workout-active-panel");
    const start = $("#workout-start-panel");
    const target = active && !active.hidden ? active
      : start && !start.hidden ? start : null;
    if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
  });
}
const todaySession = $("#today-session");
if (todaySession) todaySession.addEventListener("click", openTodaySession);

function renderFormFollowup(formEval) {
  const target = $("#form-followup");
  if (!target) return;
  if (!formEval || !formEval.status) {
    target.innerHTML = "<p class='empty'>No form evaluation recorded.</p>";
    return;
  }
  const label = {
    collecting: "collecting", threshold_met_waiting: "waiting for window",
    ready: "ready to analyse", extended: "extended", insufficient: "insufficient",
    retired: "retired",
  }[formEval.status] || formEval.status;
  target.innerHTML = `<p><strong>${esc(label)}</strong> · ${esc(formEval.message || "")}</p>
    <p class="muted">Started ${esc(formEval.started_on)} · 12-week end ${esc(formEval.window_end)}
      · extension ${esc(formEval.extension_end)}${formEval.due_on ? " · due " + esc(formEval.due_on) : ""}</p>
    <p>Low-form events: <strong>${formEval.low_events}</strong> / ${formEval.target_events}
      · lifts: <strong>${formEval.low_lifts}</strong> / ${formEval.target_lifts}</p>
    <p class="muted">${esc(formEval.note || "")}</p>
    <p class="muted">This was a prospective follow-up because the earlier retrospective
      association was near zero. Historical backfilled ratings are not counted. It never changes
      a load, set or prescription.</p>
    <p class="muted">Details:
      <a href="#docs?doc=docs/technical/readiness/FORM-PROSPECTIVE.md">prospective protocol</a> ·
      <a href="#docs?doc=docs/technical/readiness/FORM-USE-EVIDENCE.md">evidence and allowed uses</a> ·
      <a href="#outcomes" data-view-link="outcomes">Outcomes → Form trend</a>.</p>`;
}

async function loadFormEvaluation() {
  const target = $("#form-followup");
  if (!target) return;
  try {
    renderFormFollowup(await api("/api/form-evaluation"));
  } catch (error) {
    target.innerHTML = "<p class='warnbox'>" + esc(error.message) + "</p>";
  }
}

async function loadProgress() {
  try {
    const data = (await api("/api/progress")) || {};
    const p = data.performance || {};
    const rows = (data.volume || []).filter((row) => row.status !== "untargeted").slice(0, 8)
      .map((row) => `<tr><td>${esc(row.pattern)}</td><td>${row.average}</td>
        <td>${esc(row.status)}</td></tr>`).join("");
    const attendance = data.attendance || {};
    $("#progress").innerHTML = `
      <div class="cards compact-cards">
        <div class="card"><div class="label">Training days</div><div class="value">${attendance.completed ?? "unknown"}</div><div class="sub">${attendance.target == null ? "target unknown" : `${attendance.pct ?? "—"}% of configured target`}</div></div>
        <div class="card"><div class="label">Latest ratio</div><div class="value">${p.latest?.ratio == null ? "unknown" : Number(p.latest.ratio).toFixed(3)}</div><div class="sub">${esc(p.latest?.date || "no observation")}</div></div>
        <div class="card"><div class="label">Recent ratio median</div><div class="value">${p.median_ratio ?? "unknown"}</div><div class="sub">${p.n ?? 0} session observations</div></div>
      </div>
      ${typeof progressRatioSvg === "function" ? progressRatioSvg(p.points || [], "Recent performance-ratio observations") : ""}
      <table><thead><tr><th>Pattern</th><th>avg sets/week</th><th>status</th></tr></thead>
      <tbody>${rows || "<tr><td colspan='3' class='muted'>no targeted volume</td></tr>"}</tbody></table>
      <p class="muted">${esc(data.note)} Attendance is an aggregate, not adherence to planned dates.</p>
      <p><a href="#progress" data-view-link="progress">Open Progress overview</a></p>`;
    loadObservations();
    loadKpis(data);
  } catch (error) {
    $("#progress").innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
}

async function loadObservations() {
  const target = $("#progress-observations");
  if (!target) return;
  try {
    const data = await api("/api/observations");
    const rows = (data.observations || []).map((row) => `
      <div class="observation">
        <p><strong>${esc(String(row.family).replace("_", " "))}</strong> · ${esc(row.statement)}</p>
        <p class="muted">${esc(row.gate)} · n=${row.n} · <code>${esc(row.evidence_id)}</code></p>
        <details class="muted"><summary>Limitations</summary>
          <ul>${(row.evidence.limitations || []).map((item) => `<li>${esc(item)}</li>`).join("")}</ul>
        </details>
      </div>`).join("");
    const abstain = (data.abstain || []).map((row) =>
      `<li>${esc(row.family)}: ${esc(row.reason)}</li>`).join("");
    target.innerHTML =
      (rows || "<p class='muted'>No observation met its family's gate.</p>") +
      (abstain
        ? `<details class="muted"><summary>What could not be supported</summary><ul>${abstain}</ul></details>`
        : "");
  } catch (error) {
    target.innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
}


async function loadRepVelocityProgress() {
  try {
    const data = await api("/api/rep-velocity/analysis?weeks=12");
    if (!data.available) {
      $("#rep-velocity-progress").innerHTML =
        "<p class='muted'>No per-rep data yet. Import an optional per-rep CSV in Workout mode.</p>";
      return;
    }
    const corr = (data.correlations || []).map((row) =>
      "<tr><td>" + esc(row.label) + "</td><td>" + row.n + "</td><td>" +
      (row.r == null ? "—" : row.r) + "</td><td>" + esc(row.status) + "</td></tr>").join("");
    const sessionRows = (data.sessions || []).slice(-12).reverse().map((row) =>
      "<tr><td>" + esc(row.date) + "</td><td>" + esc(row.exercise_id) + "</td><td>" +
      (row.mean_loss_pct == null ? "—" : row.mean_loss_pct) + "</td><td>" +
      (row.srpe == null ? "—" : row.srpe) + "</td><td>" +
      (row.next ? (row.next.delta_pct + "% / " + row.next.days + "d") : "—") +
      "</td></tr>").join("");
    $("#rep-velocity-progress").innerHTML =
      "<p class='muted'>" + esc(data.from) + " to " + esc(data.to) + " · " +
      data.set_count + " sets across " + data.session_count + " sessions. " +
      "Minimum " + data.min_pairs + " pairs for a correlation.</p>" +
      "<table><thead><tr><th>Association</th><th>n</th><th>r</th><th>status</th></tr></thead>" +
      "<tbody>" + corr + "</tbody></table>" +
      "<details><summary>Recent session/exercise rows</summary>" +
      "<table><thead><tr><th>Date</th><th>Exercise</th><th>Mean loss %</th><th>sRPE</th>" +
      "<th>Next e1RM</th></tr></thead><tbody>" +
      (sessionRows || "<tr><td colspan='5' class='muted'>none</td></tr>") +
      "</tbody></table></details>" +
      "<p class='muted'>" + esc(data.note) + "</p>";
  } catch (error) {
    $("#rep-velocity-progress").innerHTML = "<p class='warnbox'>" + esc(error.message) + "</p>";
  }
}

// The retired probe's report, read-only: the owner should not have to run a CLI to remember
// what the measurement said. Nothing here is a decision or a threshold.
function hrReportHtml(m) {
  const within = m.within_session_sd == null ? "—" : m.within_session_sd;
  const between = m.between_session_sd == null ? "—" : m.between_session_sd;
  const load = m.corr_load == null ? "—" : m.corr_load;
  const verdicts = (m.verdict || []).map((line) => `<li>${esc(line)}</li>`).join("");
  return `<p class="muted">Corpus: ${esc(String(m.sessions ?? 0))} session(s), ` +
    `${esc(String(m.sets_matched ?? 0))}/${esc(String(m.set_completions ?? 0))} sets matched ` +
    `(coverage ${esc(String(m.coverage ?? 0))}). Median delta ${esc(String(m.median_bpm ?? "—"))} bpm; ` +
    `within ${esc(String(within))} vs between ${esc(String(between))} bpm; r(load) ${esc(String(load))}.</p>` +
    `<ul class="list">${verdicts}</ul>` +
    `<p class="muted">${esc(m.caveat || "")}.</p>`;
}

function afcGateHtml(task) {
  const gate = task.details && task.details.gate;
  if (!gate) return "";
  const excluded = Object.entries(gate.excluded || {})
    .filter(([, value]) => Number(value) > 0)
    .map(([key, value]) => key.replace(/_/g, " ") + ": " + value)
    .join(" · ");
  const best = gate.best_lift
    ? `${esc(gate.best_lift.display || gate.best_lift.exercise_id)} ` +
      `(${esc(String(gate.best_lift.sessions))} session(s))`
    : "none yet";
  return `<div class="panel" style="margin:8px 0">
    <div class="panel-head"><h3>Rolling 12-week gate</h3>
      <span class="badge ${gate.met ? "warn" : ""}">${gate.met ? "criteria met" : "not met"}</span></div>
    <p class="muted">Window ${esc(gate.window_start)} to ${esc(gate.window_end)} (as of ${esc(gate.as_of)}).</p>
    <ul class="list">
      <li>Gate-eligible sessions: ${esc(String(gate.eligible_sessions))} of ${esc(String(gate.required_sessions))}</li>
      <li>Best main lift: ${best} (target ${esc(String(gate.required_lift_sessions))} sessions)</li>
      <li>Excluded: ${excluded ? esc(excluded) : "none"}</li>
    </ul>
    <p class="muted">Counts only. No e1RM, RIR median, trend or stagnation is shown or computed.</p>
  </div>`;
}

async function loadReviews() {
  try {
    const data = await api("/api/reviews");
    const tasks = data.tasks || [];
    // Most urgent first: a flaring region must not sit below a planned research follow-up.
    const order = { attention: 0, due: 1, waiting: 2, insufficient: 3, snoozed: 4, planned: 5 };
    const actionable = tasks
      .filter((t) => ["due", "attention", "insufficient", "snoozed", "planned", "waiting"].includes(t.status))
      .sort((a, b) => (order[a.status] ?? 9) - (order[b.status] ?? 9));
    if (!actionable.length) {
      $("#reviews").innerHTML = "<p class='muted'>No reviews due.</p>";
      return;
    }
    const cards = actionable.map((task) => {
      const details = (task.steps || []).map((s) => `<li>${esc(s)}</li>`).join("");
      const dont = (task.dont || []).map((s) => `<li>${esc(s)}</li>`).join("");
      // A region task names the lifts the region loads, capped so a broad mapping stays readable.
      const linked = (task.details && task.details.linked_exercises) || [];
      const linkedNote = linked.length
        ? `<p class="muted">${linked.length} configured lifts load this region: ` +
          linked.slice(0, 12).map(esc).join(", ") +
          (linked.length > 12 ? " …" : "") + "</p>"
        : "";
      const doc = task.doc
        ? `<a href="#docs?doc=${encodeURIComponent(task.doc)}">${esc(task.doc)}</a>`
        : "";
      const decisions = `<option value="kept">kept</option><option value="changed">changed</option>
           <option value="insufficient">insufficient</option>
           <option value="not_applicable">not applicable</option>`;
      const gateHtml = task.key === "afc_5a_historical" ? afcGateHtml(task) : "";
      const actions = task.key === "afc_5a_historical"
        ? `<p class="muted">${task.details?.gate?.met
            ? "Freeze this window and record owner approval in the pre-registration. This monitor does not run the analysis."
            : "The rolling gate is not met yet. Counts only; no outcome data is inspected."}</p>`
        : task.status === "waiting"
        ? `<p class="muted">Nothing to review yet; the counter has to reach the threshold.</p>`
        : task.periodic
        ? `<details><summary>Mark reviewed</summary>
             <div class="form-row">
               <label>Decision <select id="review-decision-${esc(task.key)}">
                 ${decisions}
               </select></label>
               <label class="grow">Note <input id="review-note-${esc(task.key)}" placeholder="optional"></label>
               <button type="button" data-action="review-complete" data-task-key="${esc(task.key)}">Save review</button>
               <button type="button" class="ghost" data-action="review-snooze" data-task-key="${esc(task.key)}">Snooze ${esc(String(task.snooze_days ?? 14))} days</button>
             </div></details>`
        : `<p class="muted">Use the linked workflow; this is a data-state reminder.</p>`;
      return `<div class="panel" style="margin-bottom:8px">
        <div class="panel-head"><h3>${esc(task.label)}</h3>
          <span class="badge ${task.status === "ok" ? "" : "warn"}">${esc(task.status)}</span></div>
        <p><strong>${esc(task.summary)}</strong></p>
        ${gateHtml}
        ${linkedNote}
        <p class="muted">${esc(task.why)}</p>
        <ul class="list">${details}</ul>
        ${dont ? `<p class="muted"><strong>Do not:</strong></p><ul class="list">${dont}</ul>` : ""}
        <p class="muted">${doc}</p>${actions}</div>`;
    }).join("");
    const planned = tasks.filter((t) => t.status === "planned").length;
    $("#reviews").innerHTML = `<p class="muted">${data.due_count} item(s) need attention.` +
      (planned ? ` ${planned} planned follow-up(s).` : "") + `</p>${cards}`;
  } catch (error) {
    $("#reviews").innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
}

async function loadHrRecovery() {
  const target = $("#hr-recovery");
  if (!target) return;
  try {
    target.innerHTML = hrReportHtml(await api("/api/hr-recovery"));
  } catch (error) {
    target.innerHTML = "<p class='warnbox'>" + esc(error.message) + "</p>";
  }
}

async function completeReview(taskKey) {
  const decision = document.querySelector(`#review-decision-${CSS.escape(taskKey)}`).value;
  const note = document.querySelector(`#review-note-${CSS.escape(taskKey)}`).value;
  try {
    await api("/api/reviews", { method: "POST", body: JSON.stringify({
      task_key: taskKey, action: "completed", decision, note,
    }) });
    notify("Review marked complete.");
    await loadReviews();
  } catch (error) {
    notify(error.message, "error");
    $("#reviews").innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
}

async function snoozeReview(taskKey) {
  try {
    await api("/api/reviews", { method: "POST", body: JSON.stringify({
      task_key: taskKey, action: "snoozed",
    }) });
    notify("Review snoozed.");
    await loadReviews();
  } catch (error) {
    notify(error.message, "error");
    $("#reviews").innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
}

function renderRecent(sessions) {
  if (!sessions.length) { $("#recent").innerHTML = "<p class='empty'>No sessions.</p>"; return; }
  $("#recent").innerHTML = `<table><thead><tr><th>Date</th><th>Day</th><th>Sets</th>
    <th>Main lifts</th><th></th></tr></thead><tbody>` +
    sessions.map((s) => `<tr><td>${esc(s.occurred_on)}</td><td>${esc(sessionLabel(s.session_type))}</td>
      <td>${s.working_set_count}/${s.set_count}</td>
      <td>${esc((s.main_lifts || []).join(", "))}</td>
      <td><button class="ghost" data-action="open-review" data-session="${esc(s.session_id)}">Review</button></td></tr>`).join("")
    + "</tbody></table>";
}

function reviewWorkoutSummary(workout) {
  if (!workout) return "";
  const comp = workout.comparison || { items: [], extra: [] };
  const rows = (comp.items || []).map((row) => `<tr><td>${esc(row.exercise_id)}</td>
    <td>${esc(row.status)}</td><td>${row.actual_sets} / ${row.planned_sets}</td>
    <td>${row.actual_reps.length ? row.actual_reps.join(", ") : "—"}</td>
    <td>${row.actual_load_kg.length ? row.actual_load_kg.join(", ") : "—"}</td></tr>`).join("");
  const original = workout.plan_modified && workout.original_comparison
    ? `<h3>Original prescription</h3><div class="table-scroll"><table><thead><tr><th>Exercise</th><th>Status</th>
       <th>Actual / planned</th></tr></thead><tbody>${(workout.original_comparison.items || [])
       .map((row) => `<tr><td>${esc(row.exercise_id)}</td><td>${esc(row.status)}</td>
       <td>${row.actual_sets} / ${row.planned_sets}</td></tr>`).join("")}</tbody></table></div>`
    : "";
  return `<details open><summary><strong>Actual vs planned</strong></summary>
    <div class="table-scroll"><table><thead><tr><th>Exercise</th><th>Status</th><th>Sets actual / planned</th>
    <th>Reps</th><th>kg</th></tr></thead><tbody>${rows}</tbody></table></div>
    ${original}</details>`;
}

function openReview(session) {
  setView("review");
  $("#review-session").value = session;
  loadReview(session);
}

/* --- outcomes ------------------------------------------------------------ */
async function loadOutcomes() {
  const weeks = $("#outcomes-weeks").value;
  const day = $("#outcomes-date").value;
  $("#outcomes-result").innerHTML = "<p class='empty'>Building review…</p>";
  try {
    const query = new URLSearchParams({ weeks });
    if (day) query.set("date", day);
    const data = (await api("/api/outcomes?" + query.toString())) || {};
    const period = data.window || {};
    const strength = data.strength || {};
    const lifts = (strength.main_lifts || []).map((lift) => `
      <tr><td><strong>${esc(lift.exercise_id)}</strong><div class="muted">n=${lift.n}</div></td>
      <td>${fmt(lift.first_e1rm, 1)} → ${fmt(lift.last_e1rm, 1)} kg</td>
      <td>${lift.change_kg > 0 ? "+" : ""}${fmt(lift.change_kg, 1)} kg
        ${lift.change_pct == null ? "" : "(" + lift.change_pct + "%)"}</td>
      <td>${fmt(lift.best_e1rm, 1)} kg</td></tr>`).join("");
    const volume = (strength.volume || []).map((row) => {
      const patterns = Object.entries(row.patterns || {})
        .map(([pattern, sets]) => `${esc(pattern)} ${sets}`).join(" · ");
      return `<tr><td><strong>${esc(row.group)}</strong>
        <div class="muted">${patterns || "—"}</div></td>
        <td>${row.average_per_week}</td><td>${row.total_sets}</td>
        <td>${row.weeks_present}</td></tr>`;
    }).join("");
    const attendance = strength.attendance || {};
    const longevity = data.longevity || {};
    const cardio = longevity.cardio || {};
    const metrics = Object.entries(longevity.measurements || {}).map(([key, row]) => `
      <tr><td>${esc(key)}</td><td>${row.latest_value ?? "—"}</td>
      <td>${row.change == null ? "—" : (row.change > 0 ? "+" : "") + row.change}</td>
      <td>${row.latest_on ?? "—"}</td></tr>`).join("");
    const symptoms = (strength.symptoms?.regions || {});
    const symptomRows = Object.entries(symptoms).map(([region, row]) => `
      <tr><td>${esc(region)}</td><td>${row.flares}</td><td>${row.readings}</td>
      <td>${esc(row.latest_on)} · level ${row.latest_level}</td></tr>`).join("");
    const cardioWeeks = Object.entries(cardio.weekly_minutes || {}).map(([week, minutes]) =>
      `<tr><td>${esc(week)}</td><td>${fmt(minutes, 1)} min</td></tr>`).join("");
    const modalities = Object.entries(cardio.by_modality || {}).map(([name, count]) =>
      `<tr><td>${esc(name)}</td><td>${count}</td></tr>`).join("");
    await loadOutcomesBodyweight(period);
    $("#outcomes-result").innerHTML = `
      <p class="muted">${esc(period.from ?? "unknown")} to ${esc(period.to ?? "unknown")} · ${period.weeks ?? "—"} weeks</p>
      <h3>Strength</h3>
      <p class="muted">e1RM values are estimates from working sets, not measured maximums.</p>
      <table><thead><tr><th>Lift</th><th>First → last e1RM</th><th>Change</th><th>Best</th></tr></thead>
      <tbody>${lifts || "<tr><td colspan='4' class='muted'>no main-lift e1RM observations</td></tr>"}</tbody></table>
      <p class="muted">Attendance: ${attendance.completed ?? "unknown"} /
        ${attendance.target ?? "unknown"} (${attendance.pct ?? "unknown"}%).
        Shortfall: ${attendance.target_shortfall ?? "unknown"}.
        Families: squat ${attendance.families?.squat ?? 0} · hinge ${attendance.families?.hinge ?? 0}
        · bench ${attendance.families?.bench ?? 0}.
        Duration: ${attendance.duration?.mean_min ?? "unknown"} min
        (${attendance.duration?.measured_n ?? 0} measured).
        Injury-free weeks: ${attendance.injury_free_weeks ?? "unknown"}.
        ${esc(attendance.note || "")}</p>
      <h3>Volume</h3>
      <table><thead><tr><th>Volume group</th><th>avg sets/week</th><th>total sets</th><th>weeks present</th></tr></thead>
      <tbody>${volume || "<tr><td colspan='4' class='muted'>no working-set volume</td></tr>"}</tbody></table>
      <p class="muted">Grouped by the volume ledger's landmark key; the muted line lists the exact
        patterns. Averages divide by the weeks with training, not the whole window.</p>
      <p class="muted">${esc(data.note)}</p>`;
    await loadFormTrend(weeks, day);
  } catch (error) {
    $("#outcomes-result").innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
}

async function loadOutcomesBodyweight(period) {
  const host = $("#outcomes-bodyweight");
  if (!host) return;
  if (!period.from || !period.to) {
    host.innerHTML = "";
    return;
  }
  try {
    const data = await api("/api/measurements?metric_key=bodyweight_kg&from=" +
      encodeURIComponent(period.from) + "&to=" + encodeURIComponent(period.to) + "&limit=200");
    const points = (data && data.entries) || [];
    const rows = points.map((point) =>
      "<tr><td>" + esc(point.measured_on) + "</td><td>" + fmt(point.value) + " kg</td><td>" +
      esc(point.source || "unknown") + "</td></tr>").join("");
    host.innerHTML = "<h3>Bodyweight history</h3>" +
      (rows ? "<table><thead><tr><th>Date</th><th>Bodyweight</th><th>Source</th></tr></thead><tbody>" +
        rows + "</tbody></table>" : "<p class='empty'>No bodyweight measurements in this window.</p>") +
      "<p class='muted'>Measurement log; missing dates are not filled. " +
      points.length + " measurement(s) shown.</p>";
  } catch (error) {
    host.innerHTML = "<p class='warnbox'>" + esc(error.message) + "</p>";
  }
}

$("#outcomes-form").addEventListener("submit", (event) => {
  event.preventDefault();
  loadOutcomes();
});

$("#longevity-form").addEventListener("submit", (event) => {
  event.preventDefault();
  loadLongevity();
});

async function loadFormTrend(weeks, day) {
  const target = $("#form-trend-result");
  if (!target) return;
  try {
    const query = new URLSearchParams({ weeks });
    if (day) query.set("date", day);
    const data = await api("/api/form-trend?" + query.toString());
    const rows = (data.forms || []).map((row) => {
      const change = row.change == null ? "—" : (row.change > 0 ? "+" : "") + row.change;
      const trend = row.change > 0 ? "form-trend-up" : row.change < 0 ? "form-trend-down" : "";
      return `
      <tr><td><strong>${esc(row.exercise_id)}</strong>
        <div class="muted">n ${row.current_n}/${row.baseline_n} · ${row.low_current} low</div></td>
      <td>${row.latest_rating}/5 <div class="muted">${esc(row.latest_on)}</div></td>
      <td>${row.current_avg ?? "—"} <span class="muted">/ ${row.baseline_avg ?? "—"}</span></td>
      <td class="${trend}">${change}</td>
      <td><span class="badge ${row.status === "down" ? "warn" : ""}">${esc(row.status)}</span></td></tr>`;
    }).join("");
    target.innerHTML = rows
      ? `<p class="muted">${esc(data.window.weeks)} weeks: ${esc(data.window.current_from)} → ${esc(data.window.current_to)}
         · baseline ${esc(data.window.baseline_from)} → ${esc(data.window.baseline_to)}</p>
         <table class="form-trend-table"><thead><tr><th>Lift</th><th>Latest</th><th>Avg now / base</th>
         <th>Change</th><th>Status</th></tr></thead>
         <tbody>${rows}</tbody></table>
         <p class="muted">Low-form events (≤2) in this window: <strong>${data.low_form_events ?? 0}</strong>
         across ${data.low_form_lifts ?? 0} lift(s). ${esc(data.note)}</p>`
      : `<p class="empty">No form ratings in this window.</p>`;
  } catch (error) {
    target.innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
}

async function loadProspective(weeks, day) {
  const target = $("#prospective-result");
  if (!target) return;
  try {
    const query = new URLSearchParams({ weeks });
    if (day) query.set("date", day);
    const data = (await api("/api/prospective?" + query.toString())) || {};
    const period = data.window || {};
    const lifts = (data.strength?.lifts || []).map((lift) => `
      <tr><td>${esc(lift.exercise_id)}</td><td>${esc(lift.status)}</td>
      <td>${lift.baseline_median_e1rm ?? "—"} → ${lift.current_median_e1rm ?? "—"} kg</td>
      <td>${lift.change_pct == null ? "—" : lift.change_pct + "%"}</td>
      <td>${lift.baseline_n}/${lift.current_n}</td></tr>`).join("");
    const flags = (data.flags || []).length
      ? data.flags.map((flag) => `<li><strong>${esc(flag.code)}</strong> — ${esc(flag.detail)}</li>`).join("")
      : "<li class='muted'>none</li>";
    const attendance = data.attendance || {};
    const work = data.work || {};
    const rir = data.rir || {};
    const duration = data.duration || {};
    target.innerHTML = `
      <p class="muted">${esc(period.current_from ?? "unknown")} to ${esc(period.current_to ?? "unknown")}
        · baseline ${esc(period.baseline_from ?? "unknown")} to ${esc(period.baseline_to ?? "unknown")}</p>
      <table><thead><tr><th>Lift</th><th>status</th><th>median e1RM</th><th>change</th><th>n base/current</th></tr></thead>
      <tbody>${lifts || "<tr><td colspan='5' class='muted'>no stable-lift observations</td></tr>"}</tbody></table>
      <p>Attendance: ${attendance.completed ?? "unknown"} / ${attendance.target ?? "unknown"}
        (${attendance.pct ?? "unknown"}%). Work: ${esc(work.status || "unknown")}
        (${work.actual_sets ?? "—"}/${work.planned_sets ?? "—"} sets).
        RIR adherence: ${rir.adherence ?? "unknown"} (${rir.n ?? 0} sets).
        Duration: ${duration.median_min ?? "unknown"} min (${duration.measured_n ?? 0} measured).</p>
      <h3>Review flags</h3><ul class="list">${flags}</ul>
      <p class="muted">${esc(data.note || "")}</p>`;
  } catch (error) {
    target.innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
}

const HEALTH_CAPABILITIES = new Set([
  "get_weekly_review",
  "get_longevity_assessment",
]);
let narrateModelPromise = null;

function narrateModelLabel() {
  // One cache for the page: the disclosure names the configured provider and model.
  if (!narrateModelPromise) {
    narrateModelPromise = api("/api/settings")
      .then((settings) => {
        const llm = settings?.llm || {};
        const provider = llm.provider || "the configured provider";
        const model = llm.model || "the configured model";
        return provider + " / " + model;
      })
      .catch(() => "the configured model");
  }
  return narrateModelPromise;
}

function longevityRelationText(assessment) {
  if (!assessment) {
    return "Assessment unavailable — the server returned no longevity assessment.";
  }
  const last = assessment.last_week;
  if (!last) return "No completed week to assess yet.";
  if (last.gate === "insufficient" || last.relation === "unknown") {
    return "Last week's activity could not be classified well enough to compare with the reference.";
  }
  const minutes = fmt(last.equivalent_minutes, 0);
  if (last.relation === "below") {
    return minutes + " moderate-equivalent minutes last week — "
      + fmt(last.remaining_minutes, 0) + " short of the 150-minute reference.";
  }
  if (last.relation === "above") {
    return minutes + " moderate-equivalent minutes last week — above the 150–300 reference. "
      + "The upper bound is context, not a maximum safe dose.";
  }
  return minutes + " moderate-equivalent minutes last week — within the 150–300 reference.";
}

function longevityVo2maxText(vo2) {
  if (!vo2 || vo2.status === "absent" || vo2.value == null) {
    return "No VO₂max measurement recorded. Missing is not evidence of poor fitness.";
  }
  const parts = [fmt(vo2.value, 1) + " " + (vo2.unit || "ml/kg/min")];
  if (vo2.measured_on) parts.push(vo2.measured_on);
  if (vo2.method) parts.push(vo2.method);
  else if (vo2.source) parts.push(vo2.source);
  parts.push(vo2.status === "stale" ? "stale" : "current");
  return "VO₂max " + parts.join(" · ");
}

async function loadLongevity() {
  const day = $("#longevity-date").value;
  const includeTiz = $("#longevity-tiz").checked;
  const includePatterns = $("#longevity-patterns").checked;
  $("#longevity-summary").innerHTML = "<p class='empty'>Building assessment…</p>";
  $("#longevity-details").innerHTML = "";
  const query = new URLSearchParams({ weeks: "4" });
  if (day) query.set("as_of", day);
  if (includeTiz) query.set("tiz", "1");
  if (includePatterns) query.set("patterns", "1");
  let assessment = null;
  try {
    const payload = await api("/api/cardio/summary?" + query.toString());
    assessment = payload.assessment || null;
  } catch (error) {
    $("#longevity-summary").innerHTML = "<p class='warnbox'>" + esc(error.message) + "</p>";
    return;
  }
  if (!assessment) {
    $("#longevity-summary").innerHTML =
      "<p class='warnbox'>Assessment unavailable — the server returned no longevity assessment.</p>";
    return;
  }
  const last = assessment.last_week;
  const current = assessment.current_week || {};
  const vo2 = assessment.vo2max || {};
  const reference = assessment.reference || {};
  const relation = longevityRelationText(assessment);
  const lastLabel = last
    ? "Completed week · " + esc(last.start) + " to " + esc(last.end)
    : "Completed week · unavailable";
  const lastMinutes = last ? fmt(last.equivalent_minutes, 0) + " min" : "unknown";
  const currentSub = current.days_remaining == null
    ? "progress this week; no completed-week verdict"
    : fmt(current.equivalent_minutes ?? 0, 0) + " min so far · "
      + current.days_remaining + " day(s) remaining"
      + (assessment.sessions_remaining == null ? "" : " · "
        + assessment.sessions_remaining + " session(s) remaining")
      + "; no completed-week verdict";
  const classified = last ? Math.round((last.classified_share || 0) * 100) + "%" : "unknown";
  const unclassified = last ? fmt(last.unclassified_minutes || 0, 0) : "unknown";
  const notes = [relation];
  if (last && last.relation === "below" && last.remaining_minutes != null) {
    notes.push(fmt(last.remaining_minutes, 0) + " additional moderate-equivalent minutes would "
      + "reach the 150-minute reference; this is context, not a prescription.");
  }
  if (last && last.relation === "above") {
    notes.push("Above 300 minutes is reported as above the reference band; the band has no "
      + "maximum safe dose and this is not a warning.");
  }
  if (last && Number(last.unclassified_minutes || 0) > 0) {
    notes.push(fmt(last.unclassified_minutes, 0) + " minutes last week were unclassified and are "
      + "not counted as zero.");
  }
  notes.push("The WHO 150–300 minute band is population context, not an individualized target.");
  $("#longevity-summary").innerHTML =
    "<p class='muted'>As of " + esc(assessment.as_of || day || "today") + "</p>" +
    "<div class='cards'>" +
    "<div class='card'><div class='label'>" + lastLabel + "</div><div class='value'>" +
    lastMinutes + "</div><div class='sub'>" + esc(relation) + "</div></div>" +
    "<div class='card'><div class='label'>Current week</div><div class='value'>" +
    fmt(current.equivalent_minutes ?? 0, 0) + " min</div><div class='sub'>" +
    esc(currentSub) + "</div></div>" +
    "<div class='card'><div class='label'>Classification</div><div class='value'>" +
    classified + "</div><div class='sub'>" + unclassified +
    " min unclassified</div></div>" +
    "<div class='card'><div class='label'>VO₂max</div><div class='value'>" +
    (vo2.value == null ? "unknown" : fmt(vo2.value, 1)) + "</div><div class='sub'>" +
    esc(longevityVo2maxText(vo2)) + "</div></div></div>" +
    "<h3>What the assessment says</h3><ul class='list'>" +
    notes.map((x) => "<li>" + esc(x) + "</li>").join("") + "</ul>" +
    "<p class='muted'>Reference " + fmt(reference.min_minutes ?? 150, 0) + "–" +
    fmt(reference.max_minutes ?? 300, 0) + " moderate-equivalent minutes per week. " +
    esc(reference.role || "context, not a target") + ".</p>";
  $("#longevity-narrative")?.remove();
  const narrativeHost = document.createElement("div");
  narrativeHost.id = "longevity-narrative";
  const modelLabel = await narrateModelLabel();
  narrativeHost.innerHTML = "<p>" + esc(relation) + "</p>" +
    "<p class='muted'>Writing the summary sends the assessment facts above to " +
    esc(modelLabel) + " over the network. The deterministic facts stay available without it.</p>" +
    "<label class='check'><input type='checkbox' id='longevity-narrative-consent'> " +
    "I understand and want to send these health facts.</label>" +
    "<div class='form-row'><button id='longevity-write' type='button' disabled>" +
    "Write the summary</button></div>" +
    "<p id='longevity-narrative-text' class='muted'></p>";
  $("#longevity-summary").appendChild(narrativeHost);
  const consent = document.querySelector("#longevity-narrative-consent");
  const write = document.querySelector("#longevity-write");
  const text = document.querySelector("#longevity-narrative-text");
  consent.addEventListener("change", () => { write.disabled = !consent.checked; });
  write.addEventListener("click", async () => {
    if (!consent.checked) {
      text.textContent = "Confirm the health-data disclosure before writing the summary.";
      return;
    }
    text.textContent = "Writing…";
    write.disabled = true;
    try {
      const payload = {
        include_time_in_zone: includeTiz,
        include_patterns: includePatterns,
      };
      if (day) payload.as_of = day;
      const result = await api("/api/intelligence/narrate", {
        method: "POST",
        body: JSON.stringify({
          capability: "get_longevity_assessment",
          payload: payload,
          health_consent: true,
        }),
      });
      const parts = [result.headline].concat(result.observations || []).filter(Boolean);
      text.textContent = parts.join(" ")
        + (result.model ? " — written by " + result.model : " — server text");
    } catch (error) {
      text.textContent = "No summary was written: " + error.message
        + ". The numbers above are the assessment.";
    } finally {
      write.disabled = !consent.checked;
    }
  });
  const details = [];
  if (includeTiz) {
    const tiz = assessment.time_in_zone;
    if (!tiz || !tiz.eligible_workouts) {
      details.push("<h3>Time in zone</h3><p class='empty'>No continuity-eligible "
        + "time-in-zone data in this window.</p>");
    } else {
      details.push("<h3>Time in zone</h3><p>" +
        fmt(tiz.minutes?.moderate ?? 0) + " moderate and " +
        fmt(tiz.minutes?.vigorous ?? 0) + " vigorous minutes across " +
        esc(tiz.eligible_workouts) + " eligible workout(s).</p>" +
        "<p class='muted'>" + fmt(tiz.covered_minutes ?? 0) + " of " +
        fmt(tiz.workout_minutes ?? 0) + " workout minutes had usable samples (" +
        Math.round((tiz.temporal_coverage_share || 0) * 100) + "% temporal coverage); " +
        fmt(tiz.unobserved_minutes ?? 0) + " minutes are unobserved. " +
        esc(tiz.method || "") + ".</p>");
    }
  }
  if (includePatterns) {
    const patterns = assessment.patterns;
    const rows = Object.entries(patterns?.per_pattern || {}).map(([key, row]) =>
      "<tr><td>" + esc(key) + "</td><td>" + esc(row.status || "unknown") + "</td><td>" +
      esc(row.short ?? "—") + "</td><td>" + esc(row.headroom_sets ?? 0) + "</td></tr>").join("");
    details.push("<h3>Volume headroom</h3>" +
      (rows ? "<table><thead><tr><th>Pattern</th><th>status</th><th>short</th>" +
        "<th>headroom sets</th></tr></thead><tbody>" + rows + "</tbody></table>"
        : "<p class='empty'>No per-pattern headroom is available.</p>") +
      "<p class='muted'>Training-volume context from the configured budget; it is not a "
      + "strength-preservation claim.</p>");
  }
  $("#longevity-details").innerHTML = details.join("");
}

/* --- prescribe ---------------------------------------------------------- */
$("#prescribe-date").value = today();
$("#prescribe-date").addEventListener("change", () => {
  invalidateStalePrescriptionCache();
  loadDropWindow();
  loadVolumeBudget();
});
$("#prescribe-session-type").addEventListener("change", invalidateStalePrescriptionCache);
const volumeDate = $("#volume-date");
const continuityDate = $("#continuity-date");
const fatigueDate = $("#fatigue-date");
const regimeDate = $("#regime-date");
if (volumeDate && !volumeDate.value) volumeDate.value = $("#prescribe-date").value;
if (continuityDate && !continuityDate.value) continuityDate.value = $("#prescribe-date").value;
if (fatigueDate && !fatigueDate.value) fatigueDate.value = $("#prescribe-date").value;
if (regimeDate && !regimeDate.value) regimeDate.value = $("#prescribe-date").value;
if (volumeDate) volumeDate.addEventListener("change", loadVolume);
if ($("#volume-weeks")) $("#volume-weeks").addEventListener("change", loadVolume);
if ($("#volume-run")) $("#volume-run").addEventListener("click", loadVolume);
if (continuityDate) continuityDate.addEventListener("change", loadContinuity);
if ($("#fatigue-run")) $("#fatigue-run").addEventListener("click", loadFatigue);
if (regimeDate) regimeDate.addEventListener("change", loadRegime);
if ($("#state-e1rm-calibration-run")) $("#state-e1rm-calibration-run").addEventListener("click", function () { loadE1rmPreview("calibration"); });
if ($("#state-e1rm-coverage-run")) $("#state-e1rm-coverage-run").addEventListener("click", function () { loadE1rmPreview("coverage"); });

/* The server owns the competition-window rule. Ask it whether the confirmation applies, rather
   than duplicating the date arithmetic in the browser; hide the control when it is inert and
   never send a stale true after it disappears. */
let dropWindowRequest = 0;
async function loadDropWindow() {
  const date = $("#prescribe-date")?.value;
  const request = ++dropWindowRequest;
  let result = {applies: false};
  if (date) {
    try {
      result = await api("/api/settings/drop/window?date=" + encodeURIComponent(date));
    } catch (error) {
      result = {applies: false};
    }
  }
  if (request !== dropWindowRequest) return;
  window.__dropWindow = result;
  updateDropConfirmVisibility();
}

function updateDropConfirmVisibility() {
  const wrap = $("#prescribe-drop-confirm-wrap");
  const input = $("#prescribe-drop-confirm");
  if (!wrap || !input) return;
  const show = Boolean(window.__dropWindow?.applies);
  wrap.hidden = !show;
  input.disabled = !show;
  if (!show) input.checked = false;
}

function syncMinimumSession() {
  const on = $("#prescribe-minimum").checked;
  $("#prescribe-minimum-options").hidden = !on;
  $("#prescribe-target").disabled = !on;
  const accessoriesOnly = $("#prescribe-accessories-only").checked;
  $("#prescribe-minimum-main").disabled = !on || accessoriesOnly;
  $("#prescribe-accessories-only").disabled = !on;
  const sessionSelect = $("#prescribe-session-type");
  if (!sessionSelect.value) sessionSelect.value = "auto";
  if (on && accessoriesOnly) {
    sessionSelect.dataset.previous = sessionSelect.value;
    sessionSelect.value = "accessory";
    sessionSelect.disabled = true;
  } else {
    sessionSelect.disabled = false;
    if (sessionSelect.dataset.previous !== undefined) {
      sessionSelect.value = sessionSelect.dataset.previous;
      delete sessionSelect.dataset.previous;
    }
  }
  if (!on) {
    $("#prescribe-minimum-main").checked = false;
    $("#prescribe-accessories-only").checked = false;
  }
}
$("#prescribe-minimum").addEventListener("change", syncMinimumSession);
$("#prescribe-accessories-only").addEventListener("change", syncMinimumSession);

function populateThrottlePatterns(patterns) {
  const select = $("#prescribe-throttle-pattern");
  if (!select) return;
  const values = [...new Set((patterns || []).map((pattern) =>
    typeof pattern === "string" ? pattern : pattern?.value
  ).filter(Boolean))];
  const chosen = new Set([...select.selectedOptions].map((option) => option.value));
  const mainSelected = !chosen.size || chosen.has("");
  select.innerHTML = `<option value=""${mainSelected ? " selected" : ""}>All lifts (main work)</option>`
    + values.map((value) =>
      `<option value="${esc(value)}"${chosen.has(value) ? " selected" : ""}>${esc(value)}</option>`
    ).join("");
  if (!select.selectedOptions.length) select.options[0].selected = true;
  select.dataset.loaded = "1";
}

async function loadThrottlePatterns() {
  const select = $("#prescribe-throttle-pattern");
  if (!select || select.dataset.loaded === "1") return;
  const cached = window.__exerciseCatalog?.patterns;
  if (cached && cached.length) {
    populateThrottlePatterns(cached);
    return;
  }
  try {
    const data = await api("/api/options");
    populateThrottlePatterns(data.patterns || []);
  } catch (error) {
    // Keep the "all lifts" option; the server still reports no-match for an empty scope.
  }
}

function syncTechniqueThrottle() {
  $("#prescribe-throttle-pattern-wrap").hidden = !$("#prescribe-technique").checked;
}

$("#prescribe-technique").addEventListener("change", () => {
  syncTechniqueThrottle();
  if ($("#prescribe-technique").checked) loadThrottlePatterns();
});
$("#prescribe-throttle-pattern").addEventListener("change", (event) => {
  if (!event.currentTarget.selectedOptions.length) event.currentTarget.options[0].selected = true;
});
syncMinimumSession();

let prescribeBusy = false;
let prescribeQueued = false;

$("#prescribe-apply-selection").addEventListener("change", () => {
  const confirmWrap = $("#prescribe-selection-confirm-wrap");
  const on = $("#prescribe-apply-selection").checked;
  confirmWrap.hidden = !on;
  if (!on) {
    $("#prescribe-selection-confirm").checked = false;
  }
  if (prescribeBusy) prescribeQueued = true;
});
$("#prescribe-selection-confirm").addEventListener("change", () => {
  if (prescribeBusy) prescribeQueued = true;
});

async function syncSessionTargetBlocker() {
  const blocker = $("#workflow-session-target-blocker");
  const button = $("#prescribe-form button[type='submit']");
  if (!blocker || !button) return;
  try {
    const data = await api("/api/overview");
    const value = data?.profile?.max_session_minutes;
    const missing = value == null || Number(value) <= 0;
    blocker.hidden = !missing;
    button.disabled = missing;
  } catch (error) {
    // The server remains authoritative; do not hide Build on a transient read.
  }
}

let applySelectionNoteDefault = null;

function syncPrescribeSelectionControl(profile) {
  const apply = $("#prescribe-apply-selection");
  const confirm = $("#prescribe-selection-confirm");
  const confirmWrap = $("#prescribe-selection-confirm-wrap");
  const note = $("#prescribe-apply-selection-note");
  if (!apply || !note) return;
  if (applySelectionNoteDefault === null) {
    applySelectionNoteDefault = note.innerHTML;
  }
  // The resolver assigns every slot itself; the engine rejects the fixed-template
  // selection flags. Disable the control rather than letting the request fail.
  const resolverOn = Boolean((profile.resolved || {})["resolver.enabled"]);
  apply.disabled = resolverOn;
  if (resolverOn) {
    apply.checked = false;
    if (confirm) {
      confirm.checked = false;
      confirm.disabled = true;
    }
    if (confirmWrap) confirmWrap.hidden = true;
    note.textContent =
      "Resolver owns exercise selection; Apply selection is unavailable while resolver mode is enabled.";
    note.className = "muted";
  } else {
    if (confirm) confirm.disabled = false;
    note.innerHTML = applySelectionNoteDefault;
    note.className = "muted";
  }
}

async function syncPrescribeTopSet() {
  const select = $("#prescribe-top-set");
  const note = $("#prescribe-top-set-note");
  if (!select || !note) return;
  try {
    const profile = await api("/api/settings/profile");
    syncPrescribeSelectionControl(profile);
    const mode = (profile.resolved || {})["resolver.top_set.mode"] || "off";
    const labels = { off: "straight sets", preferred: "preferred", required: "required" };
    select.disabled = false;
    note.textContent =
      "Optional main-lift structure. Profile default: " + (labels[mode] || mode) +
      "; a choice here overrides it for this request. Applies to fixed and resolver-generated sessions.";
    note.className = "muted";
  } catch (error) {
    // Do not hide the control on a transient settings read; the server remains authoritative
    // and will return the explicit top-set rejection if the setting is off.
    note.textContent = "Could not read the top-set setting: " + error.message;
    note.className = "muted warnbox";
  }
}

let lastPrescribePayload = null;
let pendingScheduledDeloadDecision = null;

async function requestPrescription(payload, message = "Building…") {
  const box = $("#prescribe-result");
  const started = await api("/api/prescribe/jobs", {
    method: "POST", body: JSON.stringify(payload),
  });
  const startedAt = Date.now();
  let job = started;
  while (job.status === "running") {
    if (box) {
      const seconds = Math.max(0, Math.round((Date.now() - startedAt) / 1000));
      box.innerHTML = "<p class='empty'>" + esc(message) + " " + seconds + "s</p>";
    }
    await new Promise((resolve) => setTimeout(resolve, 1000));
    try {
      job = await api("/api/prescribe/jobs/" + encodeURIComponent(job.job_id));
    } catch (error) {
      throw new Error("prescription build was lost: " + error.message);
    }
  }
  if (job.status === "error") throw new Error(job.error || "prescription build failed");
  if (!job.result) throw new Error("prescription build returned no result");
  return job.result;
}

$("#prescribe-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (prescribeBusy) {
    prescribeQueued = true;
    return;
  }
  prescribeBusy = true;
  const date = $("#prescribe-date").value;
  const sessionType = $("#prescribe-session-type").value;
  $("#prescribe-result").innerHTML = "<p class='empty'>Building…</p>";
  const applySelection = $("#prescribe-apply-selection").checked;
  const selectionConfirmed = applySelection && $("#prescribe-selection-confirm").checked;
  const scoreReady = window.__workflowReadinessData?.score?.status === "ready";
  const topSetValue = $("#prescribe-top-set").value;
  pendingScheduledDeloadDecision = null;
  lastPrescribePayload = {
    date, session_type: sessionType,
    top_set_intent: topSetValue || null,
    apply_selection: applySelection,
    selection_confirmed: selectionConfirmed,
    minimum_session: $("#prescribe-minimum").checked,
    target_minutes: Number($("#prescribe-target").value),
    minimum_include_main: $("#prescribe-minimum-main").checked,
    minimum_accessories_only: $("#prescribe-accessories-only").checked,
    technique_throttle: $("#prescribe-technique").checked,
    technique_throttle_pattern: [...$("#prescribe-throttle-pattern").selectedOptions]
      .map((option) => option.value),
    drop_confirmed: $("#prescribe-drop-confirm").checked,
  };
  try {
    const data = await requestPrescription(lastPrescribePayload, "Building…");
    if (!prescribeQueued) renderPrescription(data);
  } catch (error) {
    if (!prescribeQueued) {
      $("#prescribe-result").innerHTML = `<div class="panel warnbox">${esc(error.message)}</div>`;
    }
  } finally {
    prescribeBusy = false;
    if (prescribeQueued) {
      prescribeQueued = false;
      $("#prescribe-form").requestSubmit();
    }
  }
});

async function recordCompensationE1rm(exerciseId) {
  const kg = Number($("#comp-e1rm-kg")?.value);
  if (!(kg > 0)) {
    $("#comp-e1rm-msg").textContent = "Enter a positive e1RM.";
    return;
  }
  try {
    await api("/api/state/e1rm", {
      method: "POST",
      body: JSON.stringify({
        exercise_id: exerciseId,
        e1rm_kg: kg,
        effective_from: lastPrescribePayload?.date || today(),
        reason: "compensation slot",
      }),
    });
    $("#comp-e1rm-msg").textContent = "Saved; rebuilding...";
    $("#prescribe-form").requestSubmit();
  } catch (error) {
    $("#comp-e1rm-msg").textContent = error.message;
  }
}

function postponeDefault() {
  const date = new Date();
  date.setDate(date.getDate() + 7);
  // Local calendar day: a UTC slice shifts the date west of UTC, and the picker is local.
  return formatLocalDate(date);
}

/* Move the scheduled deload week; unlike defer this re-anchors the cycle. */
async function postponeStandingDeload(dataset) {
  const input = document.getElementById("deload-postpone-date");
  const until = input ? input.value : "";
  if (!until) return;
  try {
    await api("/api/deload/postpone", {
      method: "POST",
      body: JSON.stringify({
        event_id: dataset.eventId,
        postponed_until: until,
        operation_id: (typeof crypto !== "undefined" && crypto.randomUUID)
          ? crypto.randomUUID().toLowerCase()
          : "postpone-" + Date.now() + "-" + Math.random().toString(36).slice(2),
      }),
    });
  } catch (error) {
    const target = document.getElementById("today-priorities");
    if (target) {
      target.innerHTML = "<div class='warnbox'>" + esc(error.message) + "</div>";
    }
    return;
  }
  await loadOverview();
}

/* Decide from the standing card, without building a prescription first. */
async function decideStandingDeload(dataset) {
  const decision = dataset.decision;
  if (!["accept", "defer", "dismiss"].includes(decision)) return;
  const payload = {
    event_id: dataset.eventId,
    decision: decision,
    expected_decision_id: dataset.decisionId ? Number(dataset.decisionId) : null,
    operation_id: (typeof crypto !== "undefined" && crypto.randomUUID)
      ? crypto.randomUUID().toLowerCase()
      : "deload-" + Date.now() + "-" + Math.random().toString(36).slice(2),
  };
  try {
    await api("/api/deload/decision", {
      method: "POST", body: JSON.stringify(payload),
    });
  } catch (error) {
    const target = document.getElementById("today-priorities");
    if (target) {
      target.innerHTML = "<div class='warnbox'>" + esc(error.message) + "</div>";
    }
    return;
  }
  await loadOverview();
}

async function applyScheduledDeloadDecision(decision) {
  const event = window.__lastPrescription?.scheduled_deload;
  if (!lastPrescribePayload || !event?.event_id ||
      !["accept", "defer", "dismiss"].includes(decision)) return;
  if (pendingScheduledDeloadDecision &&
      (pendingScheduledDeloadDecision.eventId !== event.event_id ||
       pendingScheduledDeloadDecision.decision !== decision)) {
    $("#prescribe-result").innerHTML =
      "<div class='panel warnbox'>Retry the previous deload choice before choosing another option.</div>";
    return;
  }
  if (!pendingScheduledDeloadDecision) {
    pendingScheduledDeloadDecision = {
      eventId: event.event_id,
      decision,
      operationId: typeof crypto !== "undefined" && crypto.randomUUID
        ? crypto.randomUUID().toLowerCase()
        : `deload-${Date.now()}-${Math.random().toString(36).slice(2)}`,
    };
  }
  const choice = pendingScheduledDeloadDecision;
  const payload = {
    ...lastPrescribePayload,
    scheduled_deload_decision: {
      event_id: choice.eventId,
      decision: choice.decision,
      expected_decision_id: event.decision_id ?? null,
      operation_id: choice.operationId,
    },
  };
  $("#prescribe-result").innerHTML = "<p class='empty'>Saving deload decision…</p>";
  try {
    const data = await requestPrescription(payload, "Saving decision…");
    pendingScheduledDeloadDecision = null;
    renderPrescription(data);
  } catch (error) {
    $("#prescribe-result").innerHTML =
      `<div class="panel warnbox">${esc(error.message)}. Retry the same choice to safely resume.</div>`;
  }
}

function volumePanelHtml(panel, label = "Weekly volume") {
  if (!panel || panel.target == null) return "";
  const groups = Object.entries(panel.groups || {}).filter(([, row]) => Number(row.target) > 0)
    .map(([key, row]) => "<tr><td>" + esc(key) + "</td><td>" + fmt(row.completed, 1) +
      "</td><td>" + fmt(row.after, 1) + "</td><td>" + fmt(row.target, 1) +
      "</td><td>" + fmt(row.remaining, 1) + "</td></tr>").join("");
  const warn = panel.high_band_reached || panel.feasibility?.reachable === false
    ? "<p class='warnbox'>" + (panel.high_band_reached ? "Week is at or above the high band." : "") +
      (panel.feasibility?.reachable === false ? " Target may be unreachable with the remaining sessions." : "") + "</p>"
    : "";
  return "<div class='panel' style='margin-top:1rem'><div class='panel-head'><h3>" +
    esc(label) + "</h3><span class='badge " + (panel.high_band_reached ? "warn" : "") + "'>" +
    fmt(panel.after, 1) + " / " + fmt(panel.target, 1) + " sets</span></div>" +
    "<p class='muted'>" + fmt(panel.completed, 1) + " completed before this session · " +
    fmt(panel.remaining, 1) + " remaining · sessions " + panel.sessions_done + "/" +
    panel.sessions_target + " · high band " + fmt(panel.band?.high, 1) + ".</p>" +
    warn + (groups ? "<div class='table-scroll'><table><thead><tr><th>Group</th><th>Done</th><th>After</th><th>Target</th><th>Remaining</th></tr></thead><tbody>" + groups + "</tbody></table></div>" : "") +
    "</div>";
}

function setGroupsHtml(item) {
  if (!item.set_groups || !item.set_groups.length) return "";
  // Order is the only identity: one unlabelled row per planned group, in order
  // (DEC-RESOLVER-18/23).
  return '<ul class="workout-set-groups muted">' + item.set_groups.map(function (group) {
    return "<li>" + Number(group.sets || 0) + " × " + group.reps_low + "–" + group.reps_high +
      " @ " + (group.load_kg == null ? "load unknown" : fmt(group.load_kg) + " kg") +
      (group.rir_target == null ? "" : " · RIR " + group.rir_target) + "</li>";
  }).join("") + "</ul>";
}

function cachePrescription(plan) {
  if (window.PrescriptionCache) {
    window.PrescriptionCache.save(localStorage, plan, Date.now());
  }
}

function clearCachedPrescription() {
  if (window.PrescriptionCache) window.PrescriptionCache.clear(localStorage);
}

function readCachedPrescription() {
  return window.PrescriptionCache
    ? window.PrescriptionCache.read(localStorage, Date.now()) : null;
}

function restoreCachedPrescription() {
  if (window.__lastPrescription) return true;
  var cached = readCachedPrescription();
  if (!cached) return false;
  if (window.PrescriptionCache &&
      window.PrescriptionCache.selectionDiffers(cached.plan, currentPrescribeSelection())) {
    // The plan belongs to another date/session selection; it is not a valid restore target.
    clearCachedPrescription();
    return false;
  }
  renderPrescription(cached.plan, { fromCache: true, savedAt: cached.saved_at });
  // A restored plan is a preview, not a new build: show it immediately.
  var preview = $("#workflow-preview");
  var content = $("#workflow-preview-content");
  if (preview && content) {
    preview.classList.remove("locked");
    content.hidden = false;
    updateWorkflowStep();
  }
  return true;
}

async function loadSharedWorkoutPlan() {
  let data;
  try {
    data = await api("/api/plan/current");
  } catch (error) {
    return false;
  }
  if (!data || !data.shared) return false;
  if (!data.plan) {
    clearCachedPrescription();
    window.__lastPrescription = null;
    window.__prescriptionFromCache = false;
    var result = $("#prescribe-result");
    if (result) result.innerHTML = "";
    if (typeof loadActiveWorkout === "function") loadActiveWorkout();
    return true;
  }
  const plan = Object.assign({}, data.plan, {
    issued_plan_id: data.issued_plan_id,
    execution_id: data.execution_id,
  });
  window.__lastPrescription = plan;
  window.__prescriptionFromCache = false;
  renderPrescription(plan);
  var preview = $("#workflow-preview");
  var content = $("#workflow-preview-content");
  if (preview && content) {
    preview.classList.remove("locked");
    content.hidden = false;
    updateWorkflowStep();
  }
  return true;
}

function currentPrescribeSelection() {
  var date = $("#prescribe-date") ? $("#prescribe-date").value : "";
  var type = $("#prescribe-session-type") ? $("#prescribe-session-type").value : "auto";
  return { date: date, session_type: type || "auto" };
}

function invalidateStalePrescriptionCache() {
  var cached = readCachedPrescription();
  if (!cached) return;
  if (!window.PrescriptionCache ||
      !window.PrescriptionCache.selectionDiffers(cached.plan, currentPrescribeSelection())) {
    return;
  }
  clearCachedPrescription();
  window.__lastPrescription = null;
  window.__prescriptionFromCache = false;
  $("#prescribe-result").innerHTML = "";
}

function cachedPrescriptionNotice(plan, savedAt) {
  var when = savedAt ? new Date(savedAt).toLocaleString() : "recently";
  var current = currentPrescribeSelection();
  var differs = window.PrescriptionCache
    ? window.PrescriptionCache.selectionDiffers(plan, current) : false;
  var currentType = current.session_type === "auto"
    ? "Auto (rolling)" : sessionLabel(current.session_type);
  return '<div class="warnbox"><strong>Cached prescription restored.</strong> Saved ' +
    esc(when) + '.<br><strong>Cached plan:</strong> ' + esc(plan.for_date) + ' · ' +
    esc(sessionLabel(plan.session_type || "unknown")) + '.<br><strong>Current form:</strong> ' +
    esc(current.date || "no date") + ' · ' + esc(currentType) + '. ' +
    (differs
      ? 'This cached plan is not the current form selection. Rebuild the prescription to use the form, or explicitly start the cached plan below.'
      : 'This cached plan matches the current form selection.') +
    ' Held in this browser until you discard it or start the workout. ' +
    '<button class="ghost" type="button" data-action="discard-cached-prescription">Discard</button></div>';
}

function renderPrescription(p, options = {}) {
  window.__lastPrescription = p;
  window.__prescriptionFromCache = Boolean(options.fromCache);
  if (!options.fromCache) cachePrescription(p);
  const cachedBox = options.fromCache
    ? cachedPrescriptionNotice(p, options.savedAt) : "";
  const sessionTime = p.notes?.session_time || {};
  const timeLine = sessionTime.estimated_minutes == null ? "" :
    '<p class="muted"><strong>Estimated session time:</strong> ~' +
    fmt(sessionTime.estimated_minutes) + ' min <span class="muted">(target ' +
    fmt(sessionTime.planned_minutes) + ' min; planning estimate; excludes transitions and ' +
    'idle time)</span></p>';
  const timeFit = p.notes?.time_fit || {};
  let timeFitBox = "";
  if (timeFit.status === "applied" || timeFit.status === "partial") {
    const parts = [];
    if (timeFit.trimmed_accessory_sets) {
      parts.push(timeFit.trimmed_accessory_sets + " accessory set(s)");
    }
    if (timeFit.trimmed_essential_sets) {
      parts.push(timeFit.trimmed_essential_sets + " main-lift set(s)");
    }
    if ((timeFit.removed_exercises || []).length) {
      parts.push("removed " + timeFit.removed_exercises.map(esc).join(", "));
    }
    timeFitBox = '<p class="' + (timeFit.status === "partial" ? "warnbox" : "muted") +
      '"><strong>Time fit (MOD-TIME-001)</strong> — ' + esc(timeFit.reason) +
      (parts.length ? '; ' + esc(parts.join("; ")) : "") +
      '. Load and RIR unchanged.</p>';
  }
  const stress = p.notes?.recent_stress || {};
  const liftReady = p.notes?.per_lift_adjustment || {};
  const rows = p.items.map((item) => {
    const st = stress[item.exercise_id];
    const lr = liftReady[item.exercise_id];
    const readyCell = lr
      ? `<span class="badge ${lr.triggered ? "bad" : ""}">${lr.triggered ? "step down" : "neutral"}</span>
         <div class="muted">${lr.adjustment > 0 ? "+" : ""}${lr.adjustment}</div>`
      : "<span class='muted'>—</span>";
    const stressCell = st
      ? `<span class="badge ${st.status === "high" ? "bad" : ""}">${esc(st.status)}</span>
         <div class="muted">${st.decayed_sets} sets · ${st.last_hours}h</div>`
      : "<span class='muted'>—</span>";
    return `<tr>
    <td><strong>${esc(item.exercise_id)}</strong>${item.essential ? ' <span class="badge">essential</span>' : ""}
      ${item.unknown_load_reason ? '<div class="muted">' + esc(item.unknown_load_reason) + "</div>" : ""}
      ${item.warmup && item.warmup.length ? '<div class="muted">warm-up: ' + item.warmup.map((w) => `${Math.round(w.percent * 100)}% × ${w.reps} @ ${fmt(w.load_kg)} kg`).join(" · ") + "</div>" : ""}
      ${setGroupsHtml(item)}
      ${vbtTargetDetails(item)}</td>
    <td>${item.sets}</td><td>${item.reps_low}–${item.reps_high}</td>
    <td>${fmt(item.load_kg)}</td><td>${item.effort_model === "quality"
      ? `quality stop<div class="muted">${esc(item.quality_stop || "")}</div>`
      : item.rir_target}</td>
    <td>${stressCell}</td>
    <td>${readyCell}</td>
    <td>${item.e1rm_source_sets == null ? "—" : item.e1rm_source_sets}</td>
    <td class="muted">${esc(item.refs.slice(-2).join(", "))}</td></tr>`;
  }).join("");
  const warnings = p.warnings.length
    ? '<div class="warnbox"><strong>Warnings</strong><ul class="list">' +
      p.warnings.map((w) => "<li>" + esc(w) + "</li>").join("") + "</ul></div>" : "";
  // A stored constraint that refuses an item is why the plan cannot start; say so where the
  // athlete reads the plan, not only when the start button fails.
  const constraintIssues = (p.issues || []).filter((issue) => issue.startsWith("CONSTRAINT_VETO:"));
  const constraintBox = constraintIssues.length
    ? '<div class="warnbox"><strong>A recorded constraint blocks this plan.</strong><ul class="list">' +
      constraintIssues.map((issue) => {
        const [, exercise, ...reason] = issue.split(":");
        return "<li><code>" + esc(exercise) + "</code> — " + esc(reason.join(":")) + "</li>";
      }).join("") + "</ul>Resolve or retire the constraint in Athlete state before starting.</div>"
    : "";
  const pendingRatings = p.notes?.resolver?.pending_ratings || [];
  const pendingBox = pendingRatings.length
    ? '<div class="warnbox"><strong>Suitability ratings needed.</strong> Rate ' +
      pendingRatings.map((item) => '<code>' + esc(item) + '</code>').join(', ') +
      ' in Settings → Resolver preview, then rebuild. Start is blocked until then.</div>'
    : "";
  const volumeBox = p.notes?.volume_budget?.enabled
    ? volumePanelHtml(p.notes?.volume_panel) : "";
  const comp = p.notes?.compensation || {};
  const compSelected = comp.status === "refused" ? comp.selection?.selected : null;
  const compBox = compSelected
    ? `<div class="warnbox"><strong>Compensation needs an e1RM</strong>
       <p>${esc(comp.reason || "No usable e1RM")} for <code>${esc(compSelected.exercise_id)}</code>.</p>
       <label>e1RM (kg)<input id="comp-e1rm-kg" type="number" step="0.5" min="0"></label>
       <button type="button" class="primary" data-action="comp-e1rm" data-exercise-id="${esc(compSelected.exercise_id)}">Save e1RM and rebuild</button>
       <span id="comp-e1rm-msg" class="muted"></span></div>`
    : "";
  const selection = p.notes?.selection;
  const selectionSuggestions = (selection?.slots || []).filter(
    (s) => s.trigger && s.trigger !== "none" && s.changed
  );
  const selectionBox = (selection?.applied
    ? `<p class="muted">Selection applied (deterministic); substituted slots are cited as <code>MOD-SELECT-001</code>.</p>`
    : selection?.slots?.some((s) => s.blocked_reason)
      ? `<p class="warnbox">Selection skipped: ${esc(selection.slots.filter((s) => s.blocked_reason).map((s) => s.slot_id + " (" + s.blocked_reason + ")").join("; "))}</p>`
      : selectionSuggestions.length
        ? `<p class="warnbox">Substitution suggested: ${esc(selectionSuggestions.map((s) => s.slot_id + " → " + s.suggested + " (" + s.trigger + ")").join("; "))}. Use the selection panel to apply explicitly.</p>`
        : "");
  const signal = p.notes?.injury_signal;
  const signalBox = signal ? `<p class="muted">Injury signal: <strong>${esc(signal.status)}</strong>
    — ${esc(signal.summary)}</p>` : "";
  const cadence = p.notes?.test_cadence;
  const cadenceBox = cadence?.enabled ? `<p class="muted">Strength test:
    <strong>${esc(cadence.due ? "due" : "not due")}</strong>
    — ${esc(cadence.next_scheme)} by ${esc(cadence.next_due)}. ${esc(cadence.reason)}</p>` : "";
  const vbtNoteBox = vbtPrescriptionNote(p.notes?.vbt);
  const topSet = p.top_set || p.notes?.top_set;
  const topSetApplied = topSet?.status === "applied";
  const topSetBox = topSet?.reason && topSet.reason_code !== "intent_off"
    ? `<p class="muted"><strong>${topSetApplied ? "Top set" : "Top set not applied"}${
        topSet.status ? " [" + esc(topSet.status) + "]" : ""
      }:</strong> ${esc(topSet.reason)}</p>`
    : "";
  const deload = p.notes?.deload;
  const deloadBox = deload ? `<p class="warnbox"><strong>Deload (${esc(deload.trigger)})</strong>
    — ${esc(deload.reason)}. Sets -${deload.set_reduction}, load
    ${Math.round(deload.load_multiplier * 100)}%, RIR +${deload.rir_add}.
    <span class="muted">Policy heuristic; comparative evidence is weak.</span></p>` : "";
  const spinal = p.notes?.spinal_cap;
  const spinalBox = spinal ? `<p class="muted">Weekly spinal cost:
    <strong>${fmt(spinal.cost, 1)} / ${fmt(spinal.cap, 1)}</strong>
    ${spinal.at_cap ? "· at cap, no headroom" : spinal.over_cap ? "· over cap" : `· ${fmt(spinal.headroom, 1)} headroom`}.
    Ordinal exposure guard, not a measured injury threshold.</p>` : "";
  const minimum = p.notes?.minimum_session;
  const minimumBox = minimum ? `<p class="warnbox"><strong>Minimum session</strong>
    — ${esc(minimum.status)}: ${esc(minimum.reason)}.
    ${minimum.accessories_only ? "Accessories only: main-lift work omitted." : ""}
    ${minimum.removed_sets ? `Removed ${minimum.removed_sets} set(s).` : ""}
    ${minimum.removed_exercises?.length ? `Removed exercises: ${esc(minimum.removed_exercises.join(", "))}.` : ""}
    ${minimum.retained_patterns?.length ? `Retained patterns: ${esc(minimum.retained_patterns.join(", "))}.` : ""}
    Load and RIR unchanged. Heuristic, not a validated minimum dose.</p>` : "";
  const suggestion = p.notes?.deload_suggestion;
  const scheduledEvent = p.scheduled_deload;
  const decisionControls = suggestion?.trigger === "scheduled" && scheduledEvent?.event_id
    ? `<div class="grid-fields">
      <button type="button" data-action="scheduled-deload-decision" data-decision="accept">Accept scheduled deload</button>
      <button type="button" data-action="scheduled-deload-decision" data-decision="defer">Defer one prescription</button>
      <button type="button" data-action="scheduled-deload-decision" data-decision="dismiss">Dismiss for this block</button>
    </div>
    <p class="muted">Defer skips the deload on the prescription you issue now and asks again at the next eligible prescription. Dismiss closes this scheduled block.</p>`
    : "";
  const decisionLabel = scheduledEvent?.decision_label
    ? ` <span class="muted">(${esc(scheduledEvent.decision_label)})</span>` : "";
  const suggestionBox = suggestion ? `<div class="warnbox"><strong>Deload suggested</strong>
    — ${esc(suggestion.reason)}.${decisionLabel}<br>${decisionControls}</div>` : "";
  const cards = p.items.map((item) => {
    const st = stress[item.exercise_id];
    const lr = liftReady[item.exercise_id];
    const effort = item.effort_model === "quality"
      ? `quality stop${item.quality_stop ? " · " + esc(item.quality_stop) : ""}`
      : `RIR ${item.rir_target == null ? "—" : item.rir_target}`;
    return `<article class="prescription-card">
      <div class="prescription-card-head"><strong>${esc(item.exercise_id)}</strong>
        ${item.essential ? '<span class="badge">essential</span>' : ""}</div>
      <p class="prescription-dose">${item.sets} × ${item.reps_low}–${item.reps_high} @ ${fmt(item.load_kg)} kg</p>
      <p class="muted">${effort}${item.e1rm_source_sets == null ? "" : " · e1RM n " + item.e1rm_source_sets}</p>
      ${st ? `<p class="muted">stress: ${esc(st.status)} · ${st.decayed_sets} sets · ${st.last_hours}h</p>` : ""}
      ${lr ? `<p class="muted">per-lift adjustment: ${esc(lr.status)} · ${lr.score}</p>` : ""}
      ${item.unknown_load_reason ? `<p class="muted">${esc(item.unknown_load_reason)}</p>` : ""}
      ${item.warmup && item.warmup.length ? `<p class="muted">warm-up: ${item.warmup.map((w) => `${Math.round(w.percent * 100)}% × ${w.reps} @ ${fmt(w.load_kg)} kg`).join(" · ")}</p>` : ""}
      ${setGroupsHtml(item)}
      ${vbtTargetDetails(item)}
      <p class="muted">${esc(item.refs.slice(-2).join(", "))}</p>
    </article>`;
  }).join("");
  const cachedStart = Boolean(options.fromCache);
  const startLabel = cachedStart
    ? `Start cached plan (${esc(p.for_date)})` : "Start workout";
  const startHint = cachedStart
    ? "Starts this cached plan, not the current form selection; a confirmation follows."
    : p.executable
      ? "Freezes this plan and opens the start form."
      : "This plan has unresolved loads. Start it and enter the actual load for each flagged set.";
  const startCanOpen = !pendingRatings.length;
  const startAction = `<div class="form-row">
      ${startCanOpen
        ? `<button class="primary" type="button" data-action="open-workout-start">${startLabel}</button>`
        : `<button class="primary" type="button" disabled>${startLabel}</button>`}
      <span class="muted">${startCanOpen
        ? startHint
        : "Rate the suggested exercises in Settings → Resolver preview first."}</span>
    </div>`;
  $("#prescribe-result").innerHTML = `<div class="panel">
    ${cachedBox}
    <div class="panel-head"><h2>${esc(p.for_date)} · ${esc(p.session_label || sessionLabel(p.session_type || "unknown"))}</h2>
      <span class="badge ${p.executable ? "" : "bad"}">${p.executable ? "executable" : "needs input"}</span></div>
    ${timeLine}${timeFitBox}${constraintBox}${vbtNoteBox}${volumeBox}${compBox}${topSetBox}${pendingBox}${warnings}${spinalBox}${minimumBox}${deloadBox}${suggestionBox}${selectionBox}${signalBox}${cadenceBox}
    <div class="table-scroll desktop-table"><table><thead><tr><th>Exercise</th><th>Sets</th><th>Reps</th><th>kg</th><th>RIR</th><th>recent stress</th><th>per-lift adj.</th><th>e1RM n</th><th>refs</th></tr></thead>
    <tbody>${rows}</tbody></table></div>
    <div class="mobile-cards prescription-cards">${cards}</div>
    ${startAction}
    <p class="muted">Loads are solved from estimated e1RM, not a measured maximum; treat the kg as a starting estimate.</p>
    <details><summary class="muted">notes (JSON)</summary><pre>${esc(JSON.stringify(p.notes, null, 2))}</pre></details>
  </div>`;
  loadPhonePlans();
}

/* --- review ------------------------------------------------------------- */
async function fillSessionSelect() {
  const select = $("#review-session");
  if (!window.__overview && document.querySelector("#view-review")?.classList.contains("active")) {
    try {
      window.__overview = await api("/api/overview");
    } catch (error) {
      select.innerHTML = "<option value=''>could not load sessions</option>";
      return;
    }
  }
  const sessions = window.__overview?.sessions || [];
  if (!sessions.length) { select.innerHTML = "<option value=''>no sessions</option>"; return; }
  const current = select.value;
  select.innerHTML = sessions.map((s) => `<option value="${esc(s.session_id)}">
    ${esc(s.occurred_on)} · ${esc(sessionLabel(s.session_type))}</option>`).join("");
  if (current) select.value = current;
}

$("#review-form").addEventListener("submit", (event) => {
  event.preventDefault();
  loadReview($("#review-session").value);
});

async function loadReview(session) {
  if (!session) {
    $("#review-result").innerHTML = "<p class='warnbox'>No session selected. Reload the page if the list is empty.</p>";
    return;
  }
  $("#review-result").innerHTML = "<p class='empty'>Loading sheet…</p>";
  try {
    const data = await api("/api/review/" + encodeURIComponent(session));
    const rows = (data.items || []).map((item) => `<tr>
      <td data-label="Item"><strong>${esc(item.key)}</strong>
        <div class="muted">${esc((item.rules || []).join(", "))}${item.evidence_count ? " · " + item.evidence_count + " evidence ref(s)" : ""}</div></td>
      <td data-label="Engine" class="muted">${item.measurable ? fmt(item.score, 2) : "n/a"}</td></tr>`).join("");
    const formRows = (data.form_context?.forms || []).map((form) => `
      <tr><td><code>${esc(form.exercise_id)}</code></td><td>${form.rating}/5</td>
      <td>${form.prior_avg ?? "—"} <span class="muted">(n=${form.prior_n})</span></td>
      <td>${form.prior_latest == null ? "—" : form.prior_latest + "/5"}</td></tr>`).join("");
    const formContext = formRows
      ? `<h3>Form context</h3><div class="table-scroll"><table><thead><tr><th>Lift</th><th>this session</th>
         <th>prior average</th><th>prior latest</th></tr></thead><tbody>${formRows}</tbody></table></div>`
      : "";
    const table = rows
      ? `<div class="table-scroll review-table-wrap"><table class="review-table">
         <thead><tr><th>Item</th><th>engine</th></tr></thead>
         <tbody>${rows}</tbody></table></div>`
      : "<p class='muted'>No stored critique for this session.</p>";
    $("#review-result").innerHTML = `<div class="panel">
      <div class="panel-head"><h2>${esc(data.session)} · ${esc(sessionLabel(data.session_type))}</h2>
        <span class="badge">historical · read only</span></div>
      <p class="muted">Week ${esc(data.week)} · spinal cost ${fmt(data.week_cost, 2)}</p>
      ${reviewWorkoutSummary(data.workout)}
      ${formContext}
      ${table}
      <p class="muted">Stored engine scores are shown; nothing is re-scored or recorded here,
        and post-workout evaluation lives in the workout report.</p>
    </div>`;
  } catch (error) {
    $("#review-result").innerHTML = `<div class="panel warnbox">${esc(error.message)}</div>`;
  }
}
/* --- written session review --------------------------------------------- */
let reviewChat = null;

function syncReviewConsent() {
  const consent = document.querySelector("#review-consent");
  const button = document.querySelector("#review-run");
  if (button) button.disabled = !(consent && consent.checked);
}
document.querySelector("#review-consent")?.addEventListener("change", syncReviewConsent);
document.querySelector("#review-session")?.addEventListener("change", () => {
  // A review is per session; a stale one next to a new selection would be misleading.
  const target = document.querySelector("#review-ai-result");
  if (target) target.innerHTML = "";
  const status = document.querySelector("#review-status");
  if (status) status.textContent = "";
  reviewChat = null;
});
narrateModelLabel().then((label) => {
  const target = document.querySelector("#review-model");
  if (target) target.textContent = label;
});
document.querySelector("#review-run")?.addEventListener("click", async () => {
  const session = document.querySelector("#review-session")?.value;
  const consent = document.querySelector("#review-consent");
  const status = document.querySelector("#review-status");
  const target = document.querySelector("#review-ai-result");
  const button = document.querySelector("#review-run");
  if (!session) {
    status.textContent = "No session selected. Reload the page if the list is empty.";
    return;
  }
  if (!consent?.checked) {
    status.textContent = "Confirm the health-data disclosure before writing a review.";
    return;
  }
  status.textContent = "Writing the review…";
  target.innerHTML = "";
  button.disabled = true;
  try {
    const data = await api("/api/intelligence/review", {
      method: "POST",
      body: JSON.stringify({ session_id: session, health_consent: true }),
    });
    const review = data.review || {};
    const list = (items) => (items && items.length)
      ? "<ul>" + items.map((item) => "<li>" + esc(item) + "</li>").join("") + "</ul>"
      : "";
    target.innerHTML = '<div class="panel">' +
      '<div class="panel-head"><h2>' + esc(review.headline || "Review") +
      '</h2><span class="muted">' + esc(data.model || "model") +
      (data.tokens == null ? "" : " · " + esc(data.tokens) + " tokens") +
      "</span></div>" +
      (review.assessment ? "<p>" + esc(review.assessment) + "</p>" : "") +
      (review.findings && review.findings.length
        ? "<h3>Findings</h3>" + list(review.findings) : "") +
      (review.strengths && review.strengths.length
        ? "<h3>Strengths</h3>" + list(review.strengths) : "") +
      (review.concerns && review.concerns.length
        ? "<h3>Concerns</h3>" + list(review.concerns) : "") +
      (review.questions && review.questions.length
        ? "<h3>Questions</h3>" + list(review.questions) : "") +
      (data.warnings && data.warnings.length
        ? '<p class="warnbox">' + data.warnings.map(esc).join(" ") + "</p>" : "") +
      (data.run_id ? '<p class="muted">Run ' + esc(data.run_id) + "</p>" : "") +
      '<details><summary class="muted">raw facts (JSON)</summary><pre>' +
      esc(data.raw || "") + "</pre></details>" +
      (data.run_id
        ? '<div class="review-chat"><h3>Ask about this review</h3>' +
          '<div id="review-chat-log" class="chat-log"></div>' +
          '<form id="review-chat-form" class="form-row">' +
          '<label class="grow">Question <input id="review-chat-input" autocomplete="off" ' +
          'placeholder="Why was the second set flagged?"></label>' +
          '<button class="primary" type="submit" id="review-chat-send">Send</button>' +
          '<span class="muted" id="review-chat-msg"></span></form></div>'
        : "") +
      "</div>";
    if (data.run_id) {
      reviewChat = { session, runId: data.run_id, turns: [] };
      wireReviewChat();
    } else {
      reviewChat = null;
    }
    status.textContent = "Advisory only; nothing was scored or applied.";
  } catch (error) {
    status.textContent = "No review was written: " + error.message;
  } finally {
    syncReviewConsent();
  }
});
function renderReviewChat() {
  const log = document.querySelector("#review-chat-log");
  if (!log || !reviewChat) return;
  log.innerHTML = reviewChat.turns.map((turn) => {
    if (turn.role === "user") {
      return '<div class="chat-bubble user">' + esc(turn.content) + "</div>";
    }
    const warnings = (turn.warnings || []).map((w) => "<li>" + esc(w) + "</li>").join("");
    const suggestions = (turn.suggestions || []).map((s) => "<li>" + esc(s) + "</li>").join("");
    return '<div class="chat-bubble assistant">' +
      esc(turn.content).replaceAll("\n", "<br>") +
      (suggestions
        ? '<div class="suggestion-box"><strong>Suggestion — not applied.</strong><ul>' +
          suggestions + "</ul></div>" : "") +
      estimateBlock(turn.estimates || []) +
      (warnings
        ? '<div class="warnbox"><strong>Unverified numbers</strong><ul>' +
          warnings + "</ul></div>" : "") +
      "</div>";
  }).join("");
  log.scrollTop = log.scrollHeight;
}

function wireReviewChat() {
  const form = document.querySelector("#review-chat-form");
  if (!form) return;
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const input = document.querySelector("#review-chat-input");
    const msg = document.querySelector("#review-chat-msg");
    const button = document.querySelector("#review-chat-send");
    const text = (input?.value || "").trim();
    if (!text || !reviewChat) return;
    if (reviewChat.turns.length >= 20) {
      msg.textContent = "Conversation limit reached; generate the review again to reset.";
      return;
    }
    reviewChat.turns.push({ role: "user", content: text });
    input.value = "";
    msg.textContent = "Thinking…";
    button.disabled = true;
    renderReviewChat();
    try {
      const data = await api("/api/intelligence/review/chat", {
        method: "POST",
        body: JSON.stringify({
          session_id: reviewChat.session,
          review_run_id: reviewChat.runId,
          messages: reviewChat.turns.map(({ role, content }) => ({ role, content })),
          health_consent: true,
        }),
      });
      reviewChat.turns.push({
        role: "assistant",
        content: data.answer,
        warnings: data.warnings || [],
        suggestions: data.suggestions || [],
        estimates: data.estimates || [],
      });
      msg.textContent = "";
    } catch (error) {
      msg.textContent = "No answer: " + error.message;
    } finally {
      button.disabled = false;
      renderReviewChat();
    }
  });
}

syncReviewConsent();

$("#validation-run").addEventListener("click", async () => {
  $("#validation-result").innerHTML = "<p class='empty'>Running walk-forward check…</p>";
  try {
    const maxDates = Number($("#validation-max-dates").value || 12);
    if (!Number.isInteger(maxDates) || maxDates < 1 || maxDates > 100) {
      throw new Error("Maximum dates must be an integer from 1 to 100.");
    }
    const data = await api("/api/validation?max_dates=" + encodeURIComponent(maxDates));
    $("#validation-result").innerHTML = `<pre>${esc(data.text)}</pre>`;
  } catch (error) {
    $("#validation-result").innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
});

/* --- strength fatigue model ---------------------------------------------- */
const FATIGUE_PAGE_SIZE = 10;
let fatigueModels = [];
let fatigueShown = FATIGUE_PAGE_SIZE;

function fatigueRowHtml(m) {
  const unit = m.unit === "ratio" ? "x" : " kg";
  const ci = m.state_ci && m.state_ci[0] != null
    ? ` [${m.state_ci[0]}, ${m.state_ci[1]}]` : "";
  const state = m.state_kg == null ? "—" : `${m.state_kg}${unit}${ci}`;
  return `<tr><td><strong>${esc(m.exercise_id)}</strong><div class="muted">${esc(m.family || "")}</div></td>
    <td>${m.n_observations} / ${m.span_days} d</td>
    <td>${m.r2 == null ? "—" : m.r2}</td>
    <td>${m.backtest_mae == null ? "—" : m.backtest_mae + " / " + m.backtest_naive_mae}</td>
    <td>${m.fitness_kg == null ? "—" : m.fitness_kg + unit}</td>
    <td>${m.fatigue_kg == null ? "—" : m.fatigue_kg + unit}</td>
    <td>${state}</td>
    <td>${m.latest_e1rm == null ? "—" : m.latest_e1rm + " kg"}</td>
    <td>${esc(m.status)}</td></tr>`;
}

function fatigueTableHtml(models, shown) {
  if (!models.length) return "<p class='empty'>No e1RM observations for the model yet.</p>";
  const visible = models.slice(0, shown);
  const rows = visible.map(fatigueRowHtml).join("");
  const remaining = models.length - visible.length;
  // The log can carry ~100 lift models; reveal ten at a time so this panel stays short.
  const footer = remaining > 0
    ? `<p class="fatigue-more muted">Showing ${visible.length} of ${models.length} lifts.
        <button class="ghost" type="button" id="fatigue-more">Show ${
          Math.min(FATIGUE_PAGE_SIZE, remaining)} more</button></p>`
    : `<p class="fatigue-more muted">Showing all ${models.length} lifts.</p>`;
  return `<table><thead><tr><th>Lift</th><th>obs / span</th><th>R²</th><th>backtest MAE / naive</th><th>fitness</th>
    <th>fatigue</th><th>state [95% CI]</th><th>latest e1RM</th><th>status</th></tr></thead>
    <tbody>${rows}</tbody></table>${footer}`;
}

function drawFatigue() {
  $("#fatigue-model").innerHTML = fatigueTableHtml(fatigueModels, fatigueShown);
  const more = $("#fatigue-more");
  if (more) {
    more.addEventListener("click", () => {
      fatigueShown += FATIGUE_PAGE_SIZE;
      drawFatigue();
    });
  }
}

async function loadFatigue() {
  const date = $("#fatigue-date").value || $("#prescribe-date").value;
  try {
    const data = await api("/api/fatigue" + (date ? "?date=" + encodeURIComponent(date) : ""));
    fatigueModels = data.models || [];
    fatigueShown = FATIGUE_PAGE_SIZE;
    drawFatigue();
  } catch (error) {
    $("#fatigue-model").innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
}

/* --- workout workflow -------------------------------------------------- */
const WORKFLOW_ORDER = ["preview", "active", "post"];

function setWorkflowStep(step) {
  const current = Math.max(0, WORKFLOW_ORDER.indexOf(step));
  document.querySelectorAll("[data-workflow-step]").forEach((item) => {
    const index = WORKFLOW_ORDER.indexOf(item.dataset.workflowStep);
    item.classList.toggle("active", index === current);
    item.classList.toggle("done", index < current);
  });
}

function updateWorkflowStep() {
  const ended = $("#workout-ended-panel");
  const active = $("#workout-active-panel");
  const start = $("#workout-start-panel");
  const preview = $("#workflow-preview");
  let step = "preview";
  if (ended && !ended.hidden) step = "post";
  else if (active && !active.hidden) step = "active";
  else if (start && !start.hidden) step = "active";
  else if (preview && !preview.classList.contains("locked")) step = "preview";
  setWorkflowStep(step);
}

function unlockPreview(_data) {
  // The preview is always unlocked: there is nothing to wait for.
  window.__workflowReadinessData = null;
  const preview = $("#workflow-preview");
  const content = $("#workflow-preview-content");
  if (preview) preview.classList.remove("locked");
  if (content) content.hidden = false;
  updateWorkflowStep();
}

async function recordIllness(event) {
  const day = window.__todayDate;
  if (!day) return;
  try {
    await api("/api/illness", {
      method: "POST",
      body: JSON.stringify({ date: day, action: event }),
    });
    notify(event === "start" ? "Illness episode started." : "Illness episode ended.");
    await loadState();
  } catch (error) {
    notify(error.message, "error");
  }
}




/* --- import ------------------------------------------------------------- */
$("#import-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const training = $("#import-training").files[0];
  if (!training) {
    $("#import-result").innerHTML = "<p class='warnbox'>Choose a training CSV file.</p>";
    return;
  }
  if (training.size > 20 * 1024 * 1024) {
    $("#import-result").innerHTML = "<p class='warnbox'>The file must be under 20 MB.</p>";
    return;
  }
  $("#import-result").innerHTML = "<p class='empty'>Importing…</p>";
  try {
    const trainingText = await training.text();
    const data = await api("/api/import", {
      method: "POST",
      body: JSON.stringify({
        training: { name: training.name, text: trainingText },
      }),
    });
    const issues = Object.entries(data.issues || {});
    $("#import-result").innerHTML = `<div class="warnbox"><strong>Imported</strong>
      <table><tbody>
        <tr><td>Training file</td><td>${esc(data.training_name)}</td></tr>
        <tr><td>New raw rows / overlapping</td><td>${data.raw_rows_inserted} / ${data.raw_rows_overlap}</td></tr>
        <tr><td>Clean sets inserted / existing</td><td>${data.clean_sets_inserted} / ${data.clean_sets_existing}</td></tr>
        <tr><td>Sessions written</td><td>${data.sessions_written}</td></tr>
        <tr><td>Quarantined</td><td>${data.quarantined}</td></tr>
        <tr><td>Window</td><td>${esc(data.window_start || "—")} → ${esc(data.window_end || "—")}</td></tr>
      </tbody></table>
      ${issues.length ? "<p>Issues: " + issues.map(([k, v]) => esc(k) + "=" + esc(v)).join(", ") + "</p>" : ""}
    </div>`;
    $("#import-training").value = "";
    loadOverview();
  } catch (error) {
    $("#import-result").innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
});

/* --- state -------------------------------------------------------------- */
async function loadExposureStatus() {
  try {
    const data = await api("/api/exposures");
    const exposures = data.exposures || [];
    const badge = data.status === "blocked" ? "bad" : data.status === "caution" ? "warn" : "";
    const rows = exposures.length ? `<table><thead><tr><th>Date</th><th>Kind</th><th>Region</th>
      <th>Intensity</th><th>Exercise</th></tr></thead><tbody>` + exposures.map((row) => `
      <tr><td>${esc(row.performed_on)}</td><td>${esc(row.kind)}</td>
      <td>${esc(row.region_load)}</td><td>${esc(row.intensity_class)}</td>
      <td>${esc(row.exercise_id || "—")}</td></tr>`).join("") + "</tbody></table>" :
      "<p class='muted'>No recent exposure.</p>";
    $("#exposure-status").innerHTML = `<p><span class="badge ${badge}">${esc(data.status)}</span>
      ${esc(data.reason)}${data.next_maximal_on ? " · next maximal " + esc(data.next_maximal_on) : ""}</p>${rows}`;
  } catch (error) {
    $("#exposure-status").innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
}

function vbtE1rmCell(value, note) {
  if (value == null) return "—";
  const text = fmt(value, 1) + " kg";
  if (!note) return text;
  const label = note === "below_heaviest_load" ? "below load range" : "extrapolated";
  return text + " <span class='muted'>(" + label + ")</span>";
}

function e1rmPairCell(raw, effective) {
  if (raw == null) return "—";
  return effective == null ? raw + " kg" : raw + " → " + effective + " kg";
}

function renderE1rmPreview(data, kind) {
  const box = $("#state-e1rm-preview");
  if (!box) return;
  if (kind === "coverage") {
    const rows = (data.tests_needed || []).map(function (row) {
      return "<tr><td>" + esc(row.display) + "</td><td>" + row.counted + " / " +
        row.min_tests + "</td><td>" + row.needed + "</td><td>" + esc(row.status) +
        "</td><td>" + esc(row.next_action) + "</td></tr>";
    }).join("");
    box.innerHTML = "<p class='muted'>Coverage preview window " + data.window_days +
      " days. Active coverage remains at its current defaults.</p>" +
      (rows ? "<div class='table-scroll'><table><thead><tr><th>Lift</th><th>tests</th><th>need</th><th>status</th><th>next</th></tr></thead><tbody>" +
        rows + "</tbody></table></div>" : "<p class='empty'>No lifts to report.</p>") +
      "<p class='muted'>" + esc(data.note || "") + "</p>";
    return;
  }
  const rows = (data.calibration || []).map(function (row) {
    const ci = row.ci_low == null ? "—" : row.ci_low + "–" + row.ci_high;
    return "<tr><td>" + esc(row.exercise_id) + "</td><td>" +
      e1rmPairCell(row.formula_raw, row.formula_effective) + "</td><td>" +
      e1rmPairCell(row.override_raw, row.override_effective) + "</td><td>" +
      (row.active_source || "—") + (row.active_e1rm == null ? "" : " · " + row.active_e1rm + " kg") + "</td><td>" +
      (row.latest_on || "—") + "</td><td>" + row.n + "</td><td>" +
      (row.median_ratio == null ? "—" : row.median_ratio) + "</td><td>" + ci +
      "</td><td>" + row.correction_factor + "</td><td>" +
      esc(row.correction_reason || row.status || "") + "</td><td>" +
      vbtE1rmCell(row.vbt_per_rep_e1rm, row.vbt_per_rep_note) + "</td><td>" +
      vbtE1rmCell(row.vbt_pooled_e1rm, row.vbt_pooled_note) + "</td></tr>";
  }).join("");
  box.innerHTML = "<p class='muted'>Calibration preview window " + data.window_days +
    " days; active window " + data.active_window_days +
    ". Preview only — active calibration unchanged. Formula and override use this preview window's factor; VBT columns are display only.</p>" +
    (rows ? "<div class='table-scroll'><table class='e1rm-calibration-table'><thead><tr><th>Lift</th><th>formula (raw → effective)</th><th>override (raw → effective)</th><th>used</th><th>last set</th><th>tests</th><th>median ratio</th><th>95% CI</th><th>factor</th><th>reason</th><th>VBT per-rep e1RM</th><th>VBT pooled e1RM</th></tr></thead><tbody>" +
      rows + "</tbody></table></div>" : "<p class='empty'>No measured tests in this window.</p>") +
    "<p class='muted'>" + esc(data.note || "") + "</p>";
}

async function loadE1rmPreview(kind) {
  const input = $("#state-e1rm-" + kind + "-window");
  const windowDays = Number(input.value || 84);
  if (!Number.isInteger(windowDays) || windowDays < 7 || windowDays > 365) {
    $("#state-e1rm-preview").innerHTML = "<p class='warnbox'>Window must be an integer from 7 to 365.</p>";
    return;
  }
  try {
    const endpoint = kind === "coverage" ? "tests-needed" : "calibration";
    const data = await api("/api/e1rm/" + endpoint + "?window_days=" + encodeURIComponent(windowDays));
    renderE1rmPreview(data, kind);
  } catch (error) {
    $("#state-e1rm-preview").innerHTML = "<p class='warnbox'>" + esc(error.message) + "</p>";
  }
}

async function loadSymptomHistory(allRows) {
  const box = $("#state-symptom-history");
  if (!box) return;
  box.innerHTML = "<p class='empty'>Loading symptom history…</p>";
  try {
    const data = await api("/api/symptoms/history?limit=10" + (allRows ? "&all=1" : ""));
    const rows = (data.entries || []).map(function (row) {
      const attribution = row.attributed_session_id
        ? "suspected " + esc(row.attributed_exercise_id || "session only") + " · " +
          esc(row.attribution_confidence) + " · session " +
          esc(row.attributed_session_on || row.attributed_session_id) + " · onset " +
          esc(row.onset_on)
        : "";
      return "<tr><td>" + esc(row.logged_on) + "</td><td>" + esc(row.region) +
        "</td><td>" + row.level + "</td><td>" + attribution +
        "</td><td>" + esc(row.note || "") + "</td></tr>";
    }).join("");
    box.innerHTML = "<p class='muted'>Showing " + data.shown + " of " + data.total +
      " entries, newest first.</p>" +
      (rows ? "<div class='table-scroll'><table><thead><tr><th>Date</th><th>Region</th><th>Level</th><th>Attribution</th><th>Note</th></tr></thead><tbody>" +
        rows + "</tbody></table></div>" : "<p class='empty'>No symptom entries recorded.</p>");
    if (data.has_more && !allRows) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "ghost";
      button.textContent = "Show all " + data.total + " entries";
      button.addEventListener("click", function () { loadSymptomHistory(true); });
      box.appendChild(button);
    }
  } catch (error) {
    box.innerHTML = "<p class='warnbox'>" + esc(error.message) + "</p>";
  }
}

async function loadIllnessHistory() {
  const box = $("#state-illness-history");
  if (!box) return;
  box.innerHTML = "<p class='empty'>Loading illness history…</p>";
  try {
    const data = await api("/api/illness");
    const events = data.events || [];
    const episodes = [];
    let current = null;
    for (const event of events) {
      if (event.kind === "start") {
        current = { start: event.on_date, end: null, note: event.note || "" };
        episodes.push(current);
      } else if (event.kind === "end" && current) {
        current.end = event.on_date;
        current = null;
      }
    }
    episodes.reverse();
    if (!episodes.length) {
      box.innerHTML = "<p class='empty'>No illness episodes recorded.</p>";
      return;
    }
    const rows = episodes.map((episode) =>
      "<tr><td>" + esc(episode.start || "—") + "</td><td>" +
      (episode.end ? esc(episode.end) : "<strong>active</strong>") + "</td><td>" +
      esc(episode.note) + "</td></tr>").join("");
    box.innerHTML = "<div class='table-scroll'><table><thead><tr><th>Started</th>" +
      "<th>Ended</th><th>Note</th></tr></thead><tbody>" + rows +
      "</tbody></table></div>";
  } catch (error) {
    box.innerHTML = "<p class='warnbox'>" + esc(error.message) + "</p>";
  }
}

async function loadTestCadence() {
  const box = $("#state-test-cadence");
  if (!box) return;
  try {
    const data = await api("/api/test-cadence");
    const coverage = data.coverage || {};
    const coverageLabel = coverage.status || "unavailable";
    box.innerHTML = "<p><strong>Cadence: " + (data.enabled === false ? "disabled" : (data.due ? "due" : "not due")) +
      "</strong> · last test " + esc(data.last_test || "none") + " · next " +
      esc(data.next_scheme || "—") + " by " + esc(data.next_due || "—") + ".</p>" +
      "<p><strong>Measured-test coverage: " + esc(coverageLabel) +
      "</strong> · " + esc(String(coverage.current ?? "—")) + " of " +
      esc(String(coverage.main_lifts ?? "—")) + " main lifts meet the gate (" +
      esc(String(coverage.window_days ?? "—")) + "-day window).</p>" +
      "<p class='muted'>" + esc(coverage.reason || "coverage status unavailable") +
      "</p><p class='muted'>" + esc(data.reason || "") +
      ". Read-only; no test or prescription is created.</p>" +
      "<button type='button' class='primary' id='state-test-record'>Record a strength test</button>";
    const record = document.getElementById("state-test-record");
    if (record) record.addEventListener("click", function () {
      const form = document.getElementById("test-form");
      if (!form) {
        box.innerHTML += "<p class='warnbox'>The test form is still loading; try again.</p>";
        return;
      }
      form.scrollIntoView({behavior: "smooth", block: "center"});
      form.classList.add("attention");
      const kg = form.querySelector("[data-test='kg']");
      if (kg) kg.focus();
      setTimeout(function () { form.classList.remove("attention"); }, 1800);
    });
  } catch (error) {
    box.innerHTML = "<p class='warnbox'>" + esc(error.message) + "</p>";
  }
}

function stateResultBox() {
  // A save or a load reports where the athlete is looking, not always in the overview.
  return document.querySelector(".view.active .state-result")
    || document.getElementById("state-result");
}

async function loadState() {
  const box = stateResultBox();
  if (box) box.innerHTML = "<p class='empty'>Loading…</p>";
  try {
    const data = await api("/api/state");
    const opts = data.options || {};
    const profile = data.profile;
    const profileRows = profile ? Object.entries(profile).map(([k, v]) => `
      <tr><td class="muted">${esc(k)}</td><td>${esc(v ?? "—")}</td></tr>`).join("")
      : "<tr><td class='empty'>not recorded</td></tr>";
    const constraints = data.constraints.length ? data.constraints.map((c) => `
      <li><strong>${esc(c.kind)}</strong> · ${esc(c.region)} · ${esc(c.severity)} · <span class="muted">#${c.constraint_id}</span>
      ${c.supersedes_constraint_id ? `<span class="muted">replaces #${c.supersedes_constraint_id}</span>` : ""}
      ${Array.isArray(c.forbidden_exercises) && c.forbidden_exercises.length ? " · forbids " + esc(c.forbidden_exercises.join(", ")) : ""}
      <button class="ghost" type="button" data-retire-constraint="${c.constraint_id}">Retire</button></li>`).join("")
      : "<li class='empty'>none recorded</li>";
    // Ended chains stay visible: replacing or retiring a rule is history, not a deletion.
    const endedConstraints = (data.ended_constraints || []).map((c) => `
      <li class="muted">#${c.constraint_id} ${esc(c.kind)} · ${esc(c.region)} · ${esc(c.severity)}
      · ${c.retired ? "retired" : "replaced"}${c.evidence ? " · " + esc(c.evidence) : ""}</li>`).join("");
    const suitability = Object.entries(data.suitability).map(([exercise, rating]) => `
      <tr><td>${esc(exercise)}</td><td>${rating.can_do ? "yes" : "no"}</td>
      <td>${rating.will_do ? "yes" : "no"}</td><td>${rating.feels_bad ? "yes" : "no"}</td></tr>`).join("");
    const exerciseLabel = (id) => {
      const found = (opts.exercises || []).find((row) => row.value === id);
      return found ? found.label : id;
    };
    const regions = Object.values(data.injury_signal?.regions || {});
    const irritantNote = regions.some((r) => r.irritant_exercises.length)
      ? "<p class='muted'>A lift under <em>provoked by</em> is excluded while that region is " +
        "active even though it does not load it. It is never counted as loading, so it earns " +
        "no recovery evidence.</p>"
      : "";
    const injuryRows = regions.length ? `<div class="table-scroll"><table class="injury-table"><thead><tr><th>Region</th><th>Status</th>
      <th>No flare recorded</th><th>Window</th></tr></thead><tbody>` + regions.map((r) => `
      <tr><td><strong>${esc(r.label)}</strong><div class="muted">${esc(r.summary)}</div>${r.irritant_exercises.length ? `<div class="muted">provoked by: ${esc(r.irritant_exercises.map(exerciseLabel).join(", "))}</div>` : ""}</td>
      <td>${esc(r.status)}</td><td>${r.tolerated_sessions}/${r.required_tolerated_sessions}
      <div class="muted">of ${r.loaded_sessions} loaded · ${r.flared_sessions} flared · ${r.symptomatic_load_sessions} symptomatic load · ${r.unverified_sessions} unverified</div></td>
      <td>${r.window_days} d</td></tr>`).join("") + "</tbody></table></div>"
      : "<p class='empty'>no regions configured</p>";
    const attributed = data.attributed_symptoms || [];
    const attributionBlock = attributed.length
      ? "<h3>Athlete-attributed symptoms</h3><p class='muted'>Suspected link recorded by the athlete. The injury signal does not read it; a regional deload may narrow its scope to the lift when the confidence is likely or strong.</p>" +
        "<div class='table-scroll'><table><thead><tr><th>Logged</th><th>Region</th><th>Lift</th><th>Confidence</th><th>Session</th></tr></thead><tbody>" +
        attributed.map((row) => "<tr><td>" + esc(row.logged_on) + "</td><td>" + esc(row.region) +
          "</td><td>" + esc(row.attributed_exercise_id || "session only") + "</td><td>" +
          esc(row.attribution_confidence) + "</td><td>" +
          esc(row.attributed_session_on || row.attributed_session_id) + "</td></tr>").join("") +
        "</tbody></table></div>"
      : "";
    // A region can be recorded without joining the signal; say so rather than letting the
    // reading look as though it did nothing.
    const logOnly = (opts.regions || []).filter(
      (row) => !(data.injury_signal?.regions || {})[row.value]
    );
    const logOnlyNote = logOnly.length
      ? "<p class='muted'>Regions outside the signal (recorded only): " +
        esc(logOnly.map((row) => row.label).join(", ")) + ".</p>"
      : "";
    const calibration = data.e1rm_calibration || [];
    const e1rmPair = (raw, eff) => raw == null ? "—" :
      (eff == null ? raw + " kg" : `${raw} → ${eff} kg`);
    const calibrationRows = calibration.map((row) => `
      <tr><td><strong>${esc(row.exercise_id)}</strong><div class="muted">${esc(row.status)}</div></td>
      <td>${e1rmPair(row.formula_raw, row.formula_effective)}</td>
      <td>${e1rmPair(row.override_raw, row.override_effective)}</td>
      <td>${row.active_source || "—"}${row.active_e1rm == null ? "" : ` · ${row.active_e1rm} kg`}</td>
      <td>${row.latest_on || "—"}</td>
      <td>${row.n}</td><td>${row.median_ratio ?? "—"}</td>
      <td>${row.ci_low == null ? "—" : row.ci_low + "–" + row.ci_high}</td></tr>`).join("");
    // P1 coverage: the gate is data, so show which lifts still need tests and by how many.
    // Every number comes from Python; this block only formats it.
    const coverage = data.e1rm_tests_needed || [];
    const mainCoverage = coverage.filter((row) => row.is_main_lift);
    const mainMet = mainCoverage.filter((row) => row.needed === 0).length;
    const coverageRows = coverage.map(function (row) {
      const note = row.note ? "<div class='muted'>" + esc(row.note) + "</div>" : "";
      return "<tr><td><strong>" + esc(row.display) + "</strong><div class='muted'>" +
        esc(row.exercise_id) + (row.is_main_lift ? " · main lift" : "") + "</div></td>" +
        "<td>" + row.counted + " / " + row.min_tests + "</td>" +
        "<td>" + row.needed + "</td>" +
        "<td>" + esc(row.status) + note + "</td>" +
        "<td>" + esc(row.next_action) + "</td></tr>";
    }).join("");
    const coverageTable = coverageRows
      ? "<div class='table-scroll'><table class='e1rm-table'><thead><tr><th>Lift</th><th>tests counted</th><th>need</th><th>gate</th><th>next</th></tr></thead><tbody>" + coverageRows + "</tbody></table></div>"
      : "<p class='empty'>no lifts to report.</p>";
    const coveragePanel = "<div class='panel state-wide'><div class='panel-head'><h2>Measured tests needed</h2>" +
      "<span class='muted'>" + mainMet + "/" + mainCoverage.length + " main lifts at the gate</span></div>" +
      "<p class='section-help'><span>A test counts only when a formula estimate existed within 84 days before it. Record one with <code>strength-coach test</code>; this table is read-only.</span> " + '<a class="doc-link" href="#docs?doc=ROADMAP.md">Roadmap</a></p>' +
      coverageTable + "</div>";
    renderStateForms(data);
    loadExposureStatus();
    const localRows = data.local_deloads || [];
    const localNote = localRows.length
      ? "<div class='warnbox'><strong>Local deload active: " +
        localRows.map((row) => esc(row.label)).join(", ") +
        "</strong><p class='muted'>Mapped exercises are reduced one set at 90% load with +1 " +
        "RIR; unrelated patterns are unchanged. A level 0 reading clears it.</p></div>"
      : "";
    $("#state-summary").innerHTML = localNote + `
        <p>${esc(data.injury_signal?.summary || "")}</p>
        ${injuryRows}
        ${irritantNote}
        ${attributionBlock}
        ${logOnlyNote}
        <p class="muted">${esc(data.injury_signal?.disclaimer || "")}</p>`;
    $("#state-profile-summary").innerHTML = `
      <div class="panel"><div class="panel-head"><h2>Profile</h2></div>
        <table><tbody>${profileRows}</tbody></table></div>`;
    $("#state-limits-summary").innerHTML = `
      <div class="panel"><div class="panel-head"><h2>Constraints</h2></div><ul class="list">${constraints}${endedConstraints}</ul></div>
      <div class="panel"><div class="panel-head"><h2>Suitability</h2></div>
        ${suitability ? `<table><thead><tr><th>Exercise</th><th>can-do</th><th>will-do</th><th>feels bad</th></tr></thead><tbody>${suitability}</tbody></table>` : "<p class='empty'>none recorded</p>"}</div>`;
    $("#state-metrics-summary").innerHTML = coveragePanel + `
      <div class="panel state-wide"><div class="panel-head"><h2>e1RM calibration</h2>
        <span class="muted">measured vs formula; report only</span></div>
        <details class="calibration-details">
          <summary>Show calibration details</summary>
        ${calibrationRows ? `<div class="table-scroll"><table class="e1rm-table"><thead><tr><th>Lift</th><th>formula (raw → effective)</th>
          <th>override (raw → effective)</th><th>used</th><th>last set</th><th>tests</th>
          <th>median ratio</th><th>95% CI</th></tr></thead>
          <tbody>${calibrationRows}</tbody></table></div>
          <p class="muted">A bounded correction is applied only when the 95% CI excludes 1.0;
          measured tests still override the formula. Formula-only rows show the current
          estimate and last set. e1RM is an estimate, not a measured maximum.</p>`
          : "<p class='empty'>no measured tests with a prior estimate yet.</p>"}
        </details></div>`;
    if (box) box.innerHTML = "";

  } catch (error) {
    if (box) box.innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
}

function profileField(name, label, value, type = "text") {
  return `<label>${label}<input data-profile="${name}" type="${type}" value="${esc(value ?? "")}"></label>`;
}

function choiceOptions(choices, selected) {
  const items = choices || [];
  const values = new Set(items.map((item) => String(item.value)));
  let markup = items.map((item) => {
    const value = esc(item.value);
    const label = esc(item.label || item.value);
    return `<option value="${value}"${String(selected ?? "") === String(item.value) ? " selected" : ""}>${label}</option>`;
  }).join("");
  // Never silently drop an existing value that is no longer in the current list.
  if (selected != null && selected !== "" && !values.has(String(selected))) {
    markup += `<option value="${esc(selected)}" selected>${esc(selected)} (legacy — not in current list)</option>`;
  }
  return markup;
}

function exerciseSelectOptions(selected, choices) {
  return '<option value="">choose…</option>' + (choices || []).map((item) =>
    `<option value="${esc(item.value)}"${String(selected ?? "") === String(item.value) ? " selected" : ""}>${esc(item.label || item.value)}</option>`
  ).join("");
}

function exercisePickerHtml(attrs, choices, selected) {
  return `<div class="search-select">
    <input type="search" class="search-select-filter" placeholder="Filter exercises…"
      aria-label="Filter exercise list" autocomplete="off">
    <select ${attrs} aria-label="Exercise">${exerciseSelectOptions(selected, choices)}</select>
  </div>`;
}

function choiceChecklist(name, choices, selected) {
  const chosen = new Set((selected || []).map(String));
  return `<div class="choice-list" data-choice-group="${esc(name)}">` +
    (choices || []).map((item) => `<label class="choice">
      <input type="checkbox" data-choice-choice value="${esc(item.value)}"${chosen.has(String(item.value)) ? " checked" : ""}>
      <span>${esc(item.label || item.value)}</span></label>`).join("") +
    "</div>";
}

function checkedChoices(name) {
  return [...document.querySelectorAll(`[data-choice-group="${name}"] input[type="checkbox"]:checked`)]
    .map((input) => input.value);
}

function wireChoiceSearch(inputId, groupName) {
  const input = document.getElementById(inputId);
  const group = document.querySelector(`[data-choice-group="${groupName}"]`);
  if (!input || !group) return;
  input.addEventListener("input", () => {
    const query = input.value.trim().toLowerCase();
    group.querySelectorAll("label.choice").forEach((label) => {
      label.hidden = Boolean(query) && !label.textContent.toLowerCase().includes(query);
    });
  });
}

function e1rmLedgerHtml(rows) {
  if (!rows || !rows.length) {
    return "<p class='muted'>No e1RM overrides recorded.</p>";
  }
  const body = rows.map((row) => {
    const withdrawal = row.kind === "withdrawal";
    const canWithdraw = !withdrawal && (row.status === "active" || row.status === "future");
    const action = canWithdraw
      ? "<button class='ghost' type='button' data-e1rm-withdraw='" + esc(row.exercise_id) +
        "' data-e1rm-from='" + esc(row.status === "future" ? row.effective_from : "") +
        "'>Withdraw</button>"
      : "";
    return "<tr><td>" + esc(row.exercise_id) + "</td><td>" +
      (withdrawal ? "&mdash;" : esc(row.e1rm_kg)) + "</td><td>" +
      esc(row.effective_from) + "</td><td>" +
      (row.expires_on ? esc(row.expires_on) : "&mdash;") + "</td><td>" +
      esc(row.source) + "</td><td>" + (row.reason ? esc(row.reason) : "&mdash;") +
      "</td><td>" + esc(row.status) + "</td><td>" + action + "</td></tr>";
  }).join("");
  return "<h3>All e1RM overrides</h3>" +
    "<p class='muted'>Append-only history. Withdrawing records a dated tombstone; it does not delete the override.</p>" +
    "<div class='table-scroll'><table><thead><tr><th>Exercise</th><th>kg</th>" +
    "<th>Effective from</th><th>Expires</th><th>Source</th><th>Reason</th>" +
    "<th>Status</th><th></th></tr></thead><tbody>" + body + "</tbody></table></div>";
}

async function withdrawE1rmOverride(exerciseId, effectiveFrom) {
  const reason = prompt("Reason for withdrawing the e1RM override for " + exerciseId + ".");
  if (reason === null) return;
  if (!reason.trim()) {
    notify("A reason is required to withdraw an e1RM override.", "error");
    return;
  }
  const body = { exercise_id: exerciseId, reason: reason.trim() };
  if (effectiveFrom) body.effective_from = effectiveFrom;
  try {
    await api("/api/state/e1rm/withdraw", {
      method: "POST", body: JSON.stringify(body),
    });
    notify("e1RM override withdrawn.");
    loadState();
    loadOverview();
  } catch (error) {
    notify(error.message, "error");
  }
}

function distributeStateForms(host) {
  // Panels declare `data-state-section`; the container names the sub-page. A panel with no
  // target never reaches the document, so a missing section shows up as a gap rather than
  // silently landing on the wrong page.
  //
  // Replace, never append: loadState() runs on every Athlete sub-page switch, so appending
  // added another copy of every form on each visit.
  const bySection = new Map();
  host.querySelectorAll("[data-state-section]").forEach((panel) => {
    const section = panel.dataset.stateSection;
    if (!bySection.has(section)) bySection.set(section, []);
    bySection.get(section).push(panel);
  });
  bySection.forEach((panels, section) => {
    const target = document.getElementById("state-forms-" + section);
    if (target) target.replaceChildren(...panels);
  });
}

function renderStateForms(data) {
  const p = data.profile || {};
  const opts = data.options || {};
  const regionChoices = (opts.regions || []).length
    ? opts.regions
    : Object.keys(data.injury_signal?.regions || {}).map((key) => ({ value: key, label: key }));
  const regionOptions = choiceOptions(regionChoices, "");
  const supersedeOptions = (data.constraints || []).map((c) =>
    `<option value="${c.constraint_id}">#${c.constraint_id} ${esc(c.kind)} · ${esc(c.region)} · ${esc(c.severity)}</option>`).join("");
  // Description is optional; the visible path stays region + level + timing.
  const sideOptions = choiceOptions(
    [{ value: "", label: "not recorded" }, ...(opts.symptom_sides || [])], ""
  );
  const characterChecklist = choiceChecklist(
    "symptom_characters", opts.symptom_characters || []
  );
  const exerciseChoices = (opts.exercises || []).slice();
  // A declared break freezes its weeks; the list is the record, the form appends to it.
  const todayDate = today();
  const breaks = data.declared_breaks || [];
  const breakRows = breaks.length
    ? "<div class='table-scroll'><table><thead><tr><th>From</th><th>To</th><th>Reason</th>" +
      "<th>Days</th><th>Status</th><th></th></tr></thead><tbody>" +
      breaks.map((row) => {
        const status = row.cancelled ? "cancelled"
          : (row.starts_on <= todayDate && todayDate <= row.ends_on) ? "active"
          : row.ends_on < todayDate ? "past" : "future";
        const action = (!row.cancelled && status !== "past")
          ? "<button class='ghost' type='button' data-cancel-break='" + row.break_id +
            "'>Cancel</button>"
          : "";
        return "<tr><td>" + row.starts_on + "</td><td>" + row.ends_on + "</td><td>" +
          esc(row.reason) + "</td><td>" + row.days + "</td><td>" + status + "</td><td>" +
          action + "</td></tr>";
      }).join("") + "</tbody></table></div>"
    : "<p class='empty'>no declared breaks; untrained weeks are already skipped</p>";
  // Each panel declares the Athlete sub-page it belongs to, so the split stays explicit as
  // panels are added rather than depending on their order in this template.
  const formsHost = document.createElement("div");
  formsHost.innerHTML = `
    <div class="panel" data-state-section="profile"><div class="panel-head"><h2>Edit profile</h2><span class="muted">appends a new version</span></div>
      <form id="profile-form" class="grid-fields">
        ${profileField("competition_date", "Competition date", p.competition_date, "date")}
        ${profileField("sessions_per_week_target", "Sessions/week", p.sessions_per_week_target, "number")}
        <label>Max session minutes
          <input data-profile="max_session_minutes" type="number" min="1" required
            value="${esc(p.max_session_minutes ?? "")}">
        </label>
        ${profileField("block_start_date", "Block start", p.block_start_date, "date")}
        <label>Volume budget
          <select data-profile="volume_budget_enabled">
            <option value="off" ${p.volume_budget_enabled ? "" : "selected"}>off</option>
            <option value="on" ${p.volume_budget_enabled ? "selected" : ""}>on</option>
          </select>
        </label>
        <label>Main-lift policy
          <select data-profile="main_lift_policy">
            <option value="preserve" ${(p.main_lift_policy || "preserve") === "preserve" ? "selected" : ""}>preserve</option>
            <option value="reduce" ${p.main_lift_policy === "reduce" ? "selected" : ""}>reduce</option>
            <option value="drop" ${p.main_lift_policy === "drop" ? "selected" : ""}>drop</option>
          </select>
        </label>
        <label>Exposure trim
          <select data-profile="exposure_trim_enabled">
            <option value="off" ${p.exposure_trim_enabled ? "" : "selected"}>off</option>
            <option value="on" ${p.exposure_trim_enabled ? "selected" : ""}>on</option>
          </select>
        </label>
        <button class="primary" type="submit">Save profile version</button>
      </form>
      <p class="muted"><strong>Max session minutes is required.</strong> Every build is fitted to it:
        non-essential accessory work is trimmed first, then main-lift sets down to a floor of 2.
        Main lifts are never removed; if the floor is reached first, the prescription is marked partial.
        <a class="doc-link" href="#docs?doc=docs/technical/methodology/SESSION-TIME.md">Session-time rules</a></p>
      <p class="muted">Budget <strong>on</strong> with <strong>preserve</strong> trims and tops up
        accessories only. <strong>reduce</strong> also trims filled-group main lifts;
        <strong>drop</strong> also removes/relabels the main lift. The main-lift policy is ignored
        while the volume budget is off. <a class="doc-link"
        href="#docs?doc=docs/archive/VOLUME-MODULATION-PLAN.md&amp;anchor=44-what-steps-2-and-2b-actually-do-implemented">Volume budget rules</a></p>
    </div>

    <div class="panel" data-state-section="limits"><div class="panel-head"><h2>Add constraint</h2></div>
      <form id="constraint-form" class="grid-fields">
        <label>Kind<select data-constraint="kind">${choiceOptions(opts.constraint_kinds, "")}</select></label>
        <label>Region<select data-constraint="region">${regionOptions}</select></label>
        <label>Severity<select data-constraint="severity">${choiceOptions(opts.severities, "monitor")}</select></label>
        <label>Since<input data-constraint="since" type="month"></label>
        <label>Settled on<input data-constraint="settled_on" type="month"></label>
        <label>Replaces <span class="muted">(optional)</span>
          <select data-constraint="supersedes_constraint_id">
            <option value="">nothing — a new constraint</option>
            ${supersedeOptions}
          </select>
        </label>
        <label class="grow">Evidence <span class="muted">(optional source/context)</span><input data-constraint="evidence" placeholder="e.g. diagnosis, clinician note, imaging"></label>
        <details class="advanced choice-details">
          <summary>Forbidden patterns</summary>
          ${choiceChecklist("forbidden_patterns", opts.patterns || [])}
        </details>
        <details class="advanced choice-details">
          <summary>Forbidden exercises</summary>
          <label class="grow">Search exercises
            <input id="constraint-exercise-search" type="search" placeholder="type a name or id">
          </label>
          ${choiceChecklist("forbidden_exercises", exerciseChoices)}
        </details>
        <button class="primary" type="submit">Append constraint</button>
      </form>
    </div>

    <div class="panel" data-state-section="limits"><div class="panel-head"><h2>Rate suitability</h2></div>
      <form id="suitability-form" class="grid-fields">
        <label>Exercise${exercisePickerHtml('data-suit="exercise_id"', exerciseChoices)}</label>
        <label>Can do<select data-suit="can_do"><option>yes</option><option>no</option></select></label>
        <label>Will do<select data-suit="will_do"><option>yes</option><option>no</option></select></label>
        <label>Feels bad<select data-suit="feels_bad"><option>no</option><option>yes</option></select></label>
        <label class="grow">Note<input data-suit="note"></label>
        <button class="primary" type="submit">Append rating</button>
      </form>
    </div>

    <div class="panel" data-state-section="metrics"><div class="panel-head"><h2>e1RM override</h2></div>
      <form id="e1rm-form" class="grid-fields">
        <label>Exercise${exercisePickerHtml('data-e1rm="exercise_id"', exerciseChoices)}</label>
        <label>kg<input data-e1rm="e1rm_kg" type="number" step="0.5"></label>
        <label>Effective from<input data-e1rm="effective_from" type="date"></label>
        <label>Expires<input data-e1rm="expires_on" type="date"></label>
        <label class="grow">Reason<input data-e1rm="reason"></label>
        <button class="primary" type="submit">Append override</button>
      </form>
      ${e1rmLedgerHtml(data.e1rm_override_ledger || [])}
    </div>

    <div class="panel" data-state-section="metrics"><div class="panel-head"><h2>Strength test</h2><span class="muted">records a measured e1RM; exposure is automatic</span></div>
      <form id="test-form" class="grid-fields">
        <label>Exercise${exercisePickerHtml('data-test="exercise_id"', exerciseChoices)}</label>
        <label>kg<input data-test="kg" type="number" step="0.5"></label>
        <label>Reps<input data-test="reps" type="number" min="1" max="10"></label>
        <label>Date<input data-test="date" type="date"></label>
        <label><input data-test="max" type="checkbox"> confirm true 1RM</label>
        <label class="grow">Reason<input data-test="reason"></label>
        <button class="primary" type="submit">Record test</button>
      </form>
      <p class="muted">Recording a test also registers a high-intensity exposure. It is not volume.</p>
    </div>

    <div class="panel" data-state-section="metrics"><div class="panel-head"><h2>High-intensity exposure</h2><span class="muted">max attempts, competition, unplanned work</span></div>
      <div id="exposure-status"><p class="muted">Loading…</p></div>
      <form id="exposure-form" class="grid-fields">
        <label>Date<input data-exposure="date" type="date"></label>
        <label>Kind<select data-exposure="kind">
          <option value="max_attempt">max attempt</option>
          <option value="competition">competition</option>
          <option value="unplanned">unplanned</option>
          <option value="other">other</option>
        </select></label>
        <label>Region<select data-exposure="region_load">
          <option value="axial">axial</option><option value="lower">lower</option>
          <option value="upper">upper</option><option value="mixed">mixed</option>
          <option value="unknown">unknown</option>
        </select></label>
        <label>Exercise${exercisePickerHtml('data-exposure="exercise_id"', exerciseChoices)}</label>
        <label>Intensity<select data-exposure="intensity_class">
          <option value="near_max">near max</option><option value="high">high</option>
          <option value="moderate">moderate</option><option value="unknown">unknown</option>
        </select></label>
        <label class="grow">Note<input data-exposure="note"></label>
        <button class="primary" type="submit">Log exposure</button>
      </form>
    </div>

    <div class="panel" data-state-section="symptoms"><div class="panel-head"><h2>Symptom</h2></div>
      <p class="section-help"><span>One 0-3 reading per region. Pre-session is the habit; use post-session when the pain happened during training. The latest reading at any timing drives the back rules; the whole history drives the injury signal. Any positive level is a flare (level 1 is mild: effort-only), and a later level-0 reading ends it.</span> <a class="doc-link" href="#docs?doc=docs/technical/readiness/SYMPTOM-LOGGING.md">Symptom logging</a></p>
      <form id="symptom-form" class="grid-fields">
        <label>Date<input data-symptom="date" type="date"></label>
        <label>Timing<select data-symptom="timing">
          <option value="pre_session">pre-session</option>
          <option value="post_session">post-session</option>
          <option value="next_morning">next morning</option>
        </select></label>
        <label>Region<select data-symptom="region">${regionOptions}</select></label>
        <label>Level<select data-symptom="level"><option>0</option><option>1</option><option>2</option><option>3</option></select></label>
        <label class="grow">Note<input data-symptom="note"></label>
        <details class="advanced choice-details">
          <summary>More details</summary>
          <label>Side<select data-symptom="side">${sideOptions}</select></label>
          <div class="field-block">
            <p class="muted">What it felt like. These are descriptions you chose: no rule, no
              injury signal and no deload reads them.</p>
            ${characterChecklist}
          </div>
        </details>
        <fieldset class="attribution-fields"><legend>Attribution (optional)</legend>
          <p class="muted">A suspected completed session and lift. Onset is required; confidence is a word, not a probability. The injury signal never reads it; a regional deload can narrow its scope to this lift when confidence is likely or strong and the lift is in the region map.</p>
          <label>Onset<input data-symptom="attribution_date" type="date"></label>
          <label>Confidence<select data-symptom="confidence">
            <option value="">not attributed</option>
            <option value="possible">possible</option>
            <option value="likely">likely</option>
            <option value="strong">strong</option>
          </select></label>
          <label>Session<select data-symptom="session"><option value="">none</option></select></label>
          <label>Lift<select data-symptom="exercise"><option value="">session only</option></select></label>
        </fieldset>
        <button class="primary" type="submit">Append symptom</button>
      </form>
    </div>

    <div class="panel" data-state-section="events"><div class="panel-head"><h2>Declared break</h2>
      <span class="muted">holiday, deload or test week</span></div>
      <p class="section-help"><span>A break freezes its weeks: the DUP cycle and the erector ramp do not advance inside it, nothing is edited or deleted, and no load, RIR or set changes.</span> <a class="doc-link" href="#docs?doc=docs/technical/readiness/CONTINUITY.md&anchor=declared-breaks-implemented-2026-10-26">Continuity</a></p>
      <div id="break-list">${breakRows}</div>
      <form id="break-form" class="grid-fields">
        <label>From<input data-break="starts_on" type="date"></label>
        <label>To<input data-break="ends_on" type="date"></label>
        <label>Reason<select data-break="reason">
          <option value="holiday">holiday</option><option value="deload">deload</option>
          <option value="test">test week</option><option value="other">other</option>
        </select></label>
        <label class="grow">Note<input data-break="note"></label>
        <button class="primary" type="submit">Record break</button>
      </form>
      <div id="break-msg" class="muted"></div>
    </div>

    <div class="panel" data-state-section="events"><div class="panel-head"><h2>Block start</h2><span class="muted">resets the ramp</span></div>
      <form id="block-form" class="form-row">
        <label>Date<input data-block="date" type="date"></label>
        <label><input data-block="force" type="checkbox"> reset if already set</label>
        <button class="primary" type="submit">Set block start</button>
      </form>
    </div>`;

  distributeStateForms(formsHost);

  wireChoiceSearch("constraint-exercise-search", "forbidden_exercises");

  const collect = (prefix) => Object.fromEntries(
    [...document.querySelectorAll(`[data-${prefix}]`)].map((el) => [el.dataset[prefix], el.value])
  );
  const PROFILE_ERRORS = {
    competition_date: '[data-profile="competition_date"]',
    sessions_per_week_target: '[data-profile="sessions_per_week_target"]',
    max_session_minutes: '[data-profile="max_session_minutes"]',
    block_start_date: '[data-profile="block_start_date"]',
    main_lift_policy: '[data-profile="main_lift_policy"]',
  };
  const CONSTRAINT_ERRORS = {
    kind: '[data-constraint="kind"]',
    region: '[data-constraint="region"]',
    severity: '[data-constraint="severity"]',
    forbidden_patterns: '[data-choice-group="forbidden_patterns"] input',
    forbidden_exercises: '[data-choice-group="forbidden_exercises"] input',
    since: '[data-constraint="since"]',
    settled_on: '[data-constraint="settled_on"]',
    supersedes_constraint_id: '[data-constraint="supersedes_constraint_id"]',
    evidence: '[data-constraint="evidence"]',
  };
  const save = async (path, payload, target = null, message = "Saved.", mapping = {}) => {
    try {
      await api(path, { method: "POST", body: JSON.stringify(payload) });
      notify(message);
      loadState();
      loadOverview();
      syncSessionTargetBlocker();
    } catch (error) {
      // Errors surface on the sub-page being edited, not always on the overview.
      applyFieldErrors(error, target ? $(target) : stateResultBox(), mapping);
    }
  };
  $("#profile-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const values = collect("profile");
    const exposureTrim = values.exposure_trim_enabled === "on";
    save("/api/state/profile", {
      ...values,
      exposure_trim_enabled: exposureTrim,
      sessions_per_week_target: values.sessions_per_week_target || null,
      max_session_minutes: values.max_session_minutes || null,
    }, null, "Profile saved — new version appended.", PROFILE_ERRORS);
  });
  $("#constraint-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const values = collect("constraint");
    values.forbidden_patterns = checkedChoices("forbidden_patterns");
    values.forbidden_exercises = checkedChoices("forbidden_exercises");
    values.supersedes_constraint_id = values.supersedes_constraint_id
      ? Number(values.supersedes_constraint_id) : null;
    save("/api/state/constraint", values, null,
      values.supersedes_constraint_id ? "Constraint appended; the earlier rule is retired." : "Constraint appended.",
      CONSTRAINT_ERRORS);
  });
  // Delegated: the list is re-rendered after every save, so per-button listeners would leak.
  if (!document.body.dataset.retireConstraintWired) {
    document.body.dataset.retireConstraintWired = "1";
    document.addEventListener("click", async (event) => {
      const button = event.target?.closest?.("[data-retire-constraint]");
      if (!button) return;
      event.preventDefault();
      const constraintId = Number(button.dataset.retireConstraint);
      if (!window.confirm(
        `Retire constraint #${constraintId}? Its history stays visible and it stops applying.`
      )) return;
      try {
        await api("/api/state/constraint/retire", {
          method: "POST", body: JSON.stringify({ constraint_id: constraintId }),
        });
        notify(`Constraint #${constraintId} retired.`);
        loadState();
        loadOverview();
      } catch (error) {
        applyFieldErrors(error, stateResultBox(), {});
      }
    });
  }
  $("#suitability-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const values = collect("suit");
    save("/api/state/suitability", {
      ...values,
      can_do: values.can_do === "yes",
      will_do: values.will_do === "yes",
      feels_bad: values.feels_bad === "yes",
    }, null, "Suitability appended.", { exercise_id: '[data-suit="exercise_id"]' });
  });
  $("#e1rm-form").addEventListener("submit", (event) => {
    event.preventDefault();
    save("/api/state/e1rm", collect("e1rm"), null, "e1RM override appended.", {
      exercise_id: '[data-e1rm="exercise_id"]',
      e1rm_kg: '[data-e1rm="e1rm_kg"]',
      effective_from: '[data-e1rm="effective_from"]',
    });
  });
  document.querySelectorAll("[data-e1rm-withdraw]").forEach((button) => {
    button.addEventListener("click", () => {
      withdrawE1rmOverride(
        button.getAttribute("data-e1rm-withdraw"),
        button.getAttribute("data-e1rm-from") || null,
      );
    });
  });
  $("#test-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const values = collect("test");
    const max = document.querySelector('[data-test="max"]');
    save("/api/state/test", { ...values, max: Boolean(max && max.checked) },
      "#state-result", "Strength test recorded.", {
        exercise_id: '[data-test="exercise_id"]',
        kg: '[data-test="kg"]',
        reps: '[data-test="reps"]',
        date: '[data-test="date"]',
      });
  });
  $("#exposure-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const values = collect("exposure");
    try {
      await api("/api/exposures", { method: "POST", body: JSON.stringify(values) });
      await loadExposureStatus();
    } catch (error) {
      applyFieldErrors(error, $("#exposure-status"), {
        exercise_id: '[data-exposure="exercise_id"]',
      });
    }
  });
  const symptomForm = $("#symptom-form");
  if (symptomForm) {
    const onsetInput = symptomForm.querySelector('[data-symptom="attribution_date"]');
    const timingInput = symptomForm.querySelector('[data-symptom="timing"]');
    const sessionInput = symptomForm.querySelector('[data-symptom="session"]');
    const liftInput = symptomForm.querySelector('[data-symptom="exercise"]');
    let attributionSessions = [];
    const fillLifts = () => {
      const selected = attributionSessions.find((row) => row.session_id === sessionInput.value);
      liftInput.innerHTML = '<option value="">session only</option>' +
        ((selected && selected.lifts) || []).map((item) =>
          '<option value="' + esc(item.exercise_id) + '">' + esc(item.label) +
          (item.known ? "" : " (removed)") + "</option>").join("");
    };
    const loadAttributionOptions = async () => {
      sessionInput.innerHTML = '<option value="">none</option>';
      liftInput.innerHTML = '<option value="">session only</option>';
      attributionSessions = [];
      if (!onsetInput.value) return;
      try {
        const params = new URLSearchParams({
          onset: onsetInput.value, timing: timingInput.value
        });
        const data = await api("/api/symptoms/attribution-options?" + params.toString());
        attributionSessions = data.sessions || [];
        sessionInput.innerHTML = '<option value="">none</option>' +
          attributionSessions.map((row) => '<option value="' + esc(row.session_id) + '">' +
            esc(row.occurred_on) + " · " + esc(row.session_type) + " · " +
            esc(row.source || "session") + "</option>").join("");
        fillLifts();
      } catch (error) {
        sessionInput.innerHTML = '<option value="">unavailable</option>';
      }
    };
    onsetInput.addEventListener("change", loadAttributionOptions);
    timingInput.addEventListener("change", loadAttributionOptions);
    sessionInput.addEventListener("change", fillLifts);
    const pending = window.__pendingSymptomAttribution;
    if (pending) {
      onsetInput.value = pending.date || "";
      timingInput.value = "post_session";
      window.__pendingSymptomAttribution = null;
    }
    loadAttributionOptions().then(() => {
      if (pending && pending.sessionId) {
        sessionInput.value = pending.sessionId;
        fillLifts();
        if (pending.exerciseId) liftInput.value = pending.exerciseId;
      }
    });
  }
  $("#symptom-form").addEventListener("submit", (event) => {
    event.preventDefault();
    save("/api/state/symptom", {
      ...collect("symptom"),
      characters: checkedChoices("symptom_characters"),
    }, null, "Symptom appended.", {
      date: '[data-symptom="date"]',
      region: '[data-symptom="region"]',
      level: '[data-symptom="level"]',
      timing: '[data-symptom="timing"]',
      onset_on: '[data-symptom="attribution_date"]',
      attributed_session_id: '[data-symptom="session"]',
      attributed_exercise_id: '[data-symptom="exercise"]',
      attribution_confidence: '[data-symptom="confidence"]',
    });
  });
  $("#block-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const values = collect("block");
    const force = document.querySelector('[data-block="force"]');
    save("/api/state/block", { ...values, force: Boolean(force && force.checked) },
      "#state-result", "Block start recorded.", {
        date: '[data-block="date"]',
        force: '[data-block="force"]',
      });
  });
  $("#break-form").addEventListener("submit", (event) => {
    event.preventDefault();
    save("/api/state/break", collect("break"), "#break-msg", "Declared break recorded.", {
      starts_on: '[data-break="starts_on"]',
      ends_on: '[data-break="ends_on"]',
      reason: '[data-break="reason"]',
    });
  });
  document.querySelectorAll("[data-cancel-break]").forEach((button) => {
    button.addEventListener("click", () => {
      save("/api/state/break/cancel",
        { break_id: Number(button.dataset.cancelBreak) }, "#break-msg");
    });
  });
}

/* --- docs --------------------------------------------------------------- */
async function loadLogs() {
  try {
    const data = await api("/api/logs?limit=200");
    const rows = (data.logs || []).map((row) =>
      "<tr><td>" + esc(row.time) + "</td><td>" + esc(row.level) + "</td><td>" +
      esc(row.logger) + "</td><td>" + esc(row.message) + "</td></tr>").join("");
    $("#logs-output").innerHTML = rows
      ? "<table><thead><tr><th>time</th><th>level</th><th>logger</th><th>message</th></tr></thead><tbody>" + rows + "</tbody></table>"
      : "<p class='empty'>No log entries yet.</p>";
  } catch (error) {
    $("#logs-output").innerHTML = "<p class='warnbox'>" + esc(error.message) + "</p>";
  }
}

function docsGroups(docs) {
  const groups = [];
  const byKey = new Map();
  docs.forEach((doc) => {
    const key = doc.category || "other";
    let group = byKey.get(key);
    if (!group) {
      group = { key, label: doc.category_label || key, items: [] };
      byKey.set(key, group);
      groups.push(group);
    }
    group.items.push(doc);
  });
  return { groups, byKey };
}

function renderDocsNav(groups, activeKey) {
  const host = $("#docs-nav-items");
  if (!host || !groups.length) return;
  // Boot loads the manifest for the sidebar before any docs page opens; keep the
  // category the page already selected instead of clearing it.
  const previous = host.querySelector("button.active")?.dataset.docsCategory || "";
  const active = activeKey || previous;
  host.innerHTML = groups.map((group) =>
    `<button type="button" data-view="docs" data-docs-category="${esc(group.key)}">${esc(group.label)}</button>`
  ).join("");
  host.querySelectorAll("button").forEach((button) => {
    const category = button.dataset.docsCategory;
    const isActive = category === active;
    button.classList.toggle("active", isActive);
    if (isActive) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
    button.addEventListener("click", () => {
      setView("docs", { category, fromHash: true });
      history.replaceState(null, "", "#docs?category=" + encodeURIComponent(category));
      setSidebar(false);
    });
  });
  if (active) {
    const subgroup = $("#docs-nav-group");
    if (!subgroup) return;
    subgroup.open = true;
    const summary = subgroup.querySelector(":scope > summary");
    if (summary) summary.setAttribute("aria-current", "location");
  }
}

async function loadDocsNav() {
  try {
    const docs = await api("/api/docs");
    const { groups } = docsGroups(docs);
    renderDocsNav(groups, null);
  } catch (error) {
    // The static Docs button remains usable; the page reports the error itself.
  }
}

async function loadDocs(requested, anchor, requestedCategory) {
  try {
    const docs = await api("/api/docs");
    const { groups, byKey } = docsGroups(docs);
    if (!groups.length) return;
    const requestedDoc = requested
      ? docs.find((doc) => doc.name === requested) : null;
    // A document deep link selects its own category; a category link opens that
    // category page; a plain Docs visit opens the first category.
    const group = (requestedDoc && byKey.get(requestedDoc.category)) ||
      byKey.get(requestedCategory) || groups[0];
    const target = requestedDoc ? requestedDoc.name
      : (requested ? null : group.items[0]?.name);
    renderDocsNav(groups, group.key);
    $("#docs-subnav").innerHTML = groups.map((item) =>
      `<a href="#docs?category=${encodeURIComponent(item.key)}"
        data-docs-category="${esc(item.key)}"
        class="${item.key === group.key ? "active" : ""}"
        ${item.key === group.key ? 'aria-current="page"' : ""}>${esc(item.label)}</a>`
    ).join("");
    $("#docs-category-title").textContent = group.label;
    $("#docs-list").innerHTML = group.items.map((doc) =>
      `<a href="#docs?doc=${encodeURIComponent(doc.name)}"
        class="${doc.name === target ? "active" : ""}"
        ${doc.name === target ? 'aria-current="page"' : ""}>${esc(doc.title)}</a>`
    ).join("");
    if (requested && !requestedDoc) {
      $("#doc-body").innerHTML =
        `<p class="warnbox">Unknown document: ${esc(requested)}</p>`;
      return;
    }
    if (target) await loadDoc(target, anchor);
  } catch (error) {
    $("#docs-subnav").innerHTML = "";
    $("#docs-list").innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
    $("#doc-body").innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
}

async function loadDoc(name, anchor) {
  try {
    const doc = await api("/api/docs/" + encodeURIComponent(name));
    $("#doc-body").dataset.loaded = "1";
    $("#doc-body").innerHTML = `<p class="muted">${esc(doc.name)}</p>` + doc.html;
    if (anchor) {
      requestAnimationFrame(() => {
        const target = document.getElementById(anchor);
        if (target) target.scrollIntoView({block: "start"});
      });
    }
  } catch (error) {
    $("#doc-body").innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
}

async function loadExercises() {
  try {
    const list = await api("/api/exercises");
    // Shared by the history editor's canonical exercise selects.
    window.__exerciseList = list;
    return list;
  } catch (error) {
    return [];
  }
}





/* --- weekly volume ledger ------------------------------------------------ */
async function loadVolume() {
  const dateInput = $("#volume-date");
  const date = dateInput.value || $("#prescribe-date").value;
  if (!date) { $("#volume-ledger").innerHTML = "<p class='empty'>Choose a date.</p>"; return; }
  const weeks = Number($("#volume-weeks").value || 4);
  if (!Number.isInteger(weeks) || weeks < 1 || weeks > 52) {
    $("#volume-ledger").innerHTML = "<p class='warnbox'>Weeks must be an integer from 1 to 52.</p>";
    return;
  }
  try {
    const data = await api("/api/volume?date=" + encodeURIComponent(date) + "&weeks=" + weeks);
    if (!data.patterns.length) {
      $("#volume-ledger").innerHTML = "<p class='empty'>No working sets in the window.</p>";
      return;
    }
    const rows = data.patterns.map((row) => `<tr>
      <td><code>${esc(row.pattern)}</code></td>
      <td>${row.raw_average ?? row.average}</td>
      <td>${row.effective_average ?? row.group_average}</td>
      <td>${row.mev ?? "—"}</td>
      <td>${row.mav ? row.mav[0] + "–" + row.mav[1] : "—"}</td>
      <td>${row.mrv ?? "—"}</td>
      <td>${esc(row.status)}</td></tr>`).join("");
    const accounting = data.coverage?.accounting || "hard";
    const heavy = data.heavy_spinal;
    const heavyLine = heavy
      ? `<p class="muted">Heavy spinal sets (RIR ≤ ${heavy.rir_max}): <strong>${heavy.total_sets}</strong>
         in the last ${heavy.window_weeks} weeks. Context only; not load-weighted and not part of the cap.</p>`
      : "";
    $("#volume-ledger").innerHTML = `<p class="muted">${esc(data.from)} to ${esc(data.to)} · accounting <strong>${esc(accounting)}</strong></p>${heavyLine}
      <table><thead><tr><th>pattern</th><th>raw/wk</th><th>effective/wk</th>
      <th>MEV</th><th>MAV</th><th>MRV</th><th>status</th></tr></thead><tbody>${rows}</tbody></table>
      <p class="muted">Effective/wk adds configured indirect work at 0.25; raw/wk is unchanged. MEV/MAV/MRV are configurable coaching landmarks, not measured individual thresholds. <a class="doc-link" href="#docs?doc=docs/archive/VOLUME-MODULATION-PLAN.md&amp;anchor=16-effective-set-audit-and-the-target-decision-step-8-pre-activation">Accounting rules</a></p>`;
  } catch (error) {
    $("#volume-ledger").innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
}

async function loadExposure() {
  const date = $("#prescribe-date").value;
  if (!date) { $("#exposure-report").innerHTML = "<p class='empty'>Choose a date.</p>"; return; }
  try {
    const data = await api(`/api/exposure?date=${encodeURIComponent(date)}`);
    $("#exposure-signal").textContent = data.signal +
      (data.ratio == null ? "" : ` (ratio ${data.ratio.toFixed(2)})`);
    const facts = [
      ["acute 7d", `${data.acute_hard_sets} hard sets`],
      ["chronic 28d", `${data.chronic_hard_sets} (${data.baseline.toFixed(2)}/week)`],
      ["coverage", `${Math.round(data.coverage * 100)}% over ${data.sessions} sessions`],
      ["largest gap", `${data.flags.gap_days} days`],
    ].map(([key, value]) => `<tr><th>${esc(key)}</th><td>${esc(value)}</td></tr>`).join("");
    const abstain = data.abstain.length
      ? `<p class="warnbox">Abstained: ${esc(data.abstain.join(", "))}</p>`
      : "";
    const advisories = data.advisories
      .map((text) => `<p class="warnbox">${esc(text)}</p>`).join("");
    const groups = data.groups.length
      ? `<table><thead><tr><th>group</th><th>ratio</th><th>signal</th></tr></thead><tbody>${
          data.groups.map((group) => `<tr><td><code>${esc(group.group)}</code></td>
            <td>${group.ratio == null ? "—" : group.ratio}</td>
            <td>${esc(group.signal)}</td></tr>`).join("")}</tbody></table>`
      : "";
    $("#exposure-report").innerHTML = `<p class="muted">${esc(data.windows.acute.start)} to ${esc(data.windows.acute.end)} acute;
      ${esc(data.windows.chronic.start)} to ${esc(data.windows.chronic.end)} chronic.</p>
      <table><tbody>${facts}</tbody></table>${abstain}${advisories}${groups}
      <p class="muted">Hard set = working set at RIR ≤ ${data.flags.effort_max_rir}, or a max/test
      exposure. Thresholds are config assumptions, not measured cut-points.</p>`;
  } catch (error) {
    $("#exposure-report").innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
}

async function loadResidual() {
  const date = $("#prescribe-date").value;
  if (!date) { $("#residual-report").innerHTML = "<p class='empty'>Choose a date.</p>"; return; }
  try {
    const data = await api(`/api/residual?date=${encodeURIComponent(date)}`);
    $("#residual-signal").textContent =
      (data.signal_available ? "signal available" : "no signal")
      + (data.evaluation_ready ? " · evaluation-ready" : "");
    const rows = (data.lifts || []).map((lift) => `<tr>
      <td><code>${esc(lift.exercise_id)}</code></td><td>${lift.reps}</td>
      <td>${lift.n}</td><td>${lift.weeks}</td>
      <td>${lift.mean_residual}</td><td>${lift.spread ?? "—"}</td>
      <td>${esc(lift.calibration_scope)}</td><td>${esc(lift.gate)}</td></tr>`).join("");
    const table = rows
      ? `<table><thead><tr><th>lift</th><th>reps</th><th>n</th><th>weeks</th>
         <th>mean residual (m/s)</th><th>spread</th><th>scope</th><th>gate</th></tr></thead>
         <tbody>${rows}</tbody></table>`
      : "";
    const abstain = (data.abstain || [])
      .map((reason) => `<p class="muted">${esc(reason)}</p>`).join("");
    const advisories = (data.advisories || [])
      .map((text) => `<p class="warnbox">${esc(text)}</p>`).join("");
    $("#residual-report").innerHTML = table + abstain + advisories
      + `<p class="muted">Gates: ${data.gates.min_observations} sets for a signal,
         ${data.gates.evaluation_observations} over ${data.gates.evaluation_weeks} weeks for
         evaluation. Negative means slower than the target.</p>`;
  } catch (error) {
    $("#residual-report").innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
}

async function loadShadowReview() {
  const date = $("#prescribe-date").value;
  if (!date) { $("#shadow-report").innerHTML = "<p class='empty'>Choose a date.</p>"; return; }
  try {
    const data = await api(`/api/shadow?date=${encodeURIComponent(date)}`);
    $("#shadow-gate").textContent = data.ready ? "ready to review" : "not ready";
    const checks = (data.checks || []).map((check) => `<tr>
      <td>${esc(check.name)}</td>
      <td>${check.passed ? "pass" : "fail"}</td>
      <td class="muted">${esc(check.detail)}</td></tr>`).join("");
    const actions = Object.entries(data.by_action || {})
      .map(([action, count]) => `<tr><td>${esc(action)}</td><td>${count}</td></tr>`).join("");
    const abstain = (data.abstentions || [])
      .map((reason) => `<p class="muted">${esc(reason)}</p>`).join("");
    $("#shadow-report").innerHTML =
      `<p class="muted">${data.rows} rows over ${data.shadow_days} days · ${data.applied}
        applied · ${data.suggestions} suggestions · ${data.high_signal_days} high-signal
        days.</p>
      <table><thead><tr><th>gate check</th><th>result</th><th>detail</th></tr></thead>
      <tbody>${checks}</tbody></table>
      <table><thead><tr><th>action</th><th>rows</th></tr></thead><tbody>${actions}</tbody></table>
      ${abstain}
      <p class="muted">Activation allowed: <strong>no</strong>. The gate says whether this
        report is substantive enough for a decision; the switch stays off until that decision is
        recorded.</p>`;
  } catch (error) {
    $("#shadow-report").innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
}

async function loadVolumeBudget() {
  const date = $("#prescribe-date").value;
  if (!date) { $("#volume-budget").innerHTML = "<p class='empty'>Choose a date.</p>"; return; }
  try {
    const data = await api(`/api/volume/budget?date=${encodeURIComponent(date)}`);
    const rows = Object.entries(data.targets).map(([key, target]) => {
      const done = data.completed[key] ?? 0;
      const projected = data.projection[key] ?? 0;
      const short = Math.max(0, (data.effective_targets[key] ?? 0) - projected);
      const diag = (data.per_pattern || {})[key] || {};
      const persistent = (diag.persistent || {}).status || "—";
      return `<tr><td><code>${esc(key)}</code></td><td>${fmt(target, 1)}</td>
        <td>${fmt(done, 1)}</td><td>${fmt(projected, 1)}</td><td>${fmt(short, 1)}</td>
        <td>${esc(diag.status || "fixed")}</td>
        <td>${diag.top_up_capacity ? diag.top_up_capacity.sets : "—"}</td>
        <td>${esc(persistent)}</td></tr>`;
    }).join("");
    const blocked = Object.entries(data.per_pattern || {})
      .filter(([, diag]) => diag.status === "under" && diag.top_up_capacity.sets === 0)
      .map(([key]) => key);
    const blockedLine = blocked.length
      ? `<p class="muted">Under with no top-up capacity: ${blocked.map(esc).join(", ")} (programme decision).</p>`
      : "";
    const feasibility = data.feasibility;
    const planLine = data.plan
      ? `<p class="muted">Today <strong>${esc(data.today.session_type)}</strong>: ${esc(data.plan.action)};
         projected ${fmt(data.plan.total_before, 1)} to ${fmt(data.plan.total_after, 1)};
         estimated ${fmt(data.plan.time_minutes, 1)} min.${data.plan.unreachable_sets ? ` Below the band by ${fmt(data.plan.unreachable_sets, 1)} sets.` : ""}</p>`
      : `<p class="muted">Today's session is already recorded.</p>`;
    const comp = data.compensation || {};
    const compLine = comp.enabled
      ? `<p class="muted">Compensation preview (9a, read-only): ${comp.selected
          ? `${esc(comp.selected.exercise_id)} into ${esc(comp.selected.group)} at ${fmt(comp.selected.sets, 1)} sets (weight ${fmt(comp.selected.weight, 2)})`
          : esc(comp.status)}. No prescription change.</p>`
      : "";
    const drop = data.drop || null;
    const dropLine = drop
      ? `<p class="muted">Drop: ${drop.applied
          ? `${esc(drop.session_type)} replaces ${esc(
              (drop.note && drop.note.original_session_type) || "today's session"
            )}; ${fmt(drop.note.freed_sets, 1)} sets freed`
          : `held — ${esc((drop.note && drop.note) || drop.status)}`}. No prescription change from this panel.</p>`
      : "";
    $("#volume-budget").innerHTML = `
      <p class="muted">Week ${esc(data.week.start)} to ${esc(data.week.end)} · target ${fmt(data.total_target, 1)} ·
        exempt ${fmt(Object.values(data.exempt).reduce((a, b) => a + b, 0), 1)} ·
        effective ${fmt(data.total_effective, 1)} ·
        completed ${fmt(Object.values(data.completed).reduce((a, b) => a + b, 0), 1)} ·
        projected ${fmt(data.total_projected, 1)} · band ±${fmt(data.band.total, 1)}</p>
      <p class="muted">Session cap ${data.session_cap.total} sets · sessions ${data.sessions_done}/${data.sessions_target} ·
        minimum ${feasibility.min_sessions} · ${feasibility.reachable ? "reachable" : "unreachable"}</p>
      <table><thead><tr><th>pattern</th><th>target</th><th>done</th><th>projected</th><th>short</th>
        <th>status</th><th>cap</th><th>4-wk</th></tr></thead>
      <tbody>${rows}</tbody></table>
      ${blockedLine}
      ${planLine}
      ${dropLine}
      ${compLine}
      <p class="muted">${esc(data.note)}</p>`;
  } catch (error) {
    $("#volume-budget").innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
}

/* --- regime change ------------------------------------------------------ */
async function loadRegime() {
  const date = $("#regime-date").value || $("#prescribe-date").value;
  if (!date) { $("#regime-result").innerHTML = "<p class='empty'>Choose a date.</p>"; return; }
  $("#regime-msg").textContent = "Checking…";
  try {
    const data = await api(`/api/regime?date=${encodeURIComponent(date)}&weeks=8`);
    const rows = (data.findings || []).map((finding) => {
      const subs = (finding.substitutes || []).map((sub) =>
        `<div>${esc(sub.exercise_id)}: ${sub.baseline_sets} → ${sub.current_sets} sets
         (+${sub.increase})</div>`).join("") || "<span class='muted'>no same-pattern substitute</span>";
      return `<tr><td><strong>${esc(finding.main_lift)}</strong>
        <div class="muted">${esc(finding.pattern || "—")} · ${esc(finding.kind)}</div></td>
        <td>${finding.baseline_sets} → ${finding.current_sets}<div class="muted">sets</div></td>
        <td>${finding.drop_pct}%</td><td>${subs}</td></tr>`;
    }).join("");
    if (rows) {
      $("#regime-result").innerHTML = `<table><thead><tr><th>Main lift</th><th>Volume</th>
        <th>drop</th><th>Same-pattern rise</th></tr></thead><tbody>${rows}</tbody></table>
        <p class="muted">${esc(data.note)}</p>`;
    } else {
      const coverage = data.coverage || {};
      $("#regime-result").innerHTML = `<p><strong>No regime change detected.</strong></p>
        <p class="muted">Checked ${coverage.main_lifts_checked ?? 0} main lift(s) with at least
        four baseline sets. No main lift fell to 25% or less of its prior volume while a
        same-pattern substitute rose by two or more sets in this window.</p>
        <p class="muted">${esc(data.note)}</p>`;
    }
    $("#regime-msg").textContent = "Checked " + data.coverage.main_lifts_checked + " main lift(s).";
  } catch (error) {
    $("#regime-result").innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
    $("#regime-msg").textContent = "";
  }
}
$("#regime-run").addEventListener("click", loadRegime);

/* --- continuity calibration --------------------------------------------- */
async function loadContinuity() {
  const date = $("#continuity-date").value || $("#prescribe-date").value;
  if (!date) { $("#continuity-model").innerHTML = "<p class='empty'>Choose a date.</p>"; return; }
  try {
    const data = await api(`/api/continuity?date=${encodeURIComponent(date)}`);
    $("#continuity-relax").checked = !!data.allow_relax_fixed;
    const c = data.calibration;
    $("#continuity-status").textContent = c.applied
      ? "calibrated factors applied"
      : "fixed rule in use";
    const rows = Object.keys(c.bands).map((key) => {
      const b = c.bands[key];
      const ci = b.ci_low == null ? "—" : `${b.ci_low}–${b.ci_high}`;
      return `<tr><td><strong>${esc(key)}</strong></td><td>${b.n}</td>
        <td>${b.median == null ? "—" : b.median}</td><td>${ci}</td>
        <td>${b.fixed}</td><td><strong>${b.factor}</strong></td>
        <td>${esc(b.status)}${b.applied ? " · applied" : ""}</td>
        <td class="muted">${esc(b.reason)}</td></tr>`;
    }).join("");
    $("#continuity-model").innerHTML = `<p class="muted">${c.n_total} return(s);
      ${c.applied ? "calibrated factors applied" : "fixed rule in use"}.</p>
      <table><thead><tr><th>band</th><th>n</th><th>median</th><th>95% CI</th>
      <th>fixed</th><th>factor</th><th>status</th><th>reason</th></tr></thead>
      <tbody>${rows}</tbody></table>`;
  } catch (error) {
    $("#continuity-model").innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
}

$("#continuity-save").addEventListener("click", async () => {
  const value = $("#continuity-relax").checked;
  $("#continuity-msg").textContent = "Saving…";
  try {
    const data = await api("/api/continuity/settings", {
      method: "POST", body: JSON.stringify({ allow_relax_fixed: value }),
    });
    $("#continuity-relax").checked = !!data.allow_relax_fixed;
    $("#continuity-msg").textContent = "Saved";
    notify("Continuity setting saved.");
    await loadContinuity();
  } catch (error) {
    $("#continuity-msg").textContent = error.message;
  }
});


/* --- programme ---------------------------------------------------------- */
function programmeStatus(entry) {
  if (entry.deload_applied || entry.deload_reason) return "deload";
  if (entry.deload_suggestion) return "suggested deload";
  if (!entry.prescription.executable) return "not executable";
  return entry.prescription.fallback_level || "forecast";
}

function renderProgramme(entries, fromCache = false) {
  if (!entries.length) {
    $("#programme-result").innerHTML = "<p class='warnbox'>No sessions in that horizon.</p>";
    return;
  }
  const cacheNote = fromCache
    ? `<p class="muted">Loaded from this session's cache for these form options. Switching an
       option back can restore its earlier build without rebuilding.</p>`
    : "";
  const rows = entries.map((entry) => {
    const stress = entry.prescription.notes?.recent_stress || {};
    const items = entry.prescription.items.map((item) => {
      const st = stress[item.exercise_id];
      const lr = (entry.prescription.notes?.per_lift_adjustment || {})[item.exercise_id];
      const tag = st && st.status === "high" ? " · high stress" :
        (st && st.status === "normal" ? " · normal stress" : "");
      const rtag = lr && lr.triggered ? ` · lift step ${lr.adjustment}` : "";
      const effort = item.effort_model === "quality"
        ? "quality stop" : `RIR ${esc(item.rir_target)}`;
      return `<li>${esc(item.exercise_id)} — ${item.sets}×${item.reps_low}-${item.reps_high}
       @ ${fmt(item.load_kg)} kg, ${effort}${tag}${rtag}</li>`;
    }).join("");
    const vp = entry.prescription.notes?.volume_panel;
    const budgetOn = entry.prescription.notes?.volume_budget?.enabled;
    const volumeTag = budgetOn && vp
      ? `<div class="muted">week ${fmt(vp.after, 1)}/${fmt(vp.target, 1)} sets · ${fmt(vp.remaining, 1)} remaining</div>`
      : "";
    const warn = entry.prescription.warnings.length
      ? `<details><summary>${entry.prescription.warnings.length} warning(s)</summary><ul>${entry.prescription.warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul></details>`
      : "<span class='empty'>none</span>";
    return `<tr>
      <td>${esc(entry.date)}</td>
      <td><strong>${esc(sessionLabel(entry.session_type))}</strong>
        ${entry.prescription.notes?.selection?.requested
          ? `<div class="muted">selection ${entry.prescription.notes.selection.applied ? "applied" : "preview"}</div>`
          : ""}</td>
      <td>${esc(programmeStatus(entry))}</td>
      <td><ul class="plain">${items}</ul>
        ${entry.deload_reason ? `<p class="warnbox">deload applied: ${esc(entry.deload_reason)}</p>` : ""}
        ${entry.deload_suggestion ? `<p class="warnbox">deload suggested: ${esc(entry.deload_suggestion)}</p>` : ""}
        ${volumeTag}
        ${warn}</td>
    </tr>`;
  }).join("");
  $("#programme-result").innerHTML = `<div class="panel">${cacheNote}<table>
    <thead><tr><th>Date</th><th>Session type</th><th>Status</th><th>Session</th></tr></thead>
    <tbody>${rows}</tbody></table></div>`;
}

let programmeBusy = false;
let programmeQueued = false;
let programmeHasResult = false;
const PROGRAMME_JOB_STORAGE = "strength-coach.programme.job";
const PROGRAMME_CACHE_PREFIX = "strength-coach.programme.cache:";

function clearProgrammeCache() {
  let removed = 0;
  for (let index = sessionStorage.length - 1; index >= 0; index -= 1) {
    const key = sessionStorage.key(index);
    if (key && key.startsWith(PROGRAMME_CACHE_PREFIX)) {
      sessionStorage.removeItem(key);
      removed += 1;
    }
  }
  sessionStorage.removeItem(PROGRAMME_JOB_STORAGE);
  programmeHasResult = false;
  $("#programme-result").innerHTML =
    "<p class='muted'>Cached forecasts cleared. Build the forecast to create a new one.</p>";
  $("#settings-clear-programme-cache-msg").textContent =
    `Cleared ${removed} cached forecast${removed === 1 ? "" : "s"}.`;
}
$("#settings-clear-programme-cache")?.addEventListener("click", clearProgrammeCache);

function programmePayload() {
  const applySelection = $("#programme-apply-selection").checked;
  return {
    weeks: Number($("#programme-weeks").value || 4),
    remaining: $("#programme-remaining").checked,
    start: $("#programme-start").value || null,
    sessions_per_week: Number($("#programme-per-week").value || 3),
    start_session_type: $("#programme-session-type").value || "auto",
    apply_selection: applySelection,
    selection_confirmed: applySelection && $("#programme-selection-confirm").checked,
  };
}

async function programmeKey(payload) {
  const data = await api("/api/programme/key", {
    method: "POST", body: JSON.stringify(payload),
  });
  return data.cache_key;
}

function readProgrammeCache(key) {
  try {
    const raw = sessionStorage.getItem(PROGRAMME_CACHE_PREFIX + key);
    return raw ? JSON.parse(raw) : null;
  } catch (error) {
    return null;
  }
}

function writeProgrammeCache(key, data) {
  try {
    sessionStorage.setItem(PROGRAMME_CACHE_PREFIX + key, JSON.stringify(data));
  } catch (error) {
    // A full sessionStorage must not break the forecast.
  }
}

async function pollProgrammeJob(jobId, key) {
  for (;;) {
    const job = await api("/api/programme/jobs/" + encodeURIComponent(jobId));
    if (job.status === "done") {
      writeProgrammeCache(key, job.result);
      sessionStorage.removeItem(PROGRAMME_JOB_STORAGE);
      return job.result;
    }
    if (job.status === "error") {
      sessionStorage.removeItem(PROGRAMME_JOB_STORAGE);
      throw new Error(job.error || "programme build failed");
    }
    await new Promise((resolve) => setTimeout(resolve, 700));
  }
}

async function restoreProgramme() {
  if (programmeBusy || programmeHasResult) return;
  const payload = programmePayload();
  if (!payload.start && !payload.remaining) return;
  try {
    const key = await programmeKey(payload);
    const cached = readProgrammeCache(key);
    if (cached) {
      renderProgramme(cached.entries || [], true);
      programmeHasResult = true;
      return;
    }
    const jobId = sessionStorage.getItem(PROGRAMME_JOB_STORAGE);
    if (!jobId) return;
    programmeBusy = true;
    const data = await pollProgrammeJob(jobId, key);
    renderProgramme(data.entries || []);
    programmeHasResult = true;
  } catch (error) {
    sessionStorage.removeItem(PROGRAMME_JOB_STORAGE);
    $("#programme-result").innerHTML = "<p class='warnbox'>" + esc(error.message) + "</p>";
  } finally {
    programmeBusy = false;
  }
}

function programmeSelectionChanged() {
  syncProgrammeSelection();
  if (programmeBusy) {
    programmeQueued = true;
  } else if (programmeHasResult) {
    $("#programme-result").innerHTML =
      "<p class='muted'>Selection options changed. The previous result is hidden; cached builds are kept per option set, so unticking an option can restore its earlier build.</p>";
    programmeHasResult = false;
  }
}

function syncProgrammeSelection() {
  const on = $("#programme-apply-selection").checked;
  $("#programme-selection-confirm-wrap").hidden = !on;
  if (!on) {
    $("#programme-selection-confirm").checked = false;
  }
}
$("#programme-apply-selection")?.addEventListener("change", programmeSelectionChanged);
$("#programme-selection-confirm")?.addEventListener("change", programmeSelectionChanged);
syncProgrammeSelection();

function programmeFormChanged() {
  if (programmeBusy) return;
  $("#programme-result").innerHTML =
    "<p class='muted'>Inputs changed; build the forecast to refresh it.</p>";
  programmeHasResult = false;
}

async function runProgramme() {
  if (programmeBusy) {
    programmeQueued = true;
    return;
  }
  programmeBusy = true;
  programmeQueued = false;
  const payload = programmePayload();
  const button = $("#programme-form button[type='submit']");
  $("#programme-result").innerHTML = "<p class='empty'>Building forecast… this can take a few seconds.</p>";
  button.disabled = true;
  try {
    const key = await programmeKey(payload);
    const cached = readProgrammeCache(key);
    if (cached) {
      renderProgramme(cached.entries || [], true);
      programmeHasResult = true;
      return;
    }
    const job = await api("/api/programme/jobs", {
      method: "POST", body: JSON.stringify(payload),
    });
    sessionStorage.setItem(PROGRAMME_JOB_STORAGE, job.job_id);
    const data = await pollProgrammeJob(job.job_id, key);
    if (!programmeQueued) {
      renderProgramme(data.entries || []);
      programmeHasResult = true;
    }
  } catch (error) {
    sessionStorage.removeItem(PROGRAMME_JOB_STORAGE);
    if (!programmeQueued) {
      $("#programme-result").innerHTML = "<p class='warnbox'>" + esc(error.message) + "</p>";
    }
  } finally {
    button.disabled = false;
    programmeBusy = false;
    if (programmeQueued) {
      programmeQueued = false;
      runProgramme();
    }
  }
}

/* --- cardio ------------------------------------------------------------- */
function cardioWeeklyChart(data) {
  const weeks = Object.entries(data.weekly_minutes || {}).sort(([a], [b]) => a.localeCompare(b));
  if (!weeks.length) return "<p class='empty'>No logged cardio weeks to chart in this window.</p>";
  return groupedBarChart({
    title: "Logged cardio minutes by recorded ISO week",
    xTitle: "ISO week", yTitle: "Logged minutes",
    categories: weeks.map(([week]) => ({label: week})),
    series: [{id: "minutes", label: "Logged cardio minutes", values: weeks.map(([, minutes]) => minutes)}],
    referenceLines: [
      {value: Number(data.reference_min), label: "WHO reference lower bound (context only)"},
      {value: Number(data.reference_max), label: "WHO reference upper bound (context only)"},
    ],
    note: "Only ISO weeks with logged sessions are shown; weeks without entries are omitted, not " +
      "treated as zero or evidence of inactivity. Reference lines are context, not personal targets; " +
      "the first and last weeks may be partial within the selected date window.",
  });
}

function cardioWeeks() {
  return Number($("#cardio-weeks")?.value || 12);
}

/**
 * Recorded activity is imported, not logged: it is classified by the backend cascade and shown
 * read-only. Unclassified minutes are printed as their own number so a missing MET or heart rate
 * never reads as a zero-activity day.
 */
async function loadRecordedActivity(weeks) {
  const target = $("#cardio-hk-result");
  if (!target) return;
  try {
    const data = await api("/api/cardio/summary?weeks=" + encodeURIComponent(weeks));
    const policy = data.policy || {};
    const rolling = data.rolling || {};
    const week28 = rolling["28d"] || {};
    const week7 = rolling["7d"] || {};
    const pct = (share) => (share == null ? "unknown" : Math.round(share * 100) + "%");
    const resistanceShare = week28.equivalent_minutes
      ? Math.round(((data.years?.[new Date().getFullYear()]?.resistance_classified_minutes ?? 0) /
          (data.years?.[new Date().getFullYear()]?.equivalent_minutes || 1)) * 100) + "%"
      : "unknown";

    const weekRows = (data.weeks || []).slice().reverse().map((week) =>
      "<tr><td>" + esc(week.iso_week) + "</td>" +
      "<td>" + Math.round(week.equivalent_minutes) + "</td>" +
      "<td>" + Math.round(week.moderate_minutes) + "</td>" +
      "<td>" + Math.round(week.vigorous_minutes) + "</td>" +
      "<td>" + Math.round(week.resistance_minutes) + "</td>" +
      "<td>" + Math.round(week.unclassified_minutes) + "</td></tr>").join("");

    const yearRows = Object.entries(data.years || {}).map(([year, value]) =>
      "<tr><td>" + esc(year) + "</td>" +
      "<td>" + Math.round(value.equivalent_minutes) + "</td>" +
      "<td>" + Math.round(value.resistance_minutes) + "</td>" +
      "<td>" + pct(value.classified_share) + "</td>" +
      "<td>" + Math.round(value.unclassified_minutes) + "</td></tr>").join("");

    const workouts = await api("/api/cardio/workouts?limit=25");
    const workoutRows = (workouts.workouts || []).map((workout) =>
      "<tr" + (workout.hidden ? " class='muted'" : "") + "><td>" + esc(workout.started_at.slice(0, 10)) +
      "</td><td>" + esc(workout.activity) + "</td><td>" + workout.minutes + " min</td><td>" +
      esc(workout.source || "") + "</td><td>" +
      (workout.session_id ? "linked" : "&mdash;") + "</td><td>" +
      (workout.hidden ? "hidden" : "") + "</td><td>" +
      "<button class='link' data-workout='" + esc(workout.id) + "' data-hidden='" +
      (workout.hidden ? "false" : "true") + "'>" +
      (workout.hidden ? "Show" : "Hide") + "</button></td></tr>").join("");

    target.innerHTML =
      "<div class='cards'>" +
      "<div class='card'><div class='label'>Last 7 days</div><div class='value'>" +
        Math.round(week7.equivalent_minutes || 0) + " min</div><div class='sub'>WHO-equivalent</div></div>" +
      "<div class='card'><div class='label'>Last 28 days</div><div class='value'>" +
        Math.round(week28.equivalent_minutes || 0) + " min</div><div class='sub'>WHO-equivalent</div></div>" +
      "<div class='card'><div class='label'>Resistance share</div><div class='value'>" +
        resistanceShare + "</div><div class='sub'>this calendar year</div></div>" +
      "</div>" +
      "<h3>Weeks</h3><table class='table'><thead><tr><th>Week</th><th>Equiv</th><th>Mod</th>" +
      "<th>Vig</th><th>Resist</th><th>Unclassified</th></tr></thead><tbody>" +
      (weekRows || "<tr><td colspan='6' class='muted'>no weeks</td></tr>") + "</tbody></table>" +
      "<h3>Years</h3><table class='table'><thead><tr><th>Year</th><th>Equiv</th><th>Resist</th>" +
      "<th>Classified</th><th>Unclassified</th></tr></thead><tbody>" +
      (yearRows || "<tr><td colspan='5' class='muted'>no years</td></tr>") + "</tbody></table>" +
      "<p class='muted'>Max HR " + esc(policy.max_hr_bpm) + " bpm · MET bands " +
      esc((policy.met_bands || []).join("–")) + " · " + esc(policy.equivalent_rule || "") +
      ". Unclassified minutes are not zero: they mean the workout had neither a MET value nor a heart rate.</p>" +
      "<h3>Recent workouts</h3><p class='muted'>Hiding removes a workout from every metric without " +
      "deleting it; the record stays and Show restores it.</p>" +
      "<table><thead><tr><th>Date</th><th>Activity</th><th>Duration</th><th>Source</th>" +
      "<th>Session</th><th></th><th></th></tr></thead><tbody>" +
      (workoutRows || "<tr><td colspan='7' class='muted'>no workouts</td></tr>") +
      "</tbody></table>";

    target.querySelectorAll("button[data-workout]").forEach(function (button) {
      button.addEventListener("click", async function () {
        button.disabled = true;
        try {
          await api("/api/cardio/visibility", {
            method: "POST",
            body: {
              workout_id: button.dataset.workout,
              hidden: button.dataset.hidden === "true",
            },
          });
          await loadRecordedActivity(weeks);
        } catch (error) {
          button.disabled = false;
          button.textContent = "error";
        }
      });
    });
  } catch (error) {
    target.innerHTML = "<p class='warnbox'>" + esc(error.message) + "</p>";
  }
}

$("#cardio-weeks").addEventListener("change", () => loadRecordedActivity(cardioWeeks()));

/* --- measurements ------------------------------------------------------- */
let lastMeasurements = null;

function measurementHistoryChart(data, metricKey, perMetric = false, windowLabel = null) {
  const metric = (data.summary || []).find((item) => item.key === metricKey);
  if (!metric) return "<p class='empty'>Select a configured measurement to view its observations.</p>";
  const entries = (data.entries || []).filter((item) => item.metric_key === metricKey);
  if (!entries.length) return "<p class='empty'>No recorded observations for this metric in the returned history.</p>";
  const unit = String(metric.unit || "recorded units");
  const byMethod = new Map();
  entries.forEach((entry) => {
    const method = String(entry.method || "Method not recorded");
    if (!byMethod.has(method)) byMethod.set(method, []);
    byMethod.get(method).push({
      date: entry.measured_on,
      value: entry.value,
      label: `${method} · ${entry.value} ${unit}`,
    });
  });
  const series = [...byMethod.entries()].sort(([a], [b]) => a.localeCompare(b)).map(([method, points], index) => ({
    id: `method-${index}`,
    label: method,
    line: false,
    points,
  }));
  const note = perMetric
    ? "Independent recorded observations for this metric in " +
      (windowLabel || "the selected window") + " (" + entries.length + "); methods separated; " +
      "same-day entries remain separate markers; no averaging, interpolation or inferred measurements."
    : "Independent recorded observations from the " + Number((data.entries || []).length) + " entries " +
      "currently returned across all metrics (newest-first pages; 50 per request). Methods are separated; " +
      "same-day entries remain separate markers, with no averaging, interpolation or inferred measurements.";
  return dateSeriesChart({
    title: metric.label + " · recorded observations by method",
    xTitle: "Measurement date", yTitle: unit,
    series,
    tooltip: (point, item) => point.date + " · " + item.label + ": " + point.value + " " + unit,
    note: note,
  });
}

function measureSideParts(metric) {
  // "Grip strength (left)" -> base "Grip strength", side "left"; a label without a trailing
  // parenthetical keeps the whole label as its base and has no side.
  const label = String(metric.label == null ? metric.key : metric.label).trim();
  const match = label.match(/^(.*?)\s*\(([^)]+)\)\s*$/);
  return match ? {base: match[1].trim(), side: match[2].trim()} : {base: label, side: ""};
}

function measureChartGroups(summary) {
  // One chart per metric with recorded data, except a metric that declares compare_with: that
  // pair shares one chart so the difference is visible. Pairing is display-only; the values
  // stay two independent series and nothing is combined or derived (DEC-GRIP-02).
  const all = summary || [];
  const byKey = new Map(all.map((metric) => [metric.key, metric]));
  const partners = new Set(all.map((metric) => metric.compare_with).filter(Boolean));
  const groups = [];
  all.forEach((metric) => {
    const hasData = Number(metric.count || 0) > 0;
    if (metric.compare_with) {
      const partner = byKey.get(metric.compare_with);
      if (!partner || (!hasData && !(Number(partner.count || 0) > 0))) return;
      const ordered = [partner, metric];
      const parts = ordered.map(measureSideParts);
      const paired = parts[0].base === parts[1].base;
      const sides = paired ? Object.fromEntries(ordered.map((item, index) => [item.key, parts[index].side])) : null;
      groups.push({
        key: metric.key,
        pair: true,
        metrics: ordered,
        sides,
        title: paired && parts.every((part) => part.side)
          ? parts[0].base + " \u2014 " + parts.map((part) => part.side).join(" vs ")
          : String(partner.label) + " vs " + String(metric.label),
      });
      return;
    }
    if (hasData && !partners.has(metric.key)) {
      groups.push({key: metric.key, pair: false, metrics: [metric], sides: null, title: String(metric.label)});
    }
  });
  return groups;
}

function renderMeasurements(data) {
  lastMeasurements = data;
  const page = data.page || {};
  const older = page.next_offset == null ? "" :
    `<button class="ghost" type="button" id="measure-older">Load older measurements (offset ${page.next_offset})</button>`;
  const all = data.summary || [];
  const filter = $("#measure-filter").value;
  const summary = all.filter((m) => !filter || m.key === filter);
  const select = $("#measure-metric");
  if (!select.options.length) {
    select.innerHTML = all.map((m) =>
      `<option value="${esc(m.key)}">${esc(m.label)} (${esc(m.unit || "no unit")})</option>`
    ).join("");
  }
  const filterSelect = $("#measure-filter");
  if (filterSelect.options.length <= 1) {
    filterSelect.innerHTML = '<option value="">all metrics</option>' + all.map((m) =>
      `<option value="${esc(m.key)}">${esc(m.label)}</option>`).join("");
  }
  const rows = summary.map((m) => {
    const latest = m.latest_value == null ? "—" : `${m.latest_value} ${m.unit || ""}`;
    const change = m.change == null ? "" :
      `${m.change > 0 ? "+" : ""}${m.change} ${m.unit || ""}`;
    return `<tr><td><strong>${esc(m.label)}</strong>
      <div class="muted">${esc(m.key)} · ${m.higher_is_better ? "higher is better" : "lower is better"}</div></td>
      <td>${esc(latest)}</td><td>${esc(change)}</td>
      <td>${m.count}${m.latest_on ? `<div class="muted">${esc(m.latest_on)}</div>` : ""}</td></tr>`;
  }).join("");
  const entries = (data.entries || []).filter((e) => !filter || e.metric_key === filter)
    .slice().reverse().map((e) => `
    <tr><td>${esc(e.measured_on)}</td><td>${esc(e.metric_key)}</td>
    <td>${e.value}</td><td>${esc(e.method || "")}</td></tr>`).join("");
  // The table follows the filter; a paired chart keeps both hands so a filtered view still
  // shows the comparison it is asking about.
  const chartGroups = measureChartGroups(all).filter((group) =>
    !filter || group.metrics.some((metric) => metric.key === filter));
  const chartPanel = chartGroups.length
    ? '<div id="measure-charts">' + chartGroups.map((group) =>
        '<div class="health-trend-chart" data-measure-chart="' + esc(group.key) + '">' +
        '<h3>' + esc(group.title) + '</h3><p class="empty">Loading…</p></div>'
      ).join("") + '</div>'
    : "<p class='empty'>No recorded measurements yet.</p>";
  $("#measure-result").innerHTML =
    '<div class="panel"><div class="panel-head"><h2>Latest</h2></div>' +
    '<table><thead><tr><th>Metric</th><th>Latest</th><th>Change</th><th>Entries</th></tr></thead>' +
    '<tbody>' + rows + '</tbody></table></div>' +
    '<div class="panel"><div class="panel-head"><h2>Recorded trends</h2></div>' + chartPanel + '</div>' +
    '<div class="panel"><div class="panel-head"><h2>Recent entries</h2></div>' +
    (entries
      ? '<table><thead><tr><th>Date</th><th>Metric</th><th>Value</th><th>Method</th></tr></thead>' +
        '<tbody>' + entries + '</tbody></table>' + older
      : "<p class='empty'>No measurements yet.</p>") +
    '</div>';
  loadMeasureCharts(chartGroups);
  const olderButton = document.getElementById("measure-older");
  if (olderButton) olderButton.addEventListener("click", () => loadMeasurements(page.next_offset));
}

let measureChartGeneration = 0;

function measureWindowFrom(value, now = new Date()) {
  const months = Number(value);
  if (!Number.isFinite(months) || months <= 0) return "";
  return formatLocalDate(new Date(now.getFullYear(), now.getMonth() - months, now.getDate()));
}

function measureWindowLabel(value) {
  return String(value) === "all" ? "all history" : "the last " + Number(value) + " months";
}

async function fetchMeasurementWindow(metricKey, from, to) {
  // The API caps one page at 200; walk the pages so a selected window is complete.
  const entries = [];
  let offset = 0;
  for (let page = 0; page < 10; page += 1) {
    const query = new URLSearchParams({
      metric_key: metricKey, limit: "200", offset: String(offset),
    });
    if (from) query.set("from", from);
    if (to) query.set("to", to);
    const data = await api("/api/measurements?" + query.toString());
    entries.push(...(data.entries || []));
    if (data.page == null || data.page.next_offset == null) break;
    offset = data.page.next_offset;
  }
  entries.sort((a, b) => String(a.measured_on).localeCompare(String(b.measured_on)));
  return entries;
}

function measureSeriesLabel(metric, group) {
  const unit = metric.unit ? " (" + metric.unit + ")" : "";
  const side = group.sides ? group.sides[metric.key] : "";
  return side ? side.charAt(0).toUpperCase() + side.slice(1) + unit : String(metric.label) + unit;
}

function measurementComparisonChart(group, entriesByKey, windowLabel) {
  // Two independent series on one axis: the gap between them is the recorded between-hand
  // difference, not a computed value. Each hand's own points are joined; no point is imputed.
  const series = group.metrics.map((metric, index) => ({
    id: metric.key,
    label: measureSeriesLabel(metric, group),
    className: "chart-series-" + index,
    line: true,
    points: (entriesByKey[metric.key] || []).map((entry) => ({
      date: entry.measured_on,
      value: entry.value,
      label: entry.method ? String(entry.method) : "",
    })),
  }));
  const total = series.reduce((sum, item) => sum + item.points.length, 0);
  const window = windowLabel || "the selected window";
  if (!total) {
    return "<p class='empty'>No recorded observations for this pair in " + esc(window) + ".</p>";
  }
  return dateSeriesChart({
    title: group.title + " · recorded observations",
    xTitle: "Measurement date",
    yTitle: group.metrics[0].unit || "recorded units",
    series,
    note: "Independent recorded observations for each series in " + esc(window) + " (" + total + " total); " +
      "a line joins only that series' own points; no averaging, interpolation or derived difference.",
  });
}

function measureGroupChart(group, entriesByKey, windowLabel) {
  if (!group.pair) {
    const metric = group.metrics[0];
    return measurementHistoryChart(
      {summary: [metric], entries: entriesByKey[metric.key] || []}, metric.key, true, windowLabel);
  }
  return measurementComparisonChart(group, entriesByKey, windowLabel);
}

async function loadMeasureCharts(groups) {
  const generation = ++measureChartGeneration;
  const windowValue = $("#measure-window") ? $("#measure-window").value : "12";
  const from = measureWindowFrom(windowValue);
  const to = today();
  const windowLabel = measureWindowLabel(windowValue);
  await Promise.all((groups || []).map(async (group) => {
    const host = document.querySelector('[data-measure-chart="' + group.key + '"]');
    if (!host) return;
    try {
      const loaded = {};
      await Promise.all(group.metrics.map(async (metric) => {
        loaded[metric.key] = await fetchMeasurementWindow(metric.key, from, to);
      }));
      if (generation !== measureChartGeneration) return;
      host.innerHTML = '<h3>' + esc(group.title) + '</h3>' +
        measureGroupChart(group, loaded, windowLabel);
    } catch (error) {
      if (generation === measureChartGeneration) {
        host.innerHTML = '<h3>' + esc(group.title) + '</h3><p class="warnbox">' +
          esc(error.message) + '</p>';
      }
    }
  }));
}

$("#measure-filter").addEventListener("change", () => {
  if (lastMeasurements) renderMeasurements(lastMeasurements);
});

$("#measure-window").addEventListener("change", () => {
  if (lastMeasurements) renderMeasurements(lastMeasurements);
});

async function loadMeasurements(offset = 0) {
  try {
    const data = await api(`/api/measurements?limit=50&offset=${Number(offset) || 0}`);
    if (Number(offset) > 0 && lastMeasurements) {
      renderMeasurements({
        ...data,
        entries: [...(lastMeasurements.entries || []), ...(data.entries || [])],
      });
    } else {
      renderMeasurements(data);
    }
  } catch (error) {
    $("#measure-result").innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
}

$("#measure-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = $("#measure-form button[type='submit']");
  button.disabled = true;
  try {
    const data = await api("/api/measurements", {
      method: "POST",
      body: JSON.stringify({
        metric: $("#measure-metric").value,
        date: $("#measure-date").value || null,
        value: $("#measure-value").value,
        method: $("#measure-method").value || null,
        note: $("#measure-note").value || null,
      }),
    });
    renderMeasurements(data);
    $("#measure-value").value = "";
    $("#measure-note").value = "";
  } catch (error) {
    applyFieldErrors(error, $("#measure-result"), {
      metric: "#measure-metric",
      date: "#measure-date",
      value: "#measure-value",
      method: "#measure-method",
    });
  } finally {
    button.disabled = false;
  }
});

$("#programme-form").addEventListener("submit", (event) => {
  event.preventDefault();
  runProgramme();
});
$("#programme-form").addEventListener("input", programmeFormChanged);
$("#logs-refresh").addEventListener("click", loadLogs);

/* --- settings ----------------------------------------------------------- */
const SETTINGS_TARGET_KEY = "strength-coach.minimumTarget";
const SETTINGS_THEME_KEY = "strength-coach.theme";
const SETTINGS_ESTIMATES_KEY = "strength-coach.showModelEstimates";

function storedThemeMode() {
  const mode = localStorage.getItem(SETTINGS_THEME_KEY) || "system";
  return ["system", "light", "dark"].includes(mode) ? mode : "system";
}

function resolvedTheme(mode) {
  if (mode === "system") {
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches
      ? "dark" : "light";
  }
  return mode;
}

function applyTheme(mode) {
  const resolved = resolvedTheme(mode);
  document.documentElement.dataset.theme = resolved;
  document.documentElement.style.colorScheme = resolved;
  const select = $("#settings-theme");
  if (select) select.value = mode;
}

function setTheme(mode) {
  localStorage.setItem(SETTINGS_THEME_KEY, mode);
  applyTheme(mode);
  notify("Theme set to " + mode + ".");
}

function showModelEstimates() {
  return localStorage.getItem(SETTINGS_ESTIMATES_KEY) !== "0";
}

function setModelEstimates(enabled) {
  localStorage.setItem(SETTINGS_ESTIMATES_KEY, enabled ? "1" : "0");
  notify("Model estimates " + (enabled ? "shown" : "hidden") + " in this browser.");
}

const estimatesToggle = $("#settings-model-estimates");
if (estimatesToggle) {
  estimatesToggle.checked = showModelEstimates();
  estimatesToggle.addEventListener("change", () => {
    setModelEstimates(estimatesToggle.checked);
    if (typeof renderChat === "function") renderChat();
  });
}

if (window.matchMedia) {
  const media = window.matchMedia("(prefers-color-scheme: dark)");
  const onChange = () => { if (storedThemeMode() === "system") applyTheme("system"); };
  if (media.addEventListener) media.addEventListener("change", onChange);
  else if (media.addListener) media.addListener(onChange);
}

function storedUiDefaults() {
  const target = localStorage.getItem(SETTINGS_TARGET_KEY) || "45";
  return {
    target: ["30", "45", "60"].includes(target) ? target : "45",
  };
}

function applyStoredUiDefaults() {
  const defaults = storedUiDefaults();
  const target = $("#prescribe-target");
  if (target) target.value = defaults.target;
  const settingsTarget = $("#settings-default-target");
  if (settingsTarget) settingsTarget.value = defaults.target;
}

async function loadTemplateStatus() {
  const data = await api("/api/templates");
  $("#template-summary-status").textContent = data.summary_stale
    ? "Programme summary is stale; refresh it after a template change."
    : "Programme summary is current.";
  return data;
}

async function openTemplateEditor() {
  try {
    const data = await loadTemplateStatus();
    $("#template-yaml").value = data.yaml || "";
    $("#template-path").textContent = data.path || "";
    $("#template-msg").textContent = "";
    $("#template-dialog").showModal();
  } catch (error) {
    $("#template-msg").textContent = error.message;
  }
}

$("#templates-edit").addEventListener("click", openTemplateEditor);
$("#template-cancel").addEventListener("click", () => $("#template-dialog").close());
$("#template-restore").addEventListener("click", async () => {
  if (!confirm("Restore the last template backup? The current file will be backed up first.")) return;
  try {
    await api("/api/templates/restore", { method: "POST", body: "{}" });
    await loadExerciseCatalog();
    await loadTemplateStatus();
  } catch (error) {
    $("#template-summary-status").textContent = error.message;
  }
});
$("#template-summary-refresh").addEventListener("click", async () => {
  try {
    await api("/api/templates/summary", { method: "POST", body: "{}" });
    await loadTemplateStatus();
  } catch (error) {
    $("#template-summary-status").textContent = error.message;
  }
});
$("#template-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("#template-msg").textContent = "Saving…";
  try {
    await api("/api/templates", {
      method: "POST",
      body: JSON.stringify({ yaml: $("#template-yaml").value }),
    });
    $("#template-msg").textContent = "Saved.";
    $("#template-dialog").close();
    await loadExerciseCatalog();
    await loadTemplateStatus();
  } catch (error) {
    $("#template-msg").textContent = error.message;
  }
});

/* --- boot --------------------------------------------------------------- */
/* Defer until every script is loaded: setView reaches history.js/workout.js loaders,
   and this also fixes the #history/#workout deep links. */
document.addEventListener("DOMContentLoaded", () => {
  applyTheme(storedThemeMode());
  applyStoredUiDefaults();
  fillSessionSelect();
  loadExercises();
  loadOverview();
  loadDocsNav();
  applyHashRoute();
});

async function renderNudges(target) {
  let data;
  try {
    data = await api("/api/nudge");
  } catch (error) {
    return;
  }
  const nudges = Array.isArray(data && data.nudges)
    ? data.nudges
    : (data && data.nudge ? [data.nudge] : []);
  const previous = document.getElementById("today-nudges");
  if (previous) previous.remove();
  if (!nudges.length) return;
  const box = document.createElement("div");
  box.id = "today-nudges";
  for (const nudge of nudges) {
    const row = document.createElement("div");
    row.className = "today-priority-row";
    const limitations = (nudge.evidence && nudge.evidence.limitations) || [];
    row.innerHTML = `<div><strong>Coaching nudge · ${esc(String(nudge.family).replace("_", " "))}</strong>
        <p class="muted">${esc(nudge.statement)}</p>
        <p class="muted">${esc(nudge.gate)} · n=${nudge.n} · <code>${esc(nudge.evidence_id)}</code></p>
        <details class="muted"><summary>Why this nudge</summary>
          <ul>${limitations.map((item) => `<li>${esc(item)}</li>`).join("")}</ul>
        </details></div>
      <div class="form-row">
        <button class="ghost" type="button" data-nudge-action="snooze">Snooze 14 days</button>
        <button class="ghost" type="button" data-nudge-action="dismiss">Dismiss</button>
      </div>`;
    row.querySelector('[data-nudge-action="snooze"]').addEventListener(
      "click", () => decideNudge(nudge, "snooze", target)
    );
    row.querySelector('[data-nudge-action="dismiss"]').addEventListener(
      "click", () => decideNudge(nudge, "dismiss", target)
    );
    box.appendChild(row);
  }
  target.prepend(box);
}

async function decideNudge(nudge, action, target) {
  try {
    await api("/api/nudge", {
      method: "POST",
      body: JSON.stringify({
        action, key: nudge.key, evidence_id: nudge.evidence_id,
      }),
    });
    notify(action === "dismiss" ? "Nudge dismissed" : "Nudge snoozed for 14 days");
    // The server returns the remaining list; re-render rather than trust a local splice.
    await renderNudges(target);
  } catch (error) {
    notify(error.message, "error");
  }
}

async function loadKpis(progress) {
  const target = $("#progress-kpis");
  if (!target) return;
  try {
    const [adherence, observations] = await Promise.all([
      api("/api/adherence/analytics?weeks=8").catch(() => ({})),
      api("/api/observations").catch(() => ({})),
    ]);
    const attendance = progress.attendance || {};
    const volume = (progress.volume || []).filter((row) => row.status !== "untargeted");
    const plan = (adherence.final_plan || {});
    const slots = plan.set_completion || {};
    const rir = plan.rir || {};
    const count = observations.count == null ? 0 : observations.count;
    target.innerHTML = `<div class="cards compact-cards">
      <div class="card"><div class="label">Training frequency</div>
        <div class="value">${attendance.completed ?? "unknown"}${attendance.target == null ? "" : " / " + attendance.target}</div>
        <div class="sub">${attendance.pct == null ? "target unknown" : attendance.pct + "% of target"}</div></div>
      <div class="card"><div class="label">Volume patterns</div>
        <div class="value">${volume.length}</div>
        <div class="sub">targeted movement patterns in view</div></div>
      <div class="card"><div class="label">Set completion</div>
        <div class="value">${slots.numerator ?? "unknown"} / ${slots.denominator ?? "—"}</div>
        <div class="sub">summed prescribed slots, 8 weeks</div></div>
      <div class="card"><div class="label">RIR at target</div>
        <div class="value">${rir.attainment && rir.attainment.ratio != null ? rir.attainment.numerator + " / " + rir.attainment.denominator : "unknown"}</div>
        <div class="sub">rated sets inside the tolerance</div></div>
      <div class="card"><div class="label">Observations</div>
        <div class="value">${count}</div>
        <div class="sub">repeated patterns currently supported</div></div>
    </div>`;
  } catch (error) {
    target.innerHTML = `<p class="warnbox">${esc(error.message)}</p>`;
  }
}

/* --- Narrate (INT-5) --------------------------------------------------- */
const NARRATE_GUIDE = {
  get_weekly_review: {
    text: "Explain the most recently completed Monday–Sunday week: activity, adherence, sessions, progression, volume and programme state.",
    usage: "Payload: {} for the latest completed week, or {\"week_end\":\"YYYY-MM-DD\"} for the week containing that date.",
    example: {},
  },
  get_training_overview: {
    text: "Explain the four-week training overview: attendance, performance direction and volume coverage.",
    usage: "Payload: {} for the last four weeks, or {\"as_of\":\"YYYY-MM-DD\",\"window_weeks\":4}.",
    example: {},
  },
  get_longevity_assessment: {
    text: "Explain the longevity assessment: the last completed week's moderate-equivalent minutes against the WHO reference as context, the current week's progress, VO2max status, and optional time-in-zone and per-pattern volume headroom. Facts only; no advice.",
    usage: "Payload: {} for today, or {\"as_of\":\"YYYY-MM-DD\"}; optional include_time_in_zone and include_patterns booleans.",
    example: {},
  },
  get_exercise_progression: {
    text: "Explain one exercise's e1RM progression, its confidence interval and whether the trend is comparable.",
    usage: "Required: exercise_id. Payload: {\"exercise_id\":\"trap_bar_deadlift\",\"window_days\":84}.",
    example: { exercise_id: "trap_bar_deadlift" },
  },
  get_prescription: {
    text: "Explain the persisted training prescription for a date, or the current prescription, including items and provenance.",
    usage: "Payload: {} for the current prescription, or {\"for_date\":\"YYYY-MM-DD\"}; prescription_id is also accepted.",
    example: {},
  },
  get_programme_block_summary: {
    text: "Explain the programme block state: window, settings, deload and attendance.",
    usage: "Payload: {} for today, or {\"as_of\":\"YYYY-MM-DD\",\"block_weeks\":4} (4, 6 or 8).",
    example: {},
  },
  get_adherence_analysis: {
    text: "Explain adherence: set completion, reps/load/RIR attainment, weekly periods and per-exercise coverage.",
    usage: "Payload: {\"weeks\":12}, or {\"from\":\"YYYY-MM-DD\",\"to\":\"YYYY-MM-DD\"}.",
    example: { weeks: 12 },
  },
  compare_training_periods: {
    text: "Explain a descriptive comparison between two date windows for one metric.",
    usage: "Required: period_a, period_b and metric. Payload example uses attendance; strength_direction also needs exercise_id.",
    example: {
      period_a: { start: "2026-09-01", end: "2026-09-30" },
      period_b: { start: "2026-10-01", end: "2026-10-31" },
      metric: "attendance",
    },
  },
  get_vbt_analysis: {
    text: "Explain velocity-based training coverage and estimated 1RM from the available rep-velocity data.",
    usage: "Payload: {\"window_days\":56}, optionally exercise_id.",
    example: { window_days: 56 },
  },
};
function syncNarrateCapability() {
  const capability = $("#narrate-capability")?.value;
  const guide = NARRATE_GUIDE[capability] || {};
  const help = $("#narrate-help");
  const usage = $("#narrate-usage");
  const payload = $("#narrate-payload");
  if (help) help.textContent = guide.text || "";
  if (usage) usage.textContent = guide.usage || "";
  if (payload) payload.value = JSON.stringify(guide.example || {}, null, 2);
  // Health-class capabilities need an explicit disclosure before their facts leave the server.
  const isHealth = HEALTH_CAPABILITIES.has(capability);
  const consentBox = $("#narrate-consent");
  if (consentBox) consentBox.hidden = !isHealth;
  const consent = $("#narrate-health-consent");
  if (consent) consent.checked = false;
  const button = $("#narrate-submit");
  if (button) button.disabled = isHealth;
  if (isHealth) {
    narrateModelLabel().then((label) => {
      const host = $("#narrate-model");
      if (host) host.textContent = label;
    });
  }
}
$("#narrate-capability")?.addEventListener("change", syncNarrateCapability);
$("#narrate-health-consent")?.addEventListener("change", (event) => {
  const button = $("#narrate-submit");
  if (button) button.disabled = !event.target.checked;
});
if ($("#narrate-capability")) syncNarrateCapability();

$("#narrate-form")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = $("#narrate-submit");
  const message = $("#narrate-msg");
  const target = $("#narrate-result");
  const capability = $("#narrate-capability").value;
  message.textContent = "Narrating…";
  message.setAttribute("role", "status");
  button.disabled = true;
  target.innerHTML = "";
  try {
    let payload;
    try {
      payload = JSON.parse($("#narrate-payload").value || "{}");
    } catch (error) {
      throw new Error("Request payload is not valid JSON: " + error.message);
    }
    if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
      throw new Error("Request payload must be a JSON object.");
    }
    const isHealth = HEALTH_CAPABILITIES.has(capability);
    const consent = $("#narrate-health-consent");
    if (isHealth && !consent?.checked) {
      throw new Error("Confirm the health-data disclosure before narrating.");
    }
    const data = await api("/api/intelligence/narrate", {
      method: "POST",
      body: JSON.stringify({
        capability: capability,
        payload: payload,
        ...(isHealth ? { health_consent: true } : {}),
      }),
    });
    const observations = (data.observations || [])
      .map((item) => "<li>" + esc(item) + "</li>").join("");
    const limitations = (data.limitations || [])
      .map((item) => "<li>" + esc(item) + "</li>").join("");
    const warnings = (data.warnings || [])
      .map((item) => "<li>" + esc(item) + "</li>").join("");
    const estimates = estimateBlock(data.estimates);
    target.innerHTML = '<div class="panel">' +
      '<div class="panel-head"><h2>' + esc(data.headline || "Narrative") +
      '</h2><span class="muted">' + esc(data.model || "model") +
      (data.tokens == null ? "" : " · " + esc(data.tokens) + " tokens") + "</span></div>" +
      (observations ? "<ul>" + observations + "</ul>" : "") +
      estimates +
      (warnings ? "<div class=\"warnbox\"><strong>Unverified numbers</strong><ul>" + warnings + "</ul></div>" : "") +
      (limitations ? "<p class=\"muted\"><strong>Limitations</strong></p><ul>" + limitations + "</ul>" : "") +
      (data.raw ? "<details class=\"raw-output\"><summary>Show raw output</summary><pre>" + esc(data.raw) + "</pre></details>" : "") +
      '<p class="muted">Read-only narrative. The envelope is unchanged; only the model and token count are traced.</p>' +
      "</div>";
    message.textContent = "";
  } catch (error) {
    message.textContent = error.message || "Narration failed.";
    message.setAttribute("role", "alert");
  } finally {
    button.disabled = false;
  }
});

/* --- Training chat (INT-6) --------------------------------------------- */
const chatTurns = [];
function estimateBlock(estimates) {
  if (!showModelEstimates() || !Array.isArray(estimates) || !estimates.length) return "";
  const rows = estimates.map((entry) => {
    const unit = entry.unit ? " " + esc(entry.unit) : "";
    const appValue = entry.authoritative
      ? '<span class="muted">App: ' + esc(String(entry.authoritative.value)) +
        (entry.authoritative.unit ? " " + esc(entry.authoritative.unit) : "") + " · </span>"
      : "";
    const basis = entry.basis ? ' <span class="muted">(' + esc(entry.basis) + ")</span>" : "";
    return "<li>" + appValue + "<strong>" + esc(entry.label || "Model estimate") + "</strong>: " +
      esc(String(entry.value)) + unit + basis +
      ' <span class="muted">· ' + esc(entry.model || "model") + " · " +
      esc(entry.generated_at || "") + "</span></li>";
  }).join("");
  return '<div class="estimate-box"><strong>Model estimates — not used for your plan</strong><ul>' +
    rows + "</ul></div>";
}

function renderChat() {
  const log = $("#chat-log");
  if (!log) return;
  log.innerHTML = chatTurns.map((turn) => {
    if (turn.role === "user") {
      return '<div class="chat-bubble user">' + esc(turn.content) + "</div>";
    }
    const warnings = (turn.warnings || []).map((w) => "<li>" + esc(w) + "</li>").join("");
    const suggestions = (turn.suggestions || []).map((s) => "<li>" + esc(s) + "</li>").join("");
    const estimates = estimateBlock(turn.estimates || []);
    const raw = turn.raw
      ? '<details class="raw-output"><summary>Show raw data</summary><pre>' +
        esc(JSON.stringify(turn.raw, null, 2)) + "</pre></details>"
      : "";
    return '<div class="chat-bubble assistant">' + esc(turn.content).replaceAll("\n", "<br>") +
      (suggestions ? '<div class="suggestion-box"><strong>Suggestion — not applied.</strong><ul>' + suggestions + "</ul></div>" : "") +
      estimates +
      (warnings ? '<div class="warnbox"><strong>Unverified numbers</strong><ul>' + warnings + "</ul></div>" : "") +
      (turn.tools?.length ? '<div class="muted">sources: ' + esc(turn.tools.join(", ")) + "</div>" : "") +
      raw +
      "</div>";
  }).join("");
  log.scrollTop = log.scrollHeight;
}
$("#chat-form")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = $("#chat-input");
  const message = $("#chat-msg");
  const button = $("#chat-send");
  const text = input.value.trim();
  if (!text) return;
  if (chatTurns.length >= 20) {
    message.textContent = "Conversation limit reached; reload to start again.";
    return;
  }
  chatTurns.push({ role: "user", content: text });
  input.value = "";
  message.textContent = "Thinking…";
  button.disabled = true;
  renderChat();
  try {
    const data = await api("/api/intelligence/chat", {
      method: "POST",
      body: JSON.stringify({ messages: chatTurns.map(({ role, content }) => ({ role, content })) }),
    });
    chatTurns.push({
      role: "assistant", content: data.answer, warnings: data.warnings || [],
      suggestions: data.suggestions || [], estimates: data.estimates || [],
      tools: data.tools || [], raw: data.raw || null,
    });
    message.textContent = "";
  } catch (error) {
    chatTurns.pop();
    message.textContent = error.message || "Chat failed.";
  } finally {
    button.disabled = false;
    renderChat();
  }
});

/* --- Explain the system -------------------------------------------------- */
async function loadExplainSettings() {
  try {
    const data = await api("/api/intelligence/knowledge/settings");
    $("#explain-top-k").value = data.top_k;
    $("#explain-max-context").value = data.max_context_chars;
    $("#explain-max-words").value = data.max_answer_words;
  } catch (error) {
    $("#explain-settings-msg").textContent = error.message;
  }
}
$("#explain-settings-form")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const message = $("#explain-settings-msg");
  message.textContent = "Saving…";
  try {
    const data = await api("/api/intelligence/knowledge/settings", {
      method: "POST",
      body: JSON.stringify({
        top_k: Number($("#explain-top-k").value),
        max_context_chars: Number($("#explain-max-context").value),
        max_answer_words: Number($("#explain-max-words").value),
      }),
    });
    message.textContent = "Saved: " + data.top_k + " chunks, " + data.max_context_chars +
      " chars, " + data.max_answer_words + " words.";
  } catch (error) {
    message.textContent = error.message;
  }
});

async function loadExplainStatus() {
  const target = $("#explain-status");
  if (!target) return;
  try {
    const data = await api("/api/intelligence/knowledge/status");
    if (!data.exists) target.textContent = "Knowledge index not built yet.";
    else target.textContent = "Index: " + data.files + " files, " + data.chunks + " chunks · " + ((data.sources || []).map((source) => source.name + ":" + (source.present ? (source.commit || "unknown").slice(0, 7) + (source.dirty ? "*" : "") : "missing")).join(" · ")) + " · " + ((data.meta || {}).state || "ready");
  } catch (error) {
    target.textContent = "Index status unavailable: " + error.message;
  }
}
$("#explain-form")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const question = $("#explain-question").value.trim();
  const message = $("#explain-msg");
  const target = $("#explain-result");
  const button = $("#explain-submit");
  if (!question) return;
  message.textContent = "Searching project sources…";
  button.disabled = true;
  target.innerHTML = "";
  try {
    const data = await api("/api/intelligence/explain", {
      method: "POST", body: JSON.stringify({ question }),
    });
    const citations = (data.citations || []).map((citation) => {
      const label = esc(citation.source) + ":" + esc(citation.path) + ":" + citation.line_start +
        (citation.line_end !== citation.line_start ? "-" + citation.line_end : "");
      const link = citation.url ? '<a href="' + esc(citation.url) + '" target="_blank" rel="noopener">' + label + "</a>" : label;
      return "<li>" + link + (citation.verified ? "" : " <span class='muted'>(unverified: " + esc(citation.warning || "citation check failed") + ")</span>") + "</li>";
    }).join("");
    const warnings = (data.warnings || []).map((warning) => "<li>" + esc(warning) + "</li>").join("");
    target.innerHTML = '<div class="panel"><div class="panel-head"><h2>Answer</h2><span class="muted">' +
      (data.grounded ? "grounded" : "ungrounded") + "</span></div>" +
      "<p>" + esc(data.answer).replaceAll("\n", "<br>") + "</p>" +
      (citations ? "<h3>Sources</h3><ul>" + citations + "</ul>" : "") +
      (warnings ? '<div class="warnbox"><strong>Checks</strong><ul>' + warnings + "</ul></div>" : "") +
      '<p class="muted">' + data.sources.length + " source chunks · " + (data.tokens || 0) + " tokens</p></div>";
    message.textContent = "";
  } catch (error) {
    message.textContent = error.message || "Explain failed.";
  } finally {
    button.disabled = false;
  }
});
