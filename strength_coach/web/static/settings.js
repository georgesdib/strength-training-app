/* Settings panels: LLM, profile, volume, modalities and monitoring inventory. */

function syncLlmFields() {
  const on = $("#settings-llm-enabled").checked;
  ["#settings-llm-model", "#settings-llm-base-url", "#settings-llm-api-key",
   "#settings-llm-clear-key", "#settings-llm-temperature", "#settings-llm-max-tokens",
   "#settings-llm-daily-tokens", "#settings-llm-timeout", "#settings-llm-test"]
    .forEach((selector) => { const node = $(selector); if (node) node.disabled = !on; });
}

function renderModalities(data) {
  window.__modalities = data || {};
  const box = $("#settings-modalities");
  if (!box) return;
  box.innerHTML = (data.modules || []).map((module) => {
    const deps = (module.dependencies || []).map((dep) => {
      const ok = module.dependency_state?.[dep];
      return '<span class="badge ' + (ok ? "" : "warn") + '">' + esc(dep) + (ok ? "" : " (off)") + "</span>";
    }).join(" ") || '<span class="muted">no dependencies</span>';
    const factors = (module.factors || []).map((factor) =>
      '<code>' + esc(factor.key) + "</code>").join(" ") || '<span class="muted">no factors</span>';
    const cls = module.class === "hard_safety" ? "badge" :
      module.class === "guarded_safety" ? "badge warn" : "badge";
    const toggle = module.toggleable
      ? '<button type="button" data-modality-toggle="' + esc(module.id) + '">' +
        (module.enabled ? "Turn off" : "Turn on") + "</button>"
      : '<span class="muted">' + (module.class === "hard_safety" ? "read-only" : "always on") + "</span>";
    return '<div class="panel" style="margin:0 0 10px"><div class="panel-head"><h3>' +
      esc(module.label) + '</h3><span class="' + cls + '">' + esc(module.class) + "</span></div>" +
      '<div class="form-row"><span><strong>' + (module.enabled ? "on" : "off") +
      "</strong> · " + esc(module.enabled_source) + "</span>" + toggle + "</div>" +
      "<p class='muted'>Dependencies: " + deps + "</p>" +
      "<p class='muted'>Factors: " + factors + "</p>" +
      (module.citations?.length ? "<p class='muted'>Citations: " + esc(module.citations.join(", ")) + "</p>" : "") +
      "</div>";
  }).join("");
}

async function updateModality(moduleId) {
  const data = window.__modalities || {};
  const module = (data.modules || []).find((row) => row.id === moduleId);
  if (!module) return;
  try {
    const guarded = module.class === "guarded_safety";
    if (guarded) {
      if (!$("#settings-profile-guard").checked ||
          $("#settings-profile-guard-text").value.trim() !== "SPINAL" ||
          !$("#settings-profile-reason").value.trim()) {
        throw new Error("Guarded modules need the confirmation tick, SPINAL and a reason.");
      }
    }
    await api("/api/modalities/" + encodeURIComponent(moduleId), {
      method: "POST",
      body: JSON.stringify({
        enabled: !module.enabled,
        guard_confirmed: $("#settings-profile-guard").checked,
        reason: $("#settings-profile-reason").value.trim() || null,
      }),
    });
    $("#settings-profile-msg").textContent = "Module updated: " + moduleId;
    await loadSettings();
  } catch (error) {
    applyFieldErrors(error, $("#settings-profile-msg"), {
      guard_confirmed: "#settings-profile-guard",
      reason: "#settings-profile-reason",
      factors: "#settings-profile-fields",
      settings: "#settings-profile-fields",
    });
  }
}

function renderSettings(data) {
  const llm = data.llm || {};
  window.__llmSettings = llm;
  $("#settings-llm-enabled").checked = !!llm.enabled;
  $("#settings-llm-model").value = llm.model || "";
  $("#settings-llm-base-url").value = llm.base_url || "";
  $("#settings-llm-temperature").value = llm.temperature ?? 0.2;
  $("#settings-llm-max-tokens").value = llm.max_tokens ?? 700;
  $("#settings-llm-daily-tokens").value = llm.daily_tokens ?? 150000;
  $("#settings-llm-timeout").value = llm.timeout_s ?? 30;
  $("#settings-llm-api-key").value = "";
  $("#settings-llm-api-key").placeholder = llm.api_key
    ? "stored: " + llm.api_key + " (leave blank to keep)"
    : "not set";
  $("#settings-llm-clear-key").checked = false;
  const status = $("#settings-llm-status");
  status.textContent = llm.enabled ? "enabled" : "off";
  status.className = "badge " + (llm.enabled ? "" : "warn");
  $("#settings-llm-source").textContent = "Source: " + (llm.source || "unknown")
    + (llm.enabled ? "" : " · deterministic mode; no model calls");
  $("#settings-version").textContent = data.version || "—";
  $("#settings-database").textContent = data.database || "—";
  $("#settings-config-path").textContent = data.llm_config_path || "—";
  applyStoredUiDefaults();
  applyTheme(storedThemeMode());
  syncLlmFields();
}

function renderIosSettings(data) {
  window.__iosSettings = data || {};
  const effective = data.effective || {};
  const ranges = data.ranges || {};
  $("#settings-ios-mutations").checked = !!effective.mutations_enabled;
  $("#settings-ios-request-ttl").value = effective.plan_request_ttl_seconds ?? "";
  $("#settings-ios-receipt-days").value = effective.receipt_retention_days ?? "";
  [["#settings-ios-request-ttl", "plan_request_ttl_seconds"],
   ["#settings-ios-receipt-days", "receipt_retention_days"]].forEach(([selector, key]) => {
    const node = $(selector);
    const range = ranges[key] || {};
    if (range.min != null) node.min = String(range.min);
    if (range.max != null) node.max = String(range.max);
  });
  const status = $("#settings-ios-status");
  status.textContent = effective.mutations_enabled ? "mutations on" : "mutations off";
  status.className = "badge " + (effective.mutations_enabled ? "" : "warn");
  $("#settings-ios-source").textContent = "Effective values below · source: " +
    (data.source || "unknown") + " · reload: " + (data.reload || "per request") +
    (data.restart_required ? " · restart required" : " · no restart required");
}

async function saveIosSettings(event) {
  event.preventDefault();
  const msg = $("#settings-ios-msg");
  const values = {
    mutations_enabled: $("#settings-ios-mutations").checked,
    plan_request_ttl_seconds: Number($("#settings-ios-request-ttl").value),
    receipt_retention_days: Number($("#settings-ios-receipt-days").value),
  };
  const ranges = window.__iosSettings?.ranges || {};
  for (const [key, selector] of [
    ["plan_request_ttl_seconds", "#settings-ios-request-ttl"],
    ["receipt_retention_days", "#settings-ios-receipt-days"],
  ]) {
    const range = ranges[key] || {};
    const value = values[key];
    if (!Number.isInteger(value) || (range.min != null && value < range.min) ||
        (range.max != null && value > range.max)) {
      applyFieldErrors(new Error("Enter a whole number within the shown range."), msg, {
        [key]: selector,
      });
      return;
    }
  }
  msg.textContent = "Saving…";
  try {
    const data = await api("/api/settings/ios", {
      method: "POST",
      body: JSON.stringify({ values }),
    });
    renderIosSettings(data);
    msg.textContent = "Saved. Effective immediately; no restart required.";
    notify("iOS settings saved.");
  } catch (error) {
    applyFieldErrors(error, msg, {
      mutations_enabled: "#settings-ios-mutations",
      plan_request_ttl_seconds: "#settings-ios-request-ttl",
      receipt_retention_days: "#settings-ios-receipt-days",
      settings: "#settings-ios-form",
    });
  }
}

function volumePolicyValue(node) {
  if (node.type === "checkbox") return node.checked;
  if (node.dataset.kind === "int") return Number(node.value);
  if (node.dataset.kind === "float") return Number(node.value);
  return node.value;
}

function volumeDiff(current, next) {
  if (JSON.stringify(current) === JSON.stringify(next)) return undefined;
  if (!current || typeof current !== "object" || Array.isArray(current)
      || !next || typeof next !== "object" || Array.isArray(next)) {
    return next;
  }
  const patch = {};
  let changed = false;
  Object.keys(next).forEach((key) => {
    const child = volumeDiff(current[key], next[key]);
    if (child !== undefined) {
      patch[key] = child;
      changed = true;
    }
  });
  return changed ? patch : undefined;
}

function volumeNestedValue(value, key) {
  return key.split(".").reduce(
    (current, part) => (current == null ? undefined : current[part]), value
  );
}

function volumeJson(text, label) {
  try {
    return JSON.parse(text || "{}");
  } catch (error) {
    throw new Error(label + ": invalid JSON — " + error.message);
  }
}

function volumeNumber(selector) {
  const node = document.querySelector(selector);
  return node ? Number(node.value) : 0;
}

function updateVolumeTotals() {
  const total = [...document.querySelectorAll("[data-volume-target]")]
    .reduce((sum, node) => sum + Number(node.value || 0), 0);
  const effective = [...document.querySelectorAll("[data-volume-effective]")]
    .reduce((sum, node) => sum + Number(node.value || 0), 0);
  const tolerance = volumeNumber('[data-volume-budget="tolerance"]');
  const totalBox = $("#settings-volume-total");
  const effectiveBox = $("#settings-volume-effective-total");
  const highBox = $("#settings-volume-high");
  const capSumBox = $("#settings-volume-cap-sum");
  const capSum = [...document.querySelectorAll("[data-volume-cap]")]
    .reduce((sum, node) => sum + Number(node.value || 0), 0);
  // The band bounds the column the engine plans against, so it follows set accounting.
  const accountingNode = document.querySelector(
    '[data-volume-policy="volume.ledger.set_accounting"]'
  );
  const accounting = (accountingNode && accountingNode.value)
    || (window.__volumeSettings || {}).accounting || "hard";
  const basis = accounting === "effective" ? effective : total;
  if (totalBox) totalBox.textContent = fmt(total, 1);
  if (effectiveBox) effectiveBox.textContent = fmt(effective, 1);
  if (highBox) highBox.textContent = fmt(basis * (1 + tolerance), 1) + " (" + accounting + ")";
  if (capSumBox) capSumBox.textContent = fmt(capSum, 0);
}

