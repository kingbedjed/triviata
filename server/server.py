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
    game["rounds"] = [r for r in rounds
                      if r["key"] in want or r.get("submitter") == "House"]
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
            elif kind == "fill":
                do_fill(code, int(key))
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

def do_fill(code, n):
    ppath = DATA / f"{code}.fill.json"
    if os.environ.get("TRIVIATA_STUB_PACK"):
        stub = json.loads(pathlib.Path(os.environ["TRIVIATA_STUB_PACK"]).read_text())
        rds = []
        for i in range(n):
            base = dict(random.choice(stub["rounds"]))
            base["submitter"] = "House"
            base["questions"] = base["questions"][:1]
            rds.append(base)
        ok = True
    else:
        ok = subprocess.run(["python3", str(GENERATOR), "--fill", str(n), str(ppath)],
                            capture_output=True, text=True, timeout=1800).returncode == 0
        rds = json.loads(ppath.read_text())["rounds"] if ok and ppath.exists() else []
    with MUTATE:
        game = load(code)
        if game.get("_filling"):
            game.pop("_filling", None)
        if ok and rds:
            existing = {r["key"] for r in game["rounds"]}
            for rd in rds:
                key = rkey("House", rd["topic"])
                while key in existing:
                    key += " +"
                existing.add(key)
                game["rounds"].append({"key": key, "submitter": "House",
                                       "topic": rd["topic"], "state": "ready",
                                       "round": rd})
        save(game)
    ppath.unlink(missing_ok=True)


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


# ---------------- live game night --------------------------------------------
# Server-held state so three views stay in sync: host (master), TV, team phones.
# game["live"] = {"teams": {name: {}}, "pos": {"r","q","phase"},
#                 "answers": {"r:q": {team: {"text","auto","correct"}}}}
# phases: lobby -> splash -> answering -> revealed -> (scores) -> ... -> final

def norm_answer(t):
    t = re.sub(r"[^a-z0-9 ]+", " ", str(t).lower())
    t = re.sub(r"\s+", " ", t).strip()
    for art in ("the ", "a ", "an "):
        if t.startswith(art):
            t = t[len(art):]
    return t

def lev(a, b):
    if abs(len(a) - len(b)) > 2:
        return 99
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[-1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]

def auto_grade(q, text):
    guess = norm_answer(text)
    if not guess:
        return False
    targets = [norm_answer(q["answer"])] + [norm_answer(a) for a in q.get("alternates", [])]
    if q.get("type") == "mc":
        targets += [norm_answer(c) for c in q.get("choices", [])
                    if norm_answer(c) == norm_answer(q["answer"])]
        # accept the letter of the right choice too
        for i, c in enumerate(q.get("choices", [])):
            if norm_answer(c) == norm_answer(q["answer"]) and guess == "abcd"[i]:
                return True
    for t in targets:
        if not t:
            continue
        if guess == t:
            return True
        if t.isdigit() and guess.isdigit():
            continue                      # numbers must match exactly
        if len(t) > 4 and lev(guess, t) <= 2:
            return True                   # spelling slack for words
        # accept a uniquely-identifying last word ("monteverdi" for "claudio monteverdi")
        if len(t.split()) > 1 and guess == t.split()[-1] and len(guess) > 3:
            return True
    return False

def cur_question(game):
    pos = game["live"]["pos"]
    try:
        return game["pack"]["rounds"][pos["r"]]["questions"][pos["q"]]
    except (KeyError, IndexError):
        return None

def live_scores(game):
    sc = {t: 0 for t in game["live"]["teams"]}
    for slot in game["live"]["answers"].values():
        for team, a in slot.items():
            if a.get("correct") and team in sc:
                sc[team] += 1
    return sc

def public_state(game):
    lv = game["live"]
    pos = lv["pos"]
    rounds = game["pack"]["rounds"]
    out = {"phase": pos["phase"], "r": pos["r"], "q": pos["q"],
           "n_rounds": len(rounds), "teams": sorted(lv["teams"]),
           "scores": live_scores(game)}
    if pos["phase"] in ("splash", "answering", "revealed", "scores"):
        rd = rounds[pos["r"]] if pos["r"] < len(rounds) else None
        if rd:
            out["round_title"] = rd["title"]
            out["n_q"] = len(rd["questions"])
    if pos["phase"] in ("answering", "revealed"):
        q = cur_question(game)
        out["question"] = {"q": q["q"], "type": q.get("type"),
                           "choices": q.get("choices"), "difficulty": q.get("difficulty")}
        key = f'{pos["r"]}:{pos["q"]}'
        subs = lv["answers"].get(key, {})
        out["submitted"] = sorted(subs.keys())
        if pos["phase"] == "revealed":
            out["answer"] = q["answer"]
            out["alternates"] = q.get("alternates", [])
            out["source_url"] = q.get("source_url")
            out["by"] = {"submitter": q.get("submitter"), "topic": q.get("topic")}
            out["grades"] = {t: {"text": a["text"], "correct": bool(a.get("correct"))}
                             for t, a in subs.items()}
    return out

