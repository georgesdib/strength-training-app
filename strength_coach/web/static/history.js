/* Session history: read all sessions and append audited corrections. */
var historyOffset = 0;
var historyTotal = 0;
var historyDetail = null;

// Apple records these on the workout itself; a session with no linked workout shows nothing
// rather than a zero, so "not recorded" never reads as "no effort".
// Anchored to the last set, not the finish tap: the tap can be minutes later, by which time the
// heart rate has already fallen. Shown, never used; the caveat travels with the number.
function finalSetRecoveryFact(hrRecovery) {
  var finalSet = hrRecovery && hrRecovery.final_set;
  if (!finalSet) return null;
  var parts = [];
  ["60", "120"].forEach(function (horizon) {
    var value = finalSet["hrr" + horizon + "_bpm"];
    if (value != null) parts.push(signedBpm(value) + " at " + (horizon === "60" ? "1" : "2") + " min");
  });
  return parts.length ? parts.join(", ") + " \u00b7 from the final set" : null;
}

// Compact per-row form of the final-set recovery: "-27/-22 bpm". Absent when unmeasured.
function recoveryShort(finalSet) {
  if (!finalSet) return "";
  var parts = [];
  if (finalSet.hrr60_bpm != null) parts.push(signedBpm(finalSet.hrr60_bpm));
  if (finalSet.hrr120_bpm != null) parts.push(String(finalSet.hrr120_bpm > 0 ? "−" : "") +
    Math.abs(finalSet.hrr120_bpm));
  if (!parts.length) return "";
  return " · " + parts.join("/") +
    ' <span title="Bpm drop from the final set at 1 and 2 minutes. Tracks effort, not recovery.">HRR</span>';
}

function signedBpm(value) {
  return (value > 0 ? "\u2212" : "") + Math.abs(value) + " bpm";
}

function heartRateFact(heartRate) {
  if (!heartRate) return null;
  var avg = heartRate.avg_bpm == null ? null : Math.round(heartRate.avg_bpm);
  var max = heartRate.max_bpm == null ? null : Math.round(heartRate.max_bpm);
  if (avg == null && max == null) return null;
  if (avg != null && max != null) return avg + " avg / " + max + " max bpm";
  return (avg != null ? avg + " avg bpm" : max + " max bpm");
}
var historyLimit = 25;

// Read-only fact for the details sheet; a missing value is said out loud, never left blank.
function fact(label, value) {
  var text = value == null || value === "" ? "not recorded" : String(value);
  return "<div><dt>" + esc(label) + "</dt><dd>" + esc(text) + "</dd></div>";
}

function historyParam(name) {
  var el = document.getElementById(name);
  return el && el.value ? encodeURIComponent(el.value) : "";
}

function historyFragmentActions(s) {
  var when = esc(s.occurred_on);
  return '<button class="ghost" type="button" aria-label="Details for ' + when + '" data-history-details="' + esc(s.session_id) + '">Details</button> ' +
    '<button class="ghost" type="button" aria-label="Edit session on ' + when + '" data-history-edit="' + esc(s.session_id) + '">Edit</button> ' +
    '<button class="ghost" type="button" aria-label="Review session on ' + when + '" data-history-review="' + esc(s.session_id) + '">Review</button> ' +
    '<button class="ghost" type="button" aria-label="' + (s.voided ? "Unvoid" : "Void") + ' session on ' + when + '" data-history-void="' + esc(s.session_id) + '">' +
    (s.voided ? "Unvoid" : "Void") + "</button>";
}

function historyFragmentLine(s) {
  var edited = s.edited_at ? '<span class="badge warn">edited</span>' : "";
  var review = s.needs_review ? '<span class="badge bad">re-review</span>' : "";
  return '<div class="history-fragment"><div class="history-fragment-head"><strong>' +
    esc(s.session_id) + '</strong> <span class="badge">' + esc(s.session_type) +
    '</span> <span class="muted">' + s.working_set_count + "/" + s.set_count +
    " sets" + (s.duration_min == null ? "" : " · " + fmt(s.duration_min) + " min") +
    recoveryShort(s.final_set) +
    '</span> ' + edited + " " + review + '</div><div class="card-actions">' +
    historyFragmentActions(s) + "</div></div>";
}

