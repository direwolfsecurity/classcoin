// Where the wallet lives: in this browser, and in a wallet file you keep.
// Both hold your PRIVATE key. The server never sees either one.
// Used by the player page and the wallet page.
"use strict";

const WalletStore = (function () {
  const STORAGE_KEY = "classcoin.wallet.v1";
  const FILE_MAX = 10000;          // a wallet file is tiny

  // ---------- This browser ----------

  // What this browser saved: { seed, chain_id }, or null.
  function read() {
    try {
      const saved = JSON.parse(localStorage.getItem(STORAGE_KEY) || "null");
      return saved && saved.seed ? saved : null;
    } catch (e) {
      return null;
    }
  }

  function write(data) {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(data));
      return true;
    } catch (e) {
      alert("This browser will not save the wallet (private mode?). Keep your wallet file!");
      return false;
    }
  }

  function forget() {
    try { localStorage.removeItem(STORAGE_KEY); } catch (e) { /* nothing saved anyway */ }
  }

  // ---------- The wallet file (wallet.py reads the same format) ----------

  function download(seed, address, name) {
    const data = { version: 1, server: location.origin, address: address, private_key: seed };
    const blob = new Blob([JSON.stringify(data, null, 2) + "\n"], { type: "application/json" });
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = "wallet-" + name + ".json";
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(function () { URL.revokeObjectURL(link.href); }, 10000);
  }

  // Read a wallet file. Returns the private key (64 hex characters).
  async function readFile(file) {
    if (file.size > FILE_MAX) throw new Error("that is not a wallet file.");
    let data = null;
    try { data = JSON.parse(await file.text()); } catch (e) { data = null; }
    if (data && data.encrypted_key) {
      throw new Error("this file has a password. Run wallet.py export-key, then import the key on the wallet page.");
    }
    if (!data || typeof data.private_key !== "string") throw new Error("that is not a wallet file.");
    const wallet = await ClassCoin.loadSeed(data.private_key);
    if (data.address && data.address !== wallet.address) throw new Error("this wallet file is damaged.");
    return data.private_key.trim().toLowerCase();
  }

  return { read, write, forget, download, readFile };
})();
