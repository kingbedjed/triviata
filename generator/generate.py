#!/usr/bin/env python3
"""Triviata pack generator — runs a headless Claude job and validates the pack.

Usage: generate.py <game.json> [out.json]
game.json: {"config": {"questions_per_round": 4},
            "topics": [{"submitter": "Dana", "topic": "opera"}, ...]}

This is the exact path the server will use (spawned on the master's Generate
click), so the prototype and production share one code path.
"""
import json
import re
import subprocess
import sys
import pathlib

HERE = pathlib.Path(__file__).parent


CATEGORIES = {"Sports", "Music", "Film & TV", "History", "Science & Nature",
              "Geography & Places", "Food & Drink", "Arts & Books",
              "Pop Culture", "Odds & Ends"}


def n_questions(game):
    return int(game.get("config", {}).get("questions_per_topic", 2))


def build_prompt(game):
    tpl = (HERE / "prompt.md").read_text()
    topics = "\n".join(f"- {t['submitter']} → {t['topic']}" for t in game["topics"])
    return tpl.replace("{TOPICS}", topics).replace("{N_QUESTIONS}", str(n_questions(game)))


def run_claude(prompt):
    r = subprocess.run(
        ["claude", "-p", prompt, "--allowedTools", "WebFetch,WebSearch"],
        capture_output=True, text=True, timeout=900)
    if r.returncode != 0:
        raise RuntimeError(f"claude exited {r.returncode}: {r.stderr[:400]}")
    return r.stdout.strip()


def parse_pack(text):
    # tolerate a stray fence or preamble: grab the outermost JSON object
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("no JSON object in output")
    return json.loads(m.group(0))


def validate(pack, game):
    errs = []
    n = n_questions(game)
    rounds = pack.get("rounds")
    if not isinstance(rounds, list) or len(rounds) != len(game["topics"]):
        errs.append(f"expected {len(game['topics'])} rounds")
        return errs
    submitted = {t["submitter"] for t in game["topics"]}
    for i, rd in enumerate(rounds):
        where = f"round {i+1} ({rd.get('topic', '?')})"
        if rd.get("submitter") not in submitted:
            errs.append(f"{where}: unknown submitter")
        if rd.get("category") not in CATEGORIES:
            errs.append(f"{where}: category must be one of the palette entries")
        qs = rd.get("questions", [])
        if len(qs) != n:
            errs.append(f"{where}: {len(qs)} questions, wanted {n}")
        mc = 0
        for j, q in enumerate(qs):
            w = f"{where} q{j+1}"
            for field in ("q", "answer", "source_url", "difficulty", "type"):
                if field not in q:
                    errs.append(f"{w}: missing {field}")
            if q.get("type") == "mc":
                mc += 1
                ch = q.get("choices", [])
                if not (3 <= len(ch) <= 5):
                    errs.append(f"{w}: mc needs 3-5 choices")
                elif q.get("answer") not in ch:
                    errs.append(f"{w}: answer not among choices")
            if not str(q.get("source_url", "")).startswith("https://en.wikipedia.org/wiki/"):
                errs.append(f"{w}: source_url not an en.wikipedia article")
            d = q.get("difficulty")
            if not (isinstance(d, int) and 1 <= d <= 5):
                errs.append(f"{w}: bad difficulty")
            if isinstance(q.get("answer"), str) and q.get("q") and \
               q["answer"].lower() in q["q"].lower() and len(q["answer"]) > 3:
                errs.append(f"{w}: answer appears in question text")
        if mc > 1:
            errs.append(f"{where}: {mc} multiple-choice questions (max 1)")
        # spread: with 2+ questions per topic, want one gettable and one hard
        if len(qs) >= 2 and all(isinstance(q.get("difficulty"), int) for q in qs):
            ds = [q["difficulty"] for q in qs]
            if min(ds) > 2 or max(ds) < 4:
                errs.append(f"{where}: need one easy (<=2) and one hard (>=4) question")
    return errs


REROLL_TPL = """You wrote a trivia pack. ONE question needs replacing.

Round topic: {SCOPED} (submitted as "{TOPIC}")
The question being replaced (difficulty {DIFF}, keep the same difficulty level):
{OLDQ}

Other questions in this round — do NOT overlap with their facts:
{OTHERS}

Research the topic's English Wikipedia article(s) with WebFetch and write ONE
replacement question about a DIFFERENT fact — do not reuse the replaced
question's fact, answer, or a rephrasing of it. Same craft rules: read-aloud friendly, unambiguous single
answer, alternates for adjudication, answer verifiable on the page you cite,
fun over dry. Difficulty {DIFF} on a 1-5 scale.

Print ONLY a JSON object for the single question:
{{"q": "...", "type": "open" or "mc", "choices": [...] (mc only),
  "answer": "...", "alternates": [...], "source_url": "https://en.wikipedia.org/wiki/...",
  "difficulty": {DIFF}, "why_fun": "..."}}"""


def reroll(pack_path, ri, qi):
    pack = json.loads(pack_path.read_text())
    rd = pack["rounds"][ri]
    old = rd["questions"][qi]
    others = "\n".join(f"- {q['q']} -> {q['answer']}"
                        for k, q in enumerate(rd["questions"]) if k != qi)
    prompt = REROLL_TPL.format(SCOPED=rd["scoped"], TOPIC=rd["topic"],
                               DIFF=old.get("difficulty", 3),
                               OLDQ=f"{old['q']} -> {old['answer']}",
                               OTHERS=others)
    for attempt in (1, 2):
        try:
            q = parse_pack(run_claude(prompt))
            assert q.get("q") and q.get("answer") and                 str(q.get("source_url", "")).startswith("https://en.wikipedia.org/wiki/")
            q.pop("_rerolling", None)
            rd["questions"][qi] = q
            pack_path.write_text(json.dumps(pack, indent=1))
            return 0
        except Exception as e:
            print(f"  reroll attempt {attempt} failed: {e}", file=sys.stderr)
            prompt += "\n\nREMINDER: output ONLY the single-question JSON object."
    return 1


def main():
    if "--reroll" in sys.argv:
        i = sys.argv.index("--reroll")
        return reroll(pathlib.Path(sys.argv[2]),
                      int(sys.argv[i + 1]), int(sys.argv[i + 2]))
    game = json.loads(pathlib.Path(sys.argv[1]).read_text())
    out = pathlib.Path(sys.argv[2] if len(sys.argv) > 2 else "pack.json")
    prompt = build_prompt(game)
    for attempt in (1, 2):
        print(f"→ claude run (attempt {attempt})…", file=sys.stderr)
        text = run_claude(prompt)
        try:
            pack = parse_pack(text)
        except ValueError as e:
            print(f"  parse failed: {e}", file=sys.stderr)
            prompt += "\n\nREMINDER: output ONLY the JSON object."
            continue
        errs = validate(pack, game)
        if not errs:
            out.write_text(json.dumps(pack, indent=1))
            print(f"✓ pack valid → {out}", file=sys.stderr)
            return 0
        print("  validation errors:\n   - " + "\n   - ".join(errs), file=sys.stderr)
        prompt += ("\n\nYour previous output had these problems — fix ALL of them:\n- "
                   + "\n- ".join(errs))
    print("✗ gave up after 2 attempts", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
