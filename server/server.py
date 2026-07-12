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
LOCK = threading.Lock()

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

# ---------------- generation worker ------------------------------------------
def run_generation(code):
    game = load(code)
    try:
        gin = {"config": game["config"],
               "topics": [{"submitter": n, "topic": t}
                          for n, ts in game["topics"].items() for t in ts]}
        random.shuffle(gin["topics"])
        gpath = DATA / f"{code}.gen.json"
        ppath = DATA / f"{code}.pack.json"
        gpath.write_text(json.dumps(gin))
        stub = os.environ.get("TRIVIATA_STUB_PACK")   # test hook: skip claude
        if stub:
            ppath.write_text(pathlib.Path(stub).read_text())
            rc = 0
        else:
            rc = subprocess.run(
                ["python3", str(GENERATOR), str(gpath), str(ppath)],
                capture_output=True, text=True, timeout=1800).returncode
        game = load(code)
        if rc == 0 and ppath.exists():
            game["pack"] = json.loads(ppath.read_text())
            game["state"] = "ready"
        else:
            game["state"] = "failed"
        save(game)
    except Exception:
        game = load(code)
        game["state"] = "failed"
        save(game)

def run_reroll(code, ri, qi):
    game = load(code)
    try:
        ppath = DATA / f"{code}.pack.json"
        gpath = DATA / f"{code}.gen.json"
        ppath.write_text(json.dumps(game["pack"]))
        if os.environ.get("TRIVIATA_STUB_PACK"):
            game = load(code)
            q = game["pack"]["rounds"][ri]["questions"][qi]
            q["q"] = "[rerolled] " + q["q"]
            q.pop("_rerolling", None)
            game["state"] = "ready"
            save(game)
            return
        rc = subprocess.run(
            ["python3", str(GENERATOR), str(gpath), str(ppath),
             "--reroll", str(ri), str(qi)],
            capture_output=True, text=True, timeout=600).returncode
        game = load(code)
        if rc == 0:
            game["pack"] = json.loads(ppath.read_text())
        else:
            game["pack"]["rounds"][ri]["questions"][qi].pop("_rerolling", None)
        game["state"] = "ready"
        save(game)
    except Exception:
        game = load(code)
        game["state"] = "ready"
        save(game)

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
                    "players": [{"name": p, "submitted": p in g["topics"]}
                                for p in g["players"]]})
            if u.path == "/api/pack":
                g = self._auth_master(q)
                return self._send(200, {"state": g["state"], "config": g["config"],
                                        "players": g["players"],
                                        "pack": g.get("pack")})
            return self._send(404, {"err": "no route"})
        except PermissionError as e:
            return self._send(403, {"err": str(e)})
        except (ValueError, FileNotFoundError):
            return self._send(400, {"err": "bad or unknown game"})

    def do_POST(self):
        b = self._body()
        try:
            if self.path == "/api/create":
                if b.get("passphrase") != config()["passphrase"]:
                    raise PermissionError("wrong passphrase")
                players = [p.strip() for p in b.get("players", []) if NAME_RE.match(p.strip())]
                if not (2 <= len(players) <= 12):
                    raise ValueError("2-12 players")
                npq = max(3, min(8, int(b.get("questions_per_round", 5))))
                code = "".join(random.choices(string.ascii_uppercase, k=4))
                pin = "".join(random.choices(string.digits, k=6))
                game = {"code": code, "pin": pin, "players": players,
                        "config": {"questions_per_round": npq},
                        "topics": {}, "state": "collecting"}
                save(game)
                return self._send(200, {"code": code, "master_pin": pin})

            if self.path == "/api/submit":
                g = self._auth_family(b)
                if g["state"] != "collecting":
                    raise ValueError("topics are closed for this game")
                name = (b.get("name") or "").strip()
                if name not in g["players"]:
                    raise PermissionError("name not on the roster")
                topics = [t.strip() for t in b.get("topics", [])
                          if isinstance(t, str) and 2 <= len(t.strip()) <= 120]
                if not (1 <= len(topics) <= 2):
                    raise ValueError("submit 1-2 topics")
                g["topics"][name] = topics
                save(g)
                return self._send(200, {"ok": True})

            if self.path == "/api/generate":
                g = self._auth_master(b)
                if g["state"] not in ("collecting", "failed"):
                    raise ValueError(f"can't generate from state {g['state']}")
                if not g["topics"]:
                    raise ValueError("no topics submitted yet")
                g["state"] = "generating"
                save(g)
                threading.Thread(target=run_generation, args=(g["code"],),
                                 daemon=True).start()
                return self._send(200, {"ok": True})

            if self.path == "/api/reroll":
                g = self._auth_master(b)
                if g["state"] != "ready":
                    raise ValueError("pack not editable")
                ri, qi = int(b["round"]), int(b["q"])
                g["pack"]["rounds"][ri]["questions"][qi]["_rerolling"] = True
                save(g)
                threading.Thread(target=run_reroll, args=(g["code"], ri, qi),
                                 daemon=True).start()
                return self._send(200, {"ok": True})

            if self.path == "/api/lock":
                g = self._auth_master(b)
                if g["state"] != "ready":
                    raise ValueError("nothing to lock")
                g["state"] = "locked"
                save(g)
                return self._send(200, {"ok": True})

            return self._send(404, {"err": "no route"})
        except PermissionError as e:
            return self._send(403, {"err": str(e)})
        except (ValueError, KeyError, IndexError, FileNotFoundError) as e:
            return self._send(400, {"err": str(e) or "bad request"})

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
