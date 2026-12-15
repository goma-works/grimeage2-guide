#!/usr/bin/env python3
"""Grimeage Control relay server. (v4.7)

v4.7 (2026-12-06): wake queue gains a per-item target node. POST
/agent/wake {text, target} stores the target (default "surface");
GET /agent/wake?target=<node> peeks only that node's items, so the
Surface and a sub-PC wake app can share one relay without mixing
queues. Ack stays id-based (ids are globally unique).

v4.6 (2026-12-05): wake queue for the desktop wake-up app. POST
/agent/wake {text} queues an instruction text; GET /agent/wake peeks
the oldest queued item without consuming it; POST /agent/wake/ack
{id} removes it after the app has delivered it (clicked the Muse
side-panel input, pasted the text, pressed Enter). Persisted to
wake_queue.json next to this script so a relay restart loses nothing.

v4.5 (2026-12-03): monitor-app settings editing. GET /chat/settings
aggregates the profile stores (status.profiles, extension v0.10.1+)
from every character's latest status; POST /chat/settings validates
{char, mode, patch} and queues a targeted setProfileConfig command,
waiting for the extension's result like /chat/control does.

v4.4.1 (2026-12-01): in /agent/status, a character that has a roster
sample but no live status (its tab sits on the character-select screen)
gets a minimal status synthesized from the roster sample, so consumers
that skip status-less characters (the Android app) still render them.
Real status payloads are never modified.

v4.4.0 (2026-12-01): POST /agent/roster — character-select (roster)
snapshots from the extension. Per reporter the latest sample is kept,
an XP delta against the previous sample is computed, and everything is
persisted to roster_state.json (survives restarts). /agent/status (and
/chat/status, which shares the snapshot) merges the freshest sample
into each characters[name] as "roster" (null when none). All existing
fields and shapes are unchanged.

v4 (2026-11-30): per-character command queues + character whitelist
(config.json) + per-character status slots, on the unchanged v3 wire API.
Design drafted by Gemini (Neon); wire compatibility, boot-takeover rule and
chat viewer behaviour restored/kept by Muse after review.


A tiny HTTP relay between the Grimeage Control Chrome extension (running on
the same Windows machine) and Muse's agent VM (reaching this server over
Tailscale through an HTTP CONNECT proxy). It replaces the GitHub-based
command/status channel with direct HTTP long-polling.

Standard library only (CPython 3.10+). No pip installs.

Design
------
- Extension leg (same machine):
    GET  /ext/poll?wait=25   long-poll for the next queued command (FIFO,
                             delivered once). 200 + JSON when a command is
                             available, 204 on timeout.
    POST /ext/event          JSON body; stored in memory (last 500) and
                             appended to events.log (JSONL). A body whose
                             "kind" field equals "status" is also kept as the
                             last extension status payload.
- Agent leg:
    POST /agent/command      JSON body {id, action, args}; queued for the
                             extension. Returns 200 {"queued": <depth>}.
    GET  /agent/events?after=<seq>&wait=25
                             events with seq > after as JSON; long-polls up
                             to `wait` seconds when there is nothing new.
    GET  /agent/status       {"status": <last status payload or null>,
                              "lastSeenMs": <epoch ms or null>,
                              "queueLength": <int>,
                              "characters": {<name>: {..., "roster":
                              <latest roster sample or null>}}}
    POST /agent/roster       JSON body {who, at, characters: [...]};
                             character-select snapshot (see v4.4.0 note).
    GET  /health             unauthenticated; {"ok": true,
                              "version": "4.4.0"}

Auth
----
Every /ext/* and /agent/* request must carry the header
    X-Relay-Key: <shared secret>
The secret is read from relay-key.txt next to this script. If the file is
missing, a new secret is generated with secrets.token_urlsafe and written
there (the value is never printed).

Timestamps are epoch milliseconds (UTC).
"""

import argparse
import datetime
import hmac
import json
import os
import secrets
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

VERSION = "4.9"

HERE = os.path.dirname(os.path.abspath(__file__))
KEY_PATH = os.path.join(HERE, "relay-key.txt")
LOG_PATH = os.path.join(HERE, "events.log")
CONFIG_PATH = os.path.join(HERE, "config.json")
ROSTER_PATH = os.path.join(HERE, "roster_state.json")
WAKE_PATH = os.path.join(HERE, "wake_queue.json")

DEFAULT_CHARACTERS = ["muse", "sibylla", "euterpe"]
DEDUP_WINDOW_S = 120.0     # same command id to the same character is dropped
BOOT_TAKEOVER_COUNT = 3    # consecutive reports from a new bootId to take over
BOOT_TAKEOVER_SILENCE_MS = 30000  # ...or this much silence from the old boot


def load_characters():
    """Character whitelist from config.json (created with defaults if absent).

    Names are stored lower-case; all target/who/player matching in this
    server is case-insensitive.
    """
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
        chars = [str(c).strip().lower() for c in (cfg.get("characters") or [])
                 if str(c).strip()]
        if chars:
            return chars
    except FileNotFoundError:
        pass
    except Exception as exc:
        print("relay: config.json unreadable (%s); using defaults" % exc)
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
            json.dump({"characters": DEFAULT_CHARACTERS}, fh, indent=2)
    except OSError:
        pass
    return list(DEFAULT_CHARACTERS)


CHARACTERS = load_characters()

MAX_EVENTS = 500
MAX_BODY = 1 << 20  # 1 MiB
SCREEN_LEASE_MS = 20000      # v4.8: app view lease for screen capture
SCREEN_MAX_BYTES = 2 << 20   # v4.8: sanity cap for one posted frame
DEFAULT_WAIT = 0
MAX_WAIT = 60


def load_or_create_key():
    try:
        with open(KEY_PATH, "r", encoding="utf-8") as fh:
            key = fh.read().strip()
        if key:
            return key
    except FileNotFoundError:
        pass
    key = secrets.token_urlsafe(32)
    with open(KEY_PATH, "w", encoding="utf-8") as fh:
        fh.write(key + "\n")
    try:
        os.chmod(KEY_PATH, 0o600)
    except OSError:
        pass
    print("relay: generated a new shared secret at %s" % KEY_PATH)
    return key


