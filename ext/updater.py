#!/usr/bin/env python3
"""Grimeage Control extension PC-side updater.

Polls a version.json (published with the guide site), and when a newer
extension version exists, downloads the zip, verifies its SHA-256,
overwrites the whitelisted files in each target extension folder, then
asks each character's extension (via the relay) to reload itself.
The extension (v0.10.58+) reloads its existing game tab once after that.

Config: updater_config.json next to this script (see config.example.json).
Run:  python updater.py          (loop, checks every intervalSec)
      python updater.py --once   (single check, for testing / Task Scheduler)
Only the Python standard library is used.
"""
import hashlib
import io
import json
import os
import sys
import time
import urllib.request
import uuid
import zipfile
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "updater_config.json")
LOG_PATH = os.path.join(HERE, "updater.log")
WHITELIST = {"manifest.json", "background.js", "content.js",
             "options.html", "options.js", "README.md"}


def log(msg):
    line = "%s %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def fetch(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "grimeage-ext-updater"})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return res.read()


def version_tuple(v):
    parts = []
    for p in str(v).split("."):
        digits = "".join(ch for ch in p if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def installed_version(folder):
    try:
        with open(os.path.join(folder, "manifest.json"), "r", encoding="utf-8") as f:
            return str(json.load(f).get("version", "0"))
    except (OSError, ValueError):
        return None


def send_reload(cfg, char):
    """Ask the character's extension to reload via the relay."""
    key_path = cfg.get("relayKeyFile") or ""
    relay_url = (cfg.get("relayUrl") or "").rstrip("/")
    if not char or not relay_url or not key_path or not os.path.exists(key_path):
        log("reload skipped for %s (relay not configured)" % (char or "?"))
        return False
    with open(key_path, "r", encoding="utf-8") as f:
        key = f.read().strip()
    cmd = {"id": str(uuid.uuid4()), "action": "reloadExtension",
           "args": {}, "target": char}
    req = urllib.request.Request(
        relay_url + "/agent/command",
        data=json.dumps(cmd).encode("utf-8"),
        headers={"X-Relay-Key": key, "Content-Type": "application/json"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as res:
            log("reload sent to %s (HTTP %s)" % (char, res.status))
            return True
    except Exception as e:  # noqa: BLE001 - log and continue
        log("reload failed for %s: %s" % (char, e))
        return False


def check_once(cfg):
    version_url = cfg["versionUrl"]
    meta = json.loads(fetch(version_url).decode("utf-8"))
    latest = str(meta["version"])
    zip_url = meta["zipUrl"]
    want_sha = str(meta.get("sha256", "")).lower()
    targets = cfg.get("targets", [])
    outdated = []
    for t in targets:
        cur = installed_version(t["dir"])
        if cur is None:
            log("target %s: no manifest.json, skipping" % t["dir"])
            continue
        if version_tuple(cur) < version_tuple(latest):
            outdated.append((t, cur))
        else:
            log("target %s: v%s up to date" % (t["dir"], cur))
    if not outdated:
        return False
    log("downloading v%s from %s" % (latest, zip_url))
    blob = fetch(zip_url, timeout=60)
    got_sha = hashlib.sha256(blob).hexdigest()
    if want_sha and got_sha != want_sha:
        log("SHA-256 mismatch (got %s), aborting" % got_sha)
        return False
    zf = zipfile.ZipFile(io.BytesIO(blob))
    names = [n for n in zf.namelist() if not n.endswith("/")]
    bad = [n for n in names if os.path.basename(n) not in WHITELIST or "/" in n.strip("/")]
    if bad:
        log("zip contains unexpected files %s, aborting" % bad)
        return False
    for t, cur in outdated:
        for name in names:
            dest = os.path.join(t["dir"], os.path.basename(name))
            with open(dest, "wb") as f:
                f.write(zf.read(name))
        log("updated %s v%s -> v%s" % (t["dir"], cur, latest))
        send_reload(cfg, t.get("char"))
    return True


def main():
    once = "--once" in sys.argv
    cfg = load_config()
    interval = int(cfg.get("intervalSec", 600))
    log("updater started (once=%s, targets=%d)" % (once, len(cfg.get("targets", []))))
    while True:
        try:
            check_once(cfg)
        except Exception as e:  # noqa: BLE001 - keep the loop alive
            log("check failed: %s" % e)
        if once:
            break
        time.sleep(interval)
    return 0


if __name__ == "__main__":
    sys.exit(main())
