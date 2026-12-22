"""One line turns a Pi into a rig:

  curl -fsS http://SERVER:8080/join/CODE | sudo bash

GET /join/CODE is a small script. It downloads the miner from this server,
trades the one-time code for the rig's key, and runs install.sh. The code
is used up only at that last step, so a failed download can be tried again.
"""
from __future__ import annotations

import re

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from access import JoinCodes
from web import PI_FILES, RateLimiter

router = APIRouter()
# The script contains the address the Pi used, so allow only safe characters.
HOST_PATTERN = re.compile(r"^([A-Za-z0-9.-]{1,253})(:[0-9]{1,5})?$")

SCRIPT = """#!/usr/bin/env bash
# Join this Raspberry Pi to a ClassCoin server as rig @RIG@.
set -euo pipefail
main() {
  local site="http://@SITE@"
  if [[ $EUID -ne 0 ]]; then
    echo "Run it with sudo:  curl -fsS $site/join/@CODE@ | sudo bash"; exit 1
  fi
  if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)'; then
    echo "This Pi needs Python 3.9 or newer."; exit 1
  fi
  local folder key
  folder="$(mktemp -d)"
  trap "rm -rf '$folder'" EXIT
  for file in @FILES@; do
    curl -fsS -o "$folder/$file" "$site/$file"
  done
  key="$(curl -fsS -X POST "$site/join/@CODE@/key")"
  POOL="@POOL@" RIG_ID="@RIG@" RIG_KEY="$key" RIG_CLASS="@CLASS@" bash "$folder/install.sh" </dev/null
}
main
"""


def codes_of(request: Request) -> JoinCodes:
    return request.app.state.join_codes


def too_many(request: Request) -> bool:
    """Wrong codes are counted per IP, so nobody can guess one."""
    who = request.client.host if request.client else "?"
    return not request.app.state.join_limiter.allow(who)


def refused(request: Request) -> Response:
    if too_many(request):
        return PlainTextResponse("Too many wrong codes. Wait a minute.\n", status_code=429)
    return PlainTextResponse("That join code is wrong, used or too old. Ask for a new one.\n",
                             status_code=404)


@router.get("/join/{code}")
async def join_script(request: Request, code: str) -> Response:
    found = codes_of(request).look(code)
    if found is None:
        return refused(request)
    host = HOST_PATTERN.match(request.headers.get("host", ""))
    if host is None:
        return JSONResponse({"error": "strange Host header"}, status_code=400)
    script = SCRIPT
    for name, value in {"SITE": host.group(0), "CODE": code, "RIG": found["rig_id"],
                        "CLASS": found["rig_class"], "FILES": " ".join(PI_FILES),
                        "POOL": f"{host.group(1)}:{request.app.state.node.pool.port()}"}.items():
        script = script.replace(f"@{name}@", value)
    return PlainTextResponse(script)


@router.post("/join/{code}/key")
async def join_key(request: Request, code: str) -> Response:
    ip = request.client.host if request.client else ""
    rig = codes_of(request).use(code, ip)
    if rig is None:
        return refused(request)
    return PlainTextResponse(rig["key"] + "\n")


def install(app: FastAPI, codes: JoinCodes) -> None:
    app.state.join_codes = codes
    app.state.join_limiter = RateLimiter(10, 60)
    app.include_router(router)