def master_state(game):
    out = public_state(game)
    q = cur_question(game)
    pos = game["live"]["pos"]
    if q and pos["phase"] in ("answering", "revealed"):
        out["master"] = {"answer": q["answer"], "alternates": q.get("alternates", []),
                         "source_url": q.get("source_url"), "why_fun": q.get("why_fun"),
                         "submitter": q.get("submitter"), "topic": q.get("topic")}
        key = f'{pos["r"]}:{pos["q"]}'
        out["answers"] = {t: {"text": a["text"], "auto": a.get("auto"),
                              "correct": bool(a.get("correct"))}
                          for t, a in game["live"]["answers"].get(key, {}).items()}
    return out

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
            if u.path == "/api/live/state":
                g = load((q.get("code") or "").upper())
                if not g.get("live"):
                    return self._send(200, {"phase": "off"})
                if q.get("master_pin"):
                    if q["master_pin"] != g["pin"]:
                        raise PermissionError("wrong master PIN")
                    return self._send(200, master_state(g))
                return self._send(200, public_state(g))

            if u.path == "/api/links":
                g = self._auth_master(q)
                from urllib.parse import quote
                frag = f"c={quote(g['code'])}&p={quote(config()['passphrase'])}"
                base = "https://jeddoman.com/triviata"
                return self._send(200, {
                    "submit": f"{base}/#{frag}",
                    "play": f"{base}/play.html#{frag}"})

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
                                        "filling": g.get("_filling"),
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

            if self.path == "/api/retopic":
                g = self._auth_master(b)
                if g["state"] == "locked":
                    raise ValueError("unlock first")
                key = str(b.get("key", ""))
                new = str(b.get("topic", "")).strip()
                if not (2 <= len(new) <= 120):
                    raise ValueError("topic must be 2-120 characters")
                r = next((x for x in g["rounds"] if x["key"] == key), None)
                if not r:
                    raise ValueError("unknown round")
                if r["state"] == "generating":
                    raise ValueError("wait for its current generation to finish")
                sub, old = r["submitter"], r["topic"]
                new_key = rkey(sub, new)
                if any(x["key"] == new_key for x in g["rounds"]):
                    raise ValueError("that exact topic already exists")
                if sub != "House":                       # keep topics dict in sync
                    ts = g["topics"].get(sub, [])
                    g["topics"][sub] = [new if t == old else t for t in ts]
                g["rounds"] = [x for x in g["rounds"] if x["key"] != key]
                g["rounds"].append({"key": new_key, "submitter": sub, "topic": new,
                                    "state": "queued", "round": None})
                save(g)
                PENDING.add(new_key)
                JOBS.put(("round", g["code"], new_key))
                return self._send(200, {"ok": True})

            if self.path == "/api/fill":
                g = self._auth_master(b)
                if g["state"] == "locked":
                    raise ValueError("unlock first")
                if g.get("_filling"):
                    raise ValueError("already generating house questions")
                target = int(g["config"].get("rounds", 6)) * int(g["config"].get("questions_per_round", 5))
                have = sum(len(r["round"]["questions"]) for r in g.get("rounds", [])
                           if r["state"] == "ready")
                n = max(1, min(10, int(b.get("n", target - have))))
                g["_filling"] = n
                save(g)
                JOBS.put(("fill", g["code"], str(n)))
                return self._send(200, {"ok": True, "n": n})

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

            if self.path == "/api/live/setup":
                g = self._auth_master(b)
                if g["state"] != "locked":
                    raise ValueError("lock the pack first")
                teams = [t.strip() for t in b.get("teams", [])
                         if NAME_RE.match(t.strip())]
                if len(set(teams)) < 2:
                    raise ValueError("need at least 2 team names")
                g["live"] = {"teams": {t: {} for t in dict.fromkeys(teams)},
                             "pos": {"r": 0, "q": 0, "phase": "splash"},
                             "answers": {}}
                save(g)
                return self._send(200, {"ok": True})

            if self.path == "/api/live/answer":
                g = self._auth_family(b)
                lv = g.get("live")
                team = str(b.get("team", "")).strip()
                if not lv or team not in lv["teams"]:
                    raise PermissionError("unknown team")
                if lv["pos"]["phase"] != "answering":
                    raise ValueError("answers are closed")
                text = str(b.get("text", ""))[:200].strip()
                if not text:
                    raise ValueError("empty answer")
                key = f'{lv["pos"]["r"]}:{lv["pos"]["q"]}'
                q = cur_question(g)
                lv["answers"].setdefault(key, {})[team] = {
                    "text": text, "auto": auto_grade(q, text),
                    "correct": auto_grade(q, text)}
                save(g)
                return self._send(200, {"ok": True})

            if self.path == "/api/live/grade":
                g = self._auth_master(b)
                lv = g["live"]
                key = f'{lv["pos"]["r"]}:{lv["pos"]["q"]}'
                team = str(b.get("team", ""))
                a = lv["answers"].get(key, {}).get(team)
                if not a:
                    raise ValueError("no answer from that team")
                a["correct"] = bool(b.get("correct"))
                save(g)
                return self._send(200, {"ok": True})

            if self.path == "/api/live/advance":
                g = self._auth_master(b)
                lv = g["live"]
                pos = lv["pos"]
                rounds = g["pack"]["rounds"]
                act = b.get("action")
                if act == "open":                 # splash/scores -> first/next question
                    pos["phase"] = "answering"
                elif act == "reveal":
                    pos["phase"] = "revealed"
                elif act == "next":
                    rd = rounds[pos["r"]]
                    if pos["q"] + 1 < len(rd["questions"]):
                        pos["q"] += 1
                        pos["phase"] = "answering"
                    else:
                        pos["phase"] = "scores"   # end-of-round scoreboard
                elif act == "next_round":
                    if pos["r"] + 1 < len(rounds):
                        pos["r"] += 1
                        pos["q"] = 0
                        pos["phase"] = "splash"
                    else:
                        pos["phase"] = "final"
                elif act == "back":               # undo one phase step
                    if pos["phase"] == "revealed":
                        pos["phase"] = "answering"
                    elif pos["phase"] == "scores":
                        pos["phase"] = "revealed"
                else:
                    raise ValueError("bad action")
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
