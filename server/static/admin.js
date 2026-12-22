// ClassCoin admin page. Everything goes through /admin/api/... .
// Every request sends the X-ClassCoin-Admin header: other web sites can't
// add it, so they can't trick your browser into making admin changes.
// We build the page with textContent only, never innerHTML.
"use strict";

function $(id) { return document.getElementById(id); }
function show(id, on) { $(id).classList.toggle("hidden", !on); }

function cell(row, text, className) {
  const td = document.createElement("td");
  td.textContent = text === null || text === undefined ? "" : String(text);
  if (className) td.className = className;
  row.appendChild(td);
  return td;
}

function button(label, onClick) {
  const b = document.createElement("button");
  b.textContent = label;
  b.addEventListener("click", onClick);
  return b;
}

function input(value, size) {
  const box = document.createElement("input");
  box.value = value === null || value === undefined ? "" : String(value);
  box.size = size || 6;
  return box;
}

function when(unix) {
  if (!unix) return "-";
  return new Date(unix * 1000).toLocaleString();
}

function flash(text) {
  $("flash").textContent = text;
  show("flash", true);
  setTimeout(function () { show("flash", false); }, 6000);
}

// ---------- Talking to the server ----------

async function api(method, path, body) {
  const options = { method: method, headers: { "X-ClassCoin-Admin": "1" } };
  if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch("/admin/api/" + path, options);
  const data = await response.json();
  if (!response.ok || !data.ok) throw new Error(data.error || response.statusText);
  return data.result;
}

// Run an action, report the result, and refresh the page data.
async function act(work, doneText) {
  try {
    const result = await work();
    flash(typeof doneText === "function" ? doneText(result) : doneText);
  } catch (err) {
    alert("Refused: " + err.message);
  }
  await loadAll();
}

// ---------- Drawing each section ----------

function drawStatus(s) {
  const table = $("status");
  table.replaceChildren();
  const rows = [
    ["Chain id", s.chain_id], ["Height", s.height],
    ["Difficulty", Math.round(s.difficulty).toLocaleString()],
    ["Mining", s.network_paused ? "PAUSED" : "running"],
    ["Rigs online", s.rigs_online.join(", ") + " (" + s.rigs_registered + " registered)"],
    ["Mempool", s.mempool + " tx(s)"], ["Players", s.players],
    ["Supply / burned", s.supply_coins + " / " + s.burned_coins],
    ["Scheduled", s.schedules_waiting + " waiting, " + s.schedules_active + " active"],
  ];
  for (const account of s.system_accounts) rows.push([account.name, account.balance_coins + " coins"]);
  for (const pair of rows) {
    const tr = document.createElement("tr");
    const th = document.createElement("th");
    th.textContent = pair[0];
    tr.appendChild(th);
    cell(tr, pair[1]);
    table.appendChild(tr);
  }
}

function drawGameCheck(s) {
  const table = $("game-check");
  table.replaceChildren();
  if (!s.game) return;
  const rows = [["MINE_ESCROW holds", s.game.escrow_coins + " coins"],
                ["Game owes players", s.game.owed_coins + " coins"],
                ["Check", s.game.ok ? "OK" : "PROBLEM: escrow is short!"]];
  for (const w of s.game.warnings) rows.push(["Warning", w]);
  for (const pair of rows) {
    const tr = document.createElement("tr");
    const th = document.createElement("th");
    th.textContent = pair[0];
    tr.appendChild(th);
    cell(tr, pair[1], pair[1].indexOf("PROBLEM") === 0 || pair[0] === "Warning" ? "warn" : "");
    table.appendChild(tr);
  }
}

