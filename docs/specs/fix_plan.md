# Fix Plan — Open Work

> **This file is the single source of truth for what to work on next, and it holds open
> work only.** Read it top to bottom, then continue at the first unchecked task of the
> highest-priority track.
>
> - Check off tasks (`[x]`) in the same commit as the work that completes them.
> - Keep **Status** below current.
> - Newly discovered work becomes a new unchecked task (or a new track) here — never done
>   silently.
> - **When a track completes, delete its section.** The commit message and the pull request
>   carry the write-up (what was wrong, what changed, the evidence); `git log` is the
>   history. Track letters run in sequence; the next free one is **ET**.
> - Other sessions may be working in parallel: fetch and rebase on `origin/main` before
>   opening a PR, and take the next free version tag and track letter from `origin/main`.

## Status

- **Last updated:** 2026-12-24. Track ES1-ES9 (typed order entry, the bot's game menu and game commands) are done; ES10 (full province names) is open. Player-facing text fixes from the first play-through (VIA CONVOY in turn DMs, the win condition in `/rules`, the auto-process wait on the movement note and the web helper's note, no "orders are due" without a deadline, a same-site adjustment replacement reported) are done.
- **Open tracks:** ES (bot play-through findings, 2026-12-24), ER (drop a temporary pip-audit ignore), F (a human playing the game end to end — the first play-throughs are
  under way — which is the maintainer's). Finished tracks are removed;
  `git log` and the versioned commit messages carry what each one did.
- Keep this block to the current state: what is open and what to pick next. A finished
  task's write-up goes in its commit message, not here.

# Track ES — Bot play-through findings (2026-12-24)

A play-through that drove the bot's command and callback handlers against a local API
(a demo game through a retreat, a winter build and a draw; a two-human game; stale
buttons; typos) found these.

Order entry (`telegram_bot/orders.py`):
- [x] ES1. Orders pasted one per line fail: only `;` splits them, and the error echoes the
      lines joined together ("unexpected trailing tokens"). Split on newlines too.
- [x] ES2. The `/orders` reply that completes a turn doesn't say so (the order walk and the
      winter path add "That completed the turn").
- [x] ES3. In a retreat or adjustment phase, a power with nothing to order gets the generic
      "a hold order is not accepted during the retreat phase" reply. Say it has nothing
      to order this phase.
- [x] ES4. `A BER S F KIE` is echoed back as `A BER S A KIE` (the unit kind in a support or
      convoy target is re-rendered from the order, not from the board).

Game menu and game commands (`telegram_bot/hub.py`, `games.py`):
- [x] ES5. A single `/draw` ends a solo demo at once, without confirmation. Ask for
      confirmation when the vote would end the game.
- [x] ES6. "Process turn now" in a demo says "Still waiting on: GERMANY … GERMANY asked to
      wait" to the GERMANY player. Name the caller as "you", and don't offer "Wait for me"
      when the caller is the game's only human.
- [x] ES7. `/concede` in a finished game asks the confirm question, then fails. Refuse it
      up front.
- [x] ES8. `/deadline 24` with a current game is read as game 24 ("You are not in game
      24"). When the number isn't a game the player is in, show the right syntax for
      their current game.
- [x] ES9. A demo start sends the bot's "Demo game N started!" reply and then the outbox
      "Game N has started!" DM: one of them is redundant.

Orders parser (engine, `maps/standard.map` / `map_loader.py`):
- [ ] ES10. Full province names don't parse (`A BER - silesia`, `A MUN - Burgundy`), though
      abbreviations like `burg` and `baltic` do and the buttons show full names. Accept
      each province's full name as an alias (multi-word names written without spaces).

# Track ER — Pillow CVE-2026-137940 ignore

The `security` job's pip-audit ignores CVE-2026-137940 (GHSA-rr9w-vmjp-9cg9: an ImageMath
integer divide of `INT32_MIN` by `-1` crashes). Pillow had no fixed release when it was
published, and the code is unreachable here: `src/` never calls ImageMath and only opens PNGs
that CairoSVG rendered from our own SVG.

- [ ] Once Pillow releases a fix: bump it in the `.in`/`.txt` locks and remove
      `--ignore-vuln CVE-2026-137940` from `.github/workflows/test.yml`.

# Track F — Manual acceptance (maintainer)

No automated test spans a real human playing a real game: it needs a live bot token and a
human at a Telegram client, so this cannot be delegated to an agent. Every phase has
automated coverage; what is unverified is whether the whole thing is *pleasant and
coherent* to use.

## F1 — End-to-end play-through, both clients

- [ ] Create a game, fill 7 powers (dummies are fine); `/map` returns a PNG in Telegram.
- [ ] Order a deliberate dislodgement (A PAR–BUR supported, vs. A MUN–BUR); process.
- [ ] Phase `S1901R`: the browser shows retreat options for the dislodged unit only; the
      bot's order walk offers retreats. Submit one, process — it takes effect.
- [ ] Play to `W1901A` with a captured centre. Both clients show exactly the builds owed
      (capped at the free home centres) with real home-centre options, and a power with
      nothing owed shows none. Submit a build, process — the unit appears on the map.
- [ ] In a Telegram group game, each processed turn posts the orders map and the result map.
- [x] A turn followed by a phase nobody orders in (a trapped retreat, a dummy-only winter)
      posts the group once, not once per phase (issue #414): one text naming the phase that
      needs orders, carrying the folded phase's news (a trapped unit's disband), then the
      ordered turn's orders map and the board after the folded phase.
- [ ] **Done when:** every box above is checked. A defect found becomes a new track here.

## F2 — Judgement pass on the web game screen

- [ ] Play the F1 game in the browser and judge it as a *player*: is the phase state
      unmistakable, does "what happened last turn" answer the question a player asks, is the
      mobile layout usable on a real phone? The automated tests prove the page works, not
      that it is good.
- [ ] **Done when:** the maintainer's opinion is recorded here. Complaints become tasks;
      "it's fine" is a valid outcome.

---

## Out of scope

- Tournaments, Discord, observer/spectator mode, AI-powered analysis. 4.0.0 removed the
  old tournament, Discord and spectator code and tables (#461).
- An interactive map component, animation, or a new layout engine.
- Map variants beyond `standard`.
- An admin web page: the host is administered over SSH (`docs/DEPLOYMENT.md`).
- Game options beyond the standard rules: engine rule switches (`BUILD_ANY`, `HOLD_WIN`,
  `SHARED_VICTORY`, …), no-press or public-press games, several powers per player (dummies
  cover small tables), custom starting positions (snapshot restore and saved-game import
  suffice).
- **DAIDE press-content parsing** (`ALY`/`XDO`/`PRP` beyond syntax-checked opaque
  forwarding) — a permanent design decision (`architecture.md`), not a gap.
