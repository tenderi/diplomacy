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
>   history. Track letters run in sequence; the next free one is **FC**.
> - Other sessions may be working in parallel: fetch and rebase on `origin/main` before
>   opening a PR, and take the next free version tag and track letter from `origin/main`.

## Status

- **Last updated:** 2026-12-30. Done: track FB (the phone play-through's order-form findings: the saved status in an adjustment phase says what is still owed instead of "All orders saved"; the Map pill bar no longer covers the Submit button). Done: track FA (the movement audit's two reporting gaps: a support against an own unit that decided a head-to-head through defend strength reads `OK`, not `VOID`, and one that stopped no one reads `VOID` even when a third attacker bounces the move it seemed to stop; a support-move that can never work gets a note on submission). Done: track EZ (the group-post findings, last part: the channel dashboard and timeline name the phase an ended game ended in, mark its conquered powers out, label retreat boards, list every survivor and say "1 center"; earlier parts:  (a migrated group's link moves to its new chat id via a bot-only route; seat changes are posted to the group); track EZ's second part (late group posts are marked "Delayed", the game-start post carries the first deadline, the ending and deadline-pass posts are worded once and consistently, `/channel_info` and `/channel_settings` default to the group's game); and its first part (a migrated group's posts are resent to its new id; a game-ending post has an ending header and no orders button; `notification_level none` posts no maps; `/players` marks eliminated powers out; removing a deadline is worded for auto-process)). Done: track EY (the web page says which powers had no orders for the turn shown, `unordered` on `/last_resolution`, and notes beside the Last resolution map that a power in it is now out). Done: track EX (the web play-through findings: a finished game opens on the board and shows the final centres per power under "Game over"; its conceded powers keep the "Out" marker, `eliminated` on `/players`; the games lists tag a finished game "Finished"; the map badge reads "Click or tap to enlarge"; auto-process stays available to every player, as the API allows any player). Done: track EW (the bot play-through findings: an ended current game no longer captures bare commands; finished games refuse `/clearorders` and say so on `/deadline` and `/status`; "got no retreat order"; the deadline nag goes to the creator; a phase-pinned "Agree to draw" button; whole turns in `/orderhistory`; no duplicate join, completed-turn or warning messages). Done: track EM (the game page on a phone: the order form on the first screen, dropdown popups that fit, 32px checkboxes, and the map viewer opening at 50% on your own units). the bot's help (`/help`, `/rules`) teaches that provinces are codes or full names and shows a spelled coast (`F MAO - Spain (sc)`), matching the parser. a convoy whose army walked (a foreign convoy, no VIA) reports `VOID`, not `NO_CONVOY` or `OK`, and a legal convoy that carried nothing says why ("A HOL moved to BEL by land, so the convoy was not used", "A LON held") instead of "was invalid". A power owed builds with no free home centre gets an empty `legal_orders` menu (no lone WAIVE) and a typed `WAIVE` from it is an accepted no-op, not "0 builds; 1 build/waive submitted" (its builds were already refused with the reason). EU-L7 is done in the repository (the agent DB role is an allow-list; its timeout cannot be lifted); production needs the toolkit reinstalled. EU-M2's application part is done (5 unfinished games and 10 creations an hour per creator, the bot's demo exempt from the cap; sandbox map 30/min, adjudicate 120/min; its host CPU limit stays open, and its history rows are at step 2 of 3: every read comes from the `game_turn_history` table, the JSON columns are still written and are dropped next). EU-L5's application part (`mark_inactive` header token, admin audit log) and EU-L6 (DAIDE lockout growth, connection cap) are done. EU-L2 (only the bot may backdate a message) and EU-L9 (per-game join-password failure budget, 8-character minimum) are done. EU-M3 is done (a group or password game's reads answer only its members and the bot; anyone else gets 404). EU-L3 (reset tokens and link codes stored as sha256, consumed atomically, one live per user) is done. EU-L1 (shared Telegram identities refused) and EU-L8 (health probes leak no exception text) are done. EU-M4 and EU-M1 are done (the `/link` limit is per Telegram user only; web sessions can be revoked: `users.token_version`, password reset and "Log out everywhere" end every session, and a refresh chain ends 30 days after login). Track ES (the bot play-through findings) is done.
- **Open tracks:** EU (the December 2026 security review — highest priority, EU-C1 and EU-H1 are done; EU-C1 takes effect once the maintainer reinstalls the host toolkit), ER (drop a temporary pip-audit ignore), F (a human playing the game end to end — the first play-throughs are
  under way — which is the maintainer's). Finished tracks are removed;
  `git log` and the versioned commit messages carry what each one did.
- Keep this block to the current state: what is open and what to pick next. A finished
  task's write-up goes in its commit message, not here.

# Track EU — Security review findings (December 2026)

From the review in [`SECURITY_REVIEW.md`](https://github.com/tenderi/diplomacy/blob/main/SECURITY_REVIEW.md)
at the repository root; each task names its finding there, which has the location, the
failure scenario and the suggested fix. Work top to bottom. Tasks marked *(host)* change the
host toolkit or the compose file and need the maintainer's approval on the host.

- [x] **EU-C1** *(host)*: `upgrade.sh` names its compose files explicitly (`-f`), the host
      override moves into the toolkit, and `deploy_hook.sh` refuses a commit containing any
      other compose or override file; a test keeps such files out of the repository.
- [x] **EU-H1**: the bot builds every API path from quoted, validated segments; commands
      validate game ids and turns; regression tests for injected ids.
- [x] **EU-C1/EU-H1 follow-up** *(host)*: `/channel_settings` passes its user through
      `params` (the path guard refused its inline query); `/join` and `/replace` delete a
      password before checking the game id; `upgrade.sh` stops instead of deploying without
      a known host override; the toolkit's `docker-compose.host.yml` is installed `0600`
      and never printed.
- [ ] **EU-H2** (maintainer): the charter and wrap-up parts are done (user data and secrets are
      a hard limit; strangers' issues, PRs and comments are never opened, and their titles
      stay out of the salvage entry). Left: required review for trust-model paths; drop
      Workflows: write from the lead agent's PAT.
- [x] **EU-M4**: key the `/auth/telegram/link` limit on the Telegram user, not the bot's address.
- [x] **EU-M1**: `users.token_version`, bumped on password reset and "log out everywhere".
- [x] **EU-M3**: decide and enforce the read visibility of group and private games.
- [x] **EU-M2** (application): per-user cap of 5 unfinished games and 10 creations an hour; sandbox rate limits.
- [ ] **EU-M2 (host)**: `cpus: 0.75` on the API container (a compose change: the maintainer approves it).
- [ ] **EU-M2 (history)**: per-turn history rows instead of the ever-growing `order_history`/`resolution_history` JSON columns.
  - [x] Step 1: the `game_turn_history` table, backfilled by its migration, written in the same transaction as the JSON columns by every writer of them; reads stay on the JSON columns.
  - [x] Step 2: switch every read of `order_history`/`resolution_history` (`GameRepo.get_order_history`, `.get_resolution_history`, `restore_state`'s `last_resolution`) to the table.
  - [x] Step 3a: stop writing the JSON columns. An older game's stay frozen at the turn they reached, unread; the table migration's downgrade writes them back from the rows.
  - [ ] Step 3b (waits on the maintainer: whether dropping columns makes it a major version): drop `games.order_history` and `games.resolution_history`. A migration whose downgrade recreates and refills them from `game_turn_history` (`WRITE_BACK_SQL` in revision `b2d3e4f5a6b7`), the two `GameModel` attributes, their entries in `host/agent_db_role.sql`'s `games` allow-list *(host: the maintainer reinstalls the toolkit)* and the tests that name the columns (`tests/test_game_turn_history.py`). Until then, before a rollback to v5.59.1 or v5.60.0, run `WRITE_BACK_SQL` by hand: they are on the same migration head, so no downgrade is due, but they still read the columns and would hide every newer turn.
- [x] **EU-L1**: the bot refuses updates from Telegram's shared identities (anonymous admins, channel posts, 777000).
- [x] **EU-L8**: `/health` and `/healthz` return a fixed `{"status": "error"}` on a database failure.
- [x] **EU-L3**: reset tokens and link codes are stored as `sha256`, consumed by one `DELETE … RETURNING`, one live per user.
- [x] **EU-L2**: a message's `client_timestamp` is honoured only from the bot; a Bearer caller gets server time.
- [x] **EU-L9**: a per-game budget of 30 wrong join passwords an hour across all accounts; new join passwords are 8 to 64 characters.
- [x] **EU-L5 (application)**: `mark_inactive` takes the token in `X-Admin-Token`, not the body; every admin-token use is logged at WARNING (`diplomacy.server.admin_audit`: the route and status, rejected attempts too; never the token).
- [x] **EU-L5 (maintainer)**: nginx answers 404 for every route only the admin token opens (`/api/admin/*`, `/api/games/import`, `/api/games/add_player`, a game's `export`, `restore/*` and `players/*/mark_inactive`); the maintainer uses them over SSH at `127.0.0.1:8000`, which does not pass nginx. A test derives the routes from the app, so a new admin route must be added to the rule.
- [x] **EU-L6**: a wrong DAIDE `IAM` passcode locks its power 5 s, doubling per consecutive failure up to 60 s (a right `IAM` resets it); at most 64 concurrent connections; `DAIDE_BIND` documented as loopback-only.
- [x] **EU-L7** *(host)*: the agent DB role is a column allow-list (revoke all, then grant; no default privileges), without any Telegram id or `messages.sender_user_id`; a test forces a decision on every new column; `agent_shell.sh sql` refuses `SET`/`RESET`/`set_config`/`DO`/`CREATE`/`WRITE`/`U&` (read-only and the 30 s statement timeout stay) and bounds the whole call to 60 s inside the container; the large-object write functions are revoked from `PUBLIC`. Production keeps the old role until the maintainer reinstalls the toolkit.
- [ ] **EU-L4**: the other low finding, its own task when picked up.
- [x] **EU-L10** *(host)*: `backup.sh` installs one pinned rclone release (version and per-architecture sha256, from the PGP-verified SHA256SUMS). The personal-cloud-login half no longer applies (checked 2026-12-30: the host's only remotes are an S3 key limited to the backup bucket and an alias to it). Takes effect when the maintainer reinstalls the toolkit.
- [ ] **Done when:** every finding above is fixed or explicitly accepted by the maintainer,
      and `SECURITY_REVIEW.md` is removed or replaced by a fresh review.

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