function drawParams(list) {
  const body = $("params");
  body.replaceChildren();
  const select = $("sch-name");
  select.replaceChildren();
  let group = "";
  for (const p of list) {
    if (p.group !== group) {
      group = p.group;
      const tr = document.createElement("tr");
      cell(tr, group.toUpperCase(), "warn");
      body.appendChild(tr);
    }
    const tr = document.createElement("tr");
    cell(tr, p.name, "mono");
    const what = cell(tr, p.description);
    if (p.history.length > 0) {
      const last = p.history[p.history.length - 1];
      const note = document.createElement("div");
      note.className = "muted";
      note.textContent = "Changed at block " + last.height + ": " + last.old + " -> " + last.new +
        (p.history.length > 1 ? " (" + p.history.length + " changes)" : "");
      what.appendChild(note);
    }
    cell(tr, p.value, p.value === p.default ? "" : "warn");
    const box = input("", 14);
    box.placeholder = p.choices.length ? p.choices.join(" / ") : "default " + p.default;
    const td = document.createElement("td");
    td.appendChild(box);
    tr.appendChild(td);
    const action = document.createElement("td");
    action.appendChild(button("Change", function () {
      const changes = {};
      changes[p.name] = box.value;
      act(function () { return api("POST", "params", { changes: changes }); },
          function (r) { return "Sent. It applies after the next block. tx " + r.txid.slice(0, 12); });
    }));
    tr.appendChild(action);
    body.appendChild(tr);
    const option = document.createElement("option");
    option.textContent = p.name;
    select.appendChild(option);
  }
}

function drawSchedules(list) {
  const body = $("schedules");
  body.replaceChildren();
  for (const s of list.slice().reverse().slice(0, 30)) {
    const tr = document.createElement("tr");
    cell(tr, s.id);
    cell(tr, s.note);
    const parts = [];
    for (const name in s.changes_shown) parts.push(name + " = " + s.changes_shown[name]);
    cell(tr, parts.join(", "), "mono");
    cell(tr, when(s.start_at));
    cell(tr, s.end_at ? when(s.end_at) : "keep");
    cell(tr, s.status + (s.message ? " (" + s.message + ")" : ""));
    const td = document.createElement("td");
    if (s.status === "waiting" || s.status === "active") {
      td.appendChild(button("Cancel", function () {
        act(function () { return api("POST", "schedules/" + s.id + "/cancel", {}); }, "Cancelled.");
      }));
    }
    tr.appendChild(td);
    body.appendChild(tr);
  }
}

const RIG_FIELDS = ["rig_class", "city_system", "workers", "paused", "temp_pause_c",
                    "temp_resume_c", "max_flags", "payout_pct", "blackout"];

function drawRigs(list) {
  const body = $("rigs");
  body.replaceChildren();
  for (const r of list) {
    const tr = document.createElement("tr");
    cell(tr, r.rig_id, "mono");
    const state = (r.online ? "yes" : "no") + (r.health_paused ? " (paused by a service check)" : "");
    cell(tr, state, r.online ? "plus" : "muted");
    const boxes = {};
    for (const name of RIG_FIELDS) {
      let value = r[name];
      if (name === "paused" || name === "blackout") value = value ? "true" : "false";
      boxes[name] = input(value, name === "city_system" ? 18 : 6);
      const td = document.createElement("td");
      td.appendChild(boxes[name]);
      tr.appendChild(td);
    }
    const actions = document.createElement("td");
    actions.appendChild(button("Save", function () {
      const fields = {};
      for (const name of RIG_FIELDS) fields[name] = boxes[name].value;
      act(function () { return api("POST", "rigs/" + r.rig_id, { fields: fields }); },
          "Saved. The miner gets the new settings now.");
    }));
    actions.appendChild(button("New key", function () {
      if (!confirm("Make a new key for " + r.rig_id + "? The old key stops working now.")) return;
      act(function () { return api("POST", "rigs/" + r.rig_id + "/key", {}); }, function (res) {
        $("rig-key").textContent = "NEW KEY for " + r.rig_id + " (shown once, copy it now): " + res.key;
        return "New key made.";
      });
    }));
    actions.appendChild(button("Kick", function () {
      act(function () { return api("POST", "kick", { rig_id: r.rig_id }); },
          function (res) { return "Disconnected " + res.sessions + " session(s)."; });
    }));
    actions.appendChild(button("Remove", function () {
      if (!confirm("Remove rig " + r.rig_id + "?")) return;
      act(function () { return api("POST", "rigs/" + r.rig_id + "/remove", {}); }, "Removed.");
    }));
    tr.appendChild(actions);
    body.appendChild(tr);
  }
}

function drawBans(bans) {
  const body = $("bans");
  body.replaceChildren();
  for (const ip in bans) {
    const tr = document.createElement("tr");
    cell(tr, ip, "mono");
    cell(tr, bans[ip]);
    const td = document.createElement("td");
    td.appendChild(button("Unban", function () {
      act(function () { return api("POST", "unban", { ip: ip }); }, "Unbanned.");
    }));
    tr.appendChild(td);
    body.appendChild(tr);
  }
}

