# Telegram Channel Integration

A game can be **linked to a Telegram channel**, turning it from a private bot conversation
into a shared, semi-public experience: maps, results, and broadcasts are posted
automatically while orders and private diplomacy stay in DMs with the bot.

## Setup

1. Create a group and add every player plus the bot, giving it permission to send messages
   and photos.
2. In the group, `/linkgroup <game_id>` (or `/newgame` for a new game) — you must be a player
   in the game. Or use the game web page's "Link a Telegram group", which opens
   `t.me/<bot>?startgroup=link_<game_id>`: Telegram adds the bot to the group you pick and
   sends `/start link_<game_id>` there, which links the same way. Once linked, the web page
   names the group and has an Unlink button (players of the game only; it asks for
   confirmation, and the group is told it was unlinked, without naming who did it; so is a
   `/unlink_channel` typed in any chat but the group itself). A group has at most one
   game; see [`TELEGRAM_BOT_COMMANDS.md`](../TELEGRAM_BOT_COMMANDS.md) for moving it.
3. `/channel_settings [game_id] <setting> <value>` to tune what gets posted (inside a linked group the game id may be left out, and so may `/channel_info`'s).

**A game is linked only from inside the group**, with the chat id the bot saw the command
in. `POST /games/{id}/channel/link` takes the bot secret (or the admin token), never a web
login, and `/link_channel` takes no chat id: if any chat id were accepted, a player
who knew a group's id could link their game to a group they are not in, and its members could
then neither start nor link a game there. A broadcast *channel*, where the bot can't read
commands, can be linked only by an admin through the API.

**Everything else about a game's group is for its players.** Reading it
(`GET /games/{id}/channel`: chat id, title, settings), changing its settings, unlinking it, and
the map, thread, timeline and dashboard posts admit a web player of the game (their login), an
admin (`X-Admin-Token`), or the bot acting for a player: the bot secret plus a `telegram_id`
query parameter naming the Telegram user, who must hold a seat in the game. The secret alone
gets 403 "Only a player in this game can change its Telegram group", as does a `telegram_id`
without a seat: the secret proves the caller is the bot, not that the person who typed
`/channel_settings` plays the game. A broadcast names its Telegram user in the body
(`telegram_id`), which must hold a seat too; only an admin posts a public broadcast without
one. The bot's one lookup that acts for nobody — may this user join, i.e. which group gates
the game — is `GET /games/{id}/channel/group` (bot secret only): `linked` and `channel_id`,
no title or settings. `/channel_info`, `/channel_settings` and `/unlink_channel` first check
that the user plays the game and say so if not ("You must be a player in game N to …").

Commands: `/linkgroup`, `/unlinkgroup`, `/unlink_channel`, `/channel_info`, `/channel_settings` — see
[`TELEGRAM_BOT_COMMANDS.md`](../TELEGRAM_BOT_COMMANDS.md).

## What gets posted

| Trigger | Content |
|---|---|
| Turn processed | The orders map (each order drawn and coloured by its result) and the new board map, if `auto_post_maps` is on; one line naming the new phase with its deadline, plus any civil-disorder, elimination and vacant-seat lines. Per-power centre counts and per-phase gains and losses are in the on-demand timeline and dashboard posts, not here. |
| Player broadcast | The message, attributed to its power. |
| Deadline approaching | Reminder with the per-power order-submission status. |
| Game end | The result as text (victory, draw, last power standing, nobody wins). A game-ending *turn* also posts its turn maps like any other; a draw or concession posts text only. |

## What stays private

Individual orders and private diplomatic messages. The channel sees the public board, not
anyone's intentions. The deadline reminder does name the powers still to come ("still to
come: ...") and those that ordered only part of what they must ("partly ordered: ..."),
but not what anyone ordered.

## Settings

| Setting | Values | Default |
|---|---|---|
| `auto_post_maps` | `true` / `false` | `true` |
| `auto_post_broadcasts` | `true` / `false` | `true` |
| `auto_post_notifications` | `true` / `false` | `true` |
| `notification_level` | `all` / `important` / `none` | `all` |

`notification_level` filters the automatic notification text (the API rejects any other value
with a 422 naming the three):

- `all`: every post.
- `important`: only the turn-processed post, game endings (victory, draw, last power standing,
  nobody wins), eliminations, concessions, and posts a player sent to the group themselves
  (broadcasts). Joins, deadline-set and schedule-set notices, deadline reminders and
  stuck-phase notices and seat changes (a player leaving, a takeover of a vacant seat, a
  power marked inactive by an admin, a power made a dummy or opened again) are skipped.
  Seat-change posts name the power, with the player's nickname in a public game and the
  power alone in an anonymous one. (Deadline proposals never go to the group at any level:
  the players get them by DM.)
- `none`: no automatic notification text and no turn maps; posts a player sent themselves (broadcast) still go,
  since the player asked for them.

`auto_post_notifications: false` silences the automatic text at any level, and `auto_post_maps`
governs the turn map rows at the levels that post turns (`all`, `important`); at `none` no
turn post goes out, maps included.

## Implementation

- **API** (`src/server/api/routes/channels.py`): link, unlink, get/update settings, and
  posts queued for the group: a broadcast, the player dashboard, the timeline, a map, a
  discussion thread.
- **Bot** (`src/server/telegram_bot/channels.py`, `channel_commands.py`): the commands above
  plus the formatting and posting helpers.
- **Persistence**: channel link and settings hang off the game row (`channel_id`,
  `channel_settings`).
- **Hooks**: automatic group text goes through `post_to_game_group` (`api/shared.py`), gated
  by `auto_post_notifications` and `notification_level`: each call site passes a `GroupPost`
  (`ROUTINE`, `IMPORTANT` or `PLAYER_SENT`) saying which levels let it through; the turn-processed
  post in `_post_turn_to_channel` is `IMPORTANT`. `auto_post_maps` gates the turn map rows, and level `none` stops them too.
  The API queues everything for Telegram in the `bot_outbox` table, pulled and
  sent by the bot: player DMs (`kind="dm"`) on turn processing, deadline reminders,
  broadcasts and game end, and group posts (`kind="channel_text"`,
  `"channel_create_thread"`) from the `/games/{id}/channel/*` routes. `telegram_bot/channels.py`
  only *formats* those posts (timeline, player dashboard); the timeline route reads the game's
  `map_snapshots` trail (`DatabaseService.get_game_board_trail`) and the formatter lists, per phase,
  eliminations, swings of 2+ centres and a win, keeping the newest phases under 4096 characters; nothing in the
  bot sends to a group except the outbox loop. The dashboard groups powers by the API's per-power
  `order_status` (`submitted`, `missing`, `nothing_to_do` from `orders_status`, or `eliminated`,
  conceded powers included): only `missing` powers are listed as owing orders, so a retreat or
  adjustment phase names just the powers that have something to do. A group post delivered late (older than the DM threshold) opens with the same "⏱ Delayed notification (from …)" line a DM does. All group posts use legacy
  `parse_mode='Markdown'`: bold is `*single*`.
- **After every processed turn** the group gets the notification and two `kind="channel_map"`
  rows: the turn's orders on the board they were given on (`/games/{id}/map/turn/{k}/orders`)
  and the board they produced (`/games/{id}/map/history/{k+1}`), both fetched by turn number
  (`docs/specs/architecture.md` §Notifications has the details).

## API routes

All under `/games/{id}/channel/` unless noted. Posts are queued in `bot_outbox` (the bot
sends them on its next poll); a game with no linked group answers 404 to every route that
posts.

| Route | Auth | Purpose and shape |
|---|---|---|
| `PUT` or `POST channel/settings` | player or bot, admin | body: any of `auto_post_maps`, `auto_post_broadcasts`, `auto_post_notifications`, `notification_level`; answers `{status, message, settings}` with the keys changed |
| `POST channel/map` | player or bot, admin | queue the current board (`kind="channel_map"`, `payload.path` is the map route); `{status: "queued", outbox_id, ...}` |
| `POST channel/thread` | player or bot, admin | queue a discussion topic named from `topic` (and `phase`); `{status, channel_id, outbox_id}`, no thread id returned |
| `GET channel/timeline` | player or bot, admin | `{status, timeline}`, the formatted history without posting |
| `POST channel/timeline` | player or bot, admin | queue that timeline as a Markdown post |
| `POST channel/dashboard` | player or bot, admin | queue the per-power order-status dashboard |
| `POST channel/broadcast` | seated web player, bot or admin | queue a player's message to the group; a web user posts as their own seat, the bot or an admin names the `telegram_id` it acts for; only an admin may post without a seat; a power that has left the game cannot |
| `POST /channels/{old_chat_id}/migrate` | bot secret only | the group became a supergroup: relink every game and re-address its undelivered posts to `new_chat_id`; `{status, games}`, idempotent, 409 when the new id already has a game |

"Player or bot" means a seated web player, or the bot secret together with a `telegram_id`
query parameter naming a seated user (the bot secret alone is refused with 403); an admin
token (`X-Admin-Token`) is always admitted.

## Out of scope

Discord bridging, spectator mode, tournament integration, AI-powered analysis, live
streaming, and web/mobile/email digests of channel content. See
[`fix_plan.md`](fix_plan.md).

**A group upgraded to a supergroup** gets a new chat id. The bot learns of it from
`ChatMigrated` on a send (the post is resent to the new id) or from the `migrate_to_chat_id` /
`migrate_from_chat_id` service message, and tells the API with `POST /channels/{old_chat_id}/migrate`
(`{"new_chat_id": ...}`, bot secret only): every game linked to the old id moves to the new one, the
group's undelivered posts are re-addressed, and the response lists the moved `games` (empty when
the old id had none, so a repeat is harmless; 409 when the new id already belongs to another
game). The call is best effort: a failure is logged and never holds up the outbox.
