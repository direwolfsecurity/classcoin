// ClassCoin projector dashboard.
// 1. Load everything once from /api/dashboard.
// 2. Listen to /events (Server-Sent Events). The server pushes fresh
//    numbers every few seconds and right after every new block.
// We build the page with textContent only, never innerHTML, so text
// from the chain or from a rig can never run as code.
"use strict";

// Words from the skin (Electricity, Water, Corn...), set on <body data-...>.
const SKIN = document.body.dataset;

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function link(href, text) {
  const a = el("a", "", text);
  a.href = href;
  return a;
}

function setText(id, text) {
  document.getElementById(id).textContent = text;
}

function friendly(n) {
  if (n >= 100) return Math.round(n).toLocaleString();
  return n.toLocaleString(undefined, { maximumFractionDigits: 2 });
}

function hashrate(h) {
  const units = ["H/s", "kH/s", "MH/s", "GH/s", "TH/s"];
  let i = 0;
  while (h >= 1000 && i < units.length - 1) { h = h / 1000; i++; }
  return h.toFixed(1) + " " + units[i];
}

function ago(seconds) {
  const s = Math.max(0, Math.round(Date.now() / 1000 - seconds));
  if (s < 60) return s + "s ago";
  if (s < 3600) return Math.floor(s / 60) + "m ago";
  return Math.floor(s / 3600) + "h ago";
}