function renderVolumeSettings(data) {
  window.__volumeSettings = data || {};
  const budget = data.budget || {};
  const policy = data.policy || {};
  const policyHelp = data.policy_help || {};
  const athlete = data.athlete || {};
  const profile = data.profile || {};
  const targets = budget.weekly_target || {};
  const effectiveTargets = budget.weekly_target_effective || {};
  const caps = (budget.session_cap || {}).per_pattern || {};
  const drop = budget.drop || {};
  const comp = budget.compensation || {};
  const targetRows = Object.keys(targets).map((key) => `
    <tr><td><code>${esc(key)}</code></td>
      <td><input type="number" step="any" min="0" data-volume-target="${esc(key)}"
        aria-label="${esc(key)} weekly target" value="${esc(targets[key])}"></td>
      <td><input type="number" step="any" min="0" data-volume-effective="${esc(key)}"
        aria-label="${esc(key)} effective weekly target" value="${esc(effectiveTargets[key] ?? targets[key])}"></td>
    </tr>`).join("");
  const capRows = Object.keys(caps).map((key) => `
    <tr><td><code>${esc(key)}</code></td>
      <td><input type="number" step="1" min="1" data-volume-cap="${esc(key)}"
        aria-label="${esc(key)} session cap" value="${esc(caps[key])}"></td>
    </tr>`).join("");
  const landmarkGroups = [...new Set(Object.keys(policy)
    .filter((key) => key.startsWith("volume.landmarks."))
    .map((key) => key.split(".")[2]))].sort();
  const landmarkRows = landmarkGroups.map((group) => {
    const cells = ["mev", "mav_low", "mav_high", "mrv"].map((name) => {
      const key = "volume.landmarks." + group + "." + name;
      return `<td><input type="number" step="0.5" min="0" data-volume-policy="${esc(key)}"
        data-kind="float" aria-label="${esc(group)} ${name}" value="${esc(policy[key] ?? 0)}"></td>`;
    }).join("");
    return `<tr><td><code>${esc(group)}</code></td>${cells}</tr>`;
  }).join("");
  const budgetValue = (key) => volumeNestedValue(budget, key);
  const budgetField = (key, label, step = "0.01", min = "0", max = "") => `
    <label>${esc(label)}<input type="number" step="${step}" min="${min}"${max ? ` max="${max}"` : ""}
      data-volume-budget="${esc(key)}" value="${esc(budgetValue(key) ?? "")}"></label>`;
  const policyTitle = (key) => {
    const help = policyHelp[key];
    return help ? ` title="${esc(help)}"` : "";
  };
  const policyInput = (key, label, kind, step = "1", min = "0") => `
    <label${policyTitle(key)}>${esc(label)}<input type="number" step="${step}" min="${min}"
      data-volume-policy="${esc(key)}" data-kind="${kind}" value="${esc(policy[key] ?? 0)}"></label>`;
  const policyCheck = (key, label) => `
    <label${policyTitle(key)}><input type="checkbox" data-volume-policy="${esc(key)}" data-kind="bool"
      ${policy[key] ? "checked" : ""}> ${esc(label)}</label>`;
  const policySelect = (key, label, choices) => `
    <label${policyTitle(key)}>${esc(label)}<select data-volume-policy="${esc(key)}" data-kind="str">
      ${choices.map((choice) => `<option value="${esc(choice)}"${policy[key] === choice ? " selected" : ""}>${esc(choice)}</option>`).join("")}
    </select></label>`;
  const athleteLine = "Budget " + (athlete.volume_budget_enabled ? "on" : "off")
    + " · main-lift policy " + esc(athlete.main_lift_policy || "preserve")
    + " · sessions/week " + esc(athlete.sessions_per_week_target ?? "—")
    + " · session target " + (athlete.max_session_minutes == null
      ? "not set" : esc(athlete.max_session_minutes) + " min") + ". "
    + 'These athlete decisions stay in <a href="#state" data-view-link="state">State</a>.';
  $("#settings-volume-athlete").innerHTML = athleteLine;
  $("#settings-volume-warnings").innerHTML = (data.warnings || [])
    .map((warning) => `<p class="warnbox">${esc(warning)}</p>`).join("");
  $("#settings-volume-fields").innerHTML = `
    <div class="panel" style="margin:0 0 10px">
      <div class="panel-head"><h3>Targets and caps</h3><span class="muted">weekly and per session · Python budget, with shared band/time values</span></div>
      <p class="muted"><strong>Python budget stage.</strong> The trim, top-up, drop and compensation flags are Python-only; flag-on Rust drops the weekly budget. Rust still uses the weekly targets, tolerance, band minimum, set seconds and warm-up estimate for its band and time target.</p>
      <div class="table-scroll"><table><thead><tr><th>movement group</th><th>weekly target</th>
        <th>effective target</th></tr></thead><tbody>${targetRows}</tbody></table></div>
      <p class="muted">Base total <strong id="settings-volume-total"></strong> ·
        effective total <strong id="settings-volume-effective-total"></strong> ·
        high band <strong id="settings-volume-high"></strong>
        (totals are derived from the rows and tolerance).</p>
      <div class="form-row">
        ${budgetField("session_cap.total", "Session total cap", "1", "1")}
        <span class="muted">Per-pattern cap sum: <code id="settings-volume-cap-sum"></code>
          (diagnostic only; not the session cap)</span>
        ${budgetField("tolerance", "Tolerance", "0.01", "0", "1")}
        ${budgetField("band_min", "Band minimum", "0.5")}
        ${budgetField("main_lift_floor", "Main-lift floor", "1", "1")}
        ${budgetField("min_accessory_sets", "Accessory floor", "1", "1")}
        ${budgetField("top_up_max_sets_per_item_accessory", "Top-up max (accessory, Python only)", "1", "1")}
        ${budgetField("top_up_max_sets_per_item_main", "Top-up max (main, Python only)", "1", "1")}
      </div>
      <div class="form-row">
        <label title="Python only: trim non-essential sets above the weekly target band. Flag-on Rust drops this budget stage."><input type="checkbox" data-volume-budget="trim_enabled" ${budget.trim_enabled ? "checked" : ""}> Trim above target (Python only)</label>
        <label title="Python only: top up under-target groups. Main lifts are eligible only when the shared Top-up: allow main lift flag is on. Flag-on Rust drops this budget stage."><input type="checkbox" data-volume-budget="top_up_enabled" ${budget.top_up_enabled ? "checked" : ""}> Top up below target (Python only)</label>
        ${budgetField("set_seconds", "Seconds per set", "1", "1")}
        ${budgetField("warmup_estimate_minutes", "Warm-up allowance min", "1", "0")}
        <span class="muted">Session target comes from the Athlete profile (fallback 90 min); this panel does not set a competing value.</span>
      </div>
      <details class="advanced"><summary>Per-pattern session caps</summary>
        <div class="table-scroll"><table><thead><tr><th>movement group</th><th>cap</th></tr></thead>
          <tbody>${capRows}</tbody></table></div>
      </details>
    </div>
    <div class="panel" style="margin:0 0 10px">
      <div class="panel-head"><h3>Volume policy</h3><span class="muted">ledger, MRV and under-MEV</span></div>
      <p class="muted"><strong>Python + Rust.</strong> The MRV, ledger and under-MEV flags feed both paths. The main-lift permission is shared too: Python applies it to under-MEV and the weekly budget; Rust applies it to under-MEV only.</p>
      <div class="form-row">
        ${policyCheck("volume.apply_mrv_cap", "Apply MRV cap (Python + Rust)")}
        ${policySelect("volume.ledger.coverage", "Ledger coverage (Python + Rust)", ["unknown", "complete"])}
        ${policySelect("volume.ledger.set_accounting", "Set accounting (Python + Rust)", ["hard", "effective"])}
      </div>
      <div class="form-row">
        ${policyCheck("volume.under_mev.enabled", "Under-MEV progression (Python + Rust)")}
        ${policyInput("volume.under_mev.weeks", "Under-MEV weeks (Python + Rust)", "int", "1", "1")}
        ${policyInput("volume.under_mev.add_sets", "Under-MEV add sets (Python + Rust)", "int", "1", "1")}
        ${policyCheck("volume.top_up.allow_main_top_up", "Top-up: allow main lift (accessory first; Python + Rust)")}
      </div>
      <details class="advanced" id="settings-volume-landmarks"><summary>MEV / MAV / MRV landmarks</summary>
        <div class="table-scroll"><table><thead><tr><th>group</th><th>MEV</th><th>MAV low</th>
          <th>MAV high</th><th>MRV</th></tr></thead><tbody>${landmarkRows}</tbody></table></div>
      </details>
    </div>
    <div class="panel" style="margin:0 0 10px">
      <div class="panel-head"><h3>Drop / volume fill</h3><span class="muted">Python only · competition and technique branch</span></div>
      <div class="form-row">
        <label title="Python only: replace a session with the drop template for competition/technique. Flag-on Rust does not support this branch."><input type="checkbox" data-volume-drop="enabled" ${drop.enabled ? "checked" : ""}> Enable drop (Python only)</label>
        <label>Competition confirm days<input type="number" min="0" max="28" step="1"
          data-volume-drop="competition_confirm_days" value="${esc(drop.competition_confirm_days ?? 7)}"></label>
        <label>Max slots/group<input type="number" min="1" max="4" step="1"
          data-volume-drop="max_slots_per_group" value="${esc(drop.max_slots_per_group ?? 1)}"></label>
        <label>Technique minutes<input type="number" min="1" max="120" step="1"
          data-volume-drop="technique_minutes" value="${esc(drop.technique_minutes ?? 30)}"></label>
      </div>
      <details class="advanced"><summary>Drop candidate pool JSON</summary>
        <label>Candidate pool<textarea id="settings-volume-drop-slots" rows="12" spellcheck="false"></textarea></label>
      </details>
    </div>
    <div class="panel" style="margin:0 0 10px">
      <div class="panel-head"><h3>Compensation</h3><span class="muted">Python only · advanced cross-group simulation/application</span></div>
      <div class="form-row">
        <label title="Python only: simulate a compensation exercise for an under-target group. Flag-on Rust drops the weekly budget/compensation stage."><input type="checkbox" data-volume-comp="enabled" ${comp.enabled ? "checked" : ""}> Enable preview (Python only)</label>
        <label title="Python only: allow the simulated compensation slot to change the prescription. Flag-on Rust drops the weekly budget/compensation stage."><input type="checkbox" data-volume-comp="apply" ${comp.apply ? "checked" : ""}> Apply compensation slot (Python only)</label>
        <label>Floor<input type="number" min="0" max="1" step="0.01" data-volume-comp="floor"
          value="${esc(comp.floor ?? 0.1)}"></label>
      </div>
      <details class="advanced"><summary>Similarity and candidate slots JSON</summary>
        <label>Similarity<textarea id="settings-volume-comp-similarity" rows="8" spellcheck="false"></textarea></label>
        <label>Slots<textarea id="settings-volume-comp-slots" rows="14" spellcheck="false"></textarea></label>
      </details>
    </div>`;
  $("#settings-volume-drop-slots").value = JSON.stringify(drop.slots || {}, null, 2);
  $("#settings-volume-comp-similarity").value = JSON.stringify(comp.similarity || {}, null, 2);
  $("#settings-volume-comp-slots").value = JSON.stringify(comp.slots || {}, null, 2);
  const meta = $("#settings-volume-meta");
  if (meta) {
    meta.textContent = "source " + (data.source || "config") +
      (profile.profile_id == null ? "" : " · profile " + profile.profile_id);
    meta.className = "badge";
  }
  const effectiveInput = $("#settings-volume-effective");
  if (effectiveInput && !effectiveInput.value) effectiveInput.value = today();
  updateVolumeTotals();
  document.querySelectorAll("#settings-volume-fields input, #settings-volume-fields select").forEach((node) => {
    node.addEventListener("input", updateVolumeTotals);
    node.addEventListener("change", updateVolumeTotals);
  });
}

function volumeDraft() {
  const data = window.__volumeSettings || {};
  const current = data.budget || {};
  const budget = JSON.parse(JSON.stringify(current));
  budget.weekly_target = Object.fromEntries([...document.querySelectorAll("[data-volume-target]")]
    .map((node) => [node.dataset.volumeTarget, Number(node.value)]));
  budget.weekly_target_effective = Object.fromEntries([...document.querySelectorAll("[data-volume-effective]")]
    .map((node) => [node.dataset.volumeEffective, Number(node.value)]));
  budget.session_cap = {
    total: Number(document.querySelector('[data-volume-budget="session_cap.total"]').value),
    per_pattern: Object.fromEntries([...document.querySelectorAll("[data-volume-cap]")]
      .map((node) => [node.dataset.volumeCap, Number(node.value)])),
  };
  document.querySelectorAll("[data-volume-budget]").forEach((node) => {
    const key = node.dataset.volumeBudget;
    if (key === "session_cap.total") return;
    budget[key] = node.type === "checkbox" ? node.checked : Number(node.value);
  });
  budget.drop = { ...(current.drop || {}) };
  document.querySelectorAll("[data-volume-drop]").forEach((node) => {
    budget.drop[node.dataset.volumeDrop] = node.type === "checkbox" ? node.checked : Number(node.value);
  });
  budget.drop.slots = volumeJson($("#settings-volume-drop-slots").value, "Drop candidate pool");
  budget.compensation = { ...(current.compensation || {}) };
  document.querySelectorAll("[data-volume-comp]").forEach((node) => {
    budget.compensation[node.dataset.volumeComp] = node.type === "checkbox" ? node.checked : Number(node.value);
  });
  budget.compensation.similarity = volumeJson(
    $("#settings-volume-comp-similarity").value, "Compensation similarity"
  );
  budget.compensation.slots = volumeJson(
    $("#settings-volume-comp-slots").value, "Compensation slots"
  );
  const budgetPatch = volumeDiff(current, budget) || {};
  const policy = {};
  document.querySelectorAll("[data-volume-policy]").forEach((node) => {
    policy[node.dataset.volumePolicy] = volumePolicyValue(node);
  });
  const policyPatch = {};
  Object.entries(policy).forEach(([key, value]) => {
    if (JSON.stringify(value) !== JSON.stringify((data.policy || {})[key])) {
      policyPatch[key] = value;
    }
  });
  return { budgetPatch, policyPatch };
}