async function loadHistory() {
  var target = document.getElementById("history-list");
  if (!target) return;
  target.innerHTML = "<p class='empty'>Loading history…</p>";
  var query = "?limit=" + historyLimit + "&offset=" + historyOffset;
  var start = historyParam("history-start");
  var end = historyParam("history-end");
  if (start) query += "&start=" + start;
  if (end) query += "&end=" + end;
  try {
    var data = await api("/api/history/days" + query);
    historyTotal = data.total;
    var rows = [];
    var cards = [];
    (data.days || []).forEach(function (day) {
      var edited = (day.fragments || []).some(function (f) { return f.edited_at; })
        ? '<span class="badge warn">edited</span>' : "";
      var review = (day.fragments || []).some(function (f) { return f.needs_review; })
        ? '<span class="badge bad">re-review</span>' : "";
      var sources = day.sources || [];
      var dateWarning = sources.indexOf("import") >= 0 && sources.indexOf("workout") >= 0
        ? '<span class="badge warn">date already recorded</span>' : "";
      var attributed = day.attributed_symptom_count
        ? '<span class="badge warn">attributed symptoms</span>' : "";
      var state = [edited, review, dateWarning, attributed].filter(Boolean).join(" ");
      var fragmentList = (day.fragments || []).map(historyFragmentLine).join("");
      rows.push("<tr><td>" + esc(day.occurred_on) + "</td><td>" + esc(day.session_type) +
        "</td><td>" + day.fragment_count + "</td><td>" + day.working_set_count + "/" + day.set_count +
        "</td><td>" + esc((day.main_lifts || []).join(", ")) + "</td><td>" + state +
        '</td><td><button class="ghost" type="button" data-history-day="' + esc(day.occurred_on) +
        '">Show</button></td></tr>' +
        '<tr class="history-day-fragments" data-history-day-row="' + esc(day.occurred_on) +
        '" hidden><td colspan="7">' + fragmentList + "</td></tr>");
      cards.push('<article class="history-card"><div class="history-card-head">' +
        '<strong>' + esc(day.occurred_on) + '</strong><span class="badge">' +
        esc(day.session_type) + '</span></div><p class="muted">' +
        day.fragment_count + " fragment(s) · sets " + day.working_set_count + "/" + day.set_count +
        (day.duration_min == null ? "" : " · " + fmt(day.duration_min) + " min") +
        (day.main_lifts && day.main_lifts.length ? " · " + esc(day.main_lifts.join(", ")) : "") +
        '</p><p>' + state + '</p><div class="card-actions"><button class="ghost" type="button" data-history-day="' +
        esc(day.occurred_on) + '">Show fragments</button></div>' +
        '<div class="history-day-fragments" data-history-day-row="' + esc(day.occurred_on) +
        '" hidden>' + fragmentList + "</div></article>");
    });
    target.innerHTML = rows.length
      ? '<div class="desktop-table"><table><thead><tr><th>Date</th><th>Type</th><th>Fragments</th><th>Sets</th>' +
        "<th>Main lifts</th><th>Flags</th><th></th></tr></thead><tbody>" + rows.join("") + "</tbody></table></div>" +
        '<div class="mobile-cards">' + cards.join("") + "</div>"
      : "<p class='empty'>No training days in this range.</p>";
    document.getElementById("history-total").textContent =
      historyTotal + " training day(s) · showing " + (data.days || []).length;
    document.querySelectorAll("[data-history-day]").forEach(function (button) {
      button.addEventListener("click", function () {
        var when = button.dataset.historyDay;
        document.querySelectorAll("[data-history-day-row=\"" + when + "\"]").forEach(function (row) {
          row.hidden = !row.hidden;
        });
      });
    });
    document.querySelectorAll("[data-history-details]").forEach(function (button) {
      button.addEventListener("click", function () { openHistoryDetails(button.dataset.historyDetails); });
    });
    document.querySelectorAll("[data-history-edit]").forEach(function (button) {
      button.addEventListener("click", function () { openHistoryEdit(button.dataset.historyEdit); });
    });
    document.querySelectorAll("[data-history-review]").forEach(function (button) {
      button.addEventListener("click", function () { openReview(button.dataset.historyReview); });
    });
    document.querySelectorAll("[data-history-void]").forEach(function (button) {
      button.addEventListener("click", function () {
        var id = button.dataset.historyVoid;
        var voided = button.textContent.trim() === "Unvoid";
        var reason = voided ? null : prompt("Reason for voiding this session (optional):");
        if (!voided && reason === null) return;
        api("/api/history/" + encodeURIComponent(id) + "/void", {
          method: "POST", body: JSON.stringify({ unvoid: voided, reason: reason })
        }).then(function (data) {
          loadHistory();
          if (historyDetail && historyDetail.session_id === id) openHistoryEdit(id);
        }).catch(function (error) { alert(error.message); });
      });
    });
  } catch (error) {
    target.innerHTML = "<p class='warnbox'>" + esc(error.message) + "</p>";
  }
}

function historyRepValues(item) {
  var values = {};
  ((item && item.device_reps) || []).forEach(function (rep) {
    values[rep.rep_index] = rep.velocity_mps;
  });
  ((item && item.vbt_reps) || []).forEach(function (rep) {
    values[rep.rep_index] = rep.velocity_mps;
  });
  return Object.keys(values).sort(function (a, b) { return Number(a) - Number(b); })
    .map(function (index) {
      return { rep_index: Number(index), velocity_mps: values[index] };
    });
}

function historyExerciseOptions(selected) {
  var list = window.__exerciseList || [];
  var values = new Set(list.map(function (row) { return String(row.id); }));
  var markup = '<option value="">choose…</option>' + list.map(function (row) {
    return '<option value="' + esc(row.id) + '"' +
      (String(selected || "") === String(row.id) ? " selected" : "") + ">" +
      esc(row.display || row.id) + "</option>";
  }).join("");
  if (selected && !values.has(String(selected))) {
    markup += '<option value="' + esc(selected) + '" selected>' +
      esc(selected) + " (legacy — not in current list)</option>";
  }
  return markup;
}

function historySetRow(item, index) {
  var reps = historyRepValues(item);
  var repRows = reps.map(function (rep, repIndex) {
    return '<label class="rep-field">Rep ' + (repIndex + 1) +
      ' <input type="number" step="0.01" min="0" data-h-rep value="' +
      (rep.velocity_mps == null ? "" : rep.velocity_mps) + '"></label>';
  }).join("");
  var device = item && item.velocity_mps != null ? " (device " + item.velocity_mps + ")" : "";
  return '<div class="history-set" data-history-set data-set-id="' +
    (item && item.set_id ? item.set_id : "") + '" data-original-velocity="' +
    (item && item.velocity_mps != null ? item.velocity_mps : "") + '">' +
    '<div class="history-set-head"><strong>Set ' + (index + 1) + '</strong>' +
    '<div class="search-select"><input type="search" class="search-select-filter" ' +
    'placeholder="Filter exercises…" aria-label="Filter exercise list">' +
    '<select data-h-exercise aria-label="Exercise">' +
    historyExerciseOptions(item ? item.exercise_id : "") +
    '</select></div></div>' +
    '<div class="history-set-grid">' +
    '<label>Load kg <input type="number" step="0.5" data-h-load value="' +
    (item && item.load_kg != null ? item.load_kg : "") + '"></label>' +
    '<label>' + (item && item.reps_unit === "seconds" ? "Seconds" : "Reps") +
    ' <input type="number" min="0" data-h-reps value="' +
    (item && item.reps != null ? item.reps : "") + '"></label>' +
    '<label>RIR <input type="number" min="0" max="6" data-h-rir value="' +
    (item && item.rir != null ? item.rir : "") + '"></label>' +
    '<label>VBT m/s override' + device + ' <input type="number" step="0.01" min="0" data-h-vbt value="' +
    (item && item.vbt_mean != null ? item.vbt_mean : "") + '"></label>' +
    '</div>' +
    '<div class="history-set-actions">' +
    '<button class="ghost" type="button" data-h-show-reps>Show reps</button>' +
    '<button class="ghost" type="button" data-h-remove>Remove set</button></div>' +
    '<div class="history-reps" hidden><div class="history-rep-grid">' + repRows +
    '</div><button class="ghost" type="button" data-h-add-rep>Add rep</button></div></div>';
}

