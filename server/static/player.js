// Player page, private part. Shown only when you are logged in as this player.
// Collect and Link use the wallet saved on THIS browser (wallet page, HTTPS).
"use strict";

// Words from the skin (Electricity, Water, Corn...), set on <body data-...>.
const SKIN = document.body.dataset;

const box = document.getElementById("private");
const ALIAS = box.dataset.alias;
const HEADERS = { "Content-Type": "application/json", "X-ClassCoin-Player": "1" };
let me = null;

function $(id) { return document.getElementById(id); }

async function call(method, path, body) {
  const options = { method: method, headers: HEADERS };
  if (body !== undefined) options.body = JSON.stringify(body);
  const response = await fetch(path, options);
  const data = await response.json();
  if (!data.ok) throw new Error(data.error);
  return data.result;
}

// The wallet saved by the wallet page, or null.
async function browserWallet() {
  if (!window.isSecureContext || !(await ClassCoin.hasEd25519())) return null;
  let saved = null;
  try { saved = JSON.parse(localStorage.getItem("classcoin.wallet.v1") || "null"); } catch (e) { saved = null; }
  if (!saved || !saved.seed) return null;
  return ClassCoin.loadSeed(saved.seed);
}

function draw() {
  $("token").textContent = me.flag_token;
  $("collector").textContent = me.collector_coins + " " + SKIN.unit + " (holds up to " + me.collector_cap_coins + ")";
  $("balance").textContent = me.balance_coins + " " + SKIN.unit;
  $("vault").textContent = me.vault_capacity_coins + " " + SKIN.unit;
  $("address").textContent = me.address || "not linked yet";
}

async function load() {
  try {
    me = await call("GET", "/api/me");
  } catch (err) {
    return;                       // not logged in as this player: public view only
  }
  if (me.alias !== ALIAS) return;
  box.classList.remove("hidden");
  draw();
}

async function collect() {
  $("collect-msg").textContent = "";
  try {
    const wallet = await browserWallet();
    if (!wallet) throw new Error("no wallet on this browser. Open the wallet page over HTTPS first.");
    if (wallet.address !== me.address) throw new Error("this browser's wallet is not your linked wallet.");
    const request = { action: "collect", address: wallet.address, time: Math.floor(Date.now() / 1000) };
    const signature = await ClassCoin.signGameRequest(wallet, request, me.chain_id);
    const result = await call("POST", "/api/game/collect",
      { request: request, pubkey: wallet.pubkey, signature: signature });
    $("collect-msg").textContent = "Collected " + result.amount_coins + " " + SKIN.unit + "! (arrives with the next block)";
    me = await call("GET", "/api/me");
    draw();
  } catch (err) {
    $("collect-msg").textContent = "Not collected: " + err.message;
  }
}

async function linkBrowserWallet() {
  $("link-msg").textContent = "";
  try {
    const wallet = await browserWallet();
    if (!wallet) throw new Error("no wallet on this browser. Open the wallet page over HTTPS first.");
    const c = await call("POST", "/api/me/link-challenge", {});
    const signature = await ClassCoin.signMessage(wallet, c.challenge, c.chain_id);
    await call("POST", "/api/me/link", { challenge: c.challenge, pubkey: wallet.pubkey, signature: signature });
    $("link-msg").textContent = "Linked!";
    me = await call("GET", "/api/me");
    draw();
  } catch (err) {
    $("link-msg").textContent = "Not linked: " + err.message;
  }
}

async function getChallenge() {
  const c = await call("POST", "/api/me/link-challenge", {});
  $("challenge").textContent = c.challenge;
}

async function linkPasted() {
  try {
    await call("POST", "/api/me/link", { challenge: $("challenge").textContent,
      pubkey: $("link-pubkey").value.trim(), signature: $("link-sig").value.trim() });
    $("link-msg").textContent = "Linked!";
    me = await call("GET", "/api/me");
    draw();
  } catch (err) {
    alert("Not linked: " + err.message);
  }
}

async function changePassword() {
  try {
    await call("POST", "/api/player/password", { old: $("pw-old").value, new: $("pw-new").value });
    $("pw-msg").textContent = "Password changed.";
    $("pw-old").value = "";
    $("pw-new").value = "";
  } catch (err) {
    $("pw-msg").textContent = err.message;
  }
}

$("collect-btn").addEventListener("click", collect);
$("link-btn").addEventListener("click", linkBrowserWallet);
$("challenge-btn").addEventListener("click", getChallenge);
$("link-paste-btn").addEventListener("click", linkPasted);
$("pw-btn").addEventListener("click", changePassword);
$("logout-btn").addEventListener("click", async function () {
  await call("POST", "/api/player/logout", {});
  location.reload();
});
load();