async function saveVolumeSettings(event) {
  event.preventDefault();
  try {
    const { budgetPatch, policyPatch } = volumeDraft();
    if (!Object.keys(budgetPatch).length && !Object.keys(policyPatch).length) {
      $("#settings-volume-msg").textContent = "No changes to save.";
      return;
    }
    const reason = $("#settings-volume-reason").value.trim();
    if (!reason) throw new Error("A reason is required for a volume settings change.");
    const data = await api("/api/settings/volume", {
      method: "POST",
      body: JSON.stringify({
        budget: budgetPatch,
        policy: policyPatch,
        effective_from: $("#settings-volume-effective").value || today(),
        reason,
        confirm_text: $("#settings-volume-confirm").value.trim(),
      }),
    });
    renderVolumeSettings(data);
    $("#settings-volume-reason").value = "";
    $("#settings-volume-confirm").value = "";
    $("#settings-volume-msg").textContent = "Saved a new profile version.";
    notify("Volume settings saved.");
    loadDropWindow();
    loadOverview();
  } catch (error) {
    applyFieldErrors(error, $("#settings-volume-msg"), {
      reason: "#settings-volume-reason",
      confirm_text: "#settings-volume-confirm",
      effective_from: "#settings-volume-effective",
      budget: "#settings-volume-fields",
      policy: "#settings-volume-fields",
    });
  }
}

$("#settings-volume-form").addEventListener("submit", saveVolumeSettings);

/* --- resolver ---------------------------------------------------------- */
function resolverSettingId(key) {
  return "resolver-" + String(key).replace(/[^a-zA-Z0-9_-]/g, "-");
}

function resolverControl(setting, id) {
  if (setting.kind === "bool") {
    return '<input type="checkbox" data-resolver-key="' + esc(setting.key) + '" id="' + id + '">';
  }
  if (setting.kind === "int" || setting.kind === "float") {
    const step = setting.kind === "int" ? "1" : "0.01";
    const min = setting.minimum == null ? "" : ' min="' + setting.minimum + '"';
    const max = setting.maximum == null ? "" : ' max="' + setting.maximum + '"';
    return '<input type="number" step="' + step + '"' + min + max +
      ' data-resolver-key="' + esc(setting.key) + '" id="' + id + '">';
  }
  if (setting.kind === "table" || setting.kind === "list") {
    return '<textarea rows="3" spellcheck="false" data-resolver-key="' + esc(setting.key) +
      '" id="' + id + '"></textarea>';
  }
  if ((setting.choices || []).length) {
    return '<select data-resolver-key="' + esc(setting.key) + '" id="' + id + '">' +
      setting.choices.map((choice) => '<option value="' + esc(choice) + '">' +
        esc(choice) + "</option>").join("") + "</select>";
  }
  return '<input type="text" data-resolver-key="' + esc(setting.key) + '" id="' + id + '">';
}

function renderResolverSettings(registry, profile) {
  window.__resolverRegistry = (registry || []).filter(
    (setting) => setting.group === "Resolver" || setting.group === "Rust resolver"
  );
  window.__resolverProfile = profile || {};
  const box = $("#settings-resolver-fields");
  if (!box) return;
  const rustBox = $("#settings-rust-resolver-fields");
  const resolved = window.__resolverProfile.resolved || {};
  const overrides = window.__resolverProfile.overrides || {};
  const renderFields = (settings) => settings.map((setting) => {
    const value = Object.prototype.hasOwnProperty.call(overrides, setting.key)
      ? overrides[setting.key] : resolved[setting.key];
    const id = resolverSettingId(setting.key);
    const badge = setting.classification === "guarded_safety"
      ? ' <span class="badge warn">guarded</span>' : "";
    return '<label class="grow">' + esc(setting.label) + badge +
      resolverControl(setting, id) + settingHelp(setting) + "</label>";
  }).join("");
  box.innerHTML = renderFields(
    window.__resolverRegistry.filter((setting) => setting.group === "Resolver")
  );
  if (rustBox) {
    rustBox.innerHTML = renderFields(
      window.__resolverRegistry.filter((setting) => setting.group === "Rust resolver")
    );
  }
  window.__resolverRegistry.forEach((setting) => {
    const node = document.getElementById(resolverSettingId(setting.key));
    if (!node) return;
    const value = Object.prototype.hasOwnProperty.call(overrides, setting.key)
      ? overrides[setting.key] : resolved[setting.key];
    if (setting.kind === "bool") node.checked = !!value;
    else if (setting.kind === "table" || setting.kind === "list") {
      node.value = JSON.stringify(value ?? (setting.kind === "list" ? [] : {}), null, 2);
    } else node.value = value ?? "";
    node.dataset.original = JSON.stringify(value ?? null);
    node.dataset.classification = setting.classification;
    node.addEventListener("input", updateResolverDiff);
    node.addEventListener("change", updateResolverDiff);
  });
  const previewDate = $("#settings-resolver-preview-date");
  if (previewDate && !previewDate.value) previewDate.value = today();
  const status = $("#resolver-status");
  if (status) {
    const enabled = !!resolved["resolver.enabled"];
    status.textContent = enabled ? "enabled" : "off";
    status.className = "badge " + (enabled ? "" : "warn");
  }
  const warning = $("#settings-resolver-warning");
  if (warning) warning.hidden = !resolved["resolver.enabled"];
  updateResolverDiff();
}

function resolverNodeValue(node, setting) {
  if (setting.kind === "bool") return node.checked;
  if (setting.kind === "int") return Number(node.value);
  if (setting.kind === "float") return Number(node.value);
  if (setting.kind === "table" || setting.kind === "list") {
    try { return JSON.parse(node.value || (setting.kind === "list" ? "[]" : "{}")); }
    catch (error) { throw new Error(setting.key + ": invalid JSON — " + error.message); }
  }
  return node.value;
}

function resolverChanges() {
  const changes = [];
  (window.__resolverRegistry || []).forEach((setting) => {
    const node = document.getElementById(resolverSettingId(setting.key));
    if (!node) return;
    const value = resolverNodeValue(node, setting);
    const original = JSON.parse(node.dataset.original || "null");
    if (JSON.stringify(value) !== JSON.stringify(original)) {
      changes.push({ setting, value, original });
    }
  });
  return changes;
}

function updateResolverDiff() {
  const box = $("#settings-resolver-diff");
  if (!box) return;
  try {
    const changes = resolverChanges();
    box.innerHTML = changes.length
      ? changes.map(({ setting, value, original }) =>
          "<div><code>" + esc(setting.key) + "</code>: " +
          esc(JSON.stringify(original)) + " → " + esc(JSON.stringify(value)) +
          "</div>").join("")
      : "No changes.";
    const warning = $("#settings-resolver-warning");
    const enabledNode = document.getElementById(resolverSettingId("resolver.enabled"));
    if (warning) warning.hidden = !(enabledNode && enabledNode.checked);
    const status = $("#resolver-status");
    if (status && enabledNode) {
      status.textContent = enabledNode.checked ? "enabled" : "off";
      status.className = "badge " + (enabledNode.checked ? "" : "warn");
    }
  } catch (error) {
    box.textContent = error.message;
  }
}

async function saveResolverDraft() {
  const msg = $("#settings-resolver-msg");
  try {
    const changes = resolverChanges();
    if (!changes.length) {
      msg.textContent = "No changes to save.";
      return;
    }
    const set = {};
    const guarded = [];
    changes.forEach(({ setting, value, original }) => {
      set[setting.key] = value;
      if (setting.classification === "guarded_safety") guarded.push(setting.key);
      if (setting.key === "resolver.enabled" && value && !original &&
          !$("#settings-resolver-enable-confirm").checked) {
        throw new Error("Tick 'Confirm resolver enable' before enabling resolver mode.");
      }
    });
    const reason = $("#settings-resolver-reason").value.trim();
    if (guarded.length) {
      if (!$("#settings-resolver-guard").checked ||
          $("#settings-resolver-guard-text").value.trim() !== "SPINAL" || !reason) {
        throw new Error("Guarded resolver changes need the confirmation tick, SPINAL and a reason.");
      }
    }
    await api("/api/settings/profile", {
      method: "POST",
      body: JSON.stringify({
        set,
        reason: reason || null,
        guard_confirmed: $("#settings-resolver-guard").checked,
        resolver_enable_confirmed: $("#settings-resolver-enable-confirm").checked,
      }),
    });
    msg.textContent = "Saved a new profile version.";
    $("#settings-resolver-enable-confirm").checked = false;
    $("#settings-resolver-guard").checked = false;
    $("#settings-resolver-guard-text").value = "";
    $("#settings-resolver-reason").value = "";
    await loadSettings();
  } catch (error) {
    msg.textContent = error.message;
    applyFieldErrors(error, msg, (field) => {
      if (field === "guard_confirmed") return "#settings-resolver-guard";
      if (field === "reason") return "#settings-resolver-reason";
      if (field === "settings") return "#settings-resolver-fields";
      return "#" + resolverSettingId(field);
    });
  }
}

function renderResolverPolicy(policy) {
  window.__resolverPolicy = policy || {};
  const yaml = $("#settings-resolver-policy-yaml");
  if (yaml) yaml.value = policy?.yaml || "";
  const meta = $("#settings-resolver-policy-meta");
  if (meta) {
    meta.textContent = policy
      ? "path " + policy.path + " · digest " + String(policy.digest || "").slice(0, 12) +
        "… · backups " + (policy.backups || []).length + "/" + (policy.backup_keep || 20)
      : "Policy unavailable.";
  }
  const box = $("#settings-resolver-backups");
  if (box) {
    box.innerHTML = (policy?.backups || []).slice(0, 20).map((row) =>
      "<div><code>" + esc(row.name) + "</code> · " + esc(String(row.digest).slice(0, 12)) +
      "…</div>").join("") || "<span>No backups yet.</span>";
  }
}

async function saveResolverPolicy() {
  const msg = $("#settings-resolver-policy-msg");
  const text = $("#settings-resolver-policy-yaml").value;
  if (!text.trim()) {
    msg.textContent = "Policy YAML is empty.";
    return;
  }
  if (!window.confirm("Validate and save the resolver policy? The current file is backed up first.")) {
    return;
  }
  msg.textContent = "Validating…";
  try {
    const data = await api("/api/resolver/policy", {
      method: "POST", body: JSON.stringify({ yaml: text }),
    });
    renderResolverPolicy(data);
    msg.textContent = "Policy validated and saved.";
    notify("Resolver policy saved.");
  } catch (error) {
    msg.textContent = error.message;
  }
}

