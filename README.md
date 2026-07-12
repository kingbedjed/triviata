# Triviata — family trivia nights, questions written by Claude

Family members secretly submit specialty topics; a headless Claude job
researches Wikipedia and writes a ramped question pack; the master proofreads
and rerolls; game night runs from a TV deck. Nobody writes questions.

## Architecture
```
            jeddoman.com/triviata (nginx, static)         ~/.config/triviata/config.json
            ┌──────────────────────────────────┐              (family passphrase, 0600)
 family ───►│ index.html  join · submit · who's-done
 phones     │             + master console (preview/reroll/lock)
 TV ───────►│ deck.html   splash → guess-the-submitter →       ~/.local/share/triviata/games/
            │             ramped Qs → reveal(+source) → scores   <CODE>.json  (sealed topics,
            └──────────────┬───────────────────┘                 pack, state)
                           │ /triviata/api/*  (nginx proxy)
            ┌──────────────▼───────────────────┐
            │ server/server.py  stdlib-only     │ 127.0.0.1:8006, systemd --user
            │ create/submit/status/generate/    │ state: collecting → generating
            │ pack/reroll/lock                  │        → ready → locked
            └──────────────┬───────────────────┘
                           │ background thread spawns
            ┌──────────────▼───────────────────┐
            │ generator/generate.py             │ headless `claude -p` + WebFetch
            │ Wikipedia research → pack JSON    │ schema/ramp validation,
            │ --reroll ROUND Q for one question │ self-repair retry
            └──────────────────────────────────┘
```
- **Auth**: family passphrase gates create/submit/status (players see WHO
  sealed, never WHAT); per-game 6-digit master PIN gates pack/reroll/lock/deck.
- **Scores/position**: deck localStorage — survives reloads, never on the server.
- **No dependencies**: stdlib Python server, vanilla-JS pages, claude CLI.

## Ops
- Service: `systemctl --user {status,restart} triviata` (auto-starts on boot).
- Passphrase: `~/.config/triviata/config.json`.
- Generation is per-round on a serial in-process queue (submissions enqueue
  immediately; crash recovery re-enqueues at boot; PENDING set dedupes).
- Test hook: `TRIVIATA_STUB_PACK=<pack.json>` in `~/.config/triviata/env`
  makes generation instant (used by the e2e tests); remove for real runs.
- Pack quality knobs live in `generator/prompt.md`.

## A game, start to finish
1. Anyone creates a game (passphrase only, no roster) → gets 4-letter code
   (share) + master PIN (keep).
2. Family joins with code+passphrase, types their own name, seals 1-2 topics.
3. Questions generate AUTOMATICALLY as each topic arrives (one ~90s Claude job
   per round, serial queue) — by game night they're long done. Master console
   shows live progress ("3/5 rounds ready"), lets the master proofread and
   reroll all week, then Lock 🔒 (shuffles round order).
4. TV: deck.html → code+PIN → **sort everyone into teams** (submitted names
   appear as chips; walk-ins who didn't submit can be added; teams renameable)
   → play. Scoring is per team; each round opens with a team guess-the-
   submitter bonus (+1). Space/Enter advances; answer cards carry accepted
   alternates + the Wikipedia source link. Teams/scores/position persist in
   the TV browser.