function drawPlayers(list) {
  const body = $("players");
  body.replaceChildren();
  for (const p of list) {
    const tr = document.createElement("tr");
    cell(tr, p.alias, "mono");
    cell(tr, p.first_name);
    cell(tr, p.last_name);
    const addressBox = input(p.address, 44);
    addressBox.className = "mono";
    const td = document.createElement("td");
    td.appendChild(addressBox);
    tr.appendChild(td);
    cell(tr, p.balance_coins);
    cell(tr, p.shield_until > Date.now() / 1000 ? "until " + when(p.shield_until) : "");
    const actions = document.createElement("td");
    actions.appendChild(button("Shield", function () {
      const minutes = prompt("Shield " + p.alias + " for how many minutes? (0 = remove)", "120");
      if (minutes === null) return;
      act(function () { return api("POST", "players/" + p.alias + "/shield", { minutes: parseInt(minutes, 10) || 0 }); },
          "Shield updated.");
    }));
    actions.appendChild(button("Save address", function () {
      act(function () { return api("POST", "players/" + p.alias + "/address", { address: addressBox.value }); },
          "Address saved.");
    }));
    actions.appendChild(button("New password", function () {
      if (!confirm("Give " + p.alias + " a new starting password? The old one stops working.")) return;
      act(function () { return api("POST", "players/" + p.alias + "/password", {}); }, function (res) {
        alert("New password for " + p.alias + " (shown once): " + res.password);
        return "Password set.";
      });
    }));
    actions.appendChild(button("Rename", function () {
      const newAlias = prompt("New alias for " + p.alias + ":");
      if (!newAlias) return;
      act(function () { return api("POST", "players/" + p.alias + "/alias", { new: newAlias }); }, "Renamed.");
    }));
    actions.appendChild(button("Remove", function () {
      if (!confirm("Remove player " + p.alias + "? Their coins stay on the chain.")) return;
      act(function () { return api("POST", "players/" + p.alias + "/remove", {}); }, "Removed.");
    }));
    tr.appendChild(actions);
    body.appendChild(tr);
  }
}

function drawSnapshots(list) {
  const body = $("snapshots");
  body.replaceChildren();
  for (const s of list.slice().reverse()) {
    const tr = document.createElement("tr");
    cell(tr, s.name, "mono");
    cell(tr, when(s.at));
    cell(tr, Math.round(s.bytes / 1024) + " KB");
    const td = document.createElement("td");
    td.appendChild(button("Restore", function () {
      if (!confirm("Restore " + s.name + "? Everything goes back to that moment.")) return;
      act(function () { return api("POST", "restore", { name: s.name }); }, "Restored.");
    }));
    tr.appendChild(td);
    body.appendChild(tr);
  }
}

function drawLog(list) {
  const body = $("log");
  body.replaceChildren();
  for (const item of list) {
    const tr = document.createElement("tr");
    cell(tr, when(item.at));
    cell(tr, item.who);
    cell(tr, item.ip, "mono");
    cell(tr, item.action);
    cell(tr, item.detail, "memo mono");
    body.appendChild(tr);
  }
}

// ---------- Loading ----------

async function loadAll() {
  const results = await Promise.all([
    api("GET", "status"), api("GET", "params"), api("GET", "schedules"), api("GET", "rigs"),
    api("GET", "bans"), api("GET", "players"), api("GET", "snapshots"), api("GET", "log"),
  ]);
  drawStatus(results[0]);
  drawGameCheck(results[0]);
  drawParams(results[1]);
  drawSchedules(results[2]);
  drawRigs(results[3]);
  drawBans(results[4]);
  drawPlayers(results[5]);
  drawSnapshots(results[6]);
  drawLog(results[7]);
}

async function start() {
  try {
    await api("GET", "whoami");
  } catch (err) {
    show("login", true);
    return;
  }
  show("login", false);
  show("app", true);
  await loadAll();
  setInterval(function () { api("GET", "status").then(drawStatus).catch(function () {}); }, 10000);
}

function unixFromBox(id) {
  const value = $(id).value;
  if (!value) return null;
  return Math.floor(new Date(value).getTime() / 1000);
}

// ---------- Buttons ----------