async function restoreResolverPolicy() {
  const msg = $("#settings-resolver-policy-msg");
  if (!window.confirm("Restore the latest resolver policy backup? The current file is backed up first.")) {
    return;
  }
  msg.textContent = "Restoring…";
  try {
    const data = await api("/api/resolver/policy/restore", { method: "POST", body: "{}" });
    renderResolverPolicy(data);
    const source = data.restored_from?.name || "the latest backup";
    const previous = data.pre_restore_backup?.name;
    msg.textContent = "Restored " + source +
      (previous ? "; previous policy saved as " + previous + "." : ".");
    notify("Resolver policy restored.");
  } catch (error) {
    msg.textContent = error.message;
  }
}

function resolverPreviewFormPayload() {
  const value = $("#settings-resolver-preview-top-set").value;
  return {
    date: $("#settings-resolver-preview-date").value,
    session_type: $("#settings-resolver-preview-session").value,
    top_set_intent: value || null,
  };
}

function resolverPreviewChoicesHtml(data) {
  return (data.choices || []).map((choice) => {
    const alternatives = (choice.alternatives || []).length
      ? choice.alternatives.map((item) => "<code>" + esc(item) + "</code>").join(" ")
      : "<span class='muted'>none</span>";
    const suggestions = (choice.suggestions || []).length
      ? choice.suggestions.map((item) =>
          "<span class='resolver-suggestion' data-resolver-suggestion='" + esc(item) + "'>" +
          "<span class='badge warn'>" + esc(item) + "</span> " +
          "<button type='button' class='ghost' data-resolver-rate='" + esc(item) +
          "' data-resolver-rate-kind='auto' data-resolver-rate-date='" +
          esc($("#settings-resolver-preview-date").value) + "'>Can do</button>" +
          "<button type='button' class='ghost' data-resolver-rate='" + esc(item) +
          "' data-resolver-rate-kind='will_no' data-resolver-rate-date='" +
          esc($("#settings-resolver-preview-date").value) + "'>Won\'t do</button>" +
          "<button type='button' class='ghost' data-resolver-rate='" + esc(item) +
          "' data-resolver-rate-kind='feels_bad' data-resolver-rate-date='" +
          esc($("#settings-resolver-preview-date").value) + "'>Feels bad</button>" +
          "</span>"
        ).join("<br>")
      : "<span class='muted'>none</span>";
    return "<tr><td><strong>" + esc(choice.slot_id) + "</strong></td><td><strong>" +
      esc(choice.chosen) + "</strong><div class='muted'>" +
      esc(choice.pattern || "—") + "</div></td><td>" +
      (choice.rank == null ? "—" : choice.rank + "/" + choice.pool_size) +
      "</td><td>" + alternatives + "</td><td>" + suggestions + "</td></tr>";
  }).join("");
}

function resolverBuildLabel(ms) {
  // The build is CPU-bound and takes seconds on the server; show ms only when it is quick.
  const value = Number(ms);
  if (!Number.isFinite(value) || value < 0) return "";
  if (value < 1000) return Math.round(value) + " ms";
  return (value / 1000).toFixed(1) + " s";
}

function renderResolverPreview(data) {
  window.__resolverPreview = data;
  const box = $("#settings-resolver-preview");
  if (!box) return;
  const buildLabel = resolverBuildLabel(data.build_ms);
  const buildLine = buildLabel
    ? "<div class='muted' data-resolver-build-ms>Built in " + esc(buildLabel) + "</div>"
    : "";
  if (!data.ok) {
    const beam = data.beam ? "<details><summary>Search diagnostics</summary><pre>" +
      esc(JSON.stringify(data.beam, null, 2)) + "</pre></details>" : "";
    box.innerHTML = "<div class='warnbox'><strong>Resolver preview failed at " +
      esc(data.stage || "resolver") + "</strong><p>" + esc(data.message) + "</p>" +
      (buildLabel ? "<p class='muted'>Failed after " + esc(buildLabel) + "</p>" : "") +
      beam + "</div>";
    return;
  }
  const pending = data.pending_ratings || [];
  const pendingBox = pending.length
    ? "<div class='warnbox'><strong>Suitability ratings needed.</strong> Rate the suggested " +
      "exercise(s) below before starting: " +
      pending.map((item) => "<code>" + esc(item) + "</code>").join(", ") +
      "</div>" : "";
  const topSet = data.top_set
    ? "<details><summary>Top-set structure</summary><pre>" +
      esc(JSON.stringify(data.top_set, null, 2)) + "</pre></details>" : "";
  const projected = data.projected_week
    ? "<details><summary>Projected week</summary><pre>" +
      esc(JSON.stringify(data.projected_week, null, 2)) + "</pre></details>" : "";
  box.innerHTML = "<div class='panel'><div class='panel-head'><h3>" +
    esc(data.for_date) + " · " + esc(data.session_label || data.session_type) +
    "</h3><span class='badge'>preview</span></div>" + buildLine + pendingBox +
    "<div class='table-scroll'><table><thead><tr><th>Slot</th><th>Chosen</th>" +
    "<th>Rank</th><th>Alternatives</th><th>Suggestion-only</th></tr></thead><tbody>" +
    resolverPreviewChoicesHtml(data) + "</tbody></table></div>" +
    "<div class='form-row'><button type='button' class='primary' " +
    (pending.length ? "disabled " : "") +
    "data-resolver-start>" + (pending.length ? "Rate suggestions to start" : "Start this preview") +
    "</button><span class='muted'>" +
    (pending.length
      ? "The shown exercise(s) are suggestion-only until rated."
      : "Freezes the shown session; nothing is saved until the start form is submitted.") +
    "</span></div>" +
    topSet + projected +
    "<details><summary>Warnings and beam diagnostics</summary><pre>" +
    esc(JSON.stringify({warnings: data.warnings, beam: data.beam}, null, 2)) +
    "</pre></details></div>";
}

