#!/usr/bin/env python3
"""Triviata API — stdlib-only (no pip deps). Runs on 127.0.0.1:8006 behind nginx.

State machine per game: collecting -> generating -> ready -> locked
Auth: family passphrase (create/submit/status), per-game master PIN (everything else).
Storage: one JSON file per game in ~/.local/share/triviata/games/.
Generation: background thread runs generator/generate.py (headless claude).
"""
import json
import os
import pathlib
import random
import re
import string
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = pathlib.Path.home()
DATA = HOME / ".local/share/triviata/games"
CONF = HOME / ".config/triviata/config.json"
GENERATOR = pathlib.Path(__file__).parent.parent / "generator" / "generate.py"
DATA.mkdir(parents=True, exist_ok=True)
LOCK = threading.Lock()      # guards file writes
MUTATE = threading.Lock()    # guards load-modify-save sequences

def config():
    return json.loads(CONF.read_text())

def game_path(code):
    if not re.match(r"^[A-Z]{4}$", code or ""):
        raise ValueError("bad code")
    return DATA / f"{code}.json"

def load(code):
    return json.loads(game_path(code).read_text())

def save(game):
    with LOCK:
        game_path(game["code"]).write_text(json.dumps(game, indent=1))

NAME_RE = re.compile(r"^[A-Za-z0-9 _\-\.]{1,24}$")

# ---------------- per-round generation queue ---------------------------------
# One serial worker: each submitted topic becomes its own claude job (~1-2 min),
# run during the collection week instead of one big batch at the end.
import queue
JOBS = queue.Queue()
PENDING = set()          # keys with a job in flight (dedupe)

def rkey(name, topic):
    return f"{name}::{topic}"

def ensure_rounds(game):
    """Migrate legacy batch-pack games + keep rounds list in sync with topics."""
    if game.get("state") in ("generating", "ready", "failed"):   # legacy states
        game["state"] = "collecting"
    rounds = game.setdefault("rounds", [])
    if game.get("pack") and not rounds and game["state"] != "locked":   # legacy batch
        for rd in game["pack"]["rounds"]:
            if "submitter" not in rd:               # composed pack, not legacy
                break
            rounds.append({"key": rkey(rd["submitter"], rd["topic"]),
                           "submitter": rd["submitter"], "topic": rd["topic"],
                           "state": "ready", "round": rd})
        else:
            game.pop("pack", None)
    have = {r["key"] for r in rounds}
    want = {rkey(n, t): (n, t) for n, ts in game["topics"].items() for t in ts}
    game["rounds"] = [r for r in rounds if r["key"] in want]
    for k, (n, t) in want.items():
        if k not in have:
            game["rounds"].append({"key": k, "submitter": n, "topic": t,
                                   "state": "queued", "round": None})
    return game

def enqueue_missing(game):
    keys = []
    for r in game["rounds"]:
        if r["state"] in ("queued", "failed") and r["key"] not in PENDING:
            r["state"] = "queued"
            keys.append(r["key"])
            PENDING.add(r["key"])
    save(game)                                   # save FIRST -
    for k in keys:                               # - so the worker sees the round
        JOBS.put(("round", game["code"], k))

def compose_pack(game):
    """Accepted questions -> themed rounds (category-grouped, difficulty-ramped).

    The master's Accept flags are the curation: only accepted questions play.
    Falls back to ALL questions if nothing was accepted (small-game mode)."""
    per = int(game["config"].get("questions_per_round", 5))
    pool = []
    for r in game["rounds"]:
        if r["state"] != "ready":
            continue
        cat = r["round"].get("category") or "Odds & Ends"
        for q in r["round"]["questions"]:
            qq = dict(q)
            qq.pop("_rerolling", None)
            qq["submitter"] = r["submitter"]
            qq["topic"] = r["round"].get("scoped") or r["topic"]
            qq["category"] = cat
            pool.append(qq)
    accepted = [q for q in pool if q.get("_accepted")]
    if accepted:
        pool = accepted
    if not pool:
        return None
    by_cat = {}
    for q in pool:
        by_cat.setdefault(q["category"], []).append(q)
    # small categories fold into a grab bag
    grab = []
    for cat in list(by_cat):
        if len(by_cat[cat]) < max(3, per - 2):
            grab.extend(by_cat.pop(cat))
    if grab:
        by_cat.setdefault("Grab Bag", []).extend(grab)
    groups = []                       # one entry per category: list of chunks
    for cat, qs in by_cat.items():
        random.shuffle(qs)
        chunks = [qs[i:i + per] for i in range(0, len(qs), per)]
        if len(chunks) > 1 and len(chunks[-1]) < 3:   # tiny trailing chunk
            chunks[-2].extend(chunks.pop())
        groups.append((cat, chunks))
    random.shuffle(groups)            # category order varies night to night...
    rounds = []
    for cat, chunks in groups:        # ...but "Music I" always precedes "Music II"
        for i, chunk in enumerate(chunks):
            title = cat if len(chunks) == 1 else f"{cat} {['I','II','III','IV','V'][i]}"
            rounds.append({"title": title, "questions": chunk})
    # no orphan rounds: fold any round of <3 questions into the smallest other
    while len(rounds) > 1:
        small = min(rounds, key=lambda r: len(r["questions"]))
        if len(small["questions"]) >= 3:
            break
        rounds.remove(small)
        dest = min(rounds, key=lambda r: len(r["questions"]))
        dest["questions"].extend(small["questions"])
    for r in rounds:
        r["questions"].sort(key=lambda q: q.get("difficulty", 3))   # ramp
    return {"rounds": rounds}