function clock(unix) {
  return new Date(unix * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function shortAddress(address) {
  return address.slice(0, 12) + "...";
}

// ---------- Drawing each part ----------

function drawStats(data) {
  const s = data.stats;
  setText("s-height", s.height.toLocaleString());
  setText("s-difficulty", friendly(s.difficulty));
  setText("s-hashrate", hashrate(s.hashrate));
  setText("s-blocktime", Math.round(s.average_block_seconds) + "s / " + s.target_block_seconds + "s");
  setText("s-reward", s.block_reward_coins);
  setText("s-supply", s.supply_coins);
  setText("s-burned", s.burned_coins);
  setText("s-mempool", data.mempool_count);
  document.getElementById("paused").classList.toggle("hidden", !data.network_paused);
}

function drawBlocks(blocks) {
  const body = document.getElementById("blocks");
  body.replaceChildren();
  for (const b of blocks) {
    const row = el("tr");
    const cell = el("td");
    cell.appendChild(link("/block/" + b.height, b.height));
    row.appendChild(cell);
    row.appendChild(el("td", "", b.found_by));
    row.appendChild(el("td", "", b.reward_coins));
    row.appendChild(el("td", "muted", ago(b.timestamp)));
    body.appendChild(row);
  }
}

function drawRig(r) {
  let state = r.online ? "online" : "offline";
  if (r.online && (r.paused_by_server || r.paused_reasons.length > 0)) state = "paused";
  const box = el("div", "rig " + state);
  box.appendChild(el("div", "name", r.rig_id));
  if (r.class === "city") box.appendChild(el("div", "city", "City " + SKIN.rig + ": " + r.city_system));
  box.appendChild(el("div", "line", r.model));
  if (r.online) {
    const speed = r.khs === null ? "-" : friendly(r.khs) + " kH/s";
    const workers = r.workers === null ? "-" : r.workers;
    box.appendChild(el("div", "line", "Speed " + speed + " | Workers " + workers));
  } else {
    const seen = r.last_seen ? "Last seen " + ago(r.last_seen) : "Never connected";
    box.appendChild(el("div", "line", "OFFLINE | " + seen));
  }
  if (r.temp_c !== null) {
    const hot = r.paused_reasons.indexOf("hot") >= 0;
    box.appendChild(el("div", hot ? "line hot" : "line", "Temp " + r.temp_c.toFixed(1) + " C"));
  }
  const reasons = r.paused_reasons.filter(function (x) { return x !== "offline"; });
  if (r.paused_by_server && reasons.indexOf("server") < 0) reasons.push("server");
  if (r.online && reasons.length > 0) box.appendChild(el("div", "line warn", "Paused: " + reasons.join(", ")));
  box.appendChild(el("div", "line", "Blocks (last 100): " + r.blocks_recent));
  const flags = el("div", "flags");
  if (r.holders.length === 0) flags.appendChild(el("div", "line muted", "No " + SKIN.flags + ": the house wins"));
  for (const h of r.holders) {
    const line = el("div", h.counted ? "holder" : "holder muted");
    line.appendChild(link("/player/" + encodeURIComponent(h.alias), h.alias));
    let note = h.counted ? "" : " (waiting)";
    if (h.raided_until > 0) note += " (raid cap, until " + clock(h.raided_until) + ")";
    else if (h.shielded) note += " (shield)";
    line.appendChild(document.createTextNode(" " + h.minutes + " min" + note));
    flags.appendChild(line);
  }
  box.appendChild(flags);
  return box;
}

function drawRigs(rigs) {
  const area = document.getElementById("rigs");
  area.replaceChildren();
  if (rigs.length === 0) {
    area.appendChild(el("p", "muted", "No " + SKIN.rigs + " registered yet."));
    return;
  }
  for (const r of rigs) area.appendChild(drawRig(r));
}

function drawMoneyTable(id, rows, nameOf) {
  const body = document.getElementById(id);
  body.replaceChildren();
  for (const r of rows) {
    const row = el("tr");
    const cell = el("td", "mono");
    cell.appendChild(link("/address/" + r.address, nameOf(r)));
    row.appendChild(cell);
    row.appendChild(el("td", "", r.balance_coins));
    body.appendChild(row);
  }
  if (rows.length === 0) {
    const row = el("tr");
    row.appendChild(el("td", "muted", "Nobody yet."));
    body.appendChild(row);
  }
}

function drawHappening(data) {
  const list = document.getElementById("happening");
  list.replaceChildren();
  for (const e of data.happening) {
    const item = el("li");
    item.appendChild(el("span", "event", e.note.toUpperCase()));
    let text = ": " + e.changes;
    if (e.end_at) text += " until " + new Date(e.end_at * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    item.appendChild(document.createTextNode(text));
    list.appendChild(item);
  }
  if (data.happening.length === 0) list.appendChild(el("li", "muted", "No events right now."));
  const recent = document.getElementById("recent");
  recent.replaceChildren();
  for (const c of data.recent_changes) {
    recent.appendChild(el("li", "", "Block " + c.height + ": " + c.name + " " + c.old + " -> " + c.new));
  }
  document.getElementById("recent-title").classList.toggle("hidden", data.recent_changes.length === 0);
}

function drawFeed(items) {
  const list = document.getElementById("feed");
  list.replaceChildren();
  for (const e of items) {
    let text;
    if (e.kind === "takeover") text = e.alias + " knocked " + e.other + " off " + e.rig_id;
    else if (e.kind === "flag_lost") text = e.other + " lost their " + SKIN.flag + " on " + e.rig_id;
    else text = e.alias + " planted a " + SKIN.flag + " on " + e.rig_id;
    const item = el("li", e.kind === "takeover" ? "event" : "", text);
    item.appendChild(el("span", "muted", "  " + ago(e.at)));
    list.appendChild(item);
  }
  if (items.length === 0) list.appendChild(el("li", "muted", "Quiet so far."));
}

function drawAll(data) {
  drawStats(data);
  drawFeed(data.feed);
  drawHappening(data);
  drawBlocks(data.blocks);
  drawRigs(data.rigs);
  drawMoneyTable("leaders", data.leaderboard, function (r) { return r.label || shortAddress(r.address); });
  drawMoneyTable("system", data.system_accounts, function (r) { return r.name; });
}

// ---------- New block banner ----------

let bannerTimer = null;

function showBanner(text) {
  const banner = document.getElementById("banner");
  banner.textContent = text;
  banner.classList.remove("hidden");
  clearTimeout(bannerTimer);
  bannerTimer = setTimeout(function () { banner.classList.add("hidden"); }, 8000);
}

// ---------- Loading and live updates ----------

let chainId = null;

function load() {
  fetch("/api/dashboard")
    .then(function (r) { return r.json(); })
    .then(drawAll)
    .catch(function () { setText("live", "Could not load. Retrying..."); });
}

function listen() {
  const events = new EventSource("/events");
  events.addEventListener("hello", function (e) {
    const info = JSON.parse(e.data);
    // A new chain id means the instructor reset everything. Reload fully.
    if (chainId !== null && chainId !== info.chain_id) location.reload();
    chainId = info.chain_id;
    setText("live", "Live");
    load();
  });
  events.addEventListener("dashboard", function (e) {
    drawAll(JSON.parse(e.data));
    setText("live", "Live, updated " + new Date().toLocaleTimeString());
  });
  events.addEventListener("reset", function () { location.reload(); });
  events.addEventListener("announce", function (e) {
    showBanner(JSON.parse(e.data).text);
  });
  events.addEventListener("block", function (e) {
    const b = JSON.parse(e.data);
    showBanner("NEW BLOCK #" + b.height + " found by " + b.found_by + " (" + b.reward_coins + " " + SKIN.unit + ")");
  });
  events.onerror = function () { setText("live", "Connection lost. Reconnecting..."); };
}

load();
listen();