function resolverDiffValue(key, value) {
  if (value === null || value === undefined) return "—";
  if (key === "load_kg") return fmt(value);
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

function resolverItemKey(item, index) {
  return item.order_index != null ? "order:" + item.order_index :
    item.exercise_id ? "exercise:" + item.exercise_id : "index:" + index;
}

function renderResolverPreviewDiff(previous, current) {
  const box = $("#settings-resolver-preview-diff");
  if (!box) return;
  if (!previous || !previous.ok || !current || !current.ok) {
    box.textContent = "";
    return;
  }
  // The toolbar response is the prescription payload itself; it is not nested under a
  // `prescription` key.
  const before = previous;
  const after = current;
  const changes = [];
  const oldItems = {};
  (before.items || []).forEach((item, index) => {
    oldItems[resolverItemKey(item, index)] = item;
  });
  const currentKeys = new Set();
  (after.items || []).forEach((item, index) => {
    const key = resolverItemKey(item, index);
    currentKeys.add(key);
    const prior = oldItems[key];
    const name = item.exercise_id || key;
    if (!prior) {
      changes.push("<div><strong>" + esc(name) + "</strong>: added to the prescription</div>");
      return;
    }
    const fieldLabels = [
      ["sets", "sets"], ["reps_low", "reps low"], ["reps_high", "reps high"],
      ["load_kg", "load"], ["load_basis", "load basis"],
      ["rir_target", "RIR"], ["rest_s", "rest"],
      ["effort_model", "effort model"], ["quality_stop", "quality stop"],
      ["essential", "essential"],
    ];
    fieldLabels.forEach(([field, label]) => {
      const left = prior[field];
      const right = item[field];
      if (JSON.stringify(left ?? null) !== JSON.stringify(right ?? null)) {
        changes.push("<div><code>" + esc(name) + "</code> " + label + ": " +
          esc(resolverDiffValue(field, left)) + " → " +
          esc(resolverDiffValue(field, right)) + "</div>");
      }
    });
    if (JSON.stringify(prior.warmup || []) !== JSON.stringify(item.warmup || [])) {
      changes.push("<div><code>" + esc(name) + "</code>: warm-ups changed</div>");
    }
    if (JSON.stringify(prior.set_groups || []) !== JSON.stringify(item.set_groups || [])) {
      changes.push("<div><code>" + esc(name) + "</code>: set groups changed</div>");
    }
  });
  (before.items || []).forEach((item, index) => {
    const key = resolverItemKey(item, index);
    if (!currentKeys.has(key)) {
      changes.push("<div><strong>" + esc(item.exercise_id || key) +
        "</strong>: removed from the prescription</div>");
    }
  });
  const timeBefore = before.notes?.session_time?.estimated_minutes;
  const timeAfter = after.notes?.session_time?.estimated_minutes;
  if (JSON.stringify(timeBefore ?? null) !== JSON.stringify(timeAfter ?? null)) {
    changes.push("<div><strong>Estimated session time</strong>: " +
      esc(resolverDiffValue("estimated_minutes", timeBefore)) + " → " +
      esc(resolverDiffValue("estimated_minutes", timeAfter)) + "</div>");
  }
  if (JSON.stringify(previous.projected_week ?? null) !==
      JSON.stringify(current.projected_week ?? null)) {
    changes.push("<div><strong>Projected volume/week</strong> changed</div>");
  }
  ["session_type", "fallback_level", "rule_document_version",
    "executable"].forEach((field) => {
    if (JSON.stringify(before[field] ?? null) !== JSON.stringify(after[field] ?? null)) {
      changes.push("<div><strong>Session " + esc(field.replaceAll("_", " ")) +
        "</strong>: " + esc(resolverDiffValue(field, before[field])) + " → " +
        esc(resolverDiffValue(field, after[field])) + "</div>");
    }
  });
  if (JSON.stringify(before.issues || []) !== JSON.stringify(after.issues || [])) {
    changes.push("<div><strong>Validation/constraint issues</strong> changed</div>");
  }
  if (JSON.stringify(before.warnings || []) !== JSON.stringify(after.warnings || [])) {
    changes.push("<div><strong>Warnings</strong> changed</div>");
  }
  if (JSON.stringify(before.notes ?? null) !== JSON.stringify(after.notes ?? null)) {
    changes.push("<div><strong>Session notes/volume context</strong> changed</div>");
  }
  if (JSON.stringify(previous.top_set ?? null) !== JSON.stringify(current.top_set ?? null)) {
    changes.push("<div><strong>Top set</strong> changed</div>");
  }
  box.innerHTML = changes.length
    ? "<strong>Prescription changes since previous preview</strong>" + changes.join("")
    : "No prescription changes since the previous preview.";
}


let resolverPreviewRunning = false;

async function runResolverPreview() {
  const box = $("#settings-resolver-preview");
  if (resolverPreviewRunning) return;
  resolverPreviewRunning = true;
  if (box) box.innerHTML = "<p class='empty'>Building resolver preview…</p>";
  const previous = window.__resolverPreview;
  try {
    const started = await api("/api/resolver/preview/jobs", {
      method: "POST",
      body: JSON.stringify(resolverPreviewFormPayload()),
    });
    const startedAt = Date.now();
    let job = started;
    while (job.status === "running") {
      if (box) {
        const seconds = Math.max(0, Math.round((Date.now() - startedAt) / 1000));
        box.innerHTML = "<p class='empty'>Building resolver preview… " + seconds + "s</p>";
      }
      await new Promise((resolve) => setTimeout(resolve, 1000));
      try {
        job = await api("/api/resolver/preview/jobs/" + encodeURIComponent(job.job_id));
      } catch (error) {
        throw new Error("resolver preview job was lost: " + error.message);
      }
    }
    if (job.status === "error") throw new Error(job.error || "resolver preview failed");
    const data = job.result;
    if (!data) throw new Error("resolver preview returned no result");
    renderResolverPreview(data);
    renderResolverPreviewDiff(previous, data);
  } catch (error) {
    if (box) box.innerHTML = "<div class='warnbox'>" + esc(error.message) + "</div>";
    const diff = $("#settings-resolver-preview-diff");
    if (diff) diff.textContent = "";
  } finally {
    resolverPreviewRunning = false;
  }
}

let resolverRatingRunning = false;

function markResolverSuggestionRated(exerciseId, ratingLabel) {
  document.querySelectorAll("[data-resolver-suggestion]").forEach((group) => {
    if (group.dataset.resolverSuggestion !== exerciseId) return;
    group.innerHTML = "<span class='badge'>rated</span> " + esc(exerciseId) +
      " <span class='muted'>" + esc(ratingLabel) + "</span>";
  });
}

function markResolverPreviewStale() {
  const box = $("#settings-resolver-preview");
  if (!box || box.querySelector("[data-resolver-preview-stale]")) return;
  // The built preview stays on screen until the explicit Build preview click. Say so, because
  // the Start button remains disabled while the displayed suggestions are stale.
  box.insertAdjacentHTML("afterbegin",
    "<div class='warnbox' data-resolver-preview-stale='true'>" +
    "<strong>Preview is stale.</strong> Press <strong>Build preview</strong> to regenerate it.</div>");
}

async function rateResolverSuggestion(button) {
  // A repeated click would post the same (exercise, day) rating twice. Keep the rating
  // single-flight and say what is happening.
  if (resolverRatingRunning) return;
  resolverRatingRunning = true;
  const buttons = [...document.querySelectorAll("[data-resolver-rate]")];
  buttons.forEach((node) => { node.disabled = true; });
  const label = button.textContent;
  button.textContent = "Saving…";
  const exerciseId = button.dataset.resolverRate;
  const kind = button.dataset.resolverRateKind;
  const date = button.dataset.resolverRateDate;
  const payload = {
    exercise_id: exerciseId,
    rated_on: date,
    can_do: true,
    will_do: kind !== "will_no",
    feels_bad: kind === "feels_bad",
    note: "resolver preview inline rating",
  };
  try {
    await api("/api/state/suitability", { method: "POST", body: JSON.stringify(payload) });
    // Do not rebuild automatically: the build can take seconds, and the owner wants an explicit
    // Build preview click. The previous preview stays until then.
    markResolverSuggestionRated(exerciseId, label);
    markResolverPreviewStale();
    notify("Suitability recorded for " + exerciseId +
      ". Press Build preview to regenerate the preview.");
  } catch (error) {
    notify(error.message, "error");
  } finally {
    resolverRatingRunning = false;
    button.textContent = label;
    buttons.forEach((node) => { node.disabled = false; });
  }
}

// Keys the preview panel adds for display or diagnostics. They must never reach a frozen
// workout plan: build_ms is a view-only timing and the rest are diff/diagnostic metadata.
const RESOLVER_PREVIEW_ONLY_KEYS = [
  "ok", "stage", "message", "choices", "beam", "top_set", "projected_week",
  "session_time", "policy_digest", "catalogue_digest", "template_digest",
  "input_hash", "scheduled_suggestion", "build_ms",
];

function resolverPlanFromPreview(data) {
  // The response is the exact prescription payload. Remove preview-only metadata so the
  // frozen plan contains the displayed prescription, not UI/diff controls or timings.
  const plan = { ...data };
  RESOLVER_PREVIEW_ONLY_KEYS.forEach((key) => { delete plan[key]; });
  return plan;
}

async function openResolverPreviewStart() {
  const data = window.__resolverPreview;
  if (!data || !data.ok) return;
  if ((data.pending_ratings || []).length) {
    notify("Rate the suggested exercise(s) before starting this preview.", "error");
    return;
  }
  const plan = resolverPlanFromPreview(data);
  window.__lastPrescription = plan;
  if (typeof cachePrescription === "function") cachePrescription(plan);
  if (typeof openWorkoutStart === "function") openWorkoutStart();
  else notify("Open Workflow to start this preview.", "error");
}

const resolverSave = $("#settings-resolver-save");
if (resolverSave) resolverSave.addEventListener("click", saveResolverDraft);
const resolverReset = $("#settings-resolver-reset");
if (resolverReset) resolverReset.addEventListener("click", () => loadSettings());
const resolverPolicySave = $("#settings-resolver-policy-save");
if (resolverPolicySave) resolverPolicySave.addEventListener("click", saveResolverPolicy);
const resolverPolicyRestore = $("#settings-resolver-policy-restore");
if (resolverPolicyRestore) resolverPolicyRestore.addEventListener("click", restoreResolverPolicy);
const dwellAdd = $("#settings-dwell-add-save");
if (dwellAdd) dwellAdd.addEventListener("click", () => {
  const exerciseId = $("#settings-dwell-add-id").value.trim();
  if (!exerciseId) {
    $("#settings-dwell-msg").textContent = "Exercise id is required.";
    return;
  }
  saveDwellCount(exerciseId, $("#settings-dwell-add-count").value);
});
const resolverPreviewForm = $("#settings-resolver-preview-form");
if (resolverPreviewForm) resolverPreviewForm.addEventListener("submit", (event) => {
  event.preventDefault();
  runResolverPreview();
});
const resolverPreviewBox = $("#settings-resolver-preview");
if (resolverPreviewBox) resolverPreviewBox.addEventListener("click", (event) => {
  const rate = event.target.closest("[data-resolver-rate]");
  if (rate) { rateResolverSuggestion(rate); return; }
  if (event.target.closest("[data-resolver-start]")) openResolverPreviewStart();
});

/* --- profile settings --------------------------------------------------- */
function renderProfileSettings(registry, profile) {
  window.__profileSettings = profile || {};
  window.__settingsRegistry = registry || [];
  const fields = $("#settings-profile-fields");
  if (!fields) return;
  const groups = {};
  (registry || []).forEach((setting) => {
    // Volume and Resolver settings have dedicated panels, not the generic profile list.
    if (setting.group === "Volume" || setting.group === "Resolver" || setting.group === "VBT") return;
    (groups[setting.group] = groups[setting.group] || []).push(setting);
  });
  const resolved = window.__profileSettings.resolved || {};
  const overrides = window.__profileSettings.overrides || {};
  fields.innerHTML = Object.entries(groups).map(([group, settings]) => {
    const rows = settings.map((setting) => {
      const value = Object.prototype.hasOwnProperty.call(overrides, setting.key)
        ? overrides[setting.key] : resolved[setting.key];
      const id = "profile-" + setting.key.replace(/[^a-zA-Z0-9_-]/g, "-");
      let control;
      if (setting.kind === "bool") {
        control = '<input type="checkbox" data-profile-key="' + esc(setting.key) + '" id="' + id + '">';
      } else if (setting.kind === "int" || setting.kind === "float") {
        const step = setting.kind === "int" ? "1" : "0.01";
        const min = setting.minimum == null ? "" : ' min="' + setting.minimum + '"';
        const max = setting.maximum == null ? "" : ' max="' + setting.maximum + '"';
        control = '<input type="number" step="' + step + '"' + min + max + ' data-profile-key="' + esc(setting.key) + '" id="' + id + '">';
      } else if (setting.kind === "table" || setting.kind === "list") {
        control = '<textarea rows="3" spellcheck="false" data-profile-key="' + esc(setting.key) + '" id="' + id + '"></textarea>';
      } else if ((setting.choices || []).length) {
        control = '<select data-profile-key="' + esc(setting.key) + '" id="' + id + '">' +
          setting.choices.map((choice) => '<option value="' + esc(choice) + '">' + esc(choice) + '</option>').join("") + "</select>";
      } else {
        control = '<input type="text" data-profile-key="' + esc(setting.key) + '" id="' + id + '">';
      }
      const badge = setting.classification === "guarded_safety"
        ? ' <span class="badge warn">guarded</span>' : "";
      return '<label class="grow">' + esc(setting.label) + badge + control +
        settingHelp(setting) + "</label>";
    }).join("");
    return '<div class="panel" style="margin:0 0 10px"><div class="panel-head"><h3>' + esc(group) +
      '</h3><span class="muted">profile > config > default</span></div><div class="form-row">' + rows + "</div></div>";
  }).join("");
  (registry || []).forEach((setting) => {
    const node = document.getElementById("profile-" + setting.key.replace(/[^a-zA-Z0-9_-]/g, "-"));
    if (!node) return;
    const value = Object.prototype.hasOwnProperty.call(overrides, setting.key)
      ? overrides[setting.key] : resolved[setting.key];
    if (setting.kind === "bool") node.checked = !!value;
    else if (setting.kind === "table" || setting.kind === "list") {
      node.value = JSON.stringify(value ?? (setting.kind === "list" ? [] : {}), null, 2);
      // Tall enough to read the whole value; a long table scrolls instead.
      node.rows = Math.min(20, Math.max(3, node.value.split("\n").length));
    }
    else node.value = value ?? "";
    node.dataset.original = JSON.stringify(value ?? null);
    node.dataset.classification = setting.classification;
    node.addEventListener("input", updateProfileDiff);
    node.addEventListener("change", updateProfileDiff);
  });
  const meta = $("#settings-profile-meta");
  if (meta) {
    meta.textContent = window.__profileSettings.profile_id == null
      ? "config only" : "profile " + window.__profileSettings.profile_id +
        " · effective " + window.__profileSettings.effective_from;
    meta.className = "badge";
  }
  updateProfileDiff();
}

function profileNodeValue(node, setting) {
  if (setting.kind === "bool") return node.checked;
  if (setting.kind === "int") return Number(node.value);
  if (setting.kind === "float") return Number(node.value);
  if (setting.kind === "table" || setting.kind === "list") {
    try { return JSON.parse(node.value || (setting.kind === "list" ? "[]" : "{}")); }
    catch (error) { throw new Error(setting.key + ": invalid JSON — " + error.message); }
  }
  return node.value;
}

function updateProfileDiff() {
  const registry = window.__settingsRegistry || [];
  const changes = [];
  try {
    registry.forEach((setting) => {
      const node = document.getElementById("profile-" + setting.key.replace(/[^a-zA-Z0-9_-]/g, "-"));
      if (!node) return;
      const value = profileNodeValue(node, setting);
      const original = JSON.parse(node.dataset.original || "null");
      if (JSON.stringify(value) !== JSON.stringify(original)) changes.push({ setting, value, original });
    });
  } catch (error) {
    $("#settings-profile-diff").textContent = error.message;
    return;
  }
  const box = $("#settings-profile-diff");
  if (!box) return;
  if (!changes.length) { box.textContent = "No changes."; return; }
  box.innerHTML = changes.map(({ setting, value, original }) =>
    '<div><code>' + esc(setting.key) + '</code>: ' + esc(JSON.stringify(original)) +
    " → " + esc(JSON.stringify(value)) + "</div>").join("");
}

function profileDraft() {
  const registry = window.__settingsRegistry || [];
  const set = {};
  const guarded = [];
  registry.forEach((setting) => {
    const node = document.getElementById("profile-" + setting.key.replace(/[^a-zA-Z0-9_-]/g, "-"));
    if (!node) return;
    const value = profileNodeValue(node, setting);
    const original = JSON.parse(node.dataset.original || "null");
    if (JSON.stringify(value) !== JSON.stringify(original)) {
      set[setting.key] = value;
      if (setting.classification === "guarded_safety") guarded.push(setting.key);
    }
  });
  return { set, guarded };
}

async function saveProfileDraft() {
  try {
    const { set, guarded } = profileDraft();
    if (!Object.keys(set).length) {
      $("#settings-profile-msg").textContent = "No changes to save.";
      return;
    }
    const reason = $("#settings-profile-reason").value.trim();
    if (guarded.length) {
      if (!$("#settings-profile-guard").checked ||
          $("#settings-profile-guard-text").value.trim() !== "SPINAL" || !reason) {
        const error = new Error("Guarded changes need the confirmation tick, SPINAL and a reason.");
        error.fields = {
          guard_confirmed: "tick the confirmation",
          guard_text: "type SPINAL",
          reason: "give a reason",
        };
        throw error;
      }
    }
    await api("/api/settings/profile", {
      method: "POST",
      body: JSON.stringify({
        set, reason: reason || null, guard_confirmed: $("#settings-profile-guard").checked,
      }),
    });
    $("#settings-profile-msg").textContent = "Saved a new profile version.";
    $("#settings-profile-guard").checked = false;
    $("#settings-profile-guard-text").value = "";
    $("#settings-profile-reason").value = "";
    await loadSettings();
  } catch (error) {
    applyFieldErrors(error, $("#settings-profile-msg"), (field) => {
      if (field === "guard_confirmed") return "#settings-profile-guard";
      if (field === "guard_text") return "#settings-profile-guard-text";
      if (field === "reason") return "#settings-profile-reason";
      if (field === "settings") return "#settings-profile-fields";
      const id = "profile-" + String(field).replace(/[^a-zA-Z0-9_-]/g, "-");
      return "#" + id;
    });
  }
}


/* What a setting does, its key and where its default lives. */
function settingHelp(setting) {
  return '<span class="muted">' + esc(setting.description || "") + '</span>' +
    '<span class="muted">' + esc(setting.key) + " · " + esc(setting.source) + "</span>";
}

/* --- VBT policy panel (Athlete -> VBT) ---------------------------------- */
function vbtToday() {
  return today();
}

function vbtSettingValue(setting, resolved, overrides) {
  return Object.prototype.hasOwnProperty.call(overrides, setting.key)
    ? overrides[setting.key] : resolved[setting.key];
}

function vbtSettingControl(setting, value, id) {
  if (setting.kind === "bool") {
    return '<input type="checkbox" data-vbt-key="' + esc(setting.key) +
      '" data-vbt-kind="bool" id="' + id + '"' + (value ? " checked" : "") + ">";
  }
  if (setting.kind === "int" || setting.kind === "float") {
    const step = setting.kind === "int" ? "1" : "0.01";
    const min = setting.minimum == null ? "" : ' min="' + setting.minimum + '"';
    const max = setting.maximum == null ? "" : ' max="' + setting.maximum + '"';
    return '<input type="number" step="' + step + '"' + min + max +
      ' data-vbt-key="' + esc(setting.key) + '" data-vbt-kind="' + esc(setting.kind) +
      '" id="' + id + '" value="' + esc(value ?? "") + '">';
  }
  if ((setting.choices || []).length) {
    return '<select data-vbt-key="' + esc(setting.key) + '" id="' + id + '">' +
      setting.choices.map((choice) =>
        '<option value="' + esc(choice) + '"' + (choice === value ? " selected" : "") +
        ">" + esc(choice) + "</option>").join("") + "</select>";
  }
  const text = setting.kind === "list" ? JSON.stringify(value ?? []) : value ?? "";
  return '<input type="text" data-vbt-key="' + esc(setting.key) + '" id="' + id +
    '" value="' + esc(text) + '">';
}

function vbtNodeValue(node) {
  const kind = node.dataset.vbtKind;
  if (kind === "bool") return node.checked;
  if (kind === "int" || kind === "float") return Number(node.value);
  if (kind === "list") {
    // Text that is not JSON goes as typed: the server refuses it and names the setting.
    try { return JSON.parse(node.value.trim() || "[]"); } catch { return node.value; }
  }
  return node.value;
}

function updateVbtPolicyDiff() {
  const box = $("#vbt-policy-diff");
  if (!box) return;
  const changes = [];
  document.querySelectorAll("[data-vbt-key]").forEach((node) => {
    const value = vbtNodeValue(node);
    const original = JSON.parse(node.dataset.vbtOriginal || "null");
    if (JSON.stringify(value) !== JSON.stringify(original)) {
      changes.push({key: node.dataset.vbtKey, original, value});
    }
  });
  box.className = "muted";
  if (!changes.length) {
    box.textContent = "No changes.";
    return;
  }
  box.innerHTML = changes.map(({key, original, value}) =>
    "<div><code>" + esc(key) + "</code>: " + esc(JSON.stringify(original)) +
    " → " + esc(JSON.stringify(value)) + "</div>").join("");
}

function renderVbtPolicy(registry, profile) {
  const box = $("#vbt-policy");
  if (!box) return;
  const settings = (registry || []).filter((setting) => setting.group === "VBT");
  const resolved = profile.resolved || {};
  const overrides = profile.overrides || {};
  box.innerHTML = settings.map((setting) => {
    const id = "vbt-" + setting.key.replace(/[^a-zA-Z0-9_-]/g, "-");
    const value = vbtSettingValue(setting, resolved, overrides);
    const badge = Object.prototype.hasOwnProperty.call(overrides, setting.key)
      ? ' <span class="badge">override</span>' : "";
    return '<label class="grow">' + esc(setting.label) + badge +
      vbtSettingControl(setting, value, id) + settingHelp(setting) + "</label>";
  }).join("");
  settings.forEach((setting) => {
    const node = document.getElementById("vbt-" + setting.key.replace(/[^a-zA-Z0-9_-]/g, "-"));
    if (!node) return;
    node.dataset.vbtOriginal = JSON.stringify(vbtSettingValue(setting, resolved, overrides));
    node.dataset.vbtKind = setting.kind;
    node.addEventListener("input", updateVbtPolicyDiff);
    node.addEventListener("change", updateVbtPolicyDiff);
  });
  if (!settings.length) {
    box.innerHTML = "<p class='warnbox'>No VBT settings are registered.</p>";
  }
  updateVbtPolicyDiff();
}

let __vbtStatus = null;

function vbtFilterValue(id) {
  const node = document.getElementById(id);
  return node ? node.value : "";
}

function renderVbtStatus(data) {
  __vbtStatus = data;
  const repSelect = document.getElementById("vbt-filter-rep");
  if (repSelect) {
    const reps = Array.from(new Set((data.targets || []).map((row) => Number(row.rep_count))))
      .filter((value) => Number.isFinite(value))
      .sort((a, b) => a - b);
    const current = repSelect.value;
    repSelect.innerHTML = "<option value=''>All reps</option>" + reps.map((rep) =>
      "<option value='" + rep + "'>" + rep + " reps</option>").join("");
    repSelect.value = reps.some((rep) => String(rep) === current) ? current : "";
  }
  renderVbtStatusTable();
}

function renderVbtStatusTable() {
  const box = $("#vbt-status");
  if (!box || !__vbtStatus) return;
  const data = __vbtStatus;
  const all = data.targets || [];
  const targets = vbtFilterTargets(
    all, vbtFilterValue("vbt-filter-lift"), vbtFilterValue("vbt-filter-rep")
  );
  const summary = "<p class='muted'>" + esc(data.date || "—") +
    " · window " + esc(data.window_days) + " days · " +
    esc(data.recent_sets) + " of " + esc(data.total_sets) + " sets in window" +
    (data.profile_id == null
      ? " · config defaults"
      : " · profile " + esc(data.profile_id) + " effective " + esc(data.effective_from)) +
    " · showing " + esc(targets.length) + " of " + esc(all.length) + " targets.</p>";
  if (!all.length) {
    box.innerHTML = summary +
      "<p class='empty'>No calibrated target in the window or the full-history fallback.</p>";
    return;
  }
  if (!targets.length) {
    box.innerHTML = summary +
      "<p class='empty'>No targets match this lift/rep filter.</p>";
    return;
  }
  const rows = targets.map((row) => {
    const band = row.median_mps == null ? "—" :
      fmt(row.median_mps, 2) + " m/s (" + fmt(row.low_mps, 2) + "–" + fmt(row.high_mps, 2) + ")";
    const load = row.load_min == null ? "—" :
      fmt(row.load_min, 1) + "–" + fmt(row.load_max, 1) + " kg";
    return "<tr><td><strong>" + esc(row.display) + "</strong><div class='muted'>" +
      esc(row.exercise_id) + "</div></td><td>" + esc(row.rep_count) + "</td><td>" +
      esc(row.scope) + " · " + esc(row.fit_method) + "</td><td>" +
      esc(row.n_sets) + " / " + esc(row.n_sessions) + "</td><td>" +
      esc(row.window_start || "—") + (row.fallback
        ? " <span class='badge warn'>full history</span>"
        : " <span class='badge'>recent</span>") + "</td><td>" + band + "</td><td>" +
      load + "</td><td>RIR " + esc(row.rir_low) + "–" + esc(row.rir_high) + "</td></tr>";
  }).join("");
  box.innerHTML = summary +
    "<div class='table-scroll'><table class='vbt-analysis-table'><thead><tr><th>Lift</th>" +
    "<th>Reps</th><th>Scope · fit</th><th>Sets / sessions</th><th>Window start</th>" +
    "<th>Median (band)</th><th>Fitted load</th><th>Target RIR</th></tr></thead><tbody>" +
    rows + "</tbody></table></div>";
}

const vbtLiftFilter = document.getElementById("vbt-filter-lift");
if (vbtLiftFilter) vbtLiftFilter.addEventListener("input", renderVbtStatusTable);
const vbtRepFilter = document.getElementById("vbt-filter-rep");
if (vbtRepFilter) {
  vbtRepFilter.addEventListener("change", renderVbtStatusTable);
  vbtRepFilter.addEventListener("input", renderVbtStatusTable);
}

function renderVbtMethod(method) {
  const box = $("#vbt-method");
  if (!box) return;
  const rows = [
    ["Method version", method.version],
    ["Fit MAD multiplier (k)", method.k],
    ["Minimum relative spread", method.min_relative_spread],
    ["Rep range", method.reps_min + "–" + method.reps_max],
    ["Distinct reps for pooled", method.min_distinct_reps],
    ["Fit RIR band", method.fit_rir_low + "–" + method.fit_rir_high],
    ["Minimum fit R²", method.min_fit_r2],
    ["Target RIR band", method.default_rir_low + "–" + method.default_rir_high],
    ["Per-exercise RIR overrides", JSON.stringify(method.per_exercise_rir || {})],
    ["Withheld lifts", (method.unreliable || []).join(", ") || "none"],
  ];
  box.innerHTML = "<div class='table-scroll'><table><tbody>" + rows.map(([label, value]) =>
    "<tr><td class='muted'>" + esc(label) + "</td><td>" + esc(value ?? "—") + "</td></tr>"
  ).join("") + "</tbody></table></div>";
}

async function loadVbtPanel() {
  const statusBox = $("#vbt-status");
  if (statusBox) statusBox.innerHTML = "<p class='empty'>Loading…</p>";
  try {
    const [settings, profile, status] = await Promise.all([
      api("/api/settings"),
      api("/api/settings/profile"),
      api("/api/vbt/status"),
    ]);
    renderVbtStatus(status);
    renderVbtPolicy(settings.registry || [], profile);
    renderVbtMethod(status.method || {});
    const effective = $("#vbt-effective-from");
    if (effective && !effective.value) effective.value = vbtToday();
    const msg = $("#vbt-policy-msg");
    if (msg) { msg.textContent = ""; msg.className = "muted"; }
  } catch (error) {
    if (statusBox) {
      statusBox.innerHTML = "<p class='warnbox'>Could not load VBT status: " +
        esc(error.message) + "</p>";
    }
    const policyBox = $("#vbt-policy");
    if (policyBox) {
      policyBox.innerHTML = "<p class='warnbox'>Could not load VBT policy: " +
        esc(error.message) + "</p>";
    }
  }
}

async function saveVbtPolicy() {
  const msg = $("#vbt-policy-msg");
  const set = {};
  document.querySelectorAll("[data-vbt-key]").forEach((node) => {
    const value = vbtNodeValue(node);
    const original = JSON.parse(node.dataset.vbtOriginal || "null");
    if (JSON.stringify(value) !== JSON.stringify(original)) set[node.dataset.vbtKey] = value;
  });
  if (!Object.keys(set).length) {
    if (msg) { msg.textContent = "No changes to save."; msg.className = "muted"; }
    return;
  }
  const reason = ($("#vbt-reason").value || "").trim();
  if (!reason) {
    if (msg) {
      msg.textContent = "A reason is required for a VBT policy change.";
      msg.className = "warnbox";
    }
    return;
  }
  const effectiveFrom = $("#vbt-effective-from").value || undefined;
  try {
    await api("/api/settings/profile", {
      method: "POST",
      body: JSON.stringify({
        set,
        reason,
        effective_from: effectiveFrom,
      }),
    });
    if (msg) { msg.textContent = "Saved a new profile version."; msg.className = "muted"; }
    await loadVbtPanel();
  } catch (error) {
    if (msg) { msg.textContent = error.message; msg.className = "warnbox"; }
  }
}

const vbtPolicySave = $("#vbt-policy-save");
if (vbtPolicySave) vbtPolicySave.addEventListener("click", saveVbtPolicy);

const MONITORING_SOURCE_LABELS = {
  canonical_config: "Canonical config",
  local_override: "Local override",
  python_default: "Python default",
  fixed_code: "Fixed code",
};

const MONITORING_EDIT_LABELS = {
  phase5a_locked: "Phase 5A closed; locked",
  read_only: "Read-only",
  fixed: "Fixed",
  editable: "Editable",
};

function monitoringValue(row) {
  if (row.value === null || row.value === undefined) return "Not configured";
  let text;
  if (typeof row.value === "boolean") text = row.value ? "On" : "Off";
  else text = String(row.value);
  if (row.unit) text += " " + row.unit;
  return esc(text);
}

function renderMonitoringInventory(data) {
  const groupsBox = $("#settings-monitoring-groups");
  if (!groupsBox) return;
  const groups = data.groups || [];
  const select = $("#settings-monitoring-group");
  const previous = select ? select.value : "";
  if (select) {
    select.innerHTML = "<option value=''>All groups</option>" + groups.map(function (group) {
      return "<option value='" + esc(group.key) + "'>" + esc(group.label) + "</option>";
    }).join("");
    select.value = previous;
  }
  const total = groups.reduce(function (sum, group) {
    return sum + (group.parameters || []).length;
  }, 0);
  const summary = $("#settings-monitoring-summary");
  if (summary) summary.textContent = "Show inventory (" + total + " parameters)";
  const meta = $("#settings-monitoring-meta");
  if (meta) {
    meta.textContent = "v" + (data.application_version || "—") + " · " +
      String(data.revision || "").slice(0, 12);
    meta.title = data.revision || "";
  }
  const phase = $("#settings-monitoring-phase");
  if (phase && data.phase) {
    phase.textContent = data.phase.period === "post_review"
      ? data.phase.note
      : data.phase.note + " Review due " + data.phase.review_due + ".";
  }
  groupsBox.innerHTML = groups.map(function (group) {
    const firstDoc = (group.parameters || []).find(function (row) { return row.doc; });
    const rows = (group.parameters || []).map(function (row) {
      const search = [
        group.label, group.key, row.key, row.label, row.value, row.unit,
        row.source, row.source_kind, row.editability, row.reason,
      ].join(" ").toLowerCase();
      const editLabel = MONITORING_EDIT_LABELS[row.editability] || row.editability;
      const sourceLabel = MONITORING_SOURCE_LABELS[row.source_kind] || row.source_kind;
      const defaultBadge = row.source_kind === "python_default"
        ? " <span class='badge warn'>default</span>" : "";
      const reason = row.reason
        ? "<details class='monitoring-reason'><summary>Why this setting?</summary><p>" +
          esc(row.reason) + "</p></details>"
        : "";
      return "<tr class='monitoring-row' data-group='" + esc(group.key) +
        "' data-search='" + esc(search) + "'><td><strong>" + esc(row.label) +
        "</strong><div class='monitoring-key'>" + esc(row.key) +
        "</div><span class='badge'>" + esc(editLabel) + "</span>" + reason +
        "</td><td class='monitoring-value'>" +
        monitoringValue(row) + defaultBadge + "</td><td><code>" + esc(row.source) +
        "</code><div><span class='badge'>" + esc(sourceLabel) + "</span></div></td></tr>";
    }).join("");
    return "<section class='monitoring-group' data-group='" + esc(group.key) + "'>" +
      "<h3>" + esc(group.label) + "</h3>" +
      (firstDoc ? "<p class='section-help'><a class='doc-link' href='#docs?doc=" +
        encodeURIComponent(firstDoc.doc) + "'>Reference</a></p>" : "") +
      "<div class='table-scroll'><table class='monitoring-table'><thead><tr>" +
      "<th>Parameter</th><th>Effective value</th><th>Source</th></tr></thead><tbody>" +
      rows + "</tbody></table></div></section>";
  }).join("");
  applyMonitoringFilter();
  const search = $("#settings-monitoring-search");
  if (search && !search.dataset.wired) {
    search.dataset.wired = "1";
    search.addEventListener("input", applyMonitoringFilter);
  }
  if (select && !select.dataset.wired) {
    select.dataset.wired = "1";
    select.addEventListener("change", applyMonitoringFilter);
  }
}

function applyMonitoringFilter() {
  const query = ($("#settings-monitoring-search").value || "").trim().toLowerCase();
  const group = $("#settings-monitoring-group").value || "";
  let totalVisible = 0;
  document.querySelectorAll(".monitoring-group").forEach(function (section) {
    let visible = 0;
    section.querySelectorAll(".monitoring-row").forEach(function (row) {
      const show = (!group || row.dataset.group === group) &&
        (!query || (row.dataset.search || "").includes(query));
      row.hidden = !show;
      if (show) visible += 1;
    });
    section.hidden = visible === 0;
    totalVisible += visible;
  });
  const empty = $("#settings-monitoring-empty");
  if (empty) empty.hidden = totalVisible > 0;
}

async function loadDwellCounters() {
  const box = $("#settings-dwell-counters");
  if (!box) return;
  try {
    renderDwellCounters(await api("/api/resolver/dwell"));
  } catch (error) {
    box.innerHTML = "<p class='muted'>Dwell counters failed: " + esc(error.message) + "</p>";
  }
}

function renderDwellCounters(data) {
  const box = $("#settings-dwell-counters");
  if (!box) return;
  const meta = $("#settings-dwell-meta");
  if (meta) meta.textContent = "target " + data.target;
  const rows = Object.entries(data.counts || {}).sort((a, b) => a[0].localeCompare(b[0]));
  box.innerHTML = rows.length
    ? rows.map(([exerciseId, count]) =>
        "<div class='form-row'><span class='grow'><code>" + esc(exerciseId) + "</code></span>" +
        "<input type='number' min='0' value='" + esc(count) + "' data-dwell-id='" + esc(exerciseId) + "'>" +
        "<button class='ghost' type='button' data-dwell-save='" + esc(exerciseId) + "'>Save</button></div>"
      ).join("")
    : "<p class='muted'>No counters yet; a completed workout creates one.</p>";
  box.querySelectorAll("[data-dwell-save]").forEach((button) => {
    button.addEventListener("click", () => {
      const input = button.parentElement.querySelector("input");
      saveDwellCount(button.getAttribute("data-dwell-save"), input.value);
    });
  });
}

async function saveDwellCount(exerciseId, value) {
  const msg = $("#settings-dwell-msg");
  const count = Number(value);
  if (!Number.isInteger(count) || count < 0) {
    if (msg) msg.textContent = "Count must be a non-negative integer.";
    return;
  }
  try {
    renderDwellCounters(await api("/api/resolver/dwell", {
      method: "POST",
      body: JSON.stringify({ exercise_id: exerciseId, count }),
    }));
    if (msg) msg.textContent = "Saved " + exerciseId + " = " + count + ".";
  } catch (error) {
    if (msg) msg.textContent = error.message;
  }
}

/* --- Database save and restore panel ------------------------------------ */
let databasePollTimer = null;
let databasePollAttempts = 0;

function formatTransferBytes(value) {
  const n = Number(value);
  if (!Number.isFinite(n) || n <= 0) return "—";
  if (n >= 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + " MiB";
  if (n >= 1024) return (n / 1024).toFixed(1) + " KiB";
  return Math.round(n) + " B";
}

function stopDatabasePolling() {
  if (databasePollTimer) {
    clearTimeout(databasePollTimer);
    databasePollTimer = null;
  }
}

function queueDatabasePoll(delay) {
  if (databasePollTimer) clearTimeout(databasePollTimer);
  databasePollTimer = setTimeout(databasePollTick, delay);
}

function startDatabasePolling() {
  if (databasePollTimer) return;
  databasePollAttempts = 0;
  queueDatabasePoll(2000);
}

function renderPendingDatabase(pending) {
  const box = $("#settings-db-restore-confirm-box");
  const progress = $("#settings-db-restore-progress");
  if (!box) return;
  if (!pending) {
    box.hidden = true;
    box.innerHTML = "";
    if (progress) progress.textContent = "";
    return;
  }
  if (pending.state === "awaiting_confirmation") {
    box.hidden = false;
    box.innerHTML = "<p>Archive checked. Archive schema <code>" + esc(pending.source_latest) +
      "</code> · running code schema <code>" + esc(pending.code_latest) + "</code> · " +
      esc(formatTransferBytes(pending.db_bytes)) + " database · uploaded " +
      esc(pending.uploaded_at || "—") + ".</p>" +
      "<p class='muted'>Confirming replaces the live database and briefly restarts the web " +
      "service. A pre-restore backup is kept. This action cannot be undone from the UI.</p>" +
      "<button class='primary' type='button' id='settings-db-restore-confirm'>Replace database and restart</button> " +
      "<button class='ghost' type='button' id='settings-db-restore-cancel'>Cancel</button>";
    const confirmButton = box.querySelector("#settings-db-restore-confirm");
    if (confirmButton) confirmButton.addEventListener("click", () => confirmDatabaseRestore(pending.token));
    const cancelButton = box.querySelector("#settings-db-restore-cancel");
    if (cancelButton) cancelButton.addEventListener("click", () => cancelDatabaseRestore(pending.token));
    if (progress) progress.textContent = "The archive passed preflight and is waiting for your confirmation.";
    stopDatabasePolling();
    return;
  }
  if (pending.state === "scheduled" || pending.state === "running") {
    box.hidden = false;
    box.innerHTML = "<p>Restore " + (pending.state === "scheduled" ? "scheduled" : "running") +
      " · schema <code>" + esc(pending.source_latest) + "</code>.</p>";
    if (progress) {
      progress.textContent = "The web service is restarting; this page will reconnect and reload when the restore finishes.";
    }
    startDatabasePolling();
    return;
  }
  box.hidden = false;
  box.innerHTML = "<p class='warnbox'>Restore request is in an unrecognized state: " +
    esc(pending.state || "unknown") + "</p>";
}

function renderDatabaseStatus(data) {
  const badge = $("#settings-database-status");
  const last = $("#settings-db-last-result");
  const pending = data.pending || null;
  const result = data.last_result || null;
  const current = data.state || "idle";
  let label = "ready";
  let cls = "badge";
  if (current === "awaiting_confirmation") {
    label = "awaiting confirmation";
    cls = "badge warn";
  } else if (current === "restarting" || current === "running") {
    label = current;
    cls = "badge warn";
  } else if (current === "failure" || current === "restore_state_unknown") {
    label = "state error";
    cls = "badge warn";
  } else if (result) {
    if (result.state === "success") { label = "last restore succeeded"; }
    else if (result.state === "failure") { label = "last restore failed"; cls = "badge warn"; }
    else if (result.state === "canceled") { label = "last restore canceled"; }
  }
  if (badge) {
    badge.textContent = label;
    badge.className = cls;
  }
  if (last) {
    let html = "";
    if (current === "failure" && data.message) {
      html += "<p class='warnbox'>" + esc(data.message) + "</p>";
    }
    if (result) {
      html += "<p class='" + (result.state === "failure" ? "warnbox" : "muted") + "'>" +
        esc(result.message || "") + " <span class='muted'>" + esc(result.timestamp || "") + "</span></p>";
      if (result.backup) {
        html += "<p class='muted'>Pre-restore backup: <code>" + esc(result.backup) + "</code></p>";
      }
    }
    last.innerHTML = html;
  }
  renderPendingDatabase(pending);
  if (current === "restarting" || current === "running") startDatabasePolling();
}

async function loadDatabaseStatus() {
  try {
    renderDatabaseStatus(await api("/api/database/status"));
  } catch (error) {
    const badge = $("#settings-database-status");
    if (badge) { badge.textContent = "error"; badge.className = "badge warn"; }
    const last = $("#settings-db-last-result");
    if (last) last.innerHTML = "<p class='warnbox'>Database status failed: " + esc(error.message) + "</p>";
  }
}

async function databasePollTick() {
  databasePollTimer = null;
  databasePollAttempts += 1;
  let data;
  try {
    data = await api("/api/database/status");
  } catch (error) {
    const progress = $("#settings-db-restore-progress");
    if (databasePollAttempts < 90) {
      queueDatabasePoll(2000);
    } else if (progress) {
      progress.textContent = "The web service did not return; reload the page or check the server logs.";
    }
    return;
  }
  renderDatabaseStatus(data);
  const current = data.state || "idle";
  if (current === "restarting" || current === "running") {
    if (databasePollAttempts < 90) queueDatabasePoll(2000);
    return;
  }
  const result = data.last_result;
  if (result && result.restored) {
    if (result.state === "success") {
      notify("Database restored. Reloading…");
    } else {
      notify("Database restored, but a service warning was reported. Reloading…", "error");
    }
    setTimeout(() => window.location.reload(), 800);
  } else if (result && result.state === "failure") {
    notify("Database restore failed.", "error");
  }
}

async function confirmDatabaseRestore(token) {
  if (!window.confirm("Replace the live database with this archive and restart the web service? " +
      "A pre-restore backup is kept.")) return;
  const box = $("#settings-db-restore-confirm-box");
  const progress = $("#settings-db-restore-progress");
  const msg = $("#settings-db-restore-msg");
  if (box) box.hidden = true;
  if (progress) progress.textContent = "Restarting the web service…";
  try {
    await api("/api/database/restore/confirm", {
      method: "POST", body: JSON.stringify({ token }),
    });
    if (progress) progress.textContent = "Service restarting; waiting for the restore result…";
  } catch (error) {
    if (error.status) {
      if (progress) progress.textContent = "";
      if (msg) msg.textContent = "Restore was not scheduled: " + error.message;
      notify("Restore was not scheduled.", "error");
      await loadDatabaseStatus();
      return;
    }
    if (progress) progress.textContent = "Service restarting; waiting for the restore result…";
  }
  startDatabasePolling();
}

async function cancelDatabaseRestore(token) {
  const msg = $("#settings-db-restore-msg");
  try {
    await api("/api/database/restore/cancel", {
      method: "POST", body: JSON.stringify({ token }),
    });
    if (msg) msg.textContent = "Uploaded archive discarded.";
    notify("Uploaded archive discarded.");
    await loadDatabaseStatus();
  } catch (error) {
    if (msg) msg.textContent = "Cancel failed: " + error.message;
    notify("Cancel failed.", "error");
  }
}

/* One message above every settings page: the settings could not be read, or contradict each other. */
function showSettingsFault(text) {
  document.querySelectorAll("section[id^='view-settings'] > .subnav").forEach((nav) => {
    let box = nav.nextElementSibling;
    if (!box || !box.hasAttribute("data-settings-fault")) {
      box = document.createElement("p");
      box.className = "warnbox";
      box.setAttribute("data-settings-fault", "");
      box.setAttribute("role", "alert");
      nav.after(box);
    }
    box.textContent = text;
    box.hidden = !text;
  });
}

function settingsProblemText(problems) {
  if (!problems.length) return "";
  return "Some saved settings contradict each other. No plan can be made until you correct and save them. " +
    problems.map((problem) => problem.message.includes(problem.key)
      ? problem.message : problem.key + ": " + problem.message).join(" ");
}

async function loadSettings() {
  let data;
  try {
    data = await api("/api/settings");
    renderSettings(data);
  } catch (error) {
    $("#settings-llm-status").textContent = "error";
    $("#settings-llm-msg").textContent = error.message;
    showSettingsFault("The settings could not be read. " + error.message);
    return;
  }
  // The profile and modality panels are secondary. A transient failure there must not leave
  // the main Settings fields (LLM, drop, app facts) blank after the settings response arrived.
  try {
    const profile = await api("/api/settings/profile");
    renderProfileSettings(data.registry || [], profile);
    renderResolverSettings(data.registry || [], profile);
    showSettingsFault(settingsProblemText(profile.problems || []));
  } catch (error) {
    $("#settings-profile-msg").textContent = "Profile settings failed: " + error.message;
    $("#settings-resolver-msg").textContent = "Resolver settings failed: " + error.message;
  }
  try {
    renderResolverPolicy(await api("/api/resolver/policy"));
  } catch (error) {
    $("#settings-resolver-policy-msg").textContent = "Resolver policy failed: " + error.message;
  }
  await loadDwellCounters();
  try {
    renderVolumeSettings(await api("/api/settings/volume"));
  } catch (error) {
    $("#settings-volume-msg").textContent = "Volume settings failed: " + error.message;
  }
  try {
    renderMonitoringInventory(await api("/api/settings/monitoring"));
  } catch (error) {
    $("#settings-monitoring-meta").textContent = "error";
    $("#settings-monitoring-groups").innerHTML =
      "<p class='warnbox'>Monitoring inventory failed: " + esc(error.message) + "</p>";
  }
  try {
    renderIosSettings(await api("/api/settings/ios"));
  } catch (error) {
    $("#settings-ios-status").textContent = "error";
    $("#settings-ios-msg").textContent = "iOS settings failed: " + error.message;
  }
  await loadDatabaseStatus();
  try {
    const modalityData = await api("/api/modalities");
    renderModalities(modalityData);
  } catch (error) {
    $("#settings-profile-msg").textContent = "Modality settings failed: " + error.message;
  }
}

const iosForm = $("#settings-ios-form");
if (iosForm) iosForm.addEventListener("submit", saveIosSettings);

const moduleBox = $("#settings-modalities");
if (moduleBox) moduleBox.addEventListener("click", (event) => {
  const button = event.target.closest("[data-modality-toggle]");
  if (button) updateModality(button.dataset.modalityToggle);
});
const profileSave = $("#settings-profile-save");
if (profileSave) profileSave.addEventListener("click", saveProfileDraft);
const profileReset = $("#settings-profile-reset");
if (profileReset) profileReset.addEventListener("click", () => loadSettings());

function llmPayload() {
  return {
    enabled: $("#settings-llm-enabled").checked,
    model: $("#settings-llm-model").value.trim(),
    base_url: $("#settings-llm-base-url").value.trim(),
    api_key: $("#settings-llm-api-key").value,
    clear_api_key: $("#settings-llm-clear-key").checked,
    temperature: Number($("#settings-llm-temperature").value || 0.2),
    max_tokens: Number($("#settings-llm-max-tokens").value || 700),
    daily_tokens: Number($("#settings-llm-daily-tokens").value || 150000),
    timeout_s: Number($("#settings-llm-timeout").value || 30),
  };
}

$("#settings-llm-enabled").addEventListener("change", syncLlmFields);
$("#settings-llm-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("#settings-llm-msg").textContent = "Saving…";
  try {
    renderSettings(await api("/api/settings/llm", {
      method: "POST", body: JSON.stringify(llmPayload()),
    }));
    $("#settings-llm-msg").textContent = "Saved.";
    notify("LLM settings saved.");
  } catch (error) {
    applyFieldErrors(error, $("#settings-llm-msg"), {
      model: "#settings-llm-model",
      base_url: "#settings-llm-base-url",
      temperature: "#settings-llm-temperature",
      max_tokens: "#settings-llm-max-tokens",
      daily_tokens: "#settings-llm-daily-tokens",
      timeout_s: "#settings-llm-timeout",
      settings: "#settings-llm-enabled",
    });
  }
});
$("#settings-llm-test").addEventListener("click", async () => {
  $("#settings-llm-msg").textContent = "Testing…";
  try {
    const result = await api("/api/settings/llm/test", { method: "POST", body: "{}" });
    $("#settings-llm-msg").textContent = "OK: " + result.model
      + (result.tokens == null ? "" : " · " + result.tokens + " tokens");
  } catch (error) {
    $("#settings-llm-msg").textContent = "Test failed: " + error.message;
  }
});
$("#settings-theme").addEventListener("change", () => {
  setTheme($("#settings-theme").value);
});

$("#settings-defaults-save").addEventListener("click", () => {
  const target = $("#settings-default-target").value;
  localStorage.setItem(SETTINGS_TARGET_KEY, target);
  applyStoredUiDefaults();
  $("#settings-defaults-msg").textContent = "Saved in this browser.";
  notify("Prescribe defaults saved in this browser.");
});

const databaseExportButton = $("#settings-db-export");
if (databaseExportButton) databaseExportButton.addEventListener("click", async () => {
  const msg = $("#settings-db-export-msg");
  const resultBox = $("#settings-db-export-result");
  if (msg) msg.textContent = "Creating archive…";
  try {
    const result = await api("/api/database/export", { method: "POST", body: "{}" });
    if (msg) msg.textContent = "Archive created.";
    if (resultBox) {
      resultBox.innerHTML = "<p>Schema <code>" + esc(result.schema_latest) + "</code> · " +
        esc(formatTransferBytes(result.bytes)) + " · <a class='button-link' href='" +
        esc(result.download_url) + "' download='" + esc(result.name) + "'>Download " +
        esc(result.name) + "</a></p><p class='warnbox'>" + esc(result.warning) + "</p>";
    }
    notify("Database archive created.");
  } catch (error) {
    if (msg) msg.textContent = "";
    if (resultBox) {
      resultBox.innerHTML = "<p class='warnbox'>Save DB failed: " + esc(error.message) + "</p>";
    }
    notify("Save DB failed.", "error");
  }
});

const databaseRestoreButton = $("#settings-db-restore-upload");
if (databaseRestoreButton) databaseRestoreButton.addEventListener("click", async () => {
  const input = $("#settings-db-restore-file");
  const msg = $("#settings-db-restore-msg");
  const box = $("#settings-db-restore-confirm-box");
  const progress = $("#settings-db-restore-progress");
  const file = input && input.files ? input.files[0] : null;
  if (!file) {
    if (msg) msg.textContent = "Choose a Save DB archive (.tar.gz) first.";
    return;
  }
  if (msg) msg.textContent = "Uploading and checking…";
  if (box) { box.hidden = true; box.innerHTML = ""; }
  if (progress) progress.textContent = "";
  databaseRestoreButton.disabled = true;
  try {
    const response = await fetch("/api/database/restore", {
      method: "POST",
      headers: { "Content-Type": "application/octet-stream" },
      body: file,
    });
    const text = await response.text();
    let data;
    try { data = text ? JSON.parse(text) : {}; } catch { data = { error: text }; }
    if (!response.ok) {
      const error = new Error(data.error || response.statusText);
      error.status = response.status;
      throw error;
    }
    if (msg) msg.textContent = "Archive checked; confirm the restore below.";
    renderPendingDatabase(data.pending);
    notify("Archive checked; confirm the restore.");
  } catch (error) {
    if (msg) msg.textContent = "Upload rejected: " + (error.message || "unknown error");
    notify("Restore upload rejected.", "error");
  } finally {
    databaseRestoreButton.disabled = false;
  }
});