def worker():
    while True:
        kind, code, key, *rest = JOBS.get()
        try:
            if kind == "round":
                do_round(code, key)
            elif kind == "reroll":
                do_reroll(code, key, rest[0])
        except Exception:
            pass
        finally:
            PENDING.discard(key)
            JOBS.task_done()

def do_round(code, key):
    with MUTATE:
        game = load(code)
        r = next((x for x in game["rounds"] if x["key"] == key), None)
        if not r or r["state"] == "ready":
            return
        r["state"] = "generating"
        save(game)
    gpath = DATA / f"{code}.{abs(hash(key))}.gen.json"
    ppath = DATA / f"{code}.{abs(hash(key))}.pack.json"
    gpath.write_text(json.dumps({"config": game["config"],
        "topics": [{"submitter": r["submitter"], "topic": r["topic"]}]}))
    stub = os.environ.get("TRIVIATA_STUB_PACK")
    if stub:
        rd = random.choice(json.loads(pathlib.Path(stub).read_text())["rounds"])
        rd = dict(rd, submitter=r["submitter"], topic=r["topic"])
        ok = True
    else:
        ok = subprocess.run(["python3", str(GENERATOR), str(gpath), str(ppath)],
                            capture_output=True, text=True, timeout=1200).returncode == 0
        rd = json.loads(ppath.read_text())["rounds"][0] if ok and ppath.exists() else None
    with MUTATE:
        game = load(code)
        r = next((x for x in game["rounds"] if x["key"] == key), None)
        if r:                               # topic may have been replaced meanwhile
            r["state"], r["round"] = ("ready", rd) if ok and rd else ("failed", None)
            save(game)
    for p in (gpath, ppath):
        p.unlink(missing_ok=True)

def do_reroll(code, key, qi):
    game = load(code)
    r = next((x for x in game["rounds"] if x["key"] == key), None)
    if not (r and r["state"] == "ready"):
        return
    if os.environ.get("TRIVIATA_STUB_PACK"):
        with MUTATE:
            game = load(code)
            r = next(x for x in game["rounds"] if x["key"] == key)
            q = r["round"]["questions"][qi]
            q["q"] = "[rerolled] " + q["q"]
            q.pop("_rerolling", None)
            q.pop("_accepted", None)
            save(game)
        return
    ppath = DATA / f"{code}.{abs(hash(key))}.reroll.json"
    ppath.write_text(json.dumps({"rounds": [r["round"]]}))
    ok = subprocess.run(["python3", str(GENERATOR), "/dev/null", str(ppath),
                         "--reroll", "0", str(qi)],
                        capture_output=True, text=True, timeout=600).returncode == 0
    with MUTATE:
        game = load(code)
        r = next((x for x in game["rounds"] if x["key"] == key), None)
        if r:
            if ok:
                r["round"] = json.loads(ppath.read_text())["rounds"][0]
            else:
                r["round"]["questions"][qi].pop("_rerolling", None)
            save(game)
    ppath.unlink(missing_ok=True)

threading.Thread(target=worker, daemon=True).start()

def recover():
    for f in DATA.glob("[A-Z][A-Z][A-Z][A-Z].json"):
        try:
            game = json.loads(f.read_text())
            dirty = False
            for r in game.get("rounds", []):
                if r["state"] == "generating":
                    r["state"] = "queued"
                    dirty = True
                if r["state"] == "queued" and r["key"] not in PENDING:
                    PENDING.add(r["key"])
                    JOBS.put(("round", game["code"], r["key"]))
            if dirty:
                save(game)
        except Exception:
            pass

recover()

