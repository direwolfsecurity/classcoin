// Player page, private part. Shown only when you are logged in as this player.
// Collect and Link use the wallet saved in THIS browser (HTTPS only).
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

// The wallet saved in this browser, or null.
async function browserWallet() {
  const saved = WalletStore.read();
  return saved ? ClassCoin.loadSeed(saved.seed) : null;
}

function show(id, on) { $(id).classList.toggle("hidden", !on); }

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
  await drawWallet();
}

// ---------- Your wallet: say what is missing and show only the buttons that help ----------

// Which of the five situations is this student in?
function walletState(wallet) {
  if (!wallet) return me.address ? "elsewhere" : "none";
  if (wallet.address === me.address) return "ready";
  return me.address ? "different" : "unlinked";
}

const WALLET_TEXT = {
  none: ["You have no wallet yet.",
    "This makes your wallet, links it to you, and saves a wallet file on this computer. " +
    "Keep that file safe and secret: it holds your key. " +
    "Did you make a wallet on another resource already? Then load that file instead."],
  elsewhere: ["Your wallet is linked, but its key is not in this browser.",
    "Load the wallet file you saved when you made it. One file works on every resource."],
  ready: ["Your wallet is ready.",
    "Keep your wallet file safe and secret. You need it on every other resource, and on another computer."],
  different: ["This browser holds a different wallet, not yours.",
    "Load your own wallet file. It takes the other wallet's place in this browser."],
  unlinked: ["This browser has a wallet, but it is not linked to you.",
    "Is it yours? Then link it. If someone else used this computer, load your own file or make your own wallet."],
};

async function drawWallet() {
  if (!window.isSecureContext || !(await ClassCoin.hasEd25519())) {
    $("wallet-state").textContent = "Your wallet does not work on this page yet.";
    $("wallet-help").textContent = "";
    const link = document.createElement("a");
    link.href = "/wallet";
    link.textContent = "See what this browser needs";
    $("wallet-help").appendChild(link);
    show("collect-btn", false);
    return;
  }
  const state = walletState(await browserWallet());
  $("wallet-state").textContent = WALLET_TEXT[state][0];
  $("wallet-help").textContent = WALLET_TEXT[state][1];
  show("make-btn", state === "none" || state === "unlinked");
  show("link-btn", state === "unlinked");
  show("load-btn", state !== "ready");
  show("save-btn", state === "ready");
  show("wallet-lost", state === "elsewhere" || state === "different");
  $("collect-btn").disabled = state !== "ready";
}

// Run one wallet button: show the result or the problem, then draw the page again.
async function walletAction(action) {
  $("wallet-msg").textContent = "";
  let message = "";
  try {
    message = await action();
  } catch (err) {
    message = "Not done: " + err.message;
  }
  me = await call("GET", "/api/me");
  draw();
  await drawWallet();
  $("wallet-msg").textContent = message;      // last, so the page already matches it
}

// Saving a key here removes the one that is here now. Ask first if it is another wallet.
async function mayReplace(newAddress) {
  const old = await browserWallet();
  if (!old || old.address === newAddress) return true;
  return confirm("This browser holds another wallet (" + old.address.slice(0, 14) + "...). " +
    "It will be removed from this browser. Without its wallet file, what is in it is gone forever. Go on?");
}

// Prove to the server that this wallet is ours: sign its one-time message.
async function linkWallet(wallet) {
  const c = await call("POST", "/api/me/link-challenge", {});
  const signature = await ClassCoin.signMessage(wallet, c.challenge, c.chain_id);
  await call("POST", "/api/me/link", { challenge: c.challenge, pubkey: wallet.pubkey, signature: signature });
}

async function makeWallet() {
  const seed = await ClassCoin.newSeed();
  const wallet = await ClassCoin.loadSeed(seed);
  if (!(await mayReplace(wallet.address))) return "Nothing changed.";
  WalletStore.download(seed, wallet.address, ALIAS);     // the file first: a key is never lost half way
  WalletStore.write({ seed: seed, chain_id: me.chain_id });
  await linkWallet(wallet);
  return "Done! Your wallet file is in your Downloads folder: wallet-" + ALIAS + ".json";
}

async function linkSaved() {
  await linkWallet(await browserWallet());
  return "Linked! Save your wallet file now.";
}

async function loadFile(file) {
  const seed = await WalletStore.readFile(file);
  const wallet = await ClassCoin.loadSeed(seed);
  if (me.address && wallet.address !== me.address) {
    throw new Error("that file is for another wallet (" + wallet.address.slice(0, 14) + "...), not your linked one.");
  }
  if (!(await mayReplace(wallet.address))) return "Nothing changed.";
  if (!me.address) await linkWallet(wallet);
  WalletStore.write({ seed: seed, chain_id: me.chain_id });
  return "Loaded! You can collect here now.";
}

async function saveFile() {
  const seed = WalletStore.read().seed;
  WalletStore.download(seed, me.address, ALIAS);
  return "Saved in your Downloads folder: wallet-" + ALIAS + ".json";
}

async function startAgain() {
  if (!confirm("Make a new wallet? What is in your old wallet stays there forever.")) return "Nothing changed.";
  return makeWallet();
}

async function collect() {
  $("collect-msg").textContent = "";
  try {
    const wallet = await browserWallet();
    if (!wallet) throw new Error("no wallet in this browser. Look at the Your wallet box.");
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

async function getChallenge() {
  const c = await call("POST", "/api/me/link-challenge", {});
  $("challenge").textContent = c.challenge;
}

async function linkPasted() {
  try {
    await call("POST", "/api/me/link", { challenge: $("challenge").textContent,
      pubkey: $("link-pubkey").value.trim(), signature: $("link-sig").value.trim() });
    $("wallet-msg").textContent = "Linked!";
    me = await call("GET", "/api/me");
    draw();
    await drawWallet();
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
$("make-btn").addEventListener("click", function () { walletAction(makeWallet); });
$("link-btn").addEventListener("click", function () { walletAction(linkSaved); });
$("save-btn").addEventListener("click", function () { walletAction(saveFile); });
$("new-btn").addEventListener("click", function () { walletAction(startAgain); });
$("load-btn").addEventListener("click", function () { $("load-file").click(); });
$("load-file").addEventListener("change", function () {
  const file = $("load-file").files[0];
  $("load-file").value = "";               // so the same file can be picked again
  if (file) walletAction(function () { return loadFile(file); });
});
$("challenge-btn").addEventListener("click", getChallenge);
$("link-paste-btn").addEventListener("click", linkPasted);
$("pw-btn").addEventListener("click", changePassword);
$("logout-btn").addEventListener("click", async function () {
  await call("POST", "/api/player/logout", {});
  location.reload();
});
load();
