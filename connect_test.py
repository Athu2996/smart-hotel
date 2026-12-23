"""Smallest possible connection test for the hotel API.

Run:  python connect_test.py
(set HOTEL_KEY first, see below)
"""
import json
import os
import urllib.request

BASE = "https://ai-interview.azzurrohotels.com/api/hotel/v1"
KEY = os.environ.get("HOTEL_KEY", "")

if not KEY:
    raise SystemExit("Set your key first:  $env:HOTEL_KEY = \"your-key-here\"")


def get(path):
    req = urllib.request.Request(
        BASE + path,
        headers={"Authorization": "Bearer " + KEY, "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


print("STATUS:", json.dumps(get("/status"), indent=2))
print("ROOMS :", json.dumps(get("/rooms"), indent=2)[:600], "...")
print("EVENTS:", json.dumps(get("/events?after=0"), indent=2)[:600], "...")
