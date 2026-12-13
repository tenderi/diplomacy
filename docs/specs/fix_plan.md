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
>   history. Track letters run in sequence; the next free one is **EM**.
> - Other sessions may be working in parallel: fetch and rebase on `origin/main` before
>   opening a PR, and take the next free version tag and track letter from `origin/main`.

## Status

- **Last updated:** 2026-12-13.
- **Open tracks:** EL (web game screen at phone width; next: EL3, the only task left), and F (a human playing the
  game end to end — the first play-throughs are under way — which is the maintainer's). Finished tracks are removed;
  `git log` and the versioned commit messages carry what each one did.
- Keep this block to the current state: what is open and what to pick next. A finished
  task's write-up goes in its commit message, not here.

# Track EL — The web game screen at phone width

A 390px-wide review (headless Chrome, a local stack, 2026-12-13) found no sideways scrolling
but these defects, most harmful first.

- [x] **EL1 — "Last turn" after a retreat phase.** In W1901A, after F1901R, the last-resolution
      map is captioned "Fall 1901 retreats · F1901R", but "What happened last turn"
      (`components/PreviousTurns.tsx`) lists only the F1901M movement and never says the
      dislodged unit was then disbanded. The map and the list must describe the same
      phases, and a retreat-phase outcome (a retreat, a disband) must appear. Also drop
      "This unit was dislodged in that turn.", which repeats the red "dislodged by" badge
      above it.
      Done: a movement-phase row for a dislodged unit now says what the retreat phase
      did to it (retreated to X, bounced, or disbanded with no order), on the page and in
      "Previous turns"; the API is unchanged.
- [x] **EL2 — Tap targets under 40px.** The "Broadcast to all" and "leave these powers to civil
      disorder" checkboxes and the per-power checkboxes are 20px (`/games`, Messages in
      `/games/:id`). The private-game password input is 32px. On a `/games` card only the
      link text can be tapped. Make each checkbox's label the 40px target, give the input
      the standard height, and make the whole card the link.
- [ ] **EL3 — The map and orders are never on screen together on a phone.** The Orders block is
      about 900px tall and the map about 1300px down the page (`pages/GameView.tsx`), so a
      player cannot check an order against the board. Bring the map within reach while
      ordering, for example with a sticky "map" control or by putting the map first.
- [x] **EL4 — Adjustment turn status.** "0/2 powers have submitted… waiting on RUSSIA, TURKEY"
      does not say what each power owes ("builds needed: 1"), so it reads like the movement
      status.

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