$("login-btn").addEventListener("click", async function () {
  try {
    await api("POST", "login", { token: $("token").value.trim() });
    $("token").value = "";
    start();
  } catch (err) {
    $("login-msg").textContent = err.message;
  }
});
$("logout-btn").addEventListener("click", async function () {
  await api("POST", "logout", {});
  location.reload();
});
$("pause-btn").addEventListener("click", function () {
  act(function () { return api("POST", "pause", { paused: true }); }, "Mining paused.");
});
$("resume-btn").addEventListener("click", function () {
  act(function () { return api("POST", "pause", { paused: false }); }, "Mining resumed.");
});
$("sch-add").addEventListener("click", function () {
  const changes = {};
  changes[$("sch-name").value] = $("sch-value").value;
  const start = unixFromBox("sch-start") || Math.floor(Date.now() / 1000);
  act(function () {
    return api("POST", "schedules", { changes: changes, start_at: start,
      end_at: unixFromBox("sch-end"), note: $("sch-note").value });
  }, "Scheduled.");
});
$("rig-join").addEventListener("click", function () {
  const rigId = $("rig-id").value.trim().toLowerCase();
  act(function () {
    return api("POST", "rigs/" + encodeURIComponent(rigId) + "/join",
               { rig_class: $("rig-class").value, city_system: $("rig-city").value });
  }, function (res) {
    $("rig-key").textContent = "Run this on the Pi for " + rigId + " (works once): " + res.command;
    return "Join line made.";
  });
});
$("rig-add").addEventListener("click", function () {
  const rigId = $("rig-id").value;
  act(function () {
    return api("POST", "rigs", { rig_id: rigId, rig_class: $("rig-class").value,
      city_system: $("rig-city").value });
  }, function (res) {
    $("rig-key").textContent = "KEY for " + rigId + " (shown once, copy it now): " + res.key;
    return "Rig added.";
  });
});
$("ban-btn").addEventListener("click", function () {
  act(function () { return api("POST", "ban", { ip: $("ban-ip").value, reason: $("ban-reason").value }); },
      function (res) { return "Banned. Dropped " + res.sessions + " session(s)."; });
});
$("roster-btn").addEventListener("click", function () {
  const file = $("roster-file").files[0];
  if (!file) { alert("Pick a CSV file first."); return; }
  file.text().then(function (text) {
    act(function () { return api("POST", "players/import", { csv: text }); },
        function (res) { return "Imported: " + res.added + " added, " + res.updated + " updated."; });
  });
});
$("pl-add").addEventListener("click", function () {
  act(function () {
    return api("POST", "players", { alias: $("pl-alias").value, first: $("pl-first").value,
      last: $("pl-last").value, address: $("pl-address").value });
  }, "Player added.");
});
$("ad-btn").addEventListener("click", function () {
  if (!confirm("Send " + $("ad-amount").value + " coins from CENTRAL_BANK to " + $("ad-to").value + "?")) return;
  act(function () {
    return api("POST", "airdrop", { to: $("ad-to").value, amount: $("ad-amount").value, memo: $("ad-memo").value });
  }, function (res) { return "Sent. tx " + res.txid.slice(0, 12); });
});
$("pw-new-btn").addEventListener("click", function () {
  act(function () { return api("POST", "passwords", {}); }, function (res) {
    const lines = ["alias      starting password (shown ONCE: print or copy it now)"];
    for (const alias of Object.keys(res).sort()) lines.push(alias.padEnd(10) + " " + res[alias]);
    $("pw-list").textContent = lines.length > 1 ? lines.join("\n") : "Every player already has a password.";
    show("pw-list", true);
    return "Done.";
  });
});
$("rotate-btn").addEventListener("click", function () {
  if (!confirm("Rotate the flag secret? EVERY flag on every rig stops counting.")) return;
  act(function () { return api("POST", "flags/rotate", {}); }, "Flag secret rotated.");
});
$("snap-btn").addEventListener("click", function () {
  act(function () { return api("POST", "snapshot", { name: $("snap-name").value }); },
      function (res) { return "Snapshot " + res.name + " saved."; });
});
$("reset-btn").addEventListener("click", function () {
  if (!confirm("RESET EVERYTHING? Every coin and block is wiped. A snapshot is taken first.")) return;
  act(function () { return api("POST", "reset", { confirm: $("reset-word").value }); },
      function (res) { return "Reset done. New chain " + res.chain_id; });
});

start();