function wireHistorySetButtons() {
  document.querySelectorAll("[data-h-remove]").forEach(function (button) {
    button.onclick = function () { button.closest("[data-history-set]").remove(); };
  });
  document.querySelectorAll("[data-h-show-reps]").forEach(function (button) {
    button.onclick = function () {
      var editor = button.closest("[data-history-set]").querySelector(".history-reps");
      editor.hidden = !editor.hidden;
      button.textContent = editor.hidden ? "Show reps" : "Hide reps";
    };
  });
  document.querySelectorAll("[data-h-add-rep]").forEach(function (button) {
    button.onclick = function () {
      var grid = button.closest("[data-history-set]").querySelector(".history-rep-grid");
      var index = grid.querySelectorAll("[data-h-rep]").length + 1;
      grid.insertAdjacentHTML("beforeend",
        '<label class="rep-field">Rep ' + index +
        ' <input type="number" step="0.01" min="0" data-h-rep value=""></label>');
    };
  });
}

function historyExerciseName(exerciseId) {
  var list = window.__exerciseList || [];
  var match = list.find(function (row) { return String(row.id) === String(exerciseId); });
  return match ? (match.display || match.id || exerciseId) : exerciseId;
}

function historyFormRows(data) {
  var forms = {};
  (data.forms || []).forEach(function (form) {
    forms[String(form.exercise_id)] = form;
  });
  var ids = [];
  var seen = {};
  (data.sets || []).forEach(function (set) {
    var id = String(set.exercise_id || "");
    if (id && !seen[id]) { seen[id] = true; ids.push(id); }
  });
  (data.forms || []).forEach(function (form) {
    var id = String(form.exercise_id || "");
    if (id && !seen[id]) { seen[id] = true; ids.push(id); }
  });
  if (!ids.length) return "<p class='muted'>No exercises in this session.</p>";
  return ids.map(function (exerciseId) {
    var current = forms[exerciseId] || {};
    var options = ['<option value="">— leave unchanged</option>'];
    for (var rating = 1; rating <= 5; rating += 1) {
      options.push('<option value="' + rating + '"' +
        (Number(current.rating) === rating ? " selected" : "") + ">" + rating + "</option>");
    }
    return '<div class="history-set" data-history-form data-exercise-id="' +
      esc(exerciseId) + '">' +
      '<div class="history-set-head"><strong>' + esc(historyExerciseName(exerciseId)) +
      '</strong><span class="muted">' + esc(exerciseId) + '</span></div>' +
      '<div class="history-set-grid">' +
      '<label>Form (1–5) <select data-h-form-rating aria-label="Form rating for ' +
      esc(exerciseId) + '">' + options.join("") + '</select></label>' +
      '<label class="grow">Note <input type="text" data-h-form-note value="' +
      esc(current.note || "") + '" placeholder="optional context"></label>' +
      '</div></div>';
  }).join("");
}

function collectHistoryForms() {
  return Array.from(document.querySelectorAll("[data-history-form]")).map(function (row) {
    var rating = row.querySelector("[data-h-form-rating]").value;
    return {
      exercise_id: row.dataset.exerciseId,
      rating: rating === "" ? null : Number(rating),
      note: row.querySelector("[data-h-form-note]").value.trim() || null
    };
  // Blank is a leave-unchanged instruction, not a removal: omit the exercise so the
  // append-only correction preserves the existing rating and note.
  }).filter(function (form) { return form.rating != null; });
}

