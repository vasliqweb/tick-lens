#!/usr/bin/env sh
cd "$(dirname "$0")"
[ -d .venv ] || python3 -m venv .venv
. .venv/bin/activate
pip install -q -r requirements.txt
export TICKLENS_LOOP=1
while :; do python app.py "$@"; [ $? -eq 75 ] || break; done
