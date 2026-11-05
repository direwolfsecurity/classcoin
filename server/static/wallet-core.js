// ClassCoin wallet core: keys, addresses, transactions, messages.
// This is the browser copy of server/tx.py. The bytes MUST match exactly.
// Check it any time at /wallet/selftest.
//
// Ed25519 comes from the browser itself (WebCrypto). No outside libraries.
// Needs a recent browser: Chrome/Edge 137+, Firefox 129+, Safari 17+.
"use strict";

const ClassCoin = (function () {
  const COIN = 100000000n;               // base units in one coin (a BigInt)
  const TX_DOMAIN = "classcoin:";        // same as tx.py TX_DOMAIN
  const MESSAGE_DOMAIN = "ClassCoin Signed Message\n";
  const GAME_DOMAIN = "ClassCoin Game Request\n";   // same as tx.py GAME_DOMAIN
  // A raw 32-byte Ed25519 private key becomes PKCS#8 by adding this header.
  const PKCS8_HEADER = "302e020100300506032b657004220420";

  // ---------- Bytes and hex ----------

  function toHex(bytes) {
    let text = "";
    for (const b of new Uint8Array(bytes)) text += b.toString(16).padStart(2, "0");
    return text;
  }

  function fromHex(text) {
    if (!/^([0-9a-f]{2})*$/.test(text)) throw new Error("not hex");
    const bytes = new Uint8Array(text.length / 2);
    for (let i = 0; i < bytes.length; i++) bytes[i] = parseInt(text.substr(i * 2, 2), 16);
    return bytes;
  }

  function utf8(text) {
    return new TextEncoder().encode(text);
  }

  function base64urlToHex(text) {
    const b64 = text.replace(/-/g, "+").replace(/_/g, "/");
    const raw = atob(b64 + "===".slice((b64.length + 3) % 4));
    let hex = "";
    for (let i = 0; i < raw.length; i++) hex += raw.charCodeAt(i).toString(16).padStart(2, "0");
    return hex;
  }

  async function sha256Hex(bytes) {
    return toHex(await crypto.subtle.digest("SHA-256", bytes));
  }

  // ---------- Keys ----------

  function supported() {
    return !!(window.crypto && crypto.subtle);
  }

  // Does this browser have Ed25519? Try to make a throwaway key.
  async function hasEd25519() {
    try {
      await crypto.subtle.generateKey({ name: "Ed25519" }, true, ["sign", "verify"]);
      return true;
    } catch (e) {
      return false;
    }
  }

  // A brand new private key, as 64 hex chars (same format as wallet.py).
  async function newSeed() {
    const pair = await crypto.subtle.generateKey({ name: "Ed25519" }, true, ["sign", "verify"]);
    const jwk = await crypto.subtle.exportKey("jwk", pair.privateKey);
    return base64urlToHex(jwk.d);
  }

  // Load a key from 64 hex chars. Returns { key, pubkey, address }.
  async function loadSeed(seedHex) {
    seedHex = seedHex.trim().toLowerCase();
    if (!/^[0-9a-f]{64}$/.test(seedHex)) throw new Error("a private key is 64 hex characters");
    const key = await crypto.subtle.importKey("pkcs8", fromHex(PKCS8_HEADER + seedHex),
      { name: "Ed25519" }, true, ["sign"]);
    const jwk = await crypto.subtle.exportKey("jwk", key);
    const pubkey = base64urlToHex(jwk.x);
    return { key: key, pubkey: pubkey, address: await addressOf(pubkey) };
  }

  // Address = "cc" + first 40 hex chars of sha256(public key).
  async function addressOf(pubkeyHex) {
    return "cc" + (await sha256Hex(fromHex(pubkeyHex))).slice(0, 40);
  }

  function isAddress(text) {
    return /^cc[0-9a-f]{40}$/.test(text);
  }

  // ---------- Canonical JSON (must match Python's json.dumps) ----------
  // Python: json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)

  // A JSON string where every non-ASCII character is written as \uXXXX.
  function jsonString(text) {
    // Python escapes everything outside space..~ (0x20-0x7e), DEL included.
    // JSON.stringify already escapes control characters the same way.
    return JSON.stringify(text).replace(/[\u007f-\uffff]/g, function (ch) {
      return "\\u" + ch.charCodeAt(0).toString(16).padStart(4, "0");
    });
  }

  // Numbers are BigInt or whole Numbers. Written as plain digits.
  function jsonInt(value) {
    return BigInt(value).toString();
  }

  // The tx fields in sorted order, without the signature.
  function canonical(tx) {
    return "{" +
      '"amount":' + jsonInt(tx.amount) + "," +
      '"fee":' + jsonInt(tx.fee) + "," +
      '"from_pubkey":' + jsonString(tx.from_pubkey) + "," +
      '"memo":' + jsonString(tx.memo) + "," +
      '"nonce":' + jsonInt(tx.nonce) + "," +
      '"to":' + jsonString(tx.to) + "," +
      '"type":' + jsonString(tx.type) +
      "}";
  }

  // The JSON we send to the server: canonical fields plus the signature.
  function txBody(tx) {
    return canonical(tx).slice(0, -1) + ',"signature":' + jsonString(tx.signature) + "}";
  }

  async function txid(tx) {
    return sha256Hex(utf8(canonical(tx)));
  }

  // ---------- Signing ----------

  async function signBytes(key, bytes) {
    return toHex(await crypto.subtle.sign({ name: "Ed25519" }, key, bytes));
  }

  // Build and sign a transfer. amount and fee are BigInt base units.
  async function makeTransfer(wallet, to, amount, fee, nonce, chainId, memo) {
    const tx = { type: "transfer", from_pubkey: wallet.pubkey, to: to, amount: amount,
                 fee: fee, nonce: nonce, memo: memo, signature: "" };
    tx.signature = await signBytes(wallet.key, utf8(TX_DOMAIN + chainId + ":" + canonical(tx)));
    return tx;
  }

  // Sign a message. The prefix means it can never be a transaction.
  async function signMessage(wallet, message, chainId) {
    return signBytes(wallet.key, utf8(MESSAGE_DOMAIN + chainId + "\n" + message));
  }

  // A game request like Collect: {"action":..., "address":..., "time":...} in sorted order.
  function gameRequestJson(request) {
    return '{"action":' + jsonString(request.action) + ',"address":' +
      jsonString(request.address) + ',"time":' + jsonInt(request.time) + "}";
  }

  // Sign a game request. Its own prefix: never a transaction, never a message.
  async function signGameRequest(wallet, request, chainId) {
    return signBytes(wallet.key, utf8(GAME_DOMAIN + chainId + "\n" + gameRequestJson(request)));
  }

  // ---------- Coins (BigInt, never floats) ----------

  function parseCoins(text) {
    text = text.trim();
    const match = /^(\d*)(?:\.(\d{0,8}))?$/.exec(text);
    if (!match || text === "" || text === ".") throw new Error("not a coin amount: " + text);
    const whole = BigInt(match[1] || "0");
    const part = BigInt((match[2] || "").padEnd(8, "0"));
    return whole * COIN + part;
  }

  function formatCoins(units) {
    units = BigInt(units);
    const sign = units < 0n ? "-" : "";
    if (units < 0n) units = -units;
    const whole = units / COIN;
    const part = units % COIN;
    if (part === 0n) return sign + whole.toString();
    return sign + whole.toString() + "." + part.toString().padStart(8, "0").replace(/0+$/, "");
  }

  return {
    COIN, supported, hasEd25519, newSeed, loadSeed, addressOf, isAddress,
    canonical, txBody, txid, makeTransfer, signMessage, signGameRequest, gameRequestJson,
    parseCoins, formatCoins,
  };
})();
