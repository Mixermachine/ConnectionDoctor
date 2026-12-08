/* Renders state.json. No framework, no network calls except the one same-origin fetch, no
   dependencies -- a page that needs a CDN cannot diagnose a broken connection. */
(function () {
  "use strict";

  var KIND = {
    OK: "ok",
    DEGRADED: "warn",
    STALL: "bad",
    ERROR: "bad",
    "PENDING APPROVAL": "warn",
    DENIED: "warn",
    CLOSED: "idle",
    "NOT ENROLLED": "idle",
    "DEVICE REVOKED": "bad",
    STALE: "warn",
    STARTING: "idle",
    STOPPED: "idle"
  };

  var EXPLAIN = {
    CLOSED: "No grant is armed on the server. Nothing is being measured, and nothing is broken here.",
    "NOT ENROLLED": "This machine has no device token. Run: connectiondoctor-agent enroll.",
    "DEVICE REVOKED": "The server rejected this device's token. Re-enrol with a new one.",
    "PENDING APPROVAL": "An operator has to approve this session before it starts.",
    DENIED: "The server refused this session. That is a decision, not a network fault.",
    STALE: "The agent has stopped updating. This is not a network reading.",
    STARTING: "Waiting for the agent's first state.",
    STOPPED: "The session reached its planned duration.",
    OK: "Measuring.",
    DEGRADED: "Measuring, with something worth looking at.",
    STALL: "A silence was attributed. Read the verdict before drawing a conclusion.",
    ERROR: "The agent could not do its job. Read the notes."
  };

  function text(id, value) {
    var node = document.getElementById(id);
    if (node) { node.textContent = value; }
  }

  function isoOrNever(epoch) {
    if (!epoch) { return "never"; }
    try { return new Date(epoch * 1000).toISOString().replace(".000Z", "Z"); }
    catch (err) { return "unknown"; }
  }

  function renderLayers(layers) {
    var body = document.getElementById("layers");
    if (!body) { return; }
    body.textContent = "";
    if (!layers || !layers.length) {
      var row = document.createElement("tr");
      var cell = document.createElement("td");
      cell.colSpan = 4;
      cell.className = "muted";
      cell.textContent = "no layers reported yet";
      row.appendChild(cell);
      body.appendChild(row);
      return;
    }
    layers.forEach(function (layer) {
      var tr = document.createElement("tr");
      [layer.name, layer.state, (Number(layer.age_s) || 0).toFixed(1) + "s", layer.detail || ""]
        .forEach(function (value, index) {
          var td = document.createElement("td");
          td.textContent = String(value);
          if (index === 2) { td.className = "mono"; }
          tr.appendChild(td);
        });
      body.appendChild(tr);
    });
  }

  function renderNotes(notes) {
    var block = document.getElementById("notes-block");
    var list = document.getElementById("notes");
    if (!block || !list) { return; }
    list.textContent = "";
    if (!notes || !notes.length) { block.hidden = true; return; }
    notes.forEach(function (note) {
      var li = document.createElement("li");
      li.textContent = String(note);
      list.appendChild(li);
    });
    block.hidden = false;
  }

  function render(state) {
    var name = String(state.state || "STARTING");
    var headline = document.getElementById("state");
    if (headline) {
      headline.textContent = name;
      headline.setAttribute("data-kind", KIND[name] || "idle");
    }
    text("state-note", EXPLAIN[name] || "The agent reported a state this page does not know.");

    // One atomic announcement per state TRANSITION, not a changing number every second: a screen
    // reader reading "1, 2, 3..." once a second is unusable, and the counter is available on demand.
    var live = document.getElementById("live-status");
    if (live && live.getAttribute("data-announced") !== name) {
      live.setAttribute("data-announced", name);
      live.textContent = "State: " + name + ". " + (EXPLAIN[name] || "");
    }

    // The trace accumulates client-side from these 1 Hz updates; it is never sent anywhere.
    if (window.CDTrace && window.CDTrace.update) {
      window.CDTrace.update(state);
    }

    var verdictBlock = document.getElementById("verdict-block");
    if (state.verdict) {
      text("verdict", state.verdict);
      if (verdictBlock) { verdictBlock.hidden = false; }
      var provisional = document.getElementById("provisional");
      if (provisional) { provisional.hidden = !state.provisional; }
    } else if (verdictBlock) {
      verdictBlock.hidden = true;
    }

    renderLayers(state.layers);
    renderNotes(state.notes);

    text("label", state.label || "unknown");
    text("server", state.server || "unknown");
    text("session", state.session_id === null || state.session_id === undefined
      ? "none" : String(state.session_id));
    text("updated", isoOrNever(state.updated_epoch) +
      (state.age_s !== undefined ? "  (" + Number(state.age_s).toFixed(1) + "s ago)" : ""));

    var floor = (state.counters && state.counters.timer_floor) || null;
    text("floor", floor
      ? floor.resolution_ns + " ns resolution, " + Math.round(floor.roundtrip_p50_ns / 1000) + " us loopback"
      : "not measured");
  }

  function poll() {
    fetch("/state.json", { cache: "no-store" })
      .then(function (response) { return response.json(); })
      .then(render)
      .catch(function () {
        var headline = document.getElementById("state");
        if (headline) {
          headline.textContent = "UI OFFLINE";
          headline.setAttribute("data-kind", "bad");
        }
        text("state-note", "This page cannot read the agent's state file.");
      });
  }

  poll();
  setInterval(poll, 1000);
})();
