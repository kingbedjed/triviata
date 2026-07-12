# Triviata — family trivia nights, questions written by Claude

*Scoped 2026-07-11 across three grilling rounds. Family-only, forever.*

## The one-sentence pitch
Family members secretly submit their specialty topics; Claude researches
Wikipedia and writes a ramped question pack; the master proofreads, then runs
game night from a beautiful deck with scoreboard — nobody spends an evening
writing questions.

## Decisions locked (from scoping)
| Question | Decision |
|---|---|
| Play model | Master's screen only — deck + reveal, players answer out loud/paper |
| AI engine | This Claude account, headless on the server (personal use) |
| Secrecy | Secret from **players**; master gets **full preview** (revised from "everyone" by the safety-net answer) |
| Audience | Family-only. No accounts, no payments, no SEO |
| Specialists | Everyone plays everything; rounds **ramp easy → brutal** so the specialist gets their flex at the end |
| Format | Master-configurable per game: questions/round, MC vs open ratio, round order |
| Running it | Deck + built-in tap scoreboard; every answer card shows accepted alternates + the Wikipedia source link (dispute-killer) |
| Generation trigger | Master pushes **Generate** on the site; server queues a headless Claude job (~minutes) |
| Access | One shared family passphrase for submitting; per-game **master PIN** for preview/deck |
| Topics | 1–2 per person; AI auto-scopes vague/thin topics, notes scoping on answer cards *(defaulted — unanswered)* |
| Attribution | **Guess-the-submitter bonus**: round opens with topic only, players bet on whose it is, then reveal |
| Safety net | Full master preview with per-question **reroll** before the night + skip button during it |

## Architecture (fits the house style)
```
 family phones                     master
   │ submit page                     │ create game / preview / deck
   ▼                                 ▼
 static frontend  (nginx, jeddoman.com/triviata — client-side rendering)
   │ JSON fetch/POST
   ▼
 tiny local API  (FastAPI on 127.0.0.1:80xx behind nginx, budget-tracker precedent)
   • games as JSON files in ~/.local/share/triviata/games/<code>.json
   • endpoints: create, submit-topic, status (names-done only), generate,
     pack (master PIN), reroll-question
   ▼
 generation worker (on Generate: spawns `claude -p` headless — THIS account)
   • researches each topic via Wikipedia, auto-scopes coverage
   • writes pack JSON: rounds[{topic, scoped, submitter, questions[
       {q, answer, alternates[], source_url, difficulty 1-5, type mc|open}]}]
   • ramped difficulty; obeys game config knobs; schema-validated before save
```
Wimpy-server check: static frontend + file-backed micro-API + local CLI job.
No cloud, no keys in browsers, no per-question cost beyond this account.

## Game-night flow
1. Master creates game → gets game code (group chat) + master PIN (keeps).
2. Family opens link, enters passphrase + name, submits 1–2 topics. Status
   page shows *who* has submitted (never *what*).
3. Master hits Generate → Claude writes the pack → master previews, rerolls
   any duds, locks it.
4. Trivia night: deck on the TV. Each round: topic splash → guess-the-
   submitter bets → reveal submitter → 5-ish ramped questions with tap-to-
   reveal answers (alternates + source link) → scoreboard updates.

## Build phases
1. **API + submit flow** — create/submit/status, passphrase, file storage.
2. **Generation** — prompt + Wikipedia research + schema validation + queue;
   the quality bar lives here (ramping, alternates, source URLs, scoping).
3. **Master console** — preview, reroll, lock; then the deck: splash/guess/
   questions/reveal/scoreboard, TV-sized type.
4. **Dress rehearsal** — one fake game end-to-end, fix what the rehearsal
   exposes, then a real family night.

## Open items (small)
- Name: "Triviata" (opera pun for grandma) — veto welcome.
- Master PIN vs. "creator's browser remembers" — PIN chosen for TV-browser use.
- Rerolls run as mini Claude jobs; batch them if masters reroll a lot.