# ---------------- HTTP -------------------------------------------------------
class H(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("cache-control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        try:
            n = int(self.headers.get("content-length", 0))
            return json.loads(self.rfile.read(n) or b"{}")
        except (ValueError, TypeError):
            return {}

    def log_message(self, *a):   # quiet; nginx logs access anyway
        pass

    def do_GET(self):
        from urllib.parse import urlparse, parse_qs
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path == "/api/status":
                g = self._auth_family(q)
                return self._send(200, {
                    "state": g["state"], "config": g["config"],
                    "submitted": sorted(g["topics"].keys())})
            if u.path == "/api/pack":
                g = self._auth_master(q)
                with MUTATE:
                    g = load(g["code"])          # fresh under the lock
                    before = json.dumps(g, sort_keys=True)
                    ensure_rounds(g)
                    if g["state"] != "locked":
                        enqueue_missing(g)       # saves; kicks orphaned rounds
                    elif json.dumps(g, sort_keys=True) != before:
                        save(g)                  # persist pure migration
                return self._send(200, {"state": g["state"], "config": g["config"],
                                        "submitted": sorted(g["topics"].keys()),
                                        "rounds": [{"key": r["key"], "submitter": r["submitter"],
                                                    "topic": r["topic"], "state": r["state"],
                                                    "round": r["round"]} for r in g["rounds"]],
                                        "pack": g.get("pack") if g["state"] == "locked" else None})
            return self._send(404, {"err": "no route"})
        except PermissionError as e:
            return self._send(403, {"err": str(e)})
        except (ValueError, FileNotFoundError):
            return self._send(400, {"err": "bad or unknown game"})

    def do_POST(self):
        b = self._body()
        try:
            MUTATE.acquire()
            if self.path == "/api/create":
                if b.get("passphrase") != config()["passphrase"]:
                    raise PermissionError("wrong passphrase")
                npq = max(3, min(8, int(b.get("questions_per_round", 5))))
                nrounds = max(2, min(12, int(b.get("rounds", 6))))
                nper = max(1, min(3, int(b.get("questions_per_topic", 2))))
                code = "".join(random.choices(string.ascii_uppercase, k=4))
                pin = "".join(random.choices(string.digits, k=6))
                game = {"code": code, "pin": pin,
                        "config": {"questions_per_round": npq, "rounds": nrounds,
                                   "questions_per_topic": nper},
                        "topics": {}, "state": "collecting"}
                save(game)
                return self._send(200, {"code": code, "master_pin": pin})

            if self.path == "/api/submit":
                g = self._auth_family(b)
                if g["state"] != "collecting":
                    raise ValueError("topics are closed for this game")
                name = (b.get("name") or "").strip()
                if not NAME_RE.match(name):
                    raise ValueError("that name won't fit on a scoreboard")
                topics = [t.strip() for t in b.get("topics", [])
                          if isinstance(t, str) and 2 <= len(t.strip()) <= 120]
                if not (1 <= len(topics) <= 2):
                    raise ValueError("submit 1-2 topics")
                g["topics"][name] = topics
                ensure_rounds(g)
                enqueue_missing(g)
                return self._send(200, {"ok": True})

            if self.path == "/api/generate":
                g = self._auth_master(b)
                if not g["topics"]:
                    raise ValueError("no topics submitted yet")
                ensure_rounds(g)
                enqueue_missing(g)
                return self._send(200, {"ok": True})

            if self.path == "/api/reroll":
                g = self._auth_master(b)
                if g["state"] == "locked":
                    raise ValueError("pack is locked")
                key, qi = str(b["key"]), int(b["q"])
                r = next((x for x in g["rounds"] if x["key"] == key), None)
                if not (r and r["state"] == "ready"):
                    raise ValueError("that round isn't ready")
                r["round"]["questions"][qi]["_rerolling"] = True
                save(g)
                JOBS.put(("reroll", g["code"], key, qi))
                return self._send(200, {"ok": True})

            if self.path == "/api/accept":
                g = self._auth_master(b)
                if g["state"] == "locked":
                    raise ValueError("pack is locked")
                key, qi = str(b["key"]), int(b["q"])
                r = next((x for x in g["rounds"] if x["key"] == key), None)
                if not (r and r["state"] == "ready"):
                    raise ValueError("that round isn't ready")
                q = r["round"]["questions"][qi]
                if b.get("accepted", True):
                    q["_accepted"] = True
                else:
                    q.pop("_accepted", None)
                save(g)
                return self._send(200, {"ok": True})

            if self.path == "/api/lock":
                g = self._auth_master(b)
                ensure_rounds(g)
                not_ready = [r for r in g["rounds"] if r["state"] not in ("ready",)]
                if not_ready:
                    raise ValueError(f"{len(not_ready)} topic(s) still generating")
                pack = compose_pack(g)
                if not pack or len(pack["rounds"]) < 2:
                    raise ValueError("not enough questions to build a night — accept more")
                g["pack"] = pack
                g["state"] = "locked"
                save(g)
                return self._send(200, {"ok": True, "rounds": len(pack["rounds"])})

            if self.path == "/api/unlock":
                g = self._auth_master(b)
                if g["state"] != "locked":
                    raise ValueError("not locked")
                g["state"] = "collecting"
                g.pop("pack", None)
                save(g)
                return self._send(200, {"ok": True})

            return self._send(404, {"err": "no route"})
        except PermissionError as e:
            return self._send(403, {"err": str(e)})
        except (ValueError, KeyError, IndexError, FileNotFoundError) as e:
            return self._send(400, {"err": str(e) or "bad request"})
        finally:
            if MUTATE.locked():
                try: MUTATE.release()
                except RuntimeError: pass

    def _auth_family(self, src):
        if src.get("passphrase") != config()["passphrase"]:
            raise PermissionError("wrong passphrase")
        return load((src.get("code") or "").upper())

    def _auth_master(self, src):
        g = load((src.get("code") or "").upper())
        if src.get("master_pin") != g["pin"]:
            raise PermissionError("wrong master PIN")
        return g


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 8006), H).serve_forever()