async function openHistoryEdit(sessionId) {
  var panel = document.getElementById("history-edit-panel");
  panel.hidden = false;
  document.getElementById("history-edit-msg").textContent = "Loading…";
  try {
    if (!window.__exerciseList && typeof loadExercises === "function") {
      await loadExercises();
    }
    var data = await api("/api/history/" + encodeURIComponent(sessionId));
    historyDetail = data;
    document.getElementById("history-edit-title").textContent =
      "Edit " + data.occurred_on + " · " + data.session_type;
    document.getElementById("history-edit-sets").innerHTML =
      (data.sets || []).map(historySetRow).join("") ||
      "<p class='muted'>No current sets.</p>";
    document.getElementById("history-edit-forms").innerHTML = historyFormRows(data);
    wireHistorySetButtons();
    // Backfilled values live in session_feedback for imported sessions; show them rather than
    // an empty box that would overwrite them with a blank on the next save.
    var feedback = data.feedback || {};
    document.getElementById("history-edit-srpe").value =
      data.session_rpe != null ? data.session_rpe
        : (feedback.srpe == null ? "" : feedback.srpe);
    document.getElementById("history-edit-duration").value =
      data.duration_min != null ? data.duration_min
        : (feedback.duration_min == null ? "" : feedback.duration_min);
    document.getElementById("history-edit-productivity").value =
      feedback.productivity == null ? "" : feedback.productivity;
    renderHistoryVbt(data);
    document.getElementById("history-edit-notes").value =
      (data.feedback && data.feedback.note) || "";
    document.getElementById("history-edit-reason").value = "";
    document.getElementById("history-edit-msg").textContent = "";
    panel.scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (error) {
    panel.hidden = true;
    alert(error.message);
  }
}

function collectHistorySets() {
  return Array.from(document.querySelectorAll("[data-history-set]")).map(function (row) {
    var reps = Array.from(row.querySelectorAll("[data-h-rep]")).map(function (input, index) {
      return input.value === "" ? null : { rep_index: index + 1, velocity_mps: input.value };
    }).filter(function (rep) { return rep !== null; });
    return {
      set_id: row.dataset.setId ? Number(row.dataset.setId) : undefined,
      exercise_id: row.querySelector("[data-h-exercise]").value.trim(),
      load_kg: row.querySelector("[data-h-load]").value || null,
      reps: row.querySelector("[data-h-reps]").value || null,
      rir: row.querySelector("[data-h-rir]").value || null,
      velocity_mps: row.dataset.originalVelocity || null,
      vbt_mean: row.querySelector("[data-h-vbt]").value || null,
      vbt_reps: reps
    };
  });
}

async function saveHistoryEdit() {
  if (!historyDetail) return;
  document.getElementById("history-edit-msg").textContent = "Saving correction…";
  try {
    var data = await api("/api/history/" + encodeURIComponent(historyDetail.session_id) + "/edit", {
      method: "POST",
      body: JSON.stringify({
        sets: collectHistorySets(),
        forms: collectHistoryForms(),
        session_rpe: document.getElementById("history-edit-srpe").value || null,
        duration_min: document.getElementById("history-edit-duration").value || null,
        productivity: document.getElementById("history-edit-productivity").value || null,
        notes: document.getElementById("history-edit-notes").value || null,
        reason: document.getElementById("history-edit-reason").value || null
      })
    });
    document.getElementById("history-edit-msg").textContent =
      "Correction saved" + ((data.warnings || []).length ? ": " + data.warnings.join("; ") : ".");
    notify("Session correction saved.");
    await loadHistory();
    await openHistoryEdit(historyDetail.session_id);
  } catch (error) {
    document.getElementById("history-edit-msg").innerHTML = "<span class='warnbox'>" + esc(error.message) + "</span>";
  }
}

document.getElementById("history-refresh").addEventListener("click", function () {
  historyOffset = 0; loadHistory();
});
document.getElementById("history-prev").addEventListener("click", function () {
  historyOffset = Math.max(0, historyOffset - historyLimit); loadHistory();
});
document.getElementById("history-next").addEventListener("click", function () {
  if (historyOffset + historyLimit < historyTotal) { historyOffset += historyLimit; loadHistory(); }
});
document.getElementById("history-add-set").addEventListener("click", function () {
  var body = document.getElementById("history-edit-sets");
  if (!body) return;
  body.insertAdjacentHTML("beforeend", historySetRow(null));
  wireHistorySetButtons();
});
document.getElementById("history-save").addEventListener("click", saveHistoryEdit);
document.getElementById("history-vbt-save").addEventListener("click", saveHistoryVbt);
document.getElementById("history-cancel").addEventListener("click", function () {
  document.getElementById("history-edit-panel").hidden = true;
});

function renderHistoryVbt(data) {
  var rows = (data.sets || []).map(function (item) {
    var reps = (item.vbt_reps && item.vbt_reps.length
      ? item.vbt_reps
      : (item.device_reps || [])).map(function (rep) { return rep.velocity_mps; }).join(", ");
    return '<tr data-vbt-set data-set-id="' + item.set_id + '"><td>' + esc(item.exercise_id) +
      '</td><td><input type="number" step="0.01" data-vbt-mean value="' +
      (item.vbt_mean == null ? "" : item.vbt_mean) + '"></td><td><input data-vbt-reps value="' +
      esc(reps) + '" placeholder="e.g. 0.74, 0.72, 0.68"></td></tr>';
  }).join("");
  document.getElementById("history-vbt").innerHTML = rows
    ? "<table><thead><tr><th>Set</th><th>Mean m/s</th><th>Rep velocities</th></tr></thead><tbody>" +
      rows + "</tbody></table>"
    : "<p class='muted'>No current sets.</p>";
  document.getElementById("history-vbt-msg").textContent = "";
}

async function saveHistoryVbt() {
  if (!historyDetail) return;
  var entries = Array.from(document.querySelectorAll("[data-vbt-set]")).map(function (row) {
    var text = row.querySelector("[data-vbt-reps]").value.trim();
    var reps = text ? text.split(",").map(function (value, index) {
      return { rep_index: index + 1, velocity_mps: value.trim() };
    }).filter(function (rep) { return rep.velocity_mps !== ""; }) : [];
    return {
      set_id: Number(row.dataset.setId),
      mean: row.querySelector("[data-vbt-mean]").value || null,
      reps: reps
    };
  });
  document.getElementById("history-vbt-msg").textContent = "Saving VBT overrides…";
  try {
    var data = await api("/api/history/" + encodeURIComponent(historyDetail.session_id) + "/vbt", {
      method: "POST",
      body: JSON.stringify({ sets: entries, reason: "VBT override" })
    });
    historyDetail = data.session;
    renderHistoryVbt(data.session);
    document.getElementById("history-vbt-msg").textContent = "VBT overrides saved.";
    loadHistory();
  } catch (error) {
    document.getElementById("history-vbt-msg").innerHTML = "<span class='warnbox'>" + esc(error.message) + "</span>";
  }
}

function openHistoryDetails(sessionId) {
  var panel = document.getElementById("history-detail-panel");
  panel.hidden = false;
  document.getElementById("history-details").innerHTML = "<p class='empty'>Loading details…</p>";
  api("/api/history/" + encodeURIComponent(sessionId)).then(function (data) {
    document.getElementById("history-detail-title").textContent =
      "Session details · " + data.occurred_on + " · " + data.session_type;
    var feedback = data.feedback || {};
    // One view, grouped in performed order: exercise heading, its sets, then optional rep
    // detail. The set list keeps the log order (raw_id) instead of grouping by exercise.
    var order = [];
    var byExercise = {};
    (data.sets || []).forEach(function (item) {
      if (!byExercise[item.exercise_id]) {
        byExercise[item.exercise_id] = [];
        order.push(item.exercise_id);
      }
      byExercise[item.exercise_id].push(item);
    });
    var exerciseHeartRates = {};
    (data.exercise_heart_rates || []).forEach(function (item) {
      exerciseHeartRates[item.exercise_id] = item;
    });
    var blocks = order.map(function (exerciseId) {
      var group = byExercise[exerciseId];
      var setRows = group.map(function (item, index) {
        var units = item.reps_unit === "seconds" ? " s" : "";
        return "<tr><td>" + (index + 1) + "</td><td>" +
          (item.load_kg == null ? "—" : item.load_kg) + "</td><td>" +
          (item.reps == null ? "—" : item.reps + units) + "</td><td>" +
          (item.rir == null ? "—" : item.rir) + "</td><td>" +
          esc((Array.isArray(item.flags) ? item.flags : []).join(", ") || "—") + "</td><td>" +
          (item.velocity_mps == null ? "—" : item.velocity_mps) + "</td><td>" +
          (item.vbt_mean == null ? "—" : item.vbt_mean) + "</td><td>" +
          (item.hrr60_bpm == null ? "—" : (item.hrr60_bpm > 0 ? "−" : "") +
            Math.abs(item.hrr60_bpm)) + "</td></tr>";
      }).join("");
      var repTables = group.map(function (item, index) {
        var reps = (item.vbt_reps || []).length ? item.vbt_reps : (item.device_reps || []);
        if (!reps.length) return "";
        return "<p class='muted'>Set " + (index + 1) + " · " + reps.length + " rep(s)</p>" +
          "<table><thead><tr><th>Rep</th><th>Velocity m/s</th></tr></thead><tbody>" +
          reps.map(function (rep) {
            return "<tr><td>" + rep.rep_index + "</td><td>" + rep.velocity_mps + "</td></tr>";
          }).join("") + "</tbody></table>";
      }).join("");
      var unitLabel = group[0] && group[0].reps_unit === "seconds" ? "Seconds" : "Reps";
      var exerciseHr = heartRateFact(exerciseHeartRates[exerciseId]);
      var exerciseHrLine = exerciseHr
        ? " <span class='muted' title='Average and peak during this exercise block; includes rest between its sets. Display-only.'>" +
          esc(exerciseHr) + "</span>"
        : "";
      return "<section class='history-exercise'><h3>" + esc(exerciseId) + exerciseHrLine + "</h3>" +
        "<p class='muted'>" + group.length + " set(s)</p>" +
        "<div class='table-scroll'><table><thead><tr><th>#</th><th>Load kg</th><th>" +
        unitLabel + "</th>" +
        "<th>RIR</th><th>Flags</th><th>Device VBT</th><th>VBT override</th>" +
        "<th title='Heart rate 60 s after the set. Tracks effort, not recovery.'>HRR</th>" +
        "</tr></thead><tbody>" +
        setRows + "</tbody></table></div>" +
        (repTables ? "<details class='history-reps'><summary>Rep details (velocity)</summary>" +
          repTables + "</details>" : "") +
        (data.hr_recovery
          ? "<p class='muted'>HRR is the heart-rate drop 60 s after a set (" +
            data.hr_recovery.sets_with_value + " set(s) measured). It " +
            esc(data.hr_recovery.caveat) + "; it is shown, not used.</p>"
          : "") +
        "</section>";
    }).join("");
    var facts =
      fact("Date", data.occurred_on) +
      fact("Session type", data.session_type) +
      fact("Status", (data.voided
        ? "voided" + (data.void_reason ? " · " + data.void_reason : "")
        : "active") + (data.needs_review ? " · needs re-review" : "")) +
      fact("Source", data.source) +
      fact("Session RPE", data.session_rpe != null
        ? data.session_rpe
        : (feedback.srpe == null ? null : feedback.srpe + " (backfilled)")) +
      fact("Duration", data.duration_min != null
        ? data.duration_min + " min (" + (data.duration_basis || "unknown") + ")"
        : (feedback.duration_min != null
          ? feedback.duration_min + " min (backfilled)"
          : (data.duration_basis === "unavailable"
            ? "not recorded (imported session: no timestamps)" : "not recorded"))) +
      fact("Productivity", feedback.productivity == null
        ? null : feedback.productivity + " / 5") +
      fact("Sets (working / total)", (data.working_set_count == null ? "—" : data.working_set_count) +
        " / " + (data.set_count == null ? "—" : data.set_count)) +
      fact("Exercises", data.exercise_count) +
      fact("Tonnage", data.tonnage_kg == null ? null : Math.round(data.tonnage_kg) + " kg") +
      fact("Main lifts", (data.main_lifts || []).join(", ")) +
      fact("Heart rate", heartRateFact(data.heart_rate)) +
      fact("Final-set recovery", finalSetRecoveryFact(data.hr_recovery)) +
      fact("Flags", (Array.isArray(data.flags) ? data.flags : []).join(", ")) +
      fact("Prescription", data.prescription_id) +
      fact("Workout", data.workout_id) +
      (data.workout_note ? fact("Workout note", data.workout_note) : "") +
      fact("VBT overrides", data.vbt_override_count) +
      fact("Created", data.created_at) +
      fact("Updated", data.updated_at) +
      fact("Edited", data.edited_at);
    var forms = (data.forms || []).map(function (item) {
      return "<tr><td>" + esc(item.exercise_id) + "</td><td>" + item.rating +
        "</td><td>" + esc(item.note || "") + "</td></tr>";
    }).join("");
    var attributed = (data.attributed_symptoms || []).map(function (item) {
      return "<tr><td>" + esc(item.logged_on) + "</td><td>" + esc(item.region) +
        "</td><td>" + item.level + "</td><td>" +
        esc(item.attributed_exercise_id || "session only") + "</td><td>" +
        esc(item.attribution_confidence) + "</td><td>" +
        esc(item.onset_on) + "</td><td>" + esc(item.note || "") + "</td></tr>";
    }).join("");
    var attributionBlock = attributed
      ? "<h3>Athlete-attributed symptoms</h3><p class='muted'>Suspected link recorded by the athlete; it does not change the signal or prescription.</p>" +
        "<table><thead><tr><th>Logged</th><th>Region</th><th>Level</th><th>Lift</th>" +
        "<th>Confidence</th><th>Onset</th><th>Note</th></tr></thead><tbody>" +
        attributed + "</tbody></table>"
      : "";
    document.getElementById("history-details").innerHTML =
      "<dl class='history-facts'>" + facts + "</dl>" +
      (feedback.note ? "<p class='muted'>Note: " + esc(feedback.note) + "</p>" : "") +
      "<h3>Heart rate</h3>" +
      (data.heart_rate
        ? "<div id='history-hr-chart' class='history-hr-chart'><p class='muted'>Loading heart-rate trace…</p></div>"
        : "<p class='muted'>No linked workout heart rate for this session.</p>") +
      (forms ? "<h3>Form ratings</h3><table><thead><tr><th>Exercise</th><th>Rating (1–5)</th>" +
        "<th>Note</th></tr></thead><tbody>" + forms + "</tbody></table>" +
        "<p class='muted'>Optional self-assessment; rubric input only, never a load or set.</p>" : "") +
      attributionBlock +
      renderHistoryAdherence(data.adherence) +
      vbtSectionHtml(data.vbt) +
      "<h3>Execution</h3><div id='history-execution' class='execution-panel'>" +
      "<p class='muted'>Loading recorded execution…</p></div>" +
      "<h3>Exercises and sets</h3>" +
      (blocks || "<p class='muted'>No sets.</p>");
    panel.scrollIntoView({ behavior: "smooth", block: "start" });
    loadHistoryExecution(sessionId);
    if (data.heart_rate) loadHistoryHrChart(sessionId);
  }).catch(function (error) {
    document.getElementById("history-details").innerHTML =
      "<p class='warnbox'>" + esc(error.message) + "</p>";
  });
}


var HISTORY_HR_WIDTH = 720;
var HISTORY_HR_HEIGHT = 300;
var HISTORY_HR_PLOT = { left: 58, right: 704, top: 18, bottom: 250 };

function hrChartReason(reason) {
  if (reason === "no_linked_workout") return "No linked Apple workout for this session.";
  if (reason === "no_samples") return "The linked workout has no heart-rate samples.";
  return "No heart-rate trace is available for this session.";
}

function hrChartClock(ms, spanMs) {
  var options = { hour: "2-digit", minute: "2-digit" };
  if (spanMs < 120000) options.second = "2-digit";
  return new Date(ms).toLocaleTimeString([], options);
}

function loadHistoryHrChart(sessionId) {
  var container = document.getElementById("history-hr-chart");
  if (!container) return;
  api("/api/history/" + encodeURIComponent(sessionId) + "/hr").then(function (data) {
    renderHistoryHrChart(container, data);
  }).catch(function (error) {
    container.innerHTML = "<p class='warnbox'>" + esc(error.message) + "</p>";
  });
}

function renderHistoryHrChart(container, data) {
  var points = (data.series || []).map(function (item) {
    var t = Date.parse(item.at);
    var bpm = Number(item.bpm);
    return { t: t, bpm: bpm };
  }).filter(function (point) {
    return Number.isFinite(point.t) && Number.isFinite(point.bpm);
  }).sort(function (a, b) { return a.t - b.t; });
  if (!points.length) {
    container.innerHTML = "<p class='muted'>" + esc(hrChartReason(data.reason)) + "</p>";
    return;
  }
  var blocks = (data.blocks || []).map(function (item) {
    var start = Date.parse(item.start);
    var end = Date.parse(item.end);
    if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) return null;
    return {
      label: String(item.label || item.exercise_id || "Exercise"),
      start: start,
      end: end,
      avg: item.avg_bpm == null ? null : Number(item.avg_bpm),
      max: item.max_bpm == null ? null : Number(item.max_bpm)
    };
  }).filter(Boolean).sort(function (a, b) { return a.start - b.start; });

  var fullStart = points[0].t;
  var fullEnd = points[points.length - 1].t;
  if (fullEnd - fullStart < 60000) fullEnd = fullStart + 60000;
  var fullSpan = fullEnd - fullStart;
  var minSpan = Math.min(fullSpan, Math.max(30000, fullSpan / 200));
  var state = {
    points: points,
    blocks: blocks,
    full: [fullStart, fullEnd],
    domain: [fullStart, fullEnd]
  };

  var yValues = points.map(function (point) { return point.bpm; });
  if (data.heart_rate && data.heart_rate.avg_bpm != null) {
    yValues.push(Number(data.heart_rate.avg_bpm));
  }
  var yLow = Math.min.apply(null, yValues);
  var yHigh = Math.max.apply(null, yValues);
  var yMin = Math.floor((yLow - 4) / 5) * 5;
  var yMax = Math.ceil((yHigh + 4) / 5) * 5;
  if (yMax - yMin < 20) {
    var mid = (yMax + yMin) / 2;
    yMin = Math.floor((mid - 10) / 5) * 5;
    yMax = Math.ceil((mid + 10) / 5) * 5;
  }
  var average = data.heart_rate && data.heart_rate.avg_bpm != null
    ? Number(data.heart_rate.avg_bpm) : null;

  function clampDomain(start, end) {
    var span = end - start;
    if (span >= fullSpan) return [fullStart, fullEnd];
    if (span < minSpan) {
      var centre = (start + end) / 2;
      start = centre - minSpan / 2;
      end = centre + minSpan / 2;
      span = minSpan;
    }
    if (start < fullStart) { start = fullStart; end = start + span; }
    if (end > fullEnd) { end = fullEnd; start = end - span; }
    return [start, end];
  }

  var controls = "<div class='hr-chart-controls'>" +
    "<button type='button' class='ghost' data-hr-zoom='in'>Zoom in</button>" +
    "<button type='button' class='ghost' data-hr-zoom='out'>Zoom out</button>" +
    "<button type='button' class='ghost' data-hr-zoom='reset'>Reset</button>" +
    "<span class='muted'>Wheel to zoom · drag to pan · double-click to reset</span>" +
    "</div>";
  var note = "<p class='muted'>Heart rate from the linked Apple workout; the trace includes rest " +
    "between sets and is display-only. " +
    (blocks.length ? "" : "Exercise intervals are unavailable for this workout.") + "</p>";
  container.innerHTML = controls +
    "<svg id='history-hr-svg' class='performance-chart hr-chart' viewBox='0 0 " +
    HISTORY_HR_WIDTH + " " + HISTORY_HR_HEIGHT +
    "' role='img' aria-label='Heart rate with exercise blocks'></svg>" + note;
  var svgEl = document.getElementById("history-hr-svg");

  function draw() {
    var domain = state.domain;
    var span = domain[1] - domain[0];
    var plot = HISTORY_HR_PLOT;
    var xFor = function (time) {
      return plot.left + ((time - domain[0]) / span) * (plot.right - plot.left);
    };
    var yFor = function (value) {
      return plot.bottom - ((value - yMin) / (yMax - yMin)) * (plot.bottom - plot.top);
    };
    var xTicks = [0, 1, 2, 3, 4].map(function (index) {
      var time = domain[0] + span * index / 4;
      return { x: xFor(time), label: hrChartClock(time, span) };
    });
    var yTicks = chartTickValues(yMin, yMax, 4).map(function (value) {
      return { y: yFor(value), label: String(Math.round(value)) };
    });
    var markup = "<title>Heart rate with exercise blocks</title>";
    var bandLabels = "";
    state.blocks.forEach(function (block, index) {
      var start = Math.max(block.start, domain[0]);
      var end = Math.min(block.end, domain[1]);
      if (end <= start) return;
      var x = xFor(start);
      var width = Math.max(0.7, xFor(end) - x);
      var detail = block.label +
        (block.avg == null ? " · no HR samples" : " · " + block.avg + " avg / " + block.max + " max bpm");
      markup += "<rect class='hr-exercise-band" + (index % 2 ? " alt" : "") + "' x='" +
        x.toFixed(1) + "' y='" + plot.top + "' width='" + width.toFixed(1) + "' height='" +
        (plot.bottom - plot.top) + "'><title>" + esc(detail) + "</title></rect>";
      if (width > 48) {
        var label = block.label.length > 24 ? block.label.slice(0, 22) + "…" : block.label;
        bandLabels += "<text class='hr-band-label' x='" + (x + 4).toFixed(1) + "' y='" +
          (plot.top + 12) + "'>" + esc(label) + "</text>";
      }
    });
    markup += chartAxes("Clock time", "bpm", xTicks, yTicks, plot,
      HISTORY_HR_WIDTH, HISTORY_HR_HEIGHT);
    markup += bandLabels;
    if (average != null) {
      var avgY = yFor(average);
      markup += "<line class='hr-avg' x1='" + plot.left + "' y1='" + avgY.toFixed(1) +
        "' x2='" + plot.right + "' y2='" + avgY.toFixed(1) + "'><title>" +
        esc("Session average " + Math.round(average) + " bpm") + "</title></line>" +
        "<text class='hr-avg-label' x='" + (plot.right - 2) + "' y='" +
        (avgY - 4).toFixed(1) + "' text-anchor='end'>avg " + Math.round(average) + "</text>";
    }
    var visible = state.points.filter(function (point) {
      return point.t >= domain[0] && point.t <= domain[1];
    });
    if (visible.length > 1) {
      markup += "<polyline class='hr-line' points='" + visible.map(function (point) {
        return xFor(point.t).toFixed(1) + "," + yFor(point.bpm).toFixed(1);
      }).join(" ") + "'></polyline>";
    }
    markup += visible.map(function (point) {
      return "<circle class='hr-point' cx='" + xFor(point.t).toFixed(1) + "' cy='" +
        yFor(point.bpm).toFixed(1) + "' r='1.7'><title>" +
        esc(hrChartClock(point.t, span) + " · " + Math.round(point.bpm) + " bpm") + "</title></circle>";
    }).join("");
    svgEl.innerHTML = markup;
  }

  function zoomAt(focus, factor) {
    var span = state.domain[1] - state.domain[0];
    var target = Math.max(minSpan, Math.min(fullSpan, span * factor));
    var ratio = (focus - state.domain[0]) / span;
    var start = focus - ratio * target;
    state.domain = clampDomain(start, start + target);
    draw();
  }

  function bind() {
    container.querySelector("[data-hr-zoom='in']").addEventListener("click", function () {
      var centre = (state.domain[0] + state.domain[1]) / 2;
      zoomAt(centre, 0.65);
    });
    container.querySelector("[data-hr-zoom='out']").addEventListener("click", function () {
      var centre = (state.domain[0] + state.domain[1]) / 2;
      zoomAt(centre, 1.55);
    });
    container.querySelector("[data-hr-zoom='reset']").addEventListener("click", function () {
      state.domain = state.full.slice();
      draw();
    });
    svgEl.addEventListener("wheel", function (event) {
      event.preventDefault();
      var box = svgEl.getBoundingClientRect();
      var x = (event.clientX - box.left) * HISTORY_HR_WIDTH / box.width;
      var ratio = Math.max(0, Math.min(1,
        (x - HISTORY_HR_PLOT.left) / (HISTORY_HR_PLOT.right - HISTORY_HR_PLOT.left)));
      var span = state.domain[1] - state.domain[0];
      var focus = state.domain[0] + ratio * span;
      zoomAt(focus, Math.exp(event.deltaY * 0.0015));
    }, { passive: false });
    var drag = null;
    svgEl.addEventListener("pointerdown", function (event) {
      if (event.button !== 0) return;
      drag = { x: event.clientX, domain: state.domain.slice() };
      svgEl.setPointerCapture(event.pointerId);
      svgEl.classList.add("dragging");
    });
    svgEl.addEventListener("pointermove", function (event) {
      if (!drag) return;
      var box = svgEl.getBoundingClientRect();
      var viewDx = (event.clientX - drag.x) * HISTORY_HR_WIDTH / box.width;
      var span = drag.domain[1] - drag.domain[0];
      var shift = -viewDx * span / (HISTORY_HR_PLOT.right - HISTORY_HR_PLOT.left);
      state.domain = clampDomain(drag.domain[0] + shift, drag.domain[1] + shift);
      draw();
    });
    function endDrag(event) {
      if (!drag) return;
      drag = null;
      svgEl.classList.remove("dragging");
      if (svgEl.hasPointerCapture(event.pointerId)) {
        svgEl.releasePointerCapture(event.pointerId);
      }
    }
    svgEl.addEventListener("pointerup", endDrag);
    svgEl.addEventListener("pointercancel", endDrag);
    svgEl.addEventListener("dblclick", function () {
      state.domain = state.full.slice();
      draw();
    });
  }

  draw();
  bind();
}

