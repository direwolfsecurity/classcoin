// Player log in. On success, go to your player page.
"use strict";

async function logIn() {
  const alias = document.getElementById("alias").value.trim().toLowerCase();
  const response = await fetch("/api/player/login", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-ClassCoin-Player": "1" },
    body: JSON.stringify({ alias: alias, password: document.getElementById("password").value }),
  });
  const data = await response.json();
  if (!data.ok) {
    document.getElementById("msg").textContent = data.error;
    return;
  }
  location.href = "/player/" + encodeURIComponent(data.result.alias);
}

document.getElementById("login-btn").addEventListener("click", logIn);
document.getElementById("password").addEventListener("keydown", function (e) {
  if (e.key === "Enter") logIn();
});
