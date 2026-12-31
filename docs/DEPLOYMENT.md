# Deployment: the whole stack on one VPS

Diplomacy runs on **one host**, a Debian/Ubuntu VPS (1 vCPU / 2 GB RAM + 2 GB swap
is enough), from a single `docker-compose.yml`. This guide is everything needed to
run your own instance; [Running your own instance](#running-your-own-instance) lists
what to change from the defaults. The stack touches nothing else on the host, so it
can share a VPS with other services.

```
  Players                         VPS
  ─────────                       ┌────────────────────────────────────────────────┐
  Telegram app ── Telegram ─────► │ diplomacy_bot   long-polls Telegram;           │
                                  │                 durable queue (SQLite, /data)  │
                                  │        │ http://diplomacy_api:8000             │
                                  │        ▼                                       │
  Browser ─── https://DOMAIN ───► │ caddy           HTTPS, Let's Encrypt           │
                                  │   ├─► diplomacy_web  nginx: SPA + /api/ ─► API │
                                  │   └─► diplomacy_docs this site (DOCS_DOMAIN)   │
                                  │ diplomacy_api   FastAPI + engine + renderer    │
                                  │                 127.0.0.1:8000, DAIDE :8432    │
                                  │ postgres        not published; pg_data volume  │
                                  └────────────────────────────────────────────────┘
```

With a `DOMAIN`, only Caddy (ports 80/443) is reachable from the internet:
`ensure_env.sh` then sets `WEB_BIND=127.0.0.1` and `WEB_PORT=8080`, so nginx is on
loopback. The API is published on loopback only (for `upgrade.sh` and debugging); the
bot and nginx reach the API by its compose service name. DAIDE is published on
`${DAIDE_BIND:-127.0.0.1}:8432` -- loopback unless you set `DAIDE_BIND` in `.env`
(`ensure_env.sh` never does). Leave it on loopback unless the firewall limits who may reach
the port: a DAIDE passcode is only 13 bits, and the listener's lockout and global connection
cap slow guessing but do not stop it. Postgres is not published at all.
Without a `DOMAIN`, Caddy does not run and nginx serves plain HTTP on
`${WEB_BIND:-0.0.0.0}`, i.e. publicly unless you set `WEB_BIND`.

## Secrets

All live in `.env` in the checkout on the VPS (mode 600).

| Key | Where it comes from |
|---|---|
| `TELEGRAM_BOT_TOKEN` | The `TELEGRAM_BOT_TOKEN` repository secret; the deploy workflow writes it on every run. |
| `POSTGRES_PASSWORD`, `DIPLOMACY_JWT_SECRET`, `DIPLOMACY_ADMIN_TOKEN`, `DIPLOMACY_BOT_SECRET` | Generated **on the host** by `ensure_env.sh` the first time they are blank. They never leave the host; GitHub does not have them. |

`DIPLOMACY_BOT_SECRET` is what the bot sends as `X-Bot-Secret` and the API
checks. Both containers read it from the same `.env`, so it cannot drift.
`ensure_env.sh` also regenerates it if it ever equals the Telegram token.

`DIPLOMACY_ADMIN_TELEGRAM_ID` (optional, not a secret) is the maintainer's numeric
Telegram id. With it set, every error the API or the bot logs is DMed there
(throttled: once per 15 minutes per kind of error, 20 an hour in all; the next alert
of a kind counts the ones held back), and so is every player's `/feedback`. Set it in
`.env`, then `docker compose up -d`. You must have sent the bot `/start` once, or
Telegram will not let it message you.

`DIPLOMACY_BOT_USERNAME` (optional, not a secret) is the bot's Telegram username, without
the `@`; blank means `IronChancellorBot`. The web game page's "Link a Telegram group"
opens `https://t.me/<it>?startgroup=link_<game_id>`, so set it if you run your own bot. The `/link-telegram` page reads it from the API too.

## What "no message is ever lost" means

The API restarts on every deploy, and it can crash. That costs players
nothing but latency:

**Player → server (orders, messages).** The bot writes every such command to a
durable SQLite queue *before* the first delivery attempt
(`src/server/telegram_bot/outbox.py`, in the `bot_data` volume). If the API is
unreachable the player is told, immediately, that it is queued and when it
was sent; a background loop retries in order and DMs the result. Each queued
request carries:

- `client_timestamp` — when the player composed it. A message is stored with
  that time, not the delivery time, and the recipient's notification says
  "(sent 14:02 UTC)" when it was delayed. Orders composed *before the current
  phase began* are **refused** (HTTP 409 against `games.phase_started_at`)
  and the player is told exactly which orders did not make it, rather than
  having last turn's orders silently applied to this turn's board.
- `Idempotency-Key` — a UUID the server stores the first response under. A
  retry of a request whose response was lost is answered from that store, so
  nothing is ever applied twice.

**Server → player (turn processed, reminders, joins, messages).** The API
never talks to Telegram. It commits each notification to the `bot_outbox`
table and the bot *pulls* them (`GET /bot/outbox`, `POST /bot/outbox/ack`)
with a long-poll: the API holds each request up to 25 s and answers as soon
as a notification is committed. A notification is only acked after Telegram
accepted it. Healthy `/healthz` and `/health` checks and empty outbox polls
are left out of the API's access log; errors on them are not.
Delivered late, it is prefixed with the time it was created.

`/queue` in Telegram shows what is waiting and whether the server is
reachable.

## First-time setup (a fresh host)

You need a Debian or Ubuntu host you can SSH into **with a key** (see the warning
below), a Telegram bot token from [@BotFather](https://t.me/BotFather), and
optionally a domain name for HTTPS.

```bash
git clone https://github.com/tenderi/diplomacy.git ~/diplomacy   # or your fork
cd ~/diplomacy
./install.sh        # Docker, a 2 GB swap file if none, .env + secrets, nightly backup, hardening
```

> **`install.sh` runs `harden_host.sh`, which turns off SSH password logins** (keys
> only, root by key only) and installs fail2ban and automatic security reboots at
> 04:30 UTC. Install your SSH public key in `authorized_keys` *before* running it,
> or read [Hardening](#hardening) and skip that step on a host you share.

Put the bot token in `.env` (`TELEGRAM_BOT_TOKEN=` from @BotFather), or let
the deploy workflow write it. Set `DOMAIN` for HTTPS (below); without one, set
`DIPLOMACY_PASSWORD_RESET_BASE_URL` and `DIPLOMACY_CORS_ORIGINS` to the site's
public URL. Then:

```bash
sudo /usr/local/lib/diplomacy/upgrade.sh   # pull the images, start (migrations run in the API entrypoint), verify
```

`upgrade.sh` pulls the prebuilt images for the checked-out commit from GHCR and
builds them on the host when they are not there (any commit of yours that the
upstream Deploy workflow never built), so a fork works without a registry of its own.
Open the site, register an account, and send your bot `/start` in Telegram.

### Running your own instance

The defaults point at the upstream project. On your own instance:

- **Bot username:** set `DIPLOMACY_BOT_USERNAME` in `.env` to your bot's username
  (the web app's "Link a Telegram group" opens it).
- **Your Telegram id** (optional): `DIPLOMACY_ADMIN_TELEGRAM_ID` gets error alerts and
  player feedback ([Secrets](#secrets)).
- **Source links (AGPL):** if you change the code, point the web footer
  (`SOURCE_URL` in `frontend/src/components/AppLayout.tsx`) and the bot's `/help`
  (`SOURCE_URL` in `src/server/telegram_bot/help_text.py`) at your fork. The bot's
  `/help` also links the upstream new-player guide; change that line too if you run
  your own docs site.
- **Deploy-on-merge** is optional. Without it, update by hand: `sudo /usr/local/lib/diplomacy/upgrade.sh`
  pulls `main` and upgrades ([Running by hand](#running-by-hand)). Always run the
  installed copy: the checkout's own `upgrade.sh` refuses on a host whose toolkit holds
  host additions.
- **Backups:** configure an rclone remote ([Backups](#backups)); until you do, dumps
  stay on the host's disk.

### Ports and the firewall

The site needs **inbound TCP 80 and 443** (443 for HTTPS; see below). Nothing else
needs to be open besides SSH: the bot dials out to Telegram. Many cloud providers
apply a network-level firewall in front of the host, separate from `ufw`; check that
80/443 are permitted there before assuming nginx is broken -- a
`tcpdump -ni any tcp port 80` that shows nothing is the signature.

### HTTPS (a domain name)

Set **`DOMAIN`** in `.env` and the next upgrade (or deploy) serves the site
over HTTPS:

1. Point the name at the VPS: an **A record** for it → the host's public IP address
   (wherever the domain's DNS is). Check with `dig +short <name>`.
2. Allow inbound **TCP 80 and 443** (ufw and any provider firewall). Port 80 is needed even
   for HTTPS: Let's Encrypt checks it before issuing the certificate, and Caddy
   redirects plain HTTP there.
3. On the VPS: `DOMAIN=<name>` in the checkout's `.env`, then
   `sudo /usr/local/lib/diplomacy/upgrade.sh`.

`ensure_env.sh` then sets `COMPOSE_PROFILES=tls`, which starts the `caddy` service
(`docker/Caddyfile`): it gets and renews a Let's Encrypt certificate for `DOMAIN` by
itself (kept in the `caddy_data` volume) and redirects `http://` to `https://`. Caddy
owns the public ports 80/443, so nginx moves to `WEB_BIND=127.0.0.1`,
`WEB_PORT=8080`; password-reset links become `https://<DOMAIN>`. `upgrade.sh` checks
`https://<DOMAIN>/api/healthz` against this host and warns (without failing the
deploy) if it doesn't answer: a certificate that can't be issued is DNS or the
firewall, and `docker compose logs caddy` says which.

Clearing `DOMAIN` turns Caddy off again; nginx stays on loopback until `WEB_BIND`
is changed by hand.

**Client addresses.** Behind Caddy every request reaches nginx from Caddy's
container. nginx takes the client's address from the `X-Forwarded-For` Caddy sets
(`real_ip`, trusted only from Docker network addresses) and passes the API that one
address, replacing any `X-Forwarded-For` the client sent -- the API's per-IP login
and registration rate limits depend on it.

### The documentation site

`https://<DOCS_DOMAIN>` serves
`docs/` as a website: `mkdocs.yml` (Material for MkDocs) is built into the
`diplomacy_docs` image (`docker/docs.Dockerfile`, `mkdocs build --strict`, so a broken
link fails the build) and Caddy serves it under its own certificate. To turn it on:
an A record for the name → the VPS, then `DOCS_DOMAIN=<name>` in `.env` and
`sudo /usr/local/lib/diplomacy/upgrade.sh` (needs `DOMAIN` too; the docs container runs with Caddy).
`upgrade.sh` warns if it doesn't answer. Its image is rebuilt for every deploy, so a merged
doc change is live minutes later. Preview locally:
`pip install --no-deps --require-hashes -r docker/docs-requirements.txt && mkdocs serve`.

### Password reset ("Forgot password?")

The web login page's *Forgot password?* sends a single-use link, valid for an
hour, to `https://<DOMAIN>/reset-password?token=…`
(`DIPLOMACY_PASSWORD_RESET_BASE_URL`, set from `DOMAIN`). Telegram is preferred,
email is the fallback:

- an account **linked to Telegram** (the web app's *Link Telegram*) gets it as a
  message from the bot, and no email -- nothing to configure;
- any other account gets it **by email**, once `DIPLOMACY_SMTP_HOST` (and `_PORT`,
  `_USER`, `_PASSWORD`, `_FROM`) are set in `.env`. Email is also used if the
  Telegram message could not be queued.

With neither, nothing arrives and the API logs a warning naming the address.
The reply never says whether the address has an account. Limits: 10 requests
per IP per hour (then 429), and at most 3 links per address per hour (further
requests are answered the same but send nothing).

### Hardening

What protects the host and the site, and where it lives:

- **The host boundary.** Every script that runs as root on the host runs from the
  *host toolkit*, a root-owned copy in `/usr/local/lib/diplomacy` that only
  `sudo ./install.sh` (or `--toolkit`) installs: `upgrade.sh`, `ensure_env.sh`,
  `backup.sh` and `host/`. Neither SSH key GitHub holds can open a shell. The
  deploy key's forced command is `deploy_hook.sh`, which deploys only commits on
  `main`. The lead agent's key's forced command is `agent_shell.sh`, read-only
  diagnostics of this stack. A deploy refuses a commit that changes
  `docker-compose.yml` or `docker/Caddyfile` until the maintainer has reviewed it and
  re-run `sudo ./install.sh --toolkit`, because those two files decide what the
  containers may touch on the host. The Caddyfile is also imported into the Caddy that
  serves the host's other sites. Compose is never left to find its own files: the
  toolkit scripts set `COMPOSE_FILE` to the checkout's `docker-compose.yml` plus, if it
  exists, the toolkit's root-owned `docker-compose.host.yml` (the host's own additions,
  never in the repository; `install.sh --toolkit` copies an untracked
  `docker-compose.override.yml` there, root's only, mode `0600`, without printing it,
  and later only corrects that file's mode, keeping edits made to it on the host).
  `upgrade.sh` stops before changing anything when it would leave that file out: the
  checkout's own copy run on a host whose toolkit has one (run the installed copy
  instead), or an override in the checkout the toolkit has not taken in yet (review
  it, then `sudo ./install.sh --toolkit`). A deploy also refuses a commit that adds any other
  compose file at the top of the tree (`compose.yaml`, an override, a `.env`), which a
  manual `docker compose` would read. So a commit on `main`, from anyone or anything that
  can merge, changes what runs *inside* the containers and nothing else: not the other
  projects on the host, not root's files, not the backup store's key in
  rclone's config. See [Approving a host change](#approving-a-host-change).

- **Network.** Set ufw up yourself (no script does it, so a shared host's rules stay
  untouched): deny inbound by default, allow SSH rate-limited (`ufw limit 22/tcp`).
  Docker-published ports bypass ufw, so the compose file
  publishes only Caddy's 80/443 publicly; the API, DAIDE and nginx are on
  `127.0.0.1`, Postgres nowhere (`tests/test_deployment_infrastructure.py`).
- **OS** (`harden_host.sh`, idempotent, run by `install.sh`; re-run by hand after
  editing it): sshd keys only and root by key only, no X11 or agent forwarding,
  `MaxAuthTries 3`, idle sessions dropped; the two GitHub Actions keys get `restrict`
  and their forced commands (above); fail2ban bans an IP for an hour after
  five failed SSH logins; unattended-upgrades installs security updates daily and
  reboots at 04:30 UTC when one needs it (every container restarts itself). The
  sshd change is validated with `sshd -t` before the reload.
- **Containers.** Every service has `no-new-privileges`, drops every Linux
  capability and adds back only the ones its image needs: none for the API and the
  bot, which run as an unprivileged user; the entrypoint's for Postgres and nginx;
  binding 80/443 and reading the mounted site files for Caddy. Every service has a
  memory and a process limit, and the API (map rendering) at most 0.75 of the host's one
  vCPU, so a runaway or compromised container cannot starve the other projects on the
  host. The Postgres and Caddy images are pinned by digest
  ([Updating Postgres and Caddy](#updating-postgres-and-caddy)). No container mounts the Docker socket or a host
  path, except Caddy's read-only config and site files.
- **HTTP** (`docker/Caddyfile`, `docker/web-nginx.conf.template`): HSTS, a strict
  Content-Security-Policy (scripts from the site only), `nosniff`,
  `X-Frame-Options: DENY`, no server versions. The API's Swagger/ReDoc/OpenAPI
  pages are off in production (`DIPLOMACY_API_DOCS=0`; on by default for local
  development). Admin routes need `X-Admin-Token` and are not served publicly at
  all: nginx answers 404 (*Admin operations* below), as it does for the routes only
  the bot's secret opens, which the bot calls inside the compose network. Every token and bot-secret
  check is a constant-time comparison (`api.shared.is_admin_token`/`is_bot_secret`).
- **Secrets** are generated on the host by `ensure_env.sh` and never leave it,
  except the Telegram token, which GitHub holds (see *Deploy-on-merge*).

## Deploy-on-merge (GitHub Actions)

`.github/workflows/deploy.yml` deploys automatically after the Test Suite is
green on `main` (or on demand: *Run workflow*, optionally with a SHA, short
or full, or a tag). Nothing is built on the VPS. The workflow has three jobs:

0. **`gate`** skips an automatic deploy whose commit is no longer the tip of
   `main`. Two merges minutes apart give two Test Suite runs, and the older one
   can finish last; deploying it would roll the host back. The newer tip has its
   own Test Suite run and its own deploy. A deploy started by hand (a rollback)
   is never skipped.
1. **`images`** builds the four images of our own (`api`, `bot`, `web`, `docs`,
   from `docker/*.Dockerfile`) in GitHub Actions, with the Actions layer cache,
   and pushes them to GHCR as `ghcr.io/tenderi/diplomacy-<service>:<full commit
   SHA>`. A tag that already exists is not rebuilt.
2. **`deploy`** SSHes in with the deploy key, whose forced command is the
   toolkit's `deploy_hook.sh`; it asks for `deploy <sha>` and sends the token on
   stdin. The hook refuses anything else, a commit that is not on `main`, a commit
   that adds a compose file besides `docker-compose.yml`, and an
   unapproved change to `docker-compose.yml` or `docker/Caddyfile` (the workflow
   fails with `::error::Not deploying ...`; see
   [Approving a host change](#approving-a-host-change)). Otherwise it checks out
   that SHA (detached), writes `TELEGRAM_BOT_TOKEN` into `.env` (only that line),
   warns if the checkout's copies of the toolkit scripts differ from the installed
   ones, and runs the toolkit's `upgrade.sh` with `DIPLOMACY_IMAGE_TAG=<sha>`,
   which:
   1. runs `ensure_env.sh` (fills any missing secret);
   2. `docker compose pull` of the four services (`docker-compose.yml` names
      them `ghcr.io/tenderi/diplomacy-<service>:${DIPLOMACY_IMAGE_TAG}`;
      `postgres` and `caddy` come with step 3). **If the pull fails**, it
      prints a `::warning::` (shown on the workflow run) and builds the images
      on the host instead, as every deploy did before: a slower deploy, not a
      broken one. A failed build leaves the running stack alone;
   3. `docker compose up -d --no-build --remove-orphans`. `postgres` and `caddy` are
      pinned by digest, so this first pulls a digest the host doesn't have yet (from
      Docker Hub, and only after the maintainer approved the change) and recreates that
      container; with an unchanged digest it leaves them running. If that pull fails,
      the deploy fails before anything is stopped;
   4. removes the images of ours that no container uses (by label: never
      another project's) and the dangling ones; after a build on the host it
      also empties the BuildKit build cache (`docker builder prune -af`),
      printing its size;
   5. waits for `http://127.0.0.1:8000/healthz`, re-applies the lead agent's
      read-only database role (`host/agent_db_role.sql`: revokes everything, then
      grants its column allow-list, so a new table or column stays unreadable
      until it is listed), and checks
      `http://127.0.0.1/api/healthz` (nginx → API), and **fails the workflow** if
      either does not answer.

The token travels on stdin, never in a command line.

**The GHCR packages must be public**, because the VPS pulls anonymously and
holds no registry credential. A package GitHub creates on the first push may
start out private, and the workflow's token cannot change that: on GitHub,
*Packages* → `diplomacy-api` (and `-bot`, `-web`, `-docs`) → *Package
settings* → *Change visibility* → *Public*. Until then every deploy falls back
to building on the host (the `::warning::` above). To check from anywhere:

```bash
tok=$(curl -fsS "https://ghcr.io/token?scope=repository:tenderi/diplomacy-api:pull" | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')
curl -fsSI -H "Authorization: Bearer $tok" \
  -H "Accept: application/vnd.oci.image.index.v1+json" \
  https://ghcr.io/v2/tenderi/diplomacy-api/manifests/<full sha>   # 200: public
```

**Rollback** is a deploy of the previous commit: *Actions* → *Deploy* → *Run
workflow* with the last good SHA (`gh workflow run deploy.yml -R
tenderi/diplomacy -f ref=<sha>`). Its images are still in GHCR, so `images`
skips the build and the host pulls exactly what ran before. Database
migrations are not rolled back; a rollback across a migration needs its
`downgrade` run by hand first.

One-time setup, from a machine that can SSH into the VPS (`HOST` is its address,
`REPO` your GitHub repository, e.g. `you/diplomacy`):

```bash
# 1. A dedicated deploy key for GitHub (no passphrase), installed for root. The
#    comment must be exactly github-actions-deploy: harden_host.sh finds the key by it
#    and gives it its forced command (install.sh runs harden_host.sh; run it again
#    after adding the key).
ssh-keygen -t ed25519 -f ~/.ssh/diplomacy_deploy -N "" -C "github-actions-deploy"
cat ~/.ssh/diplomacy_deploy.pub | ssh root@$HOST 'cat >> ~/.ssh/authorized_keys && cd ~/diplomacy && ./harden_host.sh'

# 2. Secrets and the gate.
gh secret set TELEGRAM_BOT_TOKEN -R $REPO           # paste the token from @BotFather
gh secret set VPS_HOST     -R $REPO --body "$HOST"
gh secret set VPS_SSH_KEY  -R $REPO < ~/.ssh/diplomacy_deploy
gh secret set VPS_HOST_KEY -R $REPO --body "$(ssh-keyscan -t ed25519 $HOST 2>/dev/null)"
gh variable set DEPLOY_CONTROL_ENABLED --body true -R $REPO
```

The host's address is a secret rather than a variable so that it is masked in the
(public) workflow logs. An optional repository variable overrides the login,
`VPS_USER` (`root`); the checkout is wherever `install.sh` ran. Until
`DEPLOY_CONTROL_ENABLED` is `true` the workflow is skipped, not red. On a fork, the
images go to your own GHCR namespace only if you change `ghcr.io/tenderi/` in
`docker-compose.yml`, `upgrade.sh` and `deploy.yml`; otherwise the host builds them.

The lead agent (`.github/workflows/lead-agent.yml`) has its own key, never the
deploy key; its forced command is `agent_shell.sh` (status, health, logs, journal, a
read-only `sql`, backup status). Its `sql` refuses a batch containing `SET`, `RESET`,
`set_config`, `DO`, `CREATE`, `WRITE` or `U&`, so the role's read-only default and 30 s
`statement_timeout` (per statement) cannot be lifted, and runs psql under `timeout 60`
inside the container, so a batch of many statements, and the locks it holds, ends after
60 s whatever it does. The role script also revokes the large-object write functions from
`PUBLIC` (they need no table privilege):

```bash
ssh-keygen -t ed25519 -f agent_key -N "" -C "diplomacy-lead-agent"   # this exact comment
cat agent_key.pub | ssh root@$HOST 'cat >> ~/.ssh/authorized_keys && cd ~/diplomacy && ./harden_host.sh'
ssh -i agent_key root@$HOST status    # prints the stack's status, and nothing else works
gh secret set VPS_AGENT_KEY -R $REPO < agent_key && rm agent_key agent_key.pub
```

### Approving a host change

A deploy that changes `docker-compose.yml` or `docker/Caddyfile` fails with
`::error::Not deploying <sha>`, and production stays on the deployed commit. A
deploy that changes `upgrade.sh`, `ensure_env.sh`, `backup.sh` or `host/` goes ahead
with a `::warning::`, but the host keeps running its installed copies. Either way, on
the VPS:

```bash
cd ~/diplomacy && git fetch origin && git checkout --detach <sha>
git diff $(cat /usr/local/lib/diplomacy/installed-from) <sha> -- docker-compose.yml docker/Caddyfile host/ '*.sh'
sudo ./install.sh --toolkit     # shows the same diff summary, asks, installs, records the hashes
```

then re-run the Deploy workflow (*Run workflow*, or `gh workflow run deploy.yml -R
tenderi/diplomacy`). Read the diff for anything that reaches outside this stack: a
new bind mount, `privileged`, a capability, the Docker socket, `network_mode: host`, a
Caddy site that serves files, or a script that reads outside the checkout.

### Updating Postgres and Caddy

`docker-compose.yml` pins both by digest (`postgres:16-alpine@sha256:...`), so they
change only through a reviewed commit. Renovate opens one PR for new digests, titled
`Host approval needed: ...` and labelled `host-approval`, and never merges it. While such
a change is merged but not approved on the host, every later deploy is refused too, so
merge it when you are about to do the steps above, and add these:

- **Before approving**, read the release notes between the two versions (`docker image
  inspect` shows `PG_VERSION` or `CADDY_VERSION`). For Postgres, look for a `REINDEX`,
  and take a backup: `sudo /usr/local/lib/diplomacy/backup.sh`.
- **Caddy** also serves the host's other sites, whose files are not in this repository.
  Check that the new version accepts all of them, as root in the checkout at the new
  commit, before the deploy. Nothing restarts. It takes the host's additions from the
  toolkit, or, on a host whose toolkit hasn't taken them in yet, from the checkout's
  untracked override, and compares the sites with those the running Caddy serves:

  ```bash
  (
    export COMPOSE_FILE="$PWD/docker-compose.yml"
    for f in /usr/local/lib/diplomacy/docker-compose.host.yml "$PWD/docker-compose.override.yml"; do
      if [ -f "$f" ]; then COMPOSE_FILE="$COMPOSE_FILE:$f"; break; fi
    done
    old() { docker compose exec -T caddy caddy "$@" --config /etc/caddy/Caddyfile </dev/null; }
    new() { docker compose run --rm -T --no-deps caddy caddy "$@" --config /etc/caddy/Caddyfile </dev/null; }
    sites() { "$1" adapt 2>/dev/null | grep -o '"host":\[[^]]*\]' | grep -o '"[^"]*\.[^"]*"' | sort -u; }
    docker compose pull postgres caddy
    now=$(sites old); next=$(sites new)
    printf 'Files: %s\nServed now:\n%s\nRead by the new Caddy:\n%s\n' "$COMPOSE_FILE" "$now" "$next"
    if new validate && [ -n "$now" ] && [ "$now" = "$next" ]; then echo "OK: same sites, valid"; else echo "STOP: do not deploy"; fi
  )
  ```

  `STOP` means the new Caddy rejects a file (the error is above it), or the two lists
  differ, so the check did not read what production serves. "Served now" must name every
  site on the host.
- **Expect a short outage** on that deploy: Postgres restarts (the API is recreated
  after it, and the bot queues what players send), and every site behind Caddy is
  unreachable for a few seconds. The data and the certificates are named volumes and stay.
- **Rollback** to a commit with another `docker-compose.yml` is refused like any other
  change to it: approve that commit the same way first. A Postgres minor version can
  normally go back (the on-disk format is the same); a new major can't read the old data
  directory and needs a dump and restore, so Renovate doesn't propose one.

Afterwards, `docker image ls --digests` shows whether the replaced images are still there;
`docker image rm` them once the new ones have proved themselves.

## Running by hand

On the VPS, in the checkout (`~/diplomacy`):

```bash
sudo /usr/local/lib/diplomacy/upgrade.sh           # what the deploy runs (the installed copy)
sudo /usr/local/lib/diplomacy/upgrade.sh --build   # build the images here instead of pulling them
docker compose ps
docker compose logs -f diplomacy_bot   # or diplomacy_api, diplomacy_web, postgres
docker compose restart diplomacy_bot
```

Every container logs to the host's systemd journal, so logs survive the container
being recreated on each deploy (a Docker json-file log is deleted with its container).
`docker compose logs` shows the current containers; to read further back:

```bash
journalctl COM_DOCKER_COMPOSE_SERVICE=diplomacy_api --since -2d        # or diplomacy_bot, ...
journalctl COM_DOCKER_COMPOSE_SERVICE=diplomacy_api -p err --since -7d  # errors only
```

The deploy leaves the checkout on a detached SHA; `upgrade.sh` by hand there
redeploys that SHA without pulling the code. `git checkout main` first to pull.
By hand, the image tag is the checked-out commit (`git rev-parse HEAD`): a commit
of `main` that went through the Deploy workflow has its images in GHCR; any other
falls back to building on the host, as does `--build` (use it when GHCR or
Actions is down). The host build needs the 2 GB swap and pins the CPU for a few
minutes (a cold build measured 138 s with the CPU saturated throughout), so
prefer pulling. After a successful start `upgrade.sh` records the tag as
`DIPLOMACY_IMAGE_TAG` in `.env`, so a bare `docker compose up -d` by hand keeps
the deployed images instead of building new ones.

## Admin operations

Admin routes take the `X-Admin-Token` header (`DIPLOMACY_ADMIN_TOKEN` in `.env`). They are
not exposed through the bot, which holds no admin token by design, nor through the public
site: nginx (`docker/web-nginx.conf.template`) answers **404** for every route that only the
admin token opens (`/api/admin/*`, `/api/games/import`, `/api/games/add_player`, and a game's
`export`, `restore/*` and `players/*/mark_inactive`), even with the right token. They answer
only on the API's own loopback port, `127.0.0.1:8000`. On the VPS:

```bash
cd ~/diplomacy
ADMIN="X-Admin-Token: $(grep ^DIPLOMACY_ADMIN_TOKEN= .env | cut -d= -f2-)"
curl -X DELETE -H "$ADMIN" http://127.0.0.1:8000/admin/games/42    # delete one game (players are told)
curl -H "$ADMIN" http://127.0.0.1:8000/games/42/export > game42.json  # saved-game export
curl -H "$ADMIN" "http://127.0.0.1:8000/admin/feedback?limit=50"      # player feedback, newest first
```

## Backups

`backup.sh` writes `pg_dump | gzip` to `/var/backups/diplomacy/` and keeps 14
days (`BACKUP_DIR`, `BACKUP_KEEP_DAYS` override), then **copies the folder off-host**
with rclone and deletes remote copies older than 60 days
(`BACKUP_REMOTE_KEEP_DAYS`). `/etc/cron.d/diplomacy-backup` runs it nightly at
03:17 UTC, logging to `/var/log/diplomacy-backup.log`. The job runs the host
toolkit's copy of `backup.sh`, never the checkout's: rclone's config holds the
backup store's key, so no deploy changes what root runs at night.
`install.sh` (and `--toolkit`) runs its `backup.sh --install`, which (re)installs
that job and, if rclone is missing or older than 1.64 (Ubuntu's own package is
years older), installs the release `backup.sh` pins: a fixed version from
rclone.org with a sha256 for amd64 and arm64. A download that doesn't match
installs nothing and fails the run; other architectures need rclone by hand.

The remote is `BACKUP_RCLONE_REMOTE` (in `.env`; default
`offsite:diplomacy-backups`, i.e. a remote named `offsite`). Until a remote with
that name exists, the upload is skipped with a note in the log and backups stay
on the VPS disk only. Once it exists, a failed upload makes the run exit
non-zero with an `ERROR:` line (the local dump is kept either way).

### One-time setup: an append-only S3 bucket

The VPS is the public, least-trusted host, so the backup store must not trust
it, and it must hold no login that reaches anything but the backups (never a
personal cloud account): whoever controls the VPS controls whatever key rclone holds. Give it a key
that can **add backups but never delete them**, and let the store expire old
copies itself. With Amazon S3:

- A private bucket with **versioning on** (an overwrite keeps the old version),
  default encryption, public access blocked, and a bucket policy denying
  requests without TLS (`aws:SecureTransport` false).
- **Lifecycle rules**: expire the dated dumps (prefix
  `diplomacy-backups/diplomacy-`) after about 16 days, just above the 14 local
  days so a file is never uploaded twice, and noncurrent versions after a week.
  The script's own 60-day prune then never finds anything.
- An IAM user for the VPS allowed only `s3:ListBucket` on the bucket and
  `s3:PutObject`, `s3:GetObject`, `s3:AbortMultipartUpload`,
  `s3:ListMultipartUploadParts` on its objects, with an explicit **Deny** on
  `s3:DeleteObject`, `s3:DeleteObjectVersion` and on changing the bucket's
  versioning, lifecycle and policy.

Then, as root on the VPS, with that user's access key:

```bash
rclone config create s3backup s3 provider=AWS region=<region> \
    location_constraint=<region> no_check_bucket=true \
    access_key_id=<id> secret_access_key=<secret>
rclone config create offsite alias remote=s3backup:<bucket>   # backup.sh's default name
chmod 600 /root/.config/rclone/rclone.conf
cd ~/diplomacy && ./backup.sh   # expect "off-host copy done"
```

Other projects on the host can share the bucket under their own prefixes
(`offsite:<project>-backups`). Any other rclone backend works too: name the
remote `offsite`, or set `BACKUP_RCLONE_REMOTE`, with a credential limited to the
backup store, as above. Check the tail of
`/var/log/diplomacy-backup.log` now and then; every successful night ends with
`off-host copy done`. An installed rclone of 1.64 or newer is left alone. To move
to a newer pinned release (after bumping the pin in `backup.sh`, see its
comment), `dpkg -r rclone && sudo ./install.sh --toolkit`.

Restore into an empty database:

```bash
docker compose stop diplomacy_api diplomacy_bot
docker compose exec -T postgres dropdb -U diplomacy diplomacy_db
docker compose exec -T postgres createdb -U diplomacy diplomacy_db
gunzip -c /var/backups/diplomacy/diplomacy-<stamp>.sql.gz \
  | docker compose exec -T postgres psql -q -U diplomacy diplomacy_db
docker compose up -d
```

## Monitoring

- **Error alerts** in Telegram, with `DIPLOMACY_ADMIN_TELEGRAM_ID` set (see
  [Secrets](#secrets)). Every 5xx the API returns is logged at ERROR with its method
  and path, including a 500 a route raised on purpose, so it is alerted like any other
  error. The API's alerts travel the bot outbox; the bot sends its own directly,
  since they mostly happen while the API is down.
- `/queue` in Telegram: server reachability, this player's queued writes, and
  the last few delivered/refused ones.
- `docker compose ps` -- Postgres, the API, the bot, nginx and the docs site
  report `healthy` (Caddy has no healthcheck; `upgrade.sh` checks the site
  through it). The bot's healthcheck watches a heartbeat file both of its
  background loops touch, so a wedged bot is restarted by Docker. The checks are cheap on purpose: the API's is a
  bash `/dev/tcp` request to `/healthz` (no Python start-up), and both it and Postgres's
  poll every 60 s, every 2 s (`start_interval`, Docker >= 25) until first healthy.
- `docker compose logs diplomacy_bot` logs `API unreachable; player writes are
  being queued locally` once when the API drops and `API reachable again; N
  queued write(s) waiting` once when it returns, not on every poll.
- Disk: `df -h /` and `docker system df`. Every deploy empties the build
  cache, which once took 6.5 GB of the 20 GB disk unpruned. A capped prune
  (`--max-used-space`) is not enough: it skips the records `docker system df`
  calls shared, and those held 2.8 GB of real disk.
- Pending notifications:
  `curl -H "X-Bot-Secret: $(grep ^DIPLOMACY_BOT_SECRET= .env | cut -d= -f2-)" http://127.0.0.1:8000/bot/outbox/stats`.

## Troubleshooting

- **Bot replies "The game server is unreachable right now".** The API is
  down or restarting. Writes are queued; reads fail until it returns.
  `docker compose ps`, `docker compose logs diplomacy_api`.
- **The site returns 502 on `/api/…`.** Same cause, seen from nginx. nginx
  resolves the API per request, so a recreated API container is picked up
  within 10 seconds without restarting nginx.
- **401 "requires the 'X-Bot-Secret' header" in the bot log.** The bot and
  API disagree on `DIPLOMACY_BOT_SECRET`, which should be impossible with one
  `.env`: a container is running from an older `.env`. `docker compose up -d`
  recreates it.
- **A queued order was refused: "composed at ... but the turn was processed
  at ...".** Working as designed: the deadline passed while the API was down.
  The player is told; the orders were not applied to the new phase.
- **A notification arrived twice.** The bot sent it, then could not reach the
  API to ack it, so the row came back on the next poll. At-least-once is the
  deliberate side of this trade.
- **`/queue` shows attempts climbing but the server is reachable.** The entry
  at the head of the queue is being answered with a 5xx -- the API is up but
  unhealthy, most likely Postgres. `docker compose logs diplomacy_api postgres`.
  A 502/503/504 is retried for as long as it lasts; any other 5xx (a 500) only
  8 times, after which the entry is reported to its player as not
  delivered ("The server kept failing") and the queue moves on.
- **The deploy failed at "API not healthy after 90s".** Usually a migration
  error: `docker compose logs diplomacy_api` shows the Alembic traceback. The
  old containers were already replaced, so fix forward (or deploy an older
  SHA via *Run workflow*).