function executionSeconds(value) {
  if (value == null || !isFinite(value)) return "—";
  var total = Math.max(0, Math.round(value));
  return Math.floor(total / 60) + ":" + String(total % 60).padStart(2, "0");
}

function executionClock(value) {
  var date = new Date(value);
  if (isNaN(date.getTime())) return String(value || "—");
  return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function executionPct(value, start, span) {
  var time = Date.parse(value);
  if (isNaN(time) || span <= 0) return 0;
  return Math.max(0, Math.min(100, ((time - start) / span) * 100));
}

function executionBlock(startValue, endValue, start, span, className, label) {
  var left = executionPct(startValue, start, span);
  var right = executionPct(endValue, start, span);
  var width = Math.max(0.6, right - left);
  return '<span class="execution-block ' + className + '" style="left:' +
    left.toFixed(3) + '%;width:' + width.toFixed(3) + '%" title="' +
    esc(label) + '"></span>';
}

function renderHistoryExecution(data) {
  var events = data.events || [];
  if (!events.length) {
    return "<p class='muted'>No execution events were recorded for this workout. " +
      "Set and rest timing is unavailable; historical sessions are not backfilled.</p>";
  }
  var start = Date.parse(data.started_at);
  var end = data.ended_at ? Date.parse(data.ended_at) : start + (data.total_elapsed_s || 0) * 1000;
  if (isNaN(start) || isNaN(end) || end <= start) {
    return "<p class='warnbox'>Execution timestamps could not be interpreted.</p>";
  }
  var span = end - start;
  var blocks = [];
  (data.sets || []).forEach(function (item, index) {
    blocks.push(executionBlock(item.started_at, item.completed_at, start, span,
      "set", "Set " + (index + 1) + " · " + executionSeconds(item.duration_s)));
  });
  (data.rests || []).forEach(function (item, index) {
    blocks.push(executionBlock(item.started_at, item.ended_at, start, span,
      item.outcome === "skipped" ? "rest skipped" : "rest",
      "Rest " + (index + 1) + " · " + executionSeconds(item.actual_rest_s) +
      (item.prescribed_rest_s == null ? "" : " / prescribed " + executionSeconds(item.prescribed_rest_s))));
  });
  (data.exercises || []).forEach(function (item, index) {
    blocks.push(executionBlock(item.started_at, item.ended_at, start, span,
      "exercise", "Exercise interval " + (index + 1) + " · " + executionSeconds(item.duration_s)));
  });
  var markers = events.map(function (event) {
    var left = executionPct(event.occurred_at, start, span);
    return '<span class="execution-marker" style="left:' + left.toFixed(3) +
      '%" title="' + esc(event.event_type + " · " + executionClock(event.occurred_at)) +
      '"></span>';
  }).join("");
  var restRows = (data.rests || []).map(function (item) {
    var deviation = item.deviation_s == null ? "—" :
      (item.deviation_s > 0 ? "+" : "") + Math.round(item.deviation_s) + " s";
    return "<tr><td>" + executionClock(item.started_at) + "</td><td>" +
      executionSeconds(item.prescribed_rest_s) + "</td><td>" +
      executionSeconds(item.actual_rest_s) + "</td><td>" + deviation + "</td><td>" +
      esc(item.outcome || "—") + "</td></tr>";
  }).join("");
  var setRows = (data.sets || []).map(function (item, index) {
    return "<tr><td>" + (index + 1) + "</td><td>" +
      executionClock(item.started_at) + "</td><td>" +
      executionClock(item.completed_at) + "</td><td>" +
      executionSeconds(item.duration_s) + "</td></tr>";
  }).join("");
  var quality = data.data_quality || {};
  var summary = data.summary || {};
  var coverage = "<p class='muted'>" + (quality.event_count || 0) + " event(s) · " +
    (quality.set_started_events == null ? "" :
      quality.set_started_events + " set start(s), " + quality.set_completed_events + " completed · ") +
    (quality.rest_started_events == null ? "" :
      quality.rest_started_events + " rest start(s), " + quality.rest_ended_events + " ended · ") +
    (quality.sets_with_duration || 0) + " set duration(s) measurable</p>";
  return "<div class='execution-summary'>" +
    "<div><strong>" + executionSeconds(summary.active_lifting_s) + "</strong><span>active lifting</span></div>" +
    "<div><strong>" + executionSeconds(summary.recorded_recovery_s) + "</strong><span>recorded rest</span></div>" +
    "<div><strong>" + executionSeconds(summary.exercise_transition_s) + "</strong><span>transitions</span></div>" +
    "<div><strong>" + executionSeconds(summary.unclassified_s) + "</strong><span>unclassified</span></div>" +
    "<div><strong>" + executionSeconds(data.total_elapsed_s) + "</strong><span>total elapsed</span></div>" +
    "</div>" +
    "<div class='execution-legend'><span class='set'>Set</span><span class='rest'>Rest</span>" +
    "<span class='exercise'>Exercise interval</span><span class='marker'>Event</span></div>" +
    "<div class='execution-timeline'><div class='execution-track'>" + blocks.join("") +
    markers + "</div><div class='execution-axis'><span>" + executionClock(data.started_at) +
    "</span><span>" + executionClock(data.ended_at || new Date(end).toISOString()) +
    "</span></div></div>" +
    coverage +
    (setRows ? "<h4>Set timing</h4><div class='table-scroll'><table><thead><tr><th>#</th>" +
      "<th>Started</th><th>Completed</th><th>Duration</th></tr></thead><tbody>" + setRows + "</tbody></table></div>" : "") +
    (restRows ? "<h4>Prescribed versus actual rest</h4><div class='table-scroll'><table><thead><tr>" +
      "<th>Started</th><th>Prescribed</th><th>Actual</th><th>Deviation</th><th>Outcome</th>" +
      "</tr></thead><tbody>" + restRows + "</tbody></table></div>" : "") +
    "<p class='muted'>Recorded observations, not fatigue, readiness or compliance scores. " +
    "Missing starts or ends are not inferred.</p>";
}

async function loadHistoryExecution(sessionId) {
  var target = document.getElementById("history-execution");
  if (!target) return;
  try {
    var data = await api("/api/history/" + encodeURIComponent(sessionId) + "/execution");
    if (target.isConnected) target.innerHTML = renderHistoryExecution(data);
  } catch (error) {
    if (target.isConnected) {
      target.innerHTML = "<p class='muted'>Execution timeline is unavailable for this workout. " +
        "Historical workouts without execution events are not backfilled.</p>";
    }
  }
}

document.getElementById("history-details-close").addEventListener("click", function () {
  document.getElementById("history-detail-panel").hidden = true;
});
