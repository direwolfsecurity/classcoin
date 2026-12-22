// ClassCoin browser wallet (the page). The crypto lives in wallet-core.js.
// Your key is saved in this browser's localStorage. The server never sees it:
// we sign here, and send the server only the SIGNED transaction.
"use strict";

// Words from the skin (Electricity, Water, Corn...), set on <body data-...>.
const SKIN = document.body.dataset;

let info = null;     // /api/info: chain id, min fee, limits
let wallet = null;   // { key, pubkey, address }

function $(id) { return document.getElementById(id); }
function show(id, on) { $(id).classList.toggle("hidden", !on); }

// ---------- Talking to the server ----------

async function getJson(path) {
  const response = await fetch(path, { headers: { Accept: "application/json" } });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || response.statusText);
  return data;
}

async function postTx(tx) {
  const response = await fetch("/api/tx", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: ClassCoin.txBody(tx),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || response.statusText);
  return data;
}

// ---------- Start ----------

async function start() {
  info = await getJson("/api/info");
  if (!window.isSecureContext || !ClassCoin.supported()) {
    showNeedHttps();
    return;
  }
  if (!(await ClassCoin.hasEd25519())) {
    show("no-ed25519", true);
    return;
  }
  show("app", true);
  $("w-chain").textContent = info.chain_id;
  $("s-fee").value = info.min_fee_coins;
  const saved = WalletStore.read();
  if (saved && saved.seed) {
    await openWallet(saved.seed, saved.chain_id);
  } else {
    show("setup", true);
  }
}

function showNeedHttps() {
  show("need-https", true);
  if (info.https_port) {
    const url = "https://" + location.hostname + ":" + info.https_port + "/wallet";
    $("https-link").href = url;
    $("https-link").textContent = url;
    show("https-off", false);
  } else {
    $("https-link").textContent = "(not available yet)";
    $("https-link").removeAttribute("href");
  }
}

async function openWallet(seed, lastChainId) {
  wallet = await ClassCoin.loadSeed(seed);
  WalletStore.write({ seed: seed, chain_id: info.chain_id });
  if (lastChainId && lastChainId !== info.chain_id) {
    alert("The chain was reset. Your address is the same, but balances started again at zero.");
  }
  show("setup", false);
  show("main", true);
  $("w-address").textContent = wallet.address;
  await refresh();
  setInterval(function () { refresh().catch(function () {}); }, 10000);
}

// ---------- Balance and history ----------

async function refresh() {
  const account = await getJson("/api/address/" + wallet.address);
  $("w-balance").textContent = ClassCoin.formatCoins(BigInt(account.balance)) + " " + SKIN.unit;
  const waiting = account.pending_nonce - account.nonce;
  $("w-pending").textContent = waiting === 0 ? "nothing" : waiting + " tx(s) in the mempool";
  drawHistory(account.txs.slice(-20).reverse());
}

function drawHistory(rows) {
  const body = $("w-history");
  body.replaceChildren();
  for (const row of rows) {
    const tr = document.createElement("tr");
    const block = document.createElement("td");
    const link = document.createElement("a");
    link.href = "/tx/" + row.txid;
    link.textContent = row.height;
    block.appendChild(link);
    tr.appendChild(block);
    for (const text of [row.type, ClassCoin.formatCoins(BigInt(row.change)), row.memo]) {
      const td = document.createElement("td");
      td.textContent = text;
      tr.appendChild(td);
    }
    tr.children[2].className = row.change > 0 ? "plus" : (row.change < 0 ? "minus" : "");
    body.appendChild(tr);
  }
  if (rows.length === 0) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.textContent = "No transactions yet.";
    td.className = "muted";
    tr.appendChild(td);
    body.appendChild(tr);
  }
}

// ---------- Sending ----------

let pending = null;   // the transfer waiting for "Yes, send it"