def _num(v):
    """Coerce a JSON value to a number, or None when it is not numeric."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v
    return None


def _xp_delta(prev, cur):
    """XP progress between two roster samples, in percent points.

    Returns (deltaPct, windowMin). deltaPct is None when the pair looks
    anomalous (level went down, XP shrank at the same level, or either
    sample lacks level/XP) — a reset, per the roster contract. The
    window is the plain interval between the two samples, in minutes.
    """
    try:
        window = round(max(0.0, (cur["at"] - prev["at"]) / 60000.0), 1)
    except (KeyError, TypeError):
        window = None
    pl, cl = prev.get("level"), cur.get("level")
    px, cx = prev.get("xpPct"), cur.get("xpPct")
    if pl is None or cl is None or px is None or cx is None:
        return None, window
    if cl < pl:
        return None, window
    if cl == pl:
        delta = cx - px
        return (delta if delta >= 0 else None), window
    # Level(s) gained: rest of the old level + full levels + new XP.
    return (100 - px) + cx + 100 * (cl - pl - 1), window


class Store:
    """Thread-safe in-memory queues plus the append-only event log."""

    def __init__(self):
        self.cond = threading.Condition()
        self.commands = deque()          # legacy alias of the untargeted queue
        # v4: one FIFO per character; untargeted commands keep the v2/v3
        # behaviour (any poller may take them) in their own queue.
        self.queues = {c: deque() for c in CHARACTERS}
        self.any_queue = self.commands
        # v4: per-character latest status slots. bootId takeover needs
        # BOOT_TAKEOVER_COUNT consecutive reports from the new boot, or
        # BOOT_TAKEOVER_SILENCE_MS of silence from the current boot, so a
        # page reload is never locked out and cross-talk never flaps.
        self.char_status = {c: {"status": None, "lastSeenMs": None,
                                "bootId": None, "pendingBoot": None,
                                "pendingCount": 0} for c in CHARACTERS}
        self.seen_cmd_ids = {c: {} for c in CHARACTERS}  # id -> epoch s
        self.events = deque(maxlen=MAX_EVENTS)  # {seq, atMs, body}
        self.seq = 0
        self.last_status = None
        self.last_seen_ms = None
        # v3: chat viewer state (kind == 'chatstream' events) and command
        # results by id (for the /chat/draft helper).
        self.chat_items = deque(maxlen=300)
        self.chat_seq = 0
        self.chat_seen = set()
        self.cmd_results = {}
        # v4.4: roster (character-select) snapshots, keyed by reporter
        # (lower-cased `who`), then by character name (lower-cased):
        # {reporter: {char: {"cur": sample, "prev": sample | None}}}.
        # "cur" carries the computed xpDeltaPct / xpDeltaWindowMin.
        # Guarded by its own lock so roster file IO never blocks the
        # event path; persisted to roster_state.json next to this script.
        self._roster_lock = threading.Lock()
        self.roster = self._load_roster()
        self._log_lock = threading.Lock()
        self._log_fh = open(LOG_PATH, "a", encoding="utf-8")
        # v4.6: wake-up instruction queue (see module docstring).
        self._wake_lock = threading.Lock()
        self.wake_items = self._load_wake()
        # v4.8: screen frames for the monitor app's live view. Latest
        # frame per character, memory only (raw JPEG bytes + capture
        # time + sequence). screen_last_view_ms is the view lease: the
        # app stamps it on every GET /agent/screen, and the extension
        # only captures while a view is fresh (see screen_wanted), so
        # an unwatched Surface does zero capture work.
        self._screen_lock = threading.Lock()
        self.screen_frames = {}       # char -> {data, at_ms, seq}
        self.screen_last_view_ms = {}  # char -> epoch ms of last GET

    def now_ms(self):
        return int(time.time() * 1000)

    # -- commands ---------------------------------------------------------
    def push_command(self, cmd):
        """Queue a command for exactly one character (or the any-queue).

        Returns (depth, deduped). Raises ValueError for a target that is
        not on the config.json whitelist. A command id already seen for
        the same character within DEDUP_WINDOW_S is dropped (deduped).
        """
        target = str(cmd.get("target") or "").strip().lower()
        if target and target not in self.queues:
            raise ValueError("unknown target: %s" % target)
        with self.cond:
            if target:
                cid = cmd.get("id")
                now = time.time()
                seen = self.seen_cmd_ids[target]
                for old in [k for k, t in seen.items()
                            if now - t > DEDUP_WINDOW_S]:
                    del seen[old]
                if cid and cid in seen:
                    return len(self.queues[target]), True
                if cid:
                    seen[cid] = now
                self.queues[target].append(cmd)
                depth = len(self.queues[target])
            else:
                self.any_queue.append(cmd)
                depth = len(self.any_queue)
            self.cond.notify_all()
            return depth, False

    def pop_command(self, wait_s, who="", targets=None):
        # v4: a poller receives ONLY (a) untargeted commands and
        # (b) commands queued for the character name(s) it declares via
        # `who` (single) or `targets` (comma list, for a future
        # multi-character router). Per-character queues mean a command
        # can never be popped by the wrong character's poller.
        names = []
        for n in (targets or []):
            n = str(n or "").strip().lower()
            if n in self.queues and n not in names:
                names.append(n)
        who = (who or "").strip().lower()
        if who in self.queues and who not in names:
            names.append(who)
        deadline = time.monotonic() + max(0.0, wait_s)
        with self.cond:
            while True:
                if self.any_queue:
                    return self.any_queue.popleft()
                for n in names:
                    if self.queues[n]:
                        return self.queues[n].popleft()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.cond.wait(timeout=remaining)

    def queue_length(self):
        with self.cond:
            return len(self.any_queue) + sum(len(q) for q in self.queues.values())

    # -- wake queue (v4.6) -------------------------------------------------
    def _load_wake(self):
        try:
            with open(WAKE_PATH, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, list):
                return [it for it in data
                        if isinstance(it, dict) and it.get("id")
                        and isinstance(it.get("text"), str)]
        except (OSError, ValueError):
            pass
        return []

    def _save_wake(self):
        try:
            with open(WAKE_PATH, "w", encoding="utf-8") as fh:
                json.dump(self.wake_items, fh, ensure_ascii=False)
        except OSError:
            pass

    @staticmethod
    def _norm_target(val):
        s = str(val or "").strip().lower()
        return s or "surface"

    def wake_push(self, text, target="surface"):
        target = self._norm_target(target)
        with self._wake_lock:
            item = {"id": "wake-%d" % self.now_ms(),
                    "text": text, "target": target, "atMs": self.now_ms()}
            self.wake_items.append(item)
            self._save_wake()
            depth = sum(1 for it in self.wake_items
                        if self._norm_target(it.get("target")) == target)
            return item, depth

    def wake_peek(self, target="surface"):
        target = self._norm_target(target)
        with self._wake_lock:
            matched = [it for it in self.wake_items
                       if self._norm_target(it.get("target")) == target]
            return (matched[0] if matched else None, len(matched))

    def wake_ack(self, item_id):
        with self._wake_lock:
            before = len(self.wake_items)
            self.wake_items = [it for it in self.wake_items
                               if it.get("id") != item_id]
            if len(self.wake_items) != before:
                self._save_wake()
                return True
            return False

    # -- screen frames (v4.8) ----------------------------------------------
    def screen_put(self, char, data):
        with self._screen_lock:
            prev = self.screen_frames.get(char)
            seq = (prev["seq"] + 1) if prev else 1
            self.screen_frames[char] = {"data": data,
                                        "at_ms": self.now_ms(),
                                        "seq": seq}
            return seq

    def screen_get(self, char):
        """Return the latest frame for char (or None); stamps the lease."""
        with self._screen_lock:
            self.screen_last_view_ms[char] = self.now_ms()
            return self.screen_frames.get(char)

    def screen_wanted(self, char):
        with self._screen_lock:
            last = self.screen_last_view_ms.get(char)
            return bool(last) and (self.now_ms() - last) < SCREEN_LEASE_MS

    # -- events -----------------------------------------------------------
    def add_event(self, body):
        with self.cond:
            self.seq += 1
            entry = {"seq": self.seq, "atMs": self.now_ms(), "body": body}
            self.events.append(entry)
            self.last_seen_ms = entry["atMs"]
            if isinstance(body, dict) and body.get("kind") == "status":
                self.last_status = body
                lc = body.get("lastCommand") or {}
                if lc.get("id"):
                    self.cmd_results[lc["id"]] = lc.get("result")
                    if len(self.cmd_results) > 100:
                        self.cmd_results.pop(next(iter(self.cmd_results)))
                # v4: per-character status slot with bootId takeover.
                # Events are always stored above; only the slot follows
                # the takeover rule, so nothing is ever locked out.
                name = str(body.get("player") or "").strip().lower()
                slot = self.char_status.get(name)
                if slot is not None:
                    boot = body.get("bootId")
                    cur = slot["bootId"]
                    if boot and cur and boot != cur:
                        if slot["pendingBoot"] == boot:
                            slot["pendingCount"] += 1
                        else:
                            slot["pendingBoot"] = boot
                            slot["pendingCount"] = 1
                        silent = (slot["lastSeenMs"] is None or
                                  entry["atMs"] - slot["lastSeenMs"]
                                  > BOOT_TAKEOVER_SILENCE_MS)
                        if slot["pendingCount"] >= BOOT_TAKEOVER_COUNT or silent:
                            slot["status"] = body
                            slot["lastSeenMs"] = entry["atMs"]
                            slot["bootId"] = boot
                            slot["pendingBoot"] = None
                            slot["pendingCount"] = 0
                    else:
                        slot["status"] = body
                        slot["lastSeenMs"] = entry["atMs"]
                        if boot:
                            slot["bootId"] = boot
                        slot["pendingBoot"] = None
                        slot["pendingCount"] = 0
            if isinstance(body, dict) and body.get("kind") == "chatstream":
                boot = body.get("bootId") or ""
                for ln in body.get("lines") or []:
                    key = (boot, ln.get("n"))
                    if key in self.chat_seen:
                        continue
                    self.chat_seen.add(key)
                    self.chat_seq += 1
                    self.chat_items.append({
                        "id": self.chat_seq,
                        "at": body.get("at") or "",
                        "page": body.get("player") or "",
                        "name": ln.get("name") or "",
                        "msg": ln.get("msg") or ln.get("text") or "",
                        "ja": ln.get("ja"),
                        "cls": ln.get("cls") or "",
                    })
            self.cond.notify_all()
        try:
            with self._log_lock:
                self._log_fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
                self._log_fh.flush()
        except OSError:
            pass
        return entry

    def events_after(self, after_seq, wait_s, char=None):
        # v4: optional ?char=<name> filter — events whose body names that
        # character (player or who, case-insensitive).
        char = str(char or "").strip().lower() or None

        def match(e):
            if char is None:
                return True
            b = e.get("body") or {}
            if not isinstance(b, dict):
                return False
            return char in (str(b.get("player") or "").strip().lower(),
                            str(b.get("who") or "").strip().lower())

        deadline = time.monotonic() + max(0.0, wait_s)
        with self.cond:
            while True:
                out = [e for e in self.events if e["seq"] > after_seq and match(e)]
                if out:
                    return out
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []
                self.cond.wait(timeout=remaining)

    def chat_after(self, after_id):
        with self.cond:
            return [it for it in self.chat_items if it["id"] > after_id]

    def wait_result(self, cmd_id, timeout_s):
        deadline = time.monotonic() + max(0.0, timeout_s)
        with self.cond:
            while True:
                if cmd_id in self.cmd_results:
                    return self.cmd_results[cmd_id]
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.cond.wait(timeout=remaining)

    # -- roster (v4.4) ------------------------------------------------------
    def _load_roster(self):
        try:
            with open(ROSTER_PATH, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return data
        except FileNotFoundError:
            pass
        except Exception as exc:
            print("relay: roster_state.json unreadable (%s); starting empty"
                  % exc)
        return {}

    def _save_roster(self, payload):
        # Best-effort persistence via a temp file + atomic replace. A
        # failed write must never take the relay down, so errors are
        # noted on stderr and swallowed.
        try:
            tmp = ROSTER_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp, ROSTER_PATH)
        except OSError as exc:
            print("relay: roster_state.json save failed (%s)" % exc)

    def add_roster(self, body):
        """Store one roster snapshot posted by the extension.

        body: {"who": <reporter charName>, "at": <epoch ms>,
               "characters": [{name, level, hp, hpMax, mp, mpMax,
               xpPct, zone, farming, ...}]}. Returns the number of
        character samples stored.
        """
        who = str(body.get("who") or "").strip().lower() or "unknown"
        at = _num(body.get("at"))
        if at is None:
            at = self.now_ms()
        stored = 0
        payload = None
        with self._roster_lock:
            book = self.roster.setdefault(who, {})
            if not isinstance(book, dict):
                book = self.roster[who] = {}
            for ch in body.get("characters") or []:
                if not isinstance(ch, dict):
                    continue
                name = str(ch.get("name") or "").strip().lower()
                if not name:
                    continue
                sample = {
                    "at": int(at),
                    "level": _num(ch.get("level")),
                    "hp": _num(ch.get("hp")),
                    "hpMax": _num(ch.get("hpMax")),
                    "mp": _num(ch.get("mp")),
                    "mpMax": _num(ch.get("mpMax")),
                    "xpPct": _num(ch.get("xpPct")),
                    "zone": str(ch.get("zone") or ""),
                    "cls": str(ch.get("cls") or ""),
                    "farming": bool(ch.get("farming")),
                    "xpDeltaPct": None,
                    "xpDeltaWindowMin": None,
                }
                entry = book.get(name)
                prev = entry.get("cur") if isinstance(entry, dict) else None
                if prev is not None:
                    delta, window = _xp_delta(prev, sample)
                    sample["xpDeltaPct"] = delta
                    sample["xpDeltaWindowMin"] = window
                book[name] = {"cur": sample, "prev": prev}
                stored += 1
            if stored:
                try:
                    payload = json.dumps(self.roster, ensure_ascii=False)
                except (TypeError, ValueError):
                    payload = None
        if payload is not None:
            self._save_roster(payload)
        return stored

    def roster_for(self, name):
        """Freshest stored roster sample for a character, or None.

        Reporters are keyed by the reporting browser, not by character,
        so every reporter's book is checked and the newest `at` wins.
        """
        name = str(name or "").strip().lower()
        best = None
        with self._roster_lock:
            for book in self.roster.values():
                if not isinstance(book, dict):
                    continue
                entry = book.get(name)
                cur = entry.get("cur") if isinstance(entry, dict) else None
                if cur and (best is None
                            or cur.get("at", 0) > best.get("at", 0)):
                    best = cur
        return dict(best) if best is not None else None

    def status_snapshot(self):
        with self.cond:
            chars = {}
            for c in CHARACTERS:
                slot = self.char_status[c]
                chars[c] = {
                    "status": slot["status"],
                    "lastSeenMs": slot["lastSeenMs"],
                    "bootId": slot["bootId"],
                    "queueLength": len(self.queues[c]),
                }
            snap = {
                "status": self.last_status,
                "lastSeenMs": self.last_seen_ms,
                "queueLength": len(self.any_queue)
                               + sum(len(q) for q in self.queues.values()),
                "characters": chars,
            }
        # v4.4: merge the freshest roster sample into each character as
        # one new key; every existing field and shape is untouched.
        for c in CHARACTERS:
            chars[c]["roster"] = self.roster_for(c)
        # v4.4.1: a character known only from the roster (tab on the
        # character-select screen, no live status ever posted) gets a
        # minimal status synthesized from that sample, so consumers
        # that skip status-less characters still render it.
        for c in CHARACTERS:
            if chars[c]["status"] is None and chars[c]["roster"]:
                chars[c]["status"] = synthetic_status(c, chars[c]["roster"])
        return snap


def synthetic_status(name, roster):
    """Minimal status payload derived from a roster sample (v4.4.1).

    Carries only what the roster itself measured: HP/MP, zone and the
    sample time, formatted exactly like a real status ("at" in JST).
    Assist is reported off: at the character-select screen nothing is
    assisting (farming, when on, is server-side and lives in the
    roster's own "farming" flag).
    """
    at_ms = roster.get("at") or 0
    at_str = None
    if at_ms:
        jst = datetime.timezone(datetime.timedelta(hours=9))
        at_str = datetime.datetime.fromtimestamp(
            at_ms / 1000, jst).strftime("%Y-%m-%d %H:%M:%S JST")

    def pct(cur, mx):
        if cur is None or not mx:
            return None
        return round(100.0 * cur / mx, 1)

    me = {
        "hp": roster.get("hp"), "maxHp": roster.get("hpMax"),
        "hpPct": pct(roster.get("hp"), roster.get("hpMax")),
        "mp": roster.get("mp"), "maxMp": roster.get("mpMax"),
        "mpPct": pct(roster.get("mp"), roster.get("mpMax")),
    }
    return {
        "at": at_str,
        "player": name,
        "kind": "roster",
        "game": {"zone": roster.get("zone"), name: me,
                 "pet": None, "target": None, "monsters": 0},
        "assist": {"on": False, "mode": None},
    }


def collect_chat_settings(snapshot):
    """Aggregate extension profile stores for the monitor app (v4.5).

    Each character slot of the snapshot may carry status.profiles
    ({chars, roster, migratedFor}) as reported by that account's
    extension (v0.10.1+). Two passes: a character's own reporting
    extension (status.player == slot name) claims entries first, then
    other accounts' copies fill whatever is still missing, so a stale
    copy on another PC never overrides the owner's fresher data.
    """
    merged = {}
    roster = []
    classes = {}
    seen_roster = set()
    updated_at = None
    chars_map = (snapshot or {}).get("characters") or {}
    for want_owner in (True, False):
        for slot_name in CHARACTERS:
            entry = chars_map.get(slot_name) or {}
            st = entry.get("status") if isinstance(entry, dict) else None
            if not isinstance(st, dict):
                continue
            prof = st.get("profiles")
            if not isinstance(prof, dict):
                continue
            player = str(st.get("player") or "").strip().lower()
            if (player == slot_name.lower()) != want_owner:
                continue
            if st.get("at") and (updated_at is None or st["at"] > updated_at):
                updated_at = st["at"]
            for name, prof_entry in (prof.get("chars") or {}).items():
                if str(name).lower() not in [k.lower() for k in merged]:
                    merged[name] = prof_entry
            for n in (prof.get("roster") or []):
                if str(n).lower() not in seen_roster:
                    seen_roster.add(str(n).lower())
                    roster.append(n)
            for cname, cls in (prof.get("classes") or {}).items():
                if cls and str(cname).lower() not in [k.lower() for k in classes]:
                    classes[cname] = str(cls)
    return {"chars": merged, "roster": roster, "classes": classes,
            "updatedAt": updated_at}


def parse_wait(query):
    try:
        wait = float(query.get("wait", [DEFAULT_WAIT])[0])
    except (TypeError, ValueError):
        wait = DEFAULT_WAIT
    return max(0.0, min(MAX_WAIT, wait))


CHAT_PAGE = """<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Grimeage チャット翻訳</title>
<style>
  html, body { height:100%; }
  body { background:#101410; color:#e8eee8; font-family:sans-serif; margin:0;
         display:flex; flex-direction:column; height:100vh; overflow:hidden; }
  header { flex:none; background:#1a241a; padding:8px 12px; font-size:14px;
           border-bottom:1px solid #35543a; display:flex; justify-content:space-between; }
  #feed { flex:1; overflow-y:auto; padding:10px 12px; }
  .item { margin:0 0 10px; }
  .meta { font-size:11px; color:#8fa88f; }
  .orig { color:#b9c4b9; font-size:13px; }
  .ja { font-size:13px; margin-top:1px; }
  .name { color:#ffd479; }
  #draftbar { flex:none; background:#1a241a;
              border-top:1px solid #35543a; padding:8px 12px; }
  #draft { width:100%; box-sizing:border-box; background:#0c100c; color:#e8eee8;
           border:1px solid #35543a; border-radius:6px; padding:8px; font-size:15px; }
  #draftout { margin-top:6px; font-size:15px; color:#aee2ff; white-space:pre-wrap; }
  button { background:#2e5d3a; color:#fff; border:0; border-radius:6px;
           padding:8px 14px; font-size:14px; margin-top:6px; }
  #chips { flex:none; background:#141c14; padding:6px 12px;
           border-bottom:1px solid #35543a; display:flex; flex-wrap:wrap; gap:6px; }
  .chip { font-size:12px; padding:4px 10px; border-radius:20px; border:1px solid #4a6b4f;
          background:#223522; color:#e8eee8; cursor:pointer; user-select:none; }
  .chip.off { opacity:.35; text-decoration:line-through; }
  .badge { font-size:10px; padding:1px 6px; border-radius:8px; margin-right:4px;
           background:#2c442e; color:#cfe3cf; }
  .cat-trade .name, .cat-trade .badge { color:#ffb066; }
  .cat-party .name, .cat-party .badge { color:#8fe38f; }
  .cat-whisper .name, .cat-whisper .badge { color:#ff9fd0; }
  .cat-npc .name, .cat-npc .badge { color:#c9a2ff; }
  .cat-npc .ja { font-size:13px; }
  .cat-system .orig { color:#9fc6e8; }
  .cat-log .orig { color:#77877a; font-size:12px; }
  .cat-log .ja { font-size:13px; color:#a9b8ab; }
  .cat-log .meta { color:#5f7263; }
  #ctrlstrip { background:#141d14; border-bottom:1px solid #35543a; padding:6px 12px;
               font-size:12px; display:flex; flex-wrap:wrap; align-items:center;
               justify-content:space-between; gap:6px 12px;
               flex:none; }
  #ctrlstat { color:#cfe0cf; line-height:1.4; }
  #ctrlstat .k { color:#8fa88f; }
  #ctrlstat .on { color:#7ee08f; font-weight:bold; }
  #ctrlstat .off { color:#a8a8a8; }
  #ctrlstat .stale { color:#e0b34e; }
  #ctrlbtns { display:flex; flex-wrap:wrap; align-items:center; gap:5px; }
  #ctrlstrip button { margin-top:0; padding:3px 8px; font-size:12px; border-radius:4px;
                      background:#2e5d3a; color:#fff; border:1px solid #417a50; cursor:pointer; }
  #ctrlstrip button.offbtn { background:#2a332a; border-color:#445444; color:#d0dcd0; }
  #ctrlstrip button:disabled { opacity:0.5; cursor:default; }
  #ctrlnote { font-size:11px; color:#aee2ff; margin-left:4px; }
</style></head><body>
<header><span>Grimeage II チャット翻訳（受信）</span><span id="stat">接続中…</span></header>
<div id="chips"></div>
<div id="ctrlstrip">
  <div id="ctrlstat">muse: 読込中…</div>
  <div id="ctrlbtns">
    <button type="button" data-act="assistOn">アシスト ON</button>
    <button type="button" class="offbtn" data-act="assistOff">アシスト OFF</button>
    <button type="button" data-act="dodgeOn">ドッジ ON</button>
    <button type="button" class="offbtn" data-act="dodgeOff">ドッジ OFF</button>
    <span id="ctrlnote"></span>
  </div>
</div>
<div id="feed"></div>
<div id="draftbar">
  <textarea id="draft" rows="2" placeholder="返信の下書き（日本語）を入力 → 英語に翻訳して表示します。投稿はゲーム側に貼り付けてください"></textarea>
  <button id="trbtn">英語に翻訳</button>
  <div id="draftout"></div>
</div>
<script>
var lastId = 0;
function esc(s){ return String(s==null?'':s).replace(/[&<>"]/g, function(c){ return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]; }); }
// Category classification, mirroring the game's chat-column channels.
// Chat lines are recognised by their log-entry class (or a speaker
// name); the channel comes from class tokens when present. Combat /
// system classes become Log / System.
var COMBAT_FIRST = { attack:1, skill:1, loot:1, resist:1, heal:1, death:1, damage:1, exp:1 };
var CATS = [
  { id:'general', label:'General' },
  { id:'trade',   label:'Trade' },
  { id:'party',   label:'Party' },
  { id:'whisper', label:'Whisper' },
  { id:'npc',     label:'NPC' },
  { id:'system',  label:'システム' },
  { id:'log',     label:'ログ' }
];
function catOf(it){
  var cls = String(it.cls || '').toLowerCase();
  if (cls.indexOf('npc') >= 0) return 'npc';
  if (cls.indexOf('chat') >= 0 || it.name) {
    if (/trade|auction|market/.test(cls)) return 'trade';
    if (/party|group/.test(cls)) return 'party';
    if (/whisper|tell|private/.test(cls)) return 'whisper';
    return 'general';
  }
  var first = cls.split(/\\s+/)[0];
  if (first === 'info' || first === 'system') return 'system';
  if (COMBAT_FIRST[first]) return 'log';
  return 'log';
}
var CAT_LABEL = {}; CATS.forEach(function(c){ CAT_LABEL[c.id] = c.label; });
var masked = {};
try { masked = JSON.parse(localStorage.getItem('chatMasked') || '{}'); } catch(e) { masked = {}; }
function applyMask(){
  var items = document.getElementById('feed').children;
  for (var i = 0; i < items.length; i++) {
    var cat = items[i].getAttribute('data-cat');
    items[i].style.display = masked[cat] ? 'none' : '';
  }
  var chips = document.getElementById('chips').children;
  for (var j = 0; j < chips.length; j++) {
    var c2 = chips[j].getAttribute('data-cat');
    chips[j].className = 'chip' + (masked[c2] ? ' off' : '');
  }
  try { localStorage.setItem('chatMasked', JSON.stringify(masked)); } catch(e) {}
}
var chipsEl = document.getElementById('chips');
CATS.forEach(function(c){
  var s = document.createElement('span');
  s.className = 'chip'; s.setAttribute('data-cat', c.id); s.textContent = c.label;
  s.onclick = function(){ masked[c.id] = !masked[c.id]; applyMask(); };
  chipsEl.appendChild(s);
});
function render(it){
  var cat = catOf(it);
  var d = document.createElement('div');
  d.className = 'item cat-' + cat; d.setAttribute('data-cat', cat);
  if (masked[cat]) d.style.display = 'none';
  var ja = it.ja ? '<div class="ja">' + esc(it.ja) + '</div>' : '';
  d.innerHTML = '<div class="meta">' + esc(it.at) + ' <span class="badge">' + esc(CAT_LABEL[cat]) + '</span>[' + esc(it.page) + ']</div>' +
    '<div class="orig"><span class="name">' + esc(it.name) + '</span> ' + esc(it.msg) + '</div>' + ja;
  document.getElementById('feed').appendChild(d);
}
applyMask();
function poll(){
  fetch('/chat/feed?after=' + lastId).then(function(r){ return r.json(); }).then(function(d){
    document.getElementById('stat').textContent = '更新 ' + new Date().toLocaleTimeString('ja-JP');
    var addedVisible = false;
    d.items.forEach(function(it){ render(it); if (!masked[catOf(it)]) addedVisible = true; lastId = Math.max(lastId, it.id); });
    if (addedVisible) { var f = document.getElementById('feed'); f.scrollTop = f.scrollHeight; }
  }).catch(function(){ document.getElementById('stat').textContent = '接続エラー（再試行中）'; });
}
setInterval(poll, 2000); poll();
document.getElementById('trbtn').onclick = function(){
  var t = document.getElementById('draft').value.trim();
  var out = document.getElementById('draftout');
  if (!t) return;
  out.textContent = '翻訳中…（ゲーム画面の拡張が訳します）';
  fetch('/chat/draft', { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({text:t}) })
    .then(function(r){ return r.json(); })
    .then(function(d){
      if (d.en) {
        out.textContent = d.en;
        if (navigator.clipboard) navigator.clipboard.writeText(d.en).catch(function(){});
      } else out.textContent = '翻訳できませんでした: ' + (d.error || '不明');
    })
    .catch(function(){ out.textContent = '送信エラー'; });
};

(function(){
  var statEl = document.getElementById('ctrlstat');
  var noteEl = document.getElementById('ctrlnote');
  var btns = document.querySelectorAll('#ctrlbtns button');
  var noteTimer = null;

  function escHtml(s){
    return String(s == null ? '' : s).replace(/[&<>"]/g, function(c){
      return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c];
    });
  }
  function fmtPair(cur, max){
    if (cur == null && max == null) return '—';
    return (cur != null ? cur : '—') + '/' + (max != null ? max : '—');
  }
  function fmtBool(v){
    if (v === true || v === 1 || v === 'on' || v === 'ON') return '<span class="on">ON</span>';
    if (v === false || v === 0 || v === 'off' || v === 'OFF') return '<span class="off">OFF</span>';
    return '—';
  }
  function firstDefined(){
    for (var i = 0; i < arguments.length; i++){
      if (arguments[i] !== undefined && arguments[i] !== null && arguments[i] !== '') return arguments[i];
    }
    return null;
  }
  function pickSlot(snap){
    if (!snap || typeof snap !== 'object') return null;
    var chars = snap.characters || snap.chars || null;
    if (chars && chars.muse && typeof chars.muse === 'object') return chars.muse;
    return null;
  }
  function renderStatus(snap){
    try {
      var slot = pickSlot(snap);
      var st = (slot && slot.status && typeof slot.status === 'object') ? slot.status :
               ((snap && snap.status && typeof snap.status === 'object') ? snap.status : {});
      var pl = (st.player && typeof st.player === 'object') ? st.player : st;
      var ex = (st.extra && typeof st.extra === 'object') ? st.extra : {};
      var as = (ex.assistState && typeof ex.assistState === 'object') ? ex.assistState :
               ((st.assistState && typeof st.assistState === 'object') ? st.assistState : {});
      var cfg = (as.cfg && typeof as.cfg === 'object') ? as.cfg : {};

      var gm = (st.game && st.game.muse && typeof st.game.muse === 'object') ? st.game.muse : {};
      var pet = (st.game && st.game.pet && typeof st.game.pet === 'object') ? st.game.pet : {};
      var hpCur = firstDefined(gm.hp, pl.hp, st.hp);
      var hpMax = firstDefined(gm.maxHp, pl.maxHp, st.maxHp);
      var mpCur = firstDefined(gm.mp, pl.mp, st.mp);
      var mpMax = firstDefined(gm.maxMp, pl.maxMp, st.maxMp);
      var petTxt = (pet.hp != null) ? (pet.hp + '/' + (pet.maxHp != null ? pet.maxHp : '—')) : '—';
      var lcRes = (st.lastCommand && st.lastCommand.result && typeof st.lastCommand.result === 'object') ? st.lastCommand.result : {};
      var lcCfg = (lcRes.assist && lcRes.assist.cfg && typeof lcRes.assist.cfg === 'object') ? lcRes.assist.cfg : {};
      var assistVal = firstDefined(as.on, (st.assist && typeof st.assist === 'object') ? st.assist.on : null, st.assistOn);
      var dodgeVal = firstDefined(cfg.dodgeEnabled, as.dodgeEnabled, lcCfg.dodgeEnabled);

      var ageHtml = '';
      var seen = slot ? slot.lastSeenMs : (snap ? snap.lastSeenMs : null);
      if (seen) {
        var ageS = Math.max(0, Math.round((Date.now() - seen) / 1000));
        if (ageS > 45) ageHtml = '  <span class="stale">（更新 ' + ageS + '秒前）</span>';
        else ageHtml = '  <span class="k">（' + ageS + '秒前）</span>';
      }

      statEl.innerHTML =
        '<span class="k">HP:</span> ' + escHtml(fmtPair(hpCur, hpMax)) +
        '  <span class="k">MP:</span> ' + escHtml(fmtPair(mpCur, mpMax)) +
        '  <span class="k">pet:</span> ' + escHtml(petTxt) +
        '  <span class="k">assist:</span> ' + fmtBool(assistVal) +
        '  <span class="k">dodge:</span> ' + fmtBool(dodgeVal) + ageHtml;
    } catch (e) {
      statEl.textContent = 'HP: —  MP: —  pet: —  assist: —  dodge: —';
    }
  }
  function pollStatus(){
    fetch('/chat/status')
      .then(function(r){ return r.json(); })
      .then(renderStatus)
      .catch(function(){});
  }
  function showNote(text){
    noteEl.textContent = text;
    if (noteTimer) clearTimeout(noteTimer);
    noteTimer = setTimeout(function(){ noteEl.textContent = ''; }, 5000);
  }
  function sendControl(payload){
    for (var i = 0; i < btns.length; i++) btns[i].disabled = true;
    showNote('送信中…');
    fetch('/chat/control', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload)
    })
      .then(function(r){ return r.json(); })
      .then(function(d){
        if (d && d.ok) showNote('ok');
        else showNote('err: ' + ((d && d.error) || 'unknown'));
      })
      .catch(function(){ showNote('err: network'); })
      .then(function(){
        for (var i = 0; i < btns.length; i++) btns[i].disabled = false;
        setTimeout(pollStatus, 1000);
      });
  }
  for (var i = 0; i < btns.length; i++){
    btns[i].onclick = function(){
      var act = this.getAttribute('data-act');
      if (act === 'assistOn') sendControl({action: 'assistOn'});
      else if (act === 'assistOff') sendControl({action: 'assistOff'});
      else if (act === 'dodgeOn') sendControl({action: 'setConfig', args: {dodgeEnabled: 1}});
      else if (act === 'dodgeOff') sendControl({action: 'setConfig', args: {dodgeEnabled: 0}});
    };
  }
  setInterval(pollStatus, 3000);
  pollStatus();
})();
</script></body></html>
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "GrimeageRelay/" + VERSION
    protocol_version = "HTTP/1.1"

    # Quieten default logging to stderr lines we control.
    def log_message(self, fmt, *args):
        sys.stderr.write("relay: %s - %s\n" % (self.address_string(), fmt % args))

    # -- helpers ----------------------------------------------------------
    def _send_json(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _send_empty(self, code):
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send_bytes(self, code, data, content_type, extra_headers=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _read_raw_body(self, max_bytes):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if length <= 0 or length > max_bytes:
            return None
        return self.rfile.read(length)

    def _authed(self):
        provided = self.headers.get("X-Relay-Key", "")
        return hmac.compare_digest(provided, self.server.relay_key)

    def _read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if length <= 0 or length > MAX_BODY:
            return None
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None

    # -- routing ----------------------------------------------------------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)

        if path == "/health":
            self._send_json(200, {"ok": True, "version": VERSION})
            return
        # v3: chat viewer (unauthenticated like /health; reachable only on
        # the LAN / Tailscale network the relay is bound to).
        if path == "/chat":
            data = CHAT_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
            return
        if path == "/chat/status":
            self._send_json(200, self.server.store.status_snapshot())
            return
        if path == "/chat/settings":
            snap = self.server.store.status_snapshot()
            self._send_json(200, collect_chat_settings(snap))
            return
        if path == "/chat/feed":
            try:
                after = int(query.get("after", ["0"])[0])
            except ValueError:
                after = 0
            self._send_json(200, {"items": self.server.store.chat_after(after)})
            return
        if not (path.startswith("/ext/") or path.startswith("/agent/")):
            self._send_json(404, {"error": "not found"})
            return
        if not self._authed():
            self._send_json(403, {"error": "forbidden"})
            return

        store = self.server.store
        if path == "/ext/poll":
            who = (query.get("who", [""])[0] or "").strip()
            raw_targets = (query.get("targets", [""])[0] or "")
            targets = [t for t in raw_targets.split(",") if t.strip()]
            cmd = store.pop_command(parse_wait(query), who, targets)
            if cmd is None:
                self._send_empty(204)
            else:
                self._send_json(200, cmd)
        elif path == "/agent/events":
            try:
                after = int(query.get("after", ["0"])[0])
            except ValueError:
                after = 0
            char = (query.get("char", [""])[0] or "").strip()
            events = store.events_after(after, parse_wait(query), char)
            self._send_json(200, {"events": events})
        elif path == "/agent/status":
            self._send_json(200, store.status_snapshot())
        elif path == "/agent/wake":
            target = query.get("target", ["surface"])[0]
            item, depth = store.wake_peek(target)
            self._send_json(200, {"item": item, "depth": depth})
        elif path == "/agent/screen/wanted":
            char = (query.get("char", [""])[0] or "").strip().lower()
            if char not in CHARACTERS:
                self._send_json(400, {"error": "unknown char"})
                return
            self._send_json(200, {"char": char,
                                  "wanted": store.screen_wanted(char)})
        elif path == "/agent/screen":
            char = (query.get("char", [""])[0] or "").strip().lower()
            if char not in CHARACTERS:
                self._send_json(400, {"error": "unknown char"})
                return
            frame = store.screen_get(char)
            if frame is None:
                self._send_json(404, {"error": "no frame yet"})
                return
            etag = '"%d"' % frame["seq"]
            if (self.headers.get("If-None-Match") or "") == etag:
                self._send_empty(304)
                return
            self._send_bytes(200, frame["data"], "image/jpeg", {
                "ETag": etag,
                "X-Captured-At": str(frame["at_ms"]),
                "X-Frame-Seq": str(frame["seq"]),
                "Cache-Control": "no-store",
            })
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)

        # v3: draft translation helper (unauthenticated; see /chat note).
        # Queues a 'translateDraft' command for the muse page; the
        # extension translates in-page and the result returns with the
        # next status payload's lastCommand.
        if path == "/chat/draft":
            body = self._read_json_body()
            text = ""
            if isinstance(body, dict):
                text = str(body.get("text") or "").strip()
            if not text:
                self._send_json(400, {"error": "empty text"})
                return
            store = self.server.store
            cmd_id = "draft-%d" % int(time.time() * 1000)
            store.push_command({
                "id": cmd_id,
                "action": "translateDraft",
                "args": {"text": text, "reqId": cmd_id},
                "target": "muse",
            })  # returns (depth, deduped); a duplicate draft id is harmless
            res = store.wait_result(cmd_id, 25)
            if isinstance(res, dict) and res.get("en"):
                self._send_json(200, {"en": res["en"]})
            elif isinstance(res, dict):
                self._send_json(200, {"error": res.get("error") or "no result"})
            else:
                self._send_json(200, {"error": "timeout"})
            return

        if path == "/chat/control":
            body = self._read_json_body()
            action = body.get("action") if isinstance(body, dict) else None
            if action not in ("assistOn", "assistOff", "setConfig", "ptAssist", "farmMode", "enterWorld", "leaveWorld"):
                self._send_json(400, {"error": "not allowed"})
                return
            args = body.get("args")
            if not isinstance(args, dict):
                args = {}
            # v4.9: monitor per-character control. args.char selects the
            # target character (default muse for backward compat);
            # ptAssist {char, enabled, inviterFilter} is translated to
            # the extension's ptAssist {from} / {off:1} form.
            target = str(args.pop("char", "") or "muse").strip().lower()
            if target not in [c.lower() for c in CHARACTERS]:
                self._send_json(400, {"error": "unknown char"})
                return
            if action == "ptAssist":
                enabled = args.pop("enabled", 0)
                inviter = str(args.pop("inviterFilter", "") or "").strip()
                args = {"from": inviter or "muse"} if enabled else {"off": 1}
            store = self.server.store
            cmd_id = "panel-%d" % int(time.time() * 1000)
            try:
                store.push_command({
                    "id": cmd_id,
                    "action": action,
                    "args": args,
                    "target": target,
                })
            except ValueError as e:
                self._send_json(400, {"error": str(e)})
                return
            res = store.wait_result(cmd_id, 35 if action in ("farmMode", "leaveWorld", "enterWorld") else 6)
            if isinstance(res, dict):
                self._send_json(200, {"ok": True, "result": res})
            else:
                self._send_json(200, {"error": "timeout"})
            return
        if path == "/chat/settings":
            body = self._read_json_body()
            if not isinstance(body, dict):
                self._send_json(400, {"error": "expected JSON object"})
                return
            char = str(body.get("char") or "").strip()
            mode = str(body.get("mode") or "").strip()
            patch = body.get("patch")
            if char.lower() not in [c.lower() for c in CHARACTERS]:
                self._send_json(400, {"error": "unknown char"})
                return
            if mode not in ("slots", "field", "dungeon"):
                self._send_json(400, {"error": "invalid mode"})
                return
            if not isinstance(patch, dict) or not patch:
                self._send_json(400, {"error": "patch object required"})
                return
            store = self.server.store
            cmd_id = "panel-%d" % int(time.time() * 1000)
            try:
                store.push_command({
                    "id": cmd_id,
                    "action": "setProfileConfig",
                    "args": {"char": char, "mode": mode, "patch": patch},
                    "target": char.lower(),
                })
            except ValueError as e:
                self._send_json(400, {"error": str(e)})
                return
            res = store.wait_result(cmd_id, 6)
            if isinstance(res, dict):
                self._send_json(200, {"ok": True, "result": res})
            else:
                self._send_json(200, {"error": "timeout"})
            return
        if not (path.startswith("/ext/") or path.startswith("/agent/")):
            self._send_json(404, {"error": "not found"})
            return
        if not self._authed():
            self._send_json(403, {"error": "forbidden"})
            return

        store = self.server.store
        if path == "/agent/command":
            body = self._read_json_body()
            if not isinstance(body, dict) or "action" not in body:
                self._send_json(400, {"error": "expected JSON object with an 'action' field"})
                return
            cmd = {
                "id": body.get("id"),
                "action": body.get("action"),
                "args": body.get("args") or {},
                "target": body.get("target"),
            }
            try:
                depth, deduped = store.push_command(cmd)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"queued": depth, "deduped": deduped})
        elif path == "/ext/event":
            body = self._read_json_body()
            if body is None:
                self._send_json(400, {"error": "expected a JSON body"})
                return
            entry = store.add_event(body)
            self._send_json(200, {"seq": entry["seq"]})
        elif path == "/agent/roster":
            # v4.4: character-select snapshot from the extension. Same
            # X-Relay-Key auth as every other /agent/* route (checked
            # above, before this dispatch).
            body = self._read_json_body()
            if (not isinstance(body, dict)
                    or not isinstance(body.get("characters"), list)):
                self._send_json(400, {"error": "expected JSON object with "
                                      "a 'characters' list"})
                return
            stored = store.add_roster(body)
            self._send_json(200, {"ok": True, "stored": stored})
        elif path == "/agent/wake":
            body = self._read_json_body()
            text = ""
            target = "surface"
            if isinstance(body, dict):
                text = str(body.get("text") or "").strip()
                target = body.get("target") or "surface"
            if not text:
                self._send_json(400, {"error": "empty text"})
                return
            item, depth = store.wake_push(text, target)
            self._send_json(200, {"ok": True, "id": item["id"],
                                  "depth": depth})
        elif path == "/agent/wake/ack":
            body = self._read_json_body()
            item_id = ""
            if isinstance(body, dict):
                item_id = str(body.get("id") or "")
            removed = store.wake_ack(item_id) if item_id else False
            self._send_json(200, {"ok": removed})
        elif path == "/agent/screen":
            char = (query.get("char", [""])[0] or "").strip().lower()
            if char not in CHARACTERS:
                self._send_json(400, {"error": "unknown char"})
                return
            data = self._read_raw_body(SCREEN_MAX_BYTES)
            if not data:
                self._send_json(400, {"error": "empty or oversized frame"})
                return
            seq = store.screen_put(char, data)
            self._send_json(200, {"ok": True, "seq": seq})
        else:
            self._send_json(404, {"error": "not found"})


def main(argv=None):
    parser = argparse.ArgumentParser(description="Grimeage Control relay server")
    parser.add_argument("--host", default="127.0.0.1",
                        help="bind address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765,
                        help="bind port (default 8765)")
    args = parser.parse_args(argv)

    # Under pythonw.exe there is no console: sys.stdout/stderr are None and
    # the first print() would kill the server before it starts serving.
    # Redirect both to a log file next to this script in that case.
    if sys.stdout is None or sys.stderr is None:
        _log = open(os.path.join(HERE, "relay.log"), "a", buffering=1)
        if sys.stdout is None:
            sys.stdout = _log
        if sys.stderr is None:
            sys.stderr = _log

    key = load_or_create_key()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    server.relay_key = key
    server.store = Store()
    print("relay: v%s listening on http://%s:%d (key file: %s)"
          % (VERSION, args.host, args.port, KEY_PATH))
    print("relay: characters=%s" % ", ".join(CHARACTERS))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("relay: stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
