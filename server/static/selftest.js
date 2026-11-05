// Wallet self-test: compare this browser's answers with the server's.
"use strict";

const results = [];

function report(name, ok, detail) {
  results.push(ok);
  const row = document.createElement("tr");
  const nameCell = document.createElement("td");
  nameCell.textContent = name;
  const resultCell = document.createElement("td");
  resultCell.textContent = ok ? "PASS" : "FAIL" + (detail ? ": " + detail : "");
  resultCell.className = ok ? "plus" : "minus";
  row.appendChild(nameCell);
  row.appendChild(resultCell);
  document.getElementById("results").appendChild(row);
}

function same(name, got, expected) {
  report(name, got === expected, "got " + got + ", expected " + expected);
}

async function checkTx(wallet, v, n, chainId) {
  const fields = {
    type: v.tx.type, from_pubkey: v.tx.from_pubkey, to: v.tx.to,
    amount: BigInt(v.amount_text), fee: BigInt(v.fee_text), nonce: v.tx.nonce, memo: v.tx.memo,
  };
  same("tx " + n + ": canonical JSON", ClassCoin.canonical(fields), v.canonical);
  same("tx " + n + ": txid", await ClassCoin.txid(fields), v.txid);
  const signed = await ClassCoin.makeTransfer(wallet, fields.to, fields.amount, fields.fee,
    fields.nonce, chainId, fields.memo);
  same("tx " + n + ": signature", signed.signature, v.tx.signature);
  const body = JSON.parse(ClassCoin.txBody(signed));
  same("tx " + n + ": body memo survives JSON", body.memo, v.tx.memo);
}

async function run() {
  if (!ClassCoin.supported()) {
    report("WebCrypto available", false, "this page must be opened over http://SERVER or localhost");
    return;
  }
  report("WebCrypto available", true);
  const ed = await ClassCoin.hasEd25519();
  report("Ed25519 in this browser", ed, "update the browser (Chrome 137+, Firefox 129+, Safari 17+)");
  if (!ed) return;

  const v = await (await fetch("/api/wallet-selftest")).json();
  const wallet = await ClassCoin.loadSeed(v.seed);
  same("public key from private key", wallet.pubkey, v.pubkey);
  same("address", wallet.address, v.address);
  for (let i = 0; i < v.txs.length; i++) await checkTx(wallet, v.txs[i], i + 1, v.chain_id);
  same("signed message", await ClassCoin.signMessage(wallet, v.message, v.chain_id),
       v.message_signature);
  same("game request JSON", ClassCoin.gameRequestJson(v.game_request), v.game_request_json);
  same("signed game request (Collect)",
       await ClassCoin.signGameRequest(wallet, v.game_request, v.chain_id), v.game_signature);
  for (const pair of v.coins) {
    same("parse coins " + pair[0], ClassCoin.parseCoins(pair[0]).toString(), String(pair[1]));
    same("format coins " + pair[1], ClassCoin.formatCoins(BigInt(pair[1])), pair[0]);
  }
  const fresh = await ClassCoin.loadSeed(await ClassCoin.newSeed());
  report("new key works", ClassCoin.isAddress(fresh.address), fresh.address);
}

run()
  .catch(function (err) { report("self-test crashed", false, String(err)); })
  .finally(function () {
    const failed = results.filter(function (ok) { return !ok; }).length;
    const summary = document.getElementById("summary");
    summary.textContent = failed === 0 ? "ALL PASS: the browser wallet is safe to use here."
                                       : failed + " check(s) FAILED.";
    summary.className = failed === 0 ? "big plus" : "big minus";
  });