function readSendForm() {
  const to = $("s-to").value.trim().toLowerCase();
  if (!ClassCoin.isAddress(to)) throw new Error("To must be an address: cc + 40 hex characters");
  if (to === wallet.address) throw new Error("that is your own address");
  const amount = ClassCoin.parseCoins($("s-amount").value);
  if (amount <= 0n) throw new Error("amount must be more than zero");
  const fee = ClassCoin.parseCoins($("s-fee").value || "0");
  const memo = $("s-memo").value;
  if (memo.length > info.memo_max) throw new Error("memo is too long");
  return { to: to, amount: amount, fee: fee, memo: memo };
}

function review() {
  $("s-result").textContent = "";
  try {
    pending = readSendForm();
  } catch (err) {
    $("s-result").textContent = "Problem: " + err.message;
    return;
  }
  $("s-summary").textContent = "Send " + ClassCoin.formatCoins(pending.amount) + " " + SKIN.unit + " to " +
    pending.to + " with fee " + ClassCoin.formatCoins(pending.fee) + "? This cannot be undone.";
  show("s-confirm", true);
}

async function send() {
  show("s-confirm", false);
  const p = pending;
  pending = null;
  if (!p) return;
  try {
    const account = await getJson("/api/address/" + wallet.address);
    const tx = await ClassCoin.makeTransfer(wallet, p.to, p.amount, p.fee,
      account.pending_nonce, info.chain_id, p.memo);
    const result = await postTx(tx);
    $("s-result").replaceChildren();
    $("s-result").append("Sent! It is waiting for a block. ");
    const link = document.createElement("a");
    link.href = "/tx/" + result.txid;
    link.textContent = "Watch it";
    $("s-result").appendChild(link);
    $("s-amount").value = "";
    $("s-memo").value = "";
    await refresh();
  } catch (err) {
    $("s-result").textContent = "Not sent: " + err.message;
  }
}

// ---------- Messages, backup ----------

async function signMessage() {
  const text = $("m-text").value;
  const sig = await ClassCoin.signMessage(wallet, text, info.chain_id);
  $("m-address").textContent = wallet.address;
  $("m-pubkey").textContent = wallet.pubkey;
  $("m-sig").textContent = sig;
  show("m-out", true);
}

function showKey() {
  if (!confirm("Anyone who sees your private key can take ALL your " + SKIN.unit + ". Show it?")) return;
  $("b-key").textContent = WalletStore.read().seed;
}

function forget() {
  if (!confirm("Forget this wallet? Without a backup of the key, the " + SKIN.unit + " are gone forever.")) return;
  if (!confirm("Really? Did you back up your private key?")) return;
  WalletStore.forget();
  location.reload();
}

// ---------- Buttons ----------

async function makeNew() {
  await openWallet(await ClassCoin.newSeed(), null);
  saveFile();
  alert("Wallet made. Your wallet file is in your Downloads folder. Now link it on your player page.");
}

function saveFile() {
  WalletStore.download(WalletStore.read().seed, wallet.address, wallet.address.slice(0, 10));
}

async function loadFile() {
  const file = $("load-file").files[0];
  $("load-file").value = "";
  if (!file) return;
  try {
    await openWallet(await WalletStore.readFile(file), null);
  } catch (err) {
    alert("Could not load: " + err.message);
  }
}

async function importKey() {
  try {
    await openWallet($("import-key").value, null);
  } catch (err) {
    alert("Could not import: " + err.message);
  }
}

$("make").addEventListener("click", makeNew);
$("import").addEventListener("click", importKey);
$("load").addEventListener("click", function () { $("load-file").click(); });
$("load-file").addEventListener("change", loadFile);
$("b-save").addEventListener("click", saveFile);
$("s-review").addEventListener("click", review);
$("s-send").addEventListener("click", send);
$("s-cancel").addEventListener("click", function () { pending = null; show("s-confirm", false); });
$("m-sign").addEventListener("click", signMessage);
$("b-show").addEventListener("click", showKey);
$("b-forget").addEventListener("click", forget);

start().catch(function (err) { alert("Wallet could not start: " + err.message); });
