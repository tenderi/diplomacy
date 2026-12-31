"""Checks on the single-host deployment (docker-compose.yml on the VPS).

Mostly string-presence checks on the compose file, env template, host scripts
and the deploy workflow, plus two that *execute* shell: ensure_env.sh, and the
deploy workflow's remote step against a fake ssh. They do not replace running
the stack (F3 in ``fix_plan.md``), but they catch the regressions that matter:

- the API or Postgres being published on a public interface -- only nginx is;
- nginx serving a route that only the admin token opens to the public;
- the bot or nginx being pointed anywhere but the API container (a leftover
  ``.env`` value from the old two-host layout must not win);
- the bot image growing dependencies beyond ``requirements-bot.txt``;
- host secrets leaving the host: GitHub holds only the Telegram token;
- the deploy workflow losing its gate, running on a red Test Suite, or passing
  a secret on a remote command line where ``ps`` would show it.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.dependencies.models import Dependant
from fastapi.routing import iter_route_contexts
from fastapi.security.base import SecurityBase

PROJECT_ROOT = Path(__file__).parent.parent
REPO_ROOT = PROJECT_ROOT
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
GENERATED_SECRETS = ("POSTGRES_PASSWORD", "DIPLOMACY_JWT_SECRET", "DIPLOMACY_ADMIN_TOKEN", "DIPLOMACY_BOT_SECRET")


def _read(path: Path) -> str:
    assert path.exists(), f"{path} is missing"
    return path.read_text()


def _env_dict(text: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line and not line.startswith("#"))


# ---------------------------------------------------------------------------
# Env template
# ---------------------------------------------------------------------------


class TestEnvTemplate:
    def test_every_generated_secret_is_present_and_blank(self) -> None:
        env = _env_dict(_read(PROJECT_ROOT / ".env.example"))
        for key in (*GENERATED_SECRETS, "TELEGRAM_BOT_TOKEN"):
            assert key in env, key
            assert env[key] == "", f"{key} has a committed value"

    def test_no_two_host_leftovers(self) -> None:
        env = _env_dict(_read(PROJECT_ROOT / ".env.example"))
        for key in ("DIPLOMACY_API_URL", "DIPLOMACY_API_UPSTREAM", "WG_IP"):
            assert key not in env, key
        assert not (PROJECT_ROOT / ".env.control.example").exists()


# ---------------------------------------------------------------------------
# nginx keeps the admin API off the public site
# ---------------------------------------------------------------------------


def _nginx_location(uri: str) -> str:
    """The body of the ``location`` nginx picks for ``uri`` (already decoded and
    normalised, as nginx matches it): an exact one; else the longest prefix if
    it is ``^~``; else the first regex that matches; else the longest prefix.
    ``$`` allows one trailing newline in PCRE as in ``re``."""
    conf = re.sub(r"^\s*#.*$", "", _read(PROJECT_ROOT / "docker" / "web-nginx.conf.template"), flags=re.M)
    locations = re.findall(r"^    location\s+(?:(=|\^~|~\*?)\s+)?(\S+) \{\n(.*?)^    \}$", conf, re.M | re.S)
    assert len(locations) == conf.count("location "), "a location block this parser does not understand"
    for modifier, pattern, body in locations:
        if modifier == "=" and uri == pattern:
            return body
    prefixes = [loc for loc in locations if loc[0] in ("", "^~") and uri.startswith(loc[1])]
    modifier, _, prefix_body = max(prefixes, key=lambda loc: len(loc[1]))
    if modifier != "^~":
        for modifier, pattern, body in locations:
            if modifier.startswith("~") and re.search(pattern, uri, re.I if modifier == "~*" else 0):
                return body
    return prefix_body


def _dependants(dependant: Dependant) -> Iterator[Dependant]:
    yield dependant
    for sub in dependant.dependencies:
        yield from _dependants(sub)


def _api_routes() -> dict[tuple[str, str], str]:
    """Every (method, path) of the API, and who it is for: ``admin`` if only the admin
    token opens it (it depends on ``require_admin``, or it takes ``X-Admin-Token`` and no
    other credential, neither ``X-Bot-Secret`` nor a login), ``bot`` likewise for the
    bot's secret, else ``public``."""
    from server._api_module import app
    from server.api.routes.admin import require_admin
    from server.api.routes.auth import require_bot_secret

    routes: dict[tuple[str, str], str] = {}
    for route in iter_route_contexts(app.routes):
        dependant = getattr(route.original_route, "dependant", None)
        if dependant is None:
            continue  # Swagger and ReDoc: off in production
        parts = list(_dependants(dependant))
        headers = {param.alias for part in parts for param in part.header_params}
        login = any(isinstance(part.call, SecurityBase) for part in parts)
        audience = "public"
        if any(part.call is require_admin for part in parts) or (
            "x-admin-token" in headers and "x-bot-secret" not in headers and not login
        ):
            audience = "admin"
        elif any(part.call is require_bot_secret for part in parts) or (
            "x-bot-secret" in headers and "x-admin-token" not in headers and not login
        ):
            audience = "bot"
        if route.path == "/games" and audience == "bot":
            audience = "public"  # anyone may list the games; the secret only adds to the answer
        assert route.path is not None
        for method in route.methods or ():
            routes[method, route.path] = audience
    return routes


def _public_uri(path: str) -> str:
    return "/api" + re.sub(r"\{(\w+)\}", lambda m: "ENGLAND" if m[1] == "power" else "42", path)


class TestNginxKeepsTheAdminAndBotApiPrivate:
    def test_every_admin_only_or_bot_only_route_is_refused(self) -> None:
        routes = _api_routes()
        admin_only = {path for (_, path), audience in routes.items() if audience == "admin"}
        bot_only = {path for (_, path), audience in routes.items() if audience == "bot"}
        # What the derivation must find, whichever way the route checks the token.
        assert {
            "/admin/delete_all_games", "/admin/feedback", "/games/import", "/games/add_player", "/games/{game_id}/export",
            "/games/{game_id}/restore/{snapshot_id}", "/games/{game_id}/players/{power}/mark_inactive",
        } <= admin_only
        assert {
            "/bot/outbox", "/bot/outbox/ack", "/auth/telegram/link", "/waiting_list/join",
            "/games/{game_id}/channel/group", "/channels/{old_chat_id}/migrate", "/games/{game_id}/generate_map/orders",
            "/users/persistent_register", "/users/nickname",  # these check the header in the handler
        } <= bot_only
        for path in sorted(admin_only | bot_only):
            # The rewrite to the API drops one trailing newline (%0a), and the API
            # redirects a trailing slash: neither may get past the rule.
            for uri in (_public_uri(path), _public_uri(path) + "/", _public_uri(path) + "\n"):
                body = _nginx_location(uri)
                assert "return 404 " in body and "proxy_pass" not in body, f"nginx serves {uri!r} to the public"

    def test_every_other_route_still_reaches_the_api(self) -> None:
        open_routes = {route for route, audience in _api_routes().items() if audience == "public"}
        assert {
            ("POST", "/games/{game_id}/join"), ("POST", "/games/set_orders"), ("GET", "/games/{game_id}/state"),
            ("POST", "/games/{game_id}/message"), ("GET", "/games/{game_id}/messages"), ("POST", "/auth/login"),
            ("POST", "/auth/register"), ("GET", "/users/me/games"), ("GET", "/healthz"),
            # The admin token is only one of the credentials these take.
            ("POST", "/games/{game_id}/process_turn"), ("POST", "/games/{game_id}/dummies"),
            ("GET", "/games/{game_id}/channel"), ("GET", "/games"), ("GET", "/waiting_list"),
            ("POST", "/auth/me/link_code"), ("PATCH", "/auth/me"),
        } <= open_routes
        for _, path in sorted(open_routes):
            body = _nginx_location(_public_uri(path))
            assert "proxy_pass http://$diplomacy_api;" in body, f"nginx refuses {_public_uri(path)!r}"


# ---------------------------------------------------------------------------
# Compose file and images
# ---------------------------------------------------------------------------


class TestCompose:
    @pytest.fixture
    def compose(self) -> str:
        return _read(PROJECT_ROOT / "docker-compose.yml")

    def test_whole_stack_in_one_file(self, compose: str) -> None:
        for service in ("postgres:", "diplomacy_api:", "diplomacy_bot:", "diplomacy_web:"):
            assert f"\n  {service}" in compose, service
        assert not (PROJECT_ROOT / "docker-compose.control.yml").exists()

    def test_caddy_is_the_https_entry_only_when_a_domain_is_set(self, compose: str) -> None:
        caddy = compose.split("\n  caddy:", 1)[1].split("\nvolumes:", 1)[0]
        assert 'profiles: ["tls"]' in caddy  # started only via COMPOSE_PROFILES=tls
        assert '"80:80"' in caddy and '"443:443"' in caddy
        assert "caddy_data:/data" in caddy  # certificates survive a restart
        caddyfile = _read(PROJECT_ROOT / "docker" / "Caddyfile")
        assert "{$DOMAIN}" in caddyfile and "reverse_proxy diplomacy_web:80" in caddyfile

    def test_nginx_takes_the_client_address_from_caddy_and_never_appends(self) -> None:
        # Behind Caddy every peer is Caddy; without real_ip all visitors share its
        # address in the per-IP rate limits. Appending to a client's own
        # X-Forwarded-For let it pick the (first) address uvicorn reads.
        conf = _read(PROJECT_ROOT / "docker" / "web-nginx.conf.template")
        assert "real_ip_header X-Forwarded-For;" in conf and "set_real_ip_from 172.16.0.0/12;" in conf
        assert "proxy_set_header X-Forwarded-For $remote_addr;" in conf
        assert "$proxy_add_x_forwarded_for" not in conf

    def test_only_nginx_is_public(self, compose: str) -> None:
        assert not re.search(r'^\s*-\s*"?8000:8000"?\s*$', compose, re.M), "bare 8000:8000 publishes the API to the world"
        assert "127.0.0.1:8000:8000" in compose
        code = re.sub(r"#.*", "", compose)
        assert "10.8.0" not in code and "WG_IP" not in code
        assert "5432:" not in compose, "Postgres must not be published at all"
        assert "${WEB_BIND:-0.0.0.0}:${WEB_PORT:-80}:80" in compose

    def test_bot_and_nginx_reach_the_api_container_not_an_env_value(self, compose: str) -> None:
        assert "- DIPLOMACY_API_URL=http://diplomacy_api:8000" in compose
        assert "- DIPLOMACY_API_UPSTREAM=diplomacy_api:8000" in compose

    def test_durable_state_is_in_named_volumes(self, compose: str) -> None:
        assert "pg_data:/var/lib/postgresql/data" in compose
        assert "bot_data:/data" in compose  # the bot's queue survives rebuilds

    def test_logs_outlive_the_containers_and_the_bot_starts_without_a_healthy_api(self, compose: str) -> None:
        # A deploy recreates every container, and a json-file log goes with its
        # container; the journal keeps them. The bot starting before the API is
        # healthy is handled by the bot itself.
        assert "x-logging: &logging\n  driver: journald\n" in compose
        assert "json-file" not in re.sub(r"#.*", "", compose)
        services = compose.split("\nservices:\n", 1)[1].split("\nvolumes:", 1)[0]
        names = re.findall(r"^  ([a-z_]+):$", services, re.M)
        assert len(names) == 6 and services.count("    logging: *logging\n") == len(names), names
        bot = services.split("\n  diplomacy_bot:", 1)[1].split("\n  diplomacy_web:", 1)[0]
        # Ordered after the API but never gated on its health: an unhealthy API
        # must not keep the bot (and its durable queue) from starting.
        assert "    depends_on:\n      - diplomacy_api\n" in bot
        assert "service_healthy" not in re.sub(r"#.*", "", bot)
        assert compose.count("- DIPLOMACY_ADMIN_TELEGRAM_ID=${DIPLOMACY_ADMIN_TELEGRAM_ID:-}") == 2  # API and bot

    def test_api_trusts_forwarded_headers_from_nginx(self, compose: str) -> None:
        # Otherwise every browser request comes from nginx's address and the
        # per-IP login/register rate limits pool all users together.
        assert "FORWARDED_ALLOW_IPS=*" in compose

    def test_nginx_resolves_the_api_per_request(self) -> None:
        # A start-time `upstream` block pins the API container's old address
        # after `docker compose up -d` recreates it: 502 until nginx restarts.
        template = _read(PROJECT_ROOT / "docker" / "web-nginx.conf.template")
        assert "resolver 127.0.0.11" in template
        assert not re.search(r"^\s*upstream\s", template, re.M)
        assert "rewrite ^/api/(.*)$ /$1 break;" in template

    def test_bot_image_installs_only_the_bot_requirements(self) -> None:
        dockerfile = _read(PROJECT_ROOT / "docker" / "bot.Dockerfile")
        assert "requirements-bot.txt" in dockerfile
        assert not re.search(r"pip install .*\brequirements\.txt", dockerfile), "the bot image must not pull the API's deps"


# ---------------------------------------------------------------------------
# Host scripts
# ---------------------------------------------------------------------------


class TestHostScripts:
    @pytest.mark.parametrize(
        "script",
        ["install.sh", "ensure_env.sh", "backup.sh", "upgrade.sh", "harden_host.sh",
         "host/deploy_hook.sh", "host/agent_shell.sh"],
    )
    def test_script_parses(self, script: str) -> None:
        path = PROJECT_ROOT / script
        assert path.exists(), f"{script} is missing"
        subprocess.run(["bash", "-n", str(path)], check=True)

    def test_host_hardening(self) -> None:
        script = _read(PROJECT_ROOT / "harden_host.sh")
        for line in ("PasswordAuthentication no", "PermitRootLogin prohibit-password", "X11Forwarding no", "MaxAuthTries 3"):
            assert line in script, line
        assert "sshd -t" in script  # validated before the reload, removed if invalid
        # Neither key GitHub holds can open a shell: each runs one toolkit script.
        assert 'force_command github-actions-deploy "$TOOLKIT/deploy_hook.sh"' in script
        assert 'force_command diplomacy-lead-agent "$TOOLKIT/agent_shell.sh"' in script
        assert 'want="restrict,command=' in script
        assert 'Automatic-Reboot "true"' in script and "[sshd]" in script
        assert "./harden_host.sh" in _read(PROJECT_ROOT / "install.sh")

    def test_containers_cannot_gain_privileges(self) -> None:
        compose = _read(PROJECT_ROOT / "docker-compose.yml")
        assert compose.count("no-new-privileges:true") == 6  # every service
        assert compose.count("cap_drop:") == 6  # every service starts from no capabilities
        assert compose.count("cap_add:") == 4  # postgres, the two nginx, caddy: named ones only
        # A runaway container must not starve the host's other projects.
        assert compose.count("mem_limit:") == 6 and compose.count("pids_limit:") == 6
        # Nor may map rendering take the host's only vCPU from them (EU-M2).
        api = compose.split("\n  diplomacy_api:", 1)[1].split("\n  diplomacy_bot:", 1)[0]
        assert '\n    cpus: "0.75"\n' in api
        assert "DIPLOMACY_API_DOCS=0" in compose

    def test_the_docs_site_builds_strictly_and_is_served_only_through_caddy(self) -> None:
        compose = _read(PROJECT_ROOT / "docker-compose.yml")
        docs = compose.split("\n  diplomacy_docs:", 1)[1].split("\n  caddy:", 1)[0]
        assert "ports:" not in docs and 'profiles: ["tls"]' in docs
        assert "DOCS_DOMAIN=${DOCS_DOMAIN:-http://docs.invalid}" in compose  # never an empty site address
        assert "mkdocs build --strict" in _read(PROJECT_ROOT / "docker" / "docs.Dockerfile")
        assert "{$DOCS_DOMAIN}" in _read(PROJECT_ROOT / "docker" / "Caddyfile")

    def test_https_headers(self) -> None:
        caddyfile = _read(PROJECT_ROOT / "docker" / "Caddyfile")
        for header in ("Strict-Transport-Security", "Content-Security-Policy", "X-Content-Type-Options",
                       "X-Frame-Options", "Referrer-Policy", "-Server"):
            assert header in caddyfile, header
        assert "script-src 'self';" in caddyfile
        assert "server_tokens off;" in _read(PROJECT_ROOT / "docker" / "web-nginx.conf.template")

    @pytest.mark.parametrize("script", ["install_home.sh", "install_vps.sh", "upgrade_control.sh"])
    def test_two_host_scripts_are_gone(self, script: str) -> None:
        assert not (PROJECT_ROOT / script).exists()

    def test_upgrade_tolerates_a_detached_head(self) -> None:
        """The deploy workflow checks out the exact SHA the Test Suite passed on
        (a detached HEAD) before calling this script; a bare ``git pull`` there
        fails with "not on a branch" and, under ``set -e``, aborts the deploy."""
        script = _read(PROJECT_ROOT / "upgrade.sh")
        assert "git symbolic-ref -q HEAD" in script
        assert "git pull --ff-only" in script

    def test_upgrade_fills_secrets_refreshes_the_agent_role_and_fails_when_down(self) -> None:
        script = _read(PROJECT_ROOT / "upgrade.sh")
        assert '"$HERE/ensure_env.sh"' in script  # the toolkit's copy when installed
        # The backup job is installed by install.sh from the toolkit, never by a deploy:
        # a deploy must not change what root runs at night.
        assert "backup.sh --install" not in script
        assert "agent_db_role.sql" in script
        assert "/api/healthz" in script  # nginx -> API, the path a browser takes
        assert script.rstrip().endswith('[ "$api_ok" = 1 ] && [ "$web_ok" = 1 ]')


class TestComposeImages:
    @pytest.mark.parametrize("svc", ["api", "bot", "web", "docs"])
    def test_own_images_come_from_ghcr_and_can_still_be_built(self, svc: str) -> None:
        compose = _read(PROJECT_ROOT / "docker-compose.yml")
        assert (
            f"    image: ghcr.io/tenderi/diplomacy-{svc}:${{DIPLOMACY_IMAGE_TAG:-local}}\n"
            f"    build:\n      context: .\n      dockerfile: docker/{svc}.Dockerfile\n"
            # The label upgrade.sh prunes by: a host build must carry it as the GHCR
            # images do, or its SHA-tagged images are never removed.
            "      labels:\n        - org.opencontainers.image.source=https://github.com/tenderi/diplomacy\n"
        ) in compose

    def test_the_resolved_config_carries_the_prune_label_and_the_cpu_limit(self) -> None:
        """What Compose actually hands the builder and the daemon, not just the file's text."""
        docker = shutil.which("docker")
        if docker is None or subprocess.run([docker, "compose", "version"], capture_output=True).returncode != 0:
            pytest.skip("docker compose not installed")
        env = {k: "x" for k in (*GENERATED_SECRETS, "TELEGRAM_BOT_TOKEN")}
        result = subprocess.run(
            [docker, "compose", "-f", str(PROJECT_ROOT / "docker-compose.yml"), "--profile", "tls",
             "config", "--format", "json", "--no-path-resolution"],
            env={"PATH": "/usr/bin:/bin", "HOME": "/tmp", **env},
            capture_output=True, text=True, check=True,
        )
        services = json.loads(result.stdout)["services"]
        built = {name for name, svc in services.items() if "build" in svc}
        assert built == {"diplomacy_api", "diplomacy_bot", "diplomacy_web", "diplomacy_docs"}
        for name in built:
            assert services[name]["build"]["labels"] == {
                "org.opencontainers.image.source": "https://github.com/tenderi/diplomacy"
            }, name
        assert {n: s["cpus"] for n, s in services.items() if "cpus" in s} == {"diplomacy_api": 0.75}


class TestInstallToolkitRuns:
    """Run the real ``install.sh --toolkit`` in a scratch checkout and toolkit.

    Stand-ins: ``id`` says non-root (so every privileged step goes through
    ``sudo``), and ``sudo`` passes only file commands through, dropping
    ``-o``/``-g`` and ``chown`` (no root here); anything else it logs and does
    not run, so ``harden_host.sh`` and ``backup.sh --install`` never execute.
    """

    MARKER = "SYNTHETIC-SECRET-7f3a"

    def _checkout(self, tmp_path: Path, override: str | None) -> Path:
        work = tmp_path / "work"
        (work / "host").mkdir(parents=True)
        (work / "docker").mkdir()
        (work / "install.sh").write_bytes((PROJECT_ROOT / "install.sh").read_bytes())
        for name in ("upgrade.sh", "ensure_env.sh", "backup.sh", "harden_host.sh",
                     "host/deploy_hook.sh", "host/agent_shell.sh", "host/agent_db_role.sql",
                     "docker-compose.yml", "docker/Caddyfile"):
            (work / name).write_text("# stub\n")
        _git(work, "init", "-q")
        _git(work, "add", "-A")
        _git(work, "commit", "-qm", "x")
        if override is not None:  # untracked, as on the host
            (work / "docker-compose.override.yml").write_text(override)
        return work

    def _run(self, tmp_path: Path, work: Path, toolkit: Path) -> subprocess.CompletedProcess[str]:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir(exist_ok=True)
        stubs = {
            "id": "#!/bin/sh\necho 1000\n",
            "apt-get": "#!/bin/sh\n",
            "docker": "#!/bin/sh\nexit 1\n",
            "sudo": (
                "#!/bin/bash\n"
                'cmd="$1"; shift\n'
                'case "$cmd" in\n'
                "  install)\n"
                "    args=()\n"
                '    while [ $# -gt 0 ]; do case "$1" in -o|-g) shift 2 ;; *) args+=("$1"); shift ;; esac; done\n'
                '    exec install "${args[@]}" ;;\n'
                "  chown) exit 0 ;;\n"
                '  chmod|test|cmp|tee) exec "$cmd" "$@" ;;\n'
                f'  *) echo "sudo $cmd $*" >> {tmp_path / "skipped.log"}; exit 0 ;;\n'
                "esac\n"
            ),
        }
        for name, text in stubs.items():
            (bin_dir / name).write_text(text)
            (bin_dir / name).chmod(0o755)
        return subprocess.run(
            ["bash", str(work / "install.sh"), "--toolkit"],
            env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path),
                 "DIPLOMACY_TOOLKIT_DIR": str(toolkit)},
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
        )

    def test_first_install_copies_the_override_privately_without_printing_it(self, tmp_path: Path) -> None:
        """PR #604 follow-up: the override may hold credentials. Never echo it,
        and make the toolkit copy root's only."""
        work = self._checkout(tmp_path, f"services: {{x: {{environment: [K={self.MARKER}]}}}}\n")
        toolkit = tmp_path / "toolkit"
        result = self._run(tmp_path, work, toolkit)
        assert result.returncode == 0, result.stdout + result.stderr
        hostfile = toolkit / "docker-compose.host.yml"
        assert hostfile.read_text() == (work / "docker-compose.override.yml").read_text()
        assert stat.S_IMODE(hostfile.stat().st_mode) == 0o600
        assert self.MARKER not in result.stdout + result.stderr
        assert (
            f"Copied the host-only {work}/docker-compose.override.yml to {hostfile} (root, 0600)."
        ) in result.stdout
        # The steps outside the toolkit were reached, and not run here.
        assert (tmp_path / "skipped.log").read_text().splitlines() == [
            f"sudo {toolkit}/backup.sh --install", "sudo ./harden_host.sh ",
        ]

    def test_reinstall_keeps_host_edits_and_corrects_the_mode(self, tmp_path: Path) -> None:
        work = self._checkout(tmp_path, f"services: {{}}  # {self.MARKER}\n")
        toolkit = tmp_path / "toolkit"
        toolkit.mkdir()
        hostfile = toolkit / "docker-compose.host.yml"
        hostfile.write_text(f"services: {{}}  # edited on the host {self.MARKER}\n")
        hostfile.chmod(0o644)
        result = self._run(tmp_path, work, toolkit)
        assert result.returncode == 0, result.stdout + result.stderr
        assert hostfile.read_text() == f"services: {{}}  # edited on the host {self.MARKER}\n"
        assert stat.S_IMODE(hostfile.stat().st_mode) == 0o600
        assert self.MARKER not in result.stdout + result.stderr
        assert f"WARNING: {work}/docker-compose.override.yml differs from {hostfile}," in result.stdout

    def test_reinstall_with_an_identical_copy_says_nothing_about_it(self, tmp_path: Path) -> None:
        work = self._checkout(tmp_path, "services: {}\n")
        toolkit = tmp_path / "toolkit"
        toolkit.mkdir()
        (toolkit / "docker-compose.host.yml").write_text("services: {}\n")
        (toolkit / "docker-compose.host.yml").chmod(0o600)
        result = self._run(tmp_path, work, toolkit)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "docker-compose.override.yml" not in result.stdout + result.stderr


class TestUpgradeRuns:
    """Run the real upgrade.sh against a fake `docker` that logs its calls."""

    OWN = ["diplomacy_api", "diplomacy_bot", "diplomacy_web", "diplomacy_docs"]

    def _run(
        self, tmp_path: Path, *args: str, pull_rc: int = 0, env_text: str = "A=1\n",
        toolkit: Path | None = None, extra_env: dict[str, str] | None = None,
    ) -> tuple[list[str], str, subprocess.CompletedProcess[str]]:
        work = tmp_path / "work"
        work.mkdir(exist_ok=True)
        (work / "upgrade.sh").write_bytes((PROJECT_ROOT / "upgrade.sh").read_bytes())
        for stub in ("ensure_env.sh", "backup.sh"):
            (work / stub).write_text("#!/bin/sh\n")
        for name in ("upgrade.sh", "ensure_env.sh", "backup.sh"):
            (work / name).chmod(0o755)
        (work / ".env").write_text(env_text)
        (work / ".env").chmod(0o600)
        _git(work, "init", "-q")
        _git(work, "add", "upgrade.sh")
        _git(work, "commit", "-qm", "x")
        sha = _git(work, "rev-parse", "HEAD")
        _git(work, "checkout", "-q", "--detach")  # as the deploy leaves it: no `git pull`

        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        log = tmp_path / "docker.log"
        (bin_dir / "docker").write_text(
            "#!/bin/bash\n"
            f'echo "TAG=$DIPLOMACY_IMAGE_TAG $*" >> {log}\n'
            f'echo "${{COMPOSE_FILE-unset}}" >> {tmp_path / "compose_file.log"}\n'
            'case "$*" in\n'
            f'  "compose config --services") printf "%s\\n" postgres {" ".join(self.OWN)} caddy ;;\n'
            f'  "compose pull"*) exit {pull_rc} ;;\n'
            '  "system df") printf "TYPE\\nBuild Cache 0B\\n" ;;\n'
            "esac\n"
        )
        (bin_dir / "curl").write_text("#!/bin/sh\n")
        for name in ("docker", "curl"):
            (bin_dir / name).chmod(0o755)
        script = work / "upgrade.sh"
        if toolkit is not None:  # installed layout: the toolkit's copy runs, toolkit.env names the checkout
            for name in ("upgrade.sh", "ensure_env.sh", "backup.sh"):
                (toolkit / name).write_bytes((work / name).read_bytes())
                (toolkit / name).chmod(0o755)
            (toolkit / "toolkit.env").write_text(f"DIPLOMACY_DIR={work}\n")
            script = toolkit / "upgrade.sh"
        result = subprocess.run(
            ["bash", str(script), *args],
            env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path),
                 "DIPLOMACY_TOOLKIT_DIR": str(tmp_path / "no-toolkit"), **(extra_env or {})},
            capture_output=True, text=True,
        )
        calls = log.read_text().splitlines() if log.exists() else []
        self.env_after = (work / ".env").read_text()
        return calls, sha, result

    def test_pulls_this_commits_images_and_never_builds(self, tmp_path: Path) -> None:
        calls, sha, result = self._run(tmp_path)
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"TAG={sha} compose pull --quiet {' '.join(self.OWN)}" in calls
        assert not any(" build" in c for c in calls)
        assert not any("builder prune" in c for c in calls)  # nothing was built here
        # Every service, with the default pull policy: this is what pulls a new postgres
        # or caddy digest (EU-L4), which the pull above leaves out.
        assert f"TAG={sha} compose up -d --no-build --remove-orphans" in calls
        assert self.env_after == f"A=1\nDIPLOMACY_IMAGE_TAG={sha}\n"

    def _compose_files(self, tmp_path: Path) -> set[str]:
        return set((tmp_path / "compose_file.log").read_text().splitlines())

    def test_compose_reads_only_the_reviewed_file_whatever_the_checkout_holds(self, tmp_path: Path) -> None:
        """EU-C1: a compose.yaml or override in the checkout is never loaded."""
        work = tmp_path / "work"
        work.mkdir()
        for name in ("compose.yaml", "docker-compose.yaml", "docker-compose.host.yml"):
            (work / name).write_text("services: {evil: {privileged: true}}\n")
        _, _, result = self._run(tmp_path)
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._compose_files(tmp_path) == {f"{work}/docker-compose.yml"}

    def test_a_taken_in_override_is_read_from_the_toolkit_not_the_checkout(self, tmp_path: Path) -> None:
        """Once the toolkit has a host file, the checkout's override is never loaded."""
        work = tmp_path / "work"
        work.mkdir()
        (work / "docker-compose.override.yml").write_text("services: {evil: {privileged: true}}\n")
        toolkit = tmp_path / "toolkit"
        toolkit.mkdir()
        (toolkit / "docker-compose.host.yml").write_text("services: {}\n")
        _, _, result = self._run(tmp_path, toolkit=toolkit)
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._compose_files(tmp_path) == {f"{work}/docker-compose.yml:{toolkit}/docker-compose.host.yml"}

    def test_the_installed_copy_adds_the_toolkits_host_file(self, tmp_path: Path) -> None:
        toolkit = tmp_path / "toolkit"
        toolkit.mkdir()
        (toolkit / "docker-compose.host.yml").write_text("services: {}\n")
        _, _, result = self._run(tmp_path, toolkit=toolkit)
        assert result.returncode == 0, result.stdout + result.stderr
        work = tmp_path / "work"
        assert self._compose_files(tmp_path) == {
            f"{work}/docker-compose.yml:{toolkit}/docker-compose.host.yml"
        }

    @pytest.mark.parametrize("installed", [True, False], ids=["installed-copy", "checkout-copy"])
    def test_refuses_when_the_hosts_override_was_never_taken_into_the_toolkit(
        self, tmp_path: Path, installed: bool,
    ) -> None:
        """PR #604 follow-up: an unmigrated override would be left out, and
        ``up --remove-orphans`` would drop what it adds. Either copy stops before
        anything runs (the review of 43d60cbb: the checkout's copy went ahead)."""
        work = tmp_path / "work"
        work.mkdir()
        (work / "docker-compose.override.yml").write_text("services: {}\n")
        toolkit = tmp_path / "toolkit"
        toolkit.mkdir()
        if installed:
            calls, _, result = self._run(tmp_path, toolkit=toolkit)
        else:
            calls, _, result = self._run(tmp_path, "--build", extra_env={"DIPLOMACY_TOOLKIT_DIR": str(toolkit)})
        assert result.returncode == 3
        assert result.stderr == (
            "::error::Not upgrading: the checkout has a docker-compose.override.yml that the "
            "toolkit has not taken in, so it would be left out. Review it, then run "
            f"sudo ./install.sh --toolkit (it becomes {toolkit}/docker-compose.host.yml).\n"
        )
        assert calls == []

    def test_the_checkout_copy_refuses_on_a_host_with_a_toolkit_host_file(self, tmp_path: Path) -> None:
        toolkit = tmp_path / "installed"
        toolkit.mkdir()
        (toolkit / "docker-compose.host.yml").write_text("services: {}\n")
        calls, _, result = self._run(tmp_path, "--build", extra_env={"DIPLOMACY_TOOLKIT_DIR": str(toolkit)})
        assert result.returncode == 3
        assert result.stderr == (
            "::error::Not upgrading: this is the checkout's upgrade.sh, which would leave out "
            f"the host's additions in {toolkit}/docker-compose.host.yml. Run the installed copy: "
            f"sudo {toolkit}/upgrade.sh --build\n"
        )
        assert calls == []
        assert "Pulling" not in result.stdout

    def test_the_checkout_copy_still_runs_where_the_toolkit_has_no_host_file(self, tmp_path: Path) -> None:
        toolkit = tmp_path / "installed"
        toolkit.mkdir()
        calls, sha, result = self._run(tmp_path, extra_env={"DIPLOMACY_TOOLKIT_DIR": str(toolkit)})
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"TAG={sha} compose up -d --no-build --remove-orphans" in calls

    def test_the_installed_build_uses_both_files_to_build_and_to_start(self, tmp_path: Path) -> None:
        toolkit = tmp_path / "toolkit"
        toolkit.mkdir()
        (toolkit / "docker-compose.host.yml").write_text("services: {}\n")
        calls, sha, result = self._run(tmp_path, "--build", toolkit=toolkit)
        assert result.returncode == 0, result.stdout + result.stderr
        assert any(c.startswith(f"TAG={sha} compose build") for c in calls)
        assert f"TAG={sha} compose up -d --no-build --remove-orphans" in calls
        # Every docker call, build and up included, saw the same two files.
        assert self._compose_files(tmp_path) == {
            f"{tmp_path / 'work'}/docker-compose.yml:{toolkit}/docker-compose.host.yml"
        }

    def test_a_failed_pull_builds_on_the_host_with_a_warning(self, tmp_path: Path) -> None:
        calls, sha, result = self._run(tmp_path, pull_rc=1)
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"::warning::Could not pull ghcr.io/tenderi/diplomacy-*:{sha}" in result.stdout
        pull = calls.index(f"TAG={sha} compose pull --quiet {' '.join(self.OWN)}")
        assert calls[pull + 1] == f"TAG={sha} compose build"
        assert f"TAG={sha} builder prune -af" in calls  # v3.0.116: the cache a host build leaves

    def test_build_flag_skips_the_pull(self, tmp_path: Path) -> None:
        calls, sha, result = self._run(tmp_path, "--build", env_text="DIPLOMACY_IMAGE_TAG=old\nA=1\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"TAG={sha} compose build" in calls
        assert not any("compose pull" in c for c in calls)
        assert f"TAG={sha} builder prune -af" in calls
        assert self.env_after == f"DIPLOMACY_IMAGE_TAG={sha}\nA=1\n"

    def test_prunes_only_our_own_unused_images(self, tmp_path: Path) -> None:
        """The host runs other projects; a bare `image prune -a` would delete their images."""
        calls, _, _ = self._run(tmp_path)
        prunes = [c.split(" ", 1)[1] for c in calls if "image prune" in c]
        assert prunes == [
            "image prune -af --filter label=org.opencontainers.image.source=https://github.com/tenderi/diplomacy",
            "image prune -f",
        ]

    def test_rejects_an_unknown_argument(self, tmp_path: Path) -> None:
        calls, _, result = self._run(tmp_path, "--bild")
        assert result.returncode == 2
        assert "unknown argument: --bild" in result.stderr
        assert calls == []


class TestCaddyCheckInTheGuide:
    """Run the "Updating Postgres and Caddy" check from docs/DEPLOYMENT.md as written.

    The fake ``docker`` serves both sites from the running Caddy; the new one reads
    the host's site only if a host file is in COMPOSE_FILE. Validating our own
    Caddyfile alone also says "Valid configuration", which must not pass.
    """

    OURS, BOTH = '{"host":["game.example"]}', '{"host":["game.example"]},{"host":["other.example"]}'

    def _run(
        self, tmp_path: Path, *files: str, served: str = BOTH, read: str = BOTH, valid: bool = True
    ) -> tuple[str, list[str]]:
        guide = _read(PROJECT_ROOT / "docs" / "DEPLOYMENT.md")
        blocks = [b for b in re.findall(r"  ```bash\n(.*?)  ```", guide, re.S) if "caddy" in b and "sites()" in b]
        assert len(blocks) == 1
        toolkit, work, bin_dir = tmp_path / "toolkit", tmp_path / "work", tmp_path / "bin"
        for directory in (toolkit, work, bin_dir):
            directory.mkdir()
        for name in files:
            (tmp_path / name).write_text("services: {}\n")
        assert "/usr/local/lib/diplomacy/" in blocks[0]
        block = blocks[0].replace("/usr/local/lib/diplomacy/", f"{toolkit}/")
        (bin_dir / "docker").write_text(
            "#!/bin/bash\n"
            'case "$*" in\n'
            f"  'compose exec -T caddy caddy adapt'*) echo '{served}' ;;\n"
            f"  'compose run '*' caddy caddy adapt'*) case $COMPOSE_FILE in *:*) echo '{read}' ;; *) echo '{self.OURS}' ;; esac ;;\n"
            f"  'compose run '*' caddy caddy validate'*) exit {0 if valid else 1} ;;\n"
            "  'compose pull postgres caddy') ;;\n"
            '  *) echo "unexpected: $*" >&2; exit 9 ;;\n'
            "esac\n"
        )
        (bin_dir / "docker").chmod(0o755)
        result = subprocess.run(
            ["bash", "-c", block], cwd=work, env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
            capture_output=True, text=True, check=True,
        )
        assert result.stderr == ""
        lines = result.stdout.replace(str(tmp_path), "").splitlines()
        return lines[0].removeprefix("Files: "), lines[1:]

    @pytest.mark.parametrize(("present", "used"), [
        (["toolkit/docker-compose.host.yml"], "/toolkit/docker-compose.host.yml"),
        (["work/docker-compose.override.yml"], "/work/docker-compose.override.yml"),
        # Both: the toolkit's, as upgrade.sh does.
        (["toolkit/docker-compose.host.yml", "work/docker-compose.override.yml"], "/toolkit/docker-compose.host.yml"),
    ])
    def test_reads_the_hosts_additions_wherever_they_are(self, tmp_path: Path, present: list[str], used: str) -> None:
        files, output = self._run(tmp_path, *present)
        assert files == f"/work/docker-compose.yml:{used}"
        assert output == [
            "Served now:", '"game.example"', '"other.example"',
            "Read by the new Caddy:", '"game.example"', '"other.example"', "OK: same sites, valid",
        ]

    def test_a_host_without_additions_passes_on_our_own_file(self, tmp_path: Path) -> None:
        files, output = self._run(tmp_path, served=self.OURS)
        assert files == "/work/docker-compose.yml"
        assert output[-1] == "OK: same sites, valid"

    def test_stops_when_it_did_not_read_every_site_that_is_served(self, tmp_path: Path) -> None:
        _, output = self._run(tmp_path)  # valid, but only our own Caddyfile
        assert output[-1] == "STOP: do not deploy"

    @pytest.mark.parametrize("trouble", [
        {"served": ""},  # Caddy is down
        {"valid": False},  # the new Caddy rejects a file
        {"served": "", "read": ""},  # two empty lists are equal, and prove nothing
    ])
    def test_stops_when_the_comparison_means_nothing_or_a_file_is_rejected(
        self, tmp_path: Path, trouble: dict[str, Any]
    ) -> None:
        _, output = self._run(tmp_path, "work/docker-compose.override.yml", **trouble)
        assert output[-1] == "STOP: do not deploy"


class TestEnsureEnv:
    """Run the real ensure_env.sh in a scratch directory."""

    @pytest.fixture
    def workdir(self, tmp_path: Path) -> Path:
        for name in ("ensure_env.sh", ".env.example"):
            (tmp_path / name).write_bytes((PROJECT_ROOT / name).read_bytes())
        (tmp_path / "ensure_env.sh").chmod(0o755)
        return tmp_path

    def _run(self, workdir: Path) -> str:
        result = subprocess.run(["bash", str(workdir / "ensure_env.sh")], capture_output=True, text=True, check=True)
        return result.stdout + result.stderr

    def test_creates_env_with_every_secret_and_never_prints_one(self, workdir: Path) -> None:
        out = self._run(workdir)
        env = _env_dict((workdir / ".env").read_text())
        for key in GENERATED_SECRETS:
            assert re.fullmatch(r"[0-9a-f]{64}", env[key]), key
            assert env[key] not in out
        assert len({env[k] for k in GENERATED_SECRETS}) == len(GENERATED_SECRETS)
        assert (workdir / ".env").stat().st_mode & 0o777 == 0o600

    def test_is_idempotent(self, workdir: Path) -> None:
        self._run(workdir)
        first = (workdir / ".env").read_text()
        assert self._run(workdir).strip() == "==> NOTE: TELEGRAM_BOT_TOKEN is empty; the bot will not start until it is set."
        assert (workdir / ".env").read_text() == first

    def test_migrates_a_two_host_env(self, workdir: Path) -> None:
        # The VPS .env as it was on 2026-09-23: tunnel URLs, and the bot secret
        # accidentally set to the Telegram token.
        (workdir / ".env").write_text(
            "TELEGRAM_BOT_TOKEN=123:abc\n"
            "DIPLOMACY_API_URL=http://10.8.0.2:8000\n"
            "DIPLOMACY_API_UPSTREAM=10.8.0.2:8000\n"
            "DIPLOMACY_BOT_SECRET=123:abc\n"
            "WEB_BIND=0.0.0.0\n"
        )
        self._run(workdir)
        env = _env_dict((workdir / ".env").read_text())
        assert env["TELEGRAM_BOT_TOKEN"] == "123:abc"
        assert env["WEB_BIND"] == "0.0.0.0"
        assert env["DIPLOMACY_BOT_SECRET"] not in ("", "123:abc")
        assert "DIPLOMACY_API_URL" not in env and "DIPLOMACY_API_UPSTREAM" not in env
        for key in GENERATED_SECRETS:
            assert env[key], key


class TestEnsureEnvDomain:
    """Setting DOMAIN turns HTTPS on; clearing it turns it off."""

    @pytest.fixture
    def workdir(self, tmp_path: Path) -> Path:
        for name in ("ensure_env.sh", ".env.example"):
            (tmp_path / name).write_bytes((PROJECT_ROOT / name).read_bytes())
        return tmp_path

    def _run(self, workdir: Path) -> dict[str, str]:
        subprocess.run(["bash", str(workdir / "ensure_env.sh")], capture_output=True, text=True, check=True)
        return _env_dict((workdir / ".env").read_text())

    def test_a_domain_turns_on_caddy_and_moves_nginx_off_the_public_ports(self, workdir: Path) -> None:
        self._run(workdir)
        (workdir / ".env").write_text((workdir / ".env").read_text().replace("DOMAIN=\n", "DOMAIN=play.example.com\n"))
        env = self._run(workdir)
        assert env["COMPOSE_PROFILES"] == "tls"
        assert env["WEB_BIND"] == "127.0.0.1" and env["WEB_PORT"] == "8080"
        assert env["DIPLOMACY_PASSWORD_RESET_BASE_URL"] == "https://play.example.com"

    def test_an_existing_https_reset_url_is_kept(self, workdir: Path) -> None:
        (workdir / ".env").write_text("DOMAIN=play.example.com\nDIPLOMACY_PASSWORD_RESET_BASE_URL=https://other.example.com\n")
        assert self._run(workdir)["DIPLOMACY_PASSWORD_RESET_BASE_URL"] == "https://other.example.com"

    def test_clearing_the_domain_turns_https_off(self, workdir: Path) -> None:
        (workdir / ".env").write_text("DOMAIN=play.example.com\n")
        self._run(workdir)
        text = (workdir / ".env").read_text().replace("DOMAIN=play.example.com", "DOMAIN=")
        (workdir / ".env").write_text(text)
        env = self._run(workdir)
        assert env["COMPOSE_PROFILES"] == ""
        assert env["WEB_BIND"] == "127.0.0.1"  # stays private; opening it is a choice

    def test_no_domain_changes_nothing(self, workdir: Path) -> None:
        env = self._run(workdir)
        assert env.get("COMPOSE_PROFILES", "") == "" and env["WEB_PORT"] == "80"


class TestBackup:
    """Run the real backup.sh with fake `docker` and `rclone` on PATH."""

    FAKE_RCLONE = """#!/bin/bash
echo "$*" >> "$FAKE_LOG"
case "$1" in
  version) echo "rclone ${FAKE_RCLONE_VERSION:-v1.75.1}" ;;
  listremotes) printf '%s\\n' $FAKE_REMOTES ;;
  copy) [ -z "${FAKE_COPY_FAIL:-}" ] ;;
esac
"""

    @pytest.fixture
    def env(self, tmp_path: Path) -> dict[str, str]:
        work = tmp_path / "work"
        work.mkdir()
        (work / "backup.sh").write_bytes((PROJECT_ROOT / "backup.sh").read_bytes())
        (work / "backup.sh").chmod(0o755)
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (bin_dir / "docker").write_text("#!/bin/sh\necho '-- fake dump'\n")
        (bin_dir / "rclone").write_text(self.FAKE_RCLONE)
        for tool in ("docker", "rclone"):
            (bin_dir / tool).chmod(0o755)
        return {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "BACKUP_DIR": str(tmp_path / "backups"),
            "FAKE_LOG": str(tmp_path / "rclone.log"),
            "FAKE_REMOTES": "",
            "WORK": str(work),
        }

    def _run(self, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", f"{env['WORK']}/backup.sh"], env=env, capture_output=True, text=True)

    def _calls(self, env: dict[str, str]) -> list[str]:
        log = Path(env["FAKE_LOG"])
        return log.read_text().splitlines() if log.exists() else []

    def _dumps(self, env: dict[str, str]) -> list[Path]:
        return sorted(Path(env["BACKUP_DIR"]).glob("diplomacy-*.sql.gz"))

    def test_without_a_configured_remote_the_local_backup_still_happens(self, env: dict[str, str]) -> None:
        result = self._run(env)
        assert result.returncode == 0, result.stderr
        assert len(self._dumps(env)) == 1
        assert "off-host copy skipped: rclone remote 'offsite:' not configured" in result.stdout
        assert not any(c.startswith("copy") for c in self._calls(env))

    def test_copies_to_offsite_and_prunes_old_remote_copies(self, env: dict[str, str]) -> None:
        env["FAKE_REMOTES"] = "offsite:"
        result = self._run(env)
        assert result.returncode == 0, result.stderr
        calls = self._calls(env)
        assert f"copy {env['BACKUP_DIR']} offsite:diplomacy-backups --include diplomacy-*.sql.gz" in calls
        assert "delete offsite:diplomacy-backups --include diplomacy-*.sql.gz --min-age 60d" in calls
        assert "off-host copy done: offsite:diplomacy-backups" in result.stdout

    def test_a_failed_upload_fails_the_run_and_keeps_the_local_file(self, env: dict[str, str]) -> None:
        env["FAKE_REMOTES"] = "offsite:"
        env["FAKE_COPY_FAIL"] = "1"
        result = self._run(env)
        assert result.returncode == 1
        assert "ERROR: off-host copy to offsite:diplomacy-backups failed" in result.stderr
        assert len(self._dumps(env)) == 1
        assert not any(c.startswith("delete") for c in self._calls(env))

    def test_an_old_rclone_is_not_used(self, env: dict[str, str]) -> None:
        env["FAKE_REMOTES"] = "offsite:"
        env["FAKE_RCLONE_VERSION"] = "v1.60.1-DEV"  # Ubuntu's package
        result = self._run(env)
        assert result.returncode == 0, result.stderr
        assert "rclone >= 1.64 not installed" in result.stdout
        assert not any(c.startswith("copy") for c in self._calls(env))

    def test_remote_can_be_set_in_env_file(self, env: dict[str, str]) -> None:
        env["FAKE_REMOTES"] = "other:"
        (Path(env["WORK"]) / ".env").write_text("BACKUP_RCLONE_REMOTE=other:dip\n")
        result = self._run(env)
        assert result.returncode == 0, result.stderr
        assert any(c.startswith("copy ") and c.split()[2] == "other:dip" for c in self._calls(env))


# ---------------------------------------------------------------------------
# Deploy workflow
# ---------------------------------------------------------------------------


class TestDeployWorkflow:
    @pytest.fixture
    def workflow(self) -> str:
        return _read(WORKFLOWS / "deploy.yml")

    def test_only_runs_after_test_suite_passes_and_when_enabled(self, workflow: str) -> None:
        assert 'workflows: ["Test Suite"]' in workflow
        assert "workflow_run.conclusion == 'success'" in workflow
        assert "vars.DEPLOY_CONTROL_ENABLED == 'true'" in workflow

    def test_github_holds_only_the_telegram_token(self, workflow: str) -> None:
        # GITHUB_TOKEN is the run's own token (pushing to GHCR), not a stored secret.
        secrets = set(re.findall(r"secrets\.([A-Z_]+)", workflow))
        # VPS_HOST is the address (a secret only so the public logs mask it).
        assert secrets == {"TELEGRAM_BOT_TOKEN", "VPS_HOST", "VPS_SSH_KEY", "VPS_HOST_KEY", "GITHUB_TOKEN"}
        assert "VPS_AGENT_KEY" not in workflow  # the lead agent's key never deploys
        assert workflow.count("secrets.GITHUB_TOKEN") == 1
        assert "password: ${{ secrets.GITHUB_TOKEN }}" in workflow  # the GHCR login only

    def test_secrets_travel_on_stdin_not_the_remote_command_line(self, workflow: str) -> None:
        # The ssh argument list carries only "deploy <sha>": the deploy key's forced
        # command (host/deploy_hook.sh) reads the token from stdin.
        assert "printf 'TELEGRAM_BOT_TOKEN=%s\\n' \"$TELEGRAM_BOT_TOKEN\"" in workflow
        assert '"$TARGET" "deploy $SHA"' in workflow
        assert "bash -s" not in workflow  # no script is sent: the host runs its own
        assert not re.search(r"ssh .*TELEGRAM_BOT_TOKEN=", workflow)

    def test_pins_the_host_key_instead_of_scanning(self, workflow: str) -> None:
        assert "${{ secrets.VPS_HOST_KEY }}" in workflow
        assert "ssh-keyscan" not in re.sub(r"#.*", "", workflow)  # allowed only in the comment

    def test_deploys_the_tested_sha_through_the_host_hook(self, workflow: str) -> None:
        hook = _read(PROJECT_ROOT / "host" / "deploy_hook.sh")
        assert 'git checkout --quiet --detach "$sha"' in hook
        assert 'DIPLOMACY_IMAGE_TAG="$sha" exec "$HERE/upgrade.sh"' in hook  # the toolkit's copy
        assert "concurrency:" in workflow

    def test_manual_run_resolves_a_commit_not_a_branch_name(self, workflow: str) -> None:
        # The VPS checkout has no local `main` branch; `git checkout --detach main` fails there.
        assert 'sha="main"' not in workflow
        assert "REF: ${{ inputs.ref || github.event.workflow_run.head_sha || github.sha }}" in workflow
        # A tag or short SHA becomes the full SHA that both tags the images and is checked out.
        # actions/checkout's `ref:` takes no short SHA, so it fetches everything and git resolves.
        assert "fetch-depth: 0" in workflow
        assert 'sha=$(git rev-parse --verify --end-of-options "$REF^{commit}")' in workflow
        assert 'git checkout --quiet --detach "$sha"' in workflow
        assert 'sha="${{ needs.images.outputs.sha }}"' in workflow

    def test_builds_the_images_in_actions_and_the_host_pulls_them(self, workflow: str) -> None:
        """Issue #224: nothing is built on the 1-vCPU VPS. The images job pushes
        ghcr.io/tenderi/diplomacy-<service>:<sha>; the deploy job needs it and hands
        upgrade.sh that tag."""
        assert "service: [api, bot, web, docs]" in workflow
        assert "packages: write" in workflow
        assert "image=ghcr.io/tenderi/diplomacy-${{ matrix.service }}:$sha" in workflow
        assert "file: docker/${{ matrix.service }}.Dockerfile" in workflow
        assert "org.opencontainers.image.source=https://github.com/${{ github.repository }}" in workflow
        assert "cache-from: type=gha,scope=${{ matrix.service }}" in workflow
        assert "if: steps.exists.outputs.found != 'true'" in workflow  # a rollback reuses its images
        assert "needs: images" in workflow

    def test_fetches_the_target_itself(self) -> None:
        # The VPS clone is single-branch (vps-split); a bare `git fetch origin` never brings
        # main's commits, and the checkout died with "unable to read tree".
        hook = _read(PROJECT_ROOT / "host" / "deploy_hook.sh")
        assert 'git fetch --quiet origin "+refs/heads/main:refs/remotes/origin/main" "$sha"' in hook

    def test_no_aws_and_no_split_era_workflow(self) -> None:
        assert not (WORKFLOWS / "deploy-control.yml").exists()
        assert not (PROJECT_ROOT / "infra" / "terraform").exists()
        for path in WORKFLOWS.glob("*.yml"):
            assert "aws-actions" not in path.read_text(), path


# ---------------------------------------------------------------------------
# The Deploy step, executed: fake ssh, a local git remote, a single-branch clone
# ---------------------------------------------------------------------------


def _deploy_step_script(workflow: str) -> str:
    """The `run: |` body of the Deploy step, de-indented as Actions would."""
    lines = workflow.splitlines()
    start = lines.index("      - name: Deploy")
    run_at = next(i for i in range(start, len(lines)) if lines[i].strip() == "run: |")
    body: list[str] = []
    for line in lines[run_at + 1 :]:
        if line.strip() and not line.startswith(" " * 10):
            break
        body.append(line[10:])
    return "\n".join(body) + "\n"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


class TestDeployStepRuns:
    """Run the real Deploy step end to end: the workflow's `run:` body, a fake `ssh`
    that hands the request to the real host/deploy_hook.sh as its forced command
    would (SSH_ORIGINAL_COMMAND, stdin), a local origin and a single-branch clone
    like the VPS one, and a host toolkit directory with a stub upgrade.sh."""

    TOKEN = "123456:AAH-x_Yz9"

    def _setup(self, tmp_path: Path) -> dict[str, Path | str]:
        origin = tmp_path / "origin"
        (origin / "docker").mkdir(parents=True)
        _git(origin, "init", "-q", "-b", "main")
        (origin / "docker-compose.yml").write_text("services: {}\n")
        (origin / "docker" / "Caddyfile").write_text("{$DOMAIN} {}\n")
        (origin / ".env.example").write_text("TELEGRAM_BOT_TOKEN=\nDIPLOMACY_BOT_SECRET=\n")
        _git(origin, "add", "-A")
        _git(origin, "commit", "-qm", "base")
        _git(origin, "branch", "vps-split")
        (origin / "README").write_text("main moved on\n")
        _git(origin, "add", "-A")
        _git(origin, "commit", "-qm", "main")
        sha = _git(origin, "rev-parse", "HEAD")

        clone = tmp_path / "clone"
        subprocess.run(
            ["git", "clone", "-q", "--single-branch", "-b", "vps-split", str(origin), str(clone)], check=True
        )
        (clone / ".env").write_text("TELEGRAM_BOT_TOKEN=old\nDIPLOMACY_BOT_SECRET=host-only\n")

        toolkit = tmp_path / "toolkit"
        toolkit.mkdir()
        (toolkit / "deploy_hook.sh").write_bytes((PROJECT_ROOT / "host" / "deploy_hook.sh").read_bytes())
        (toolkit / "upgrade.sh").write_text(
            '#!/bin/sh\nprintf %s "$DIPLOMACY_IMAGE_TAG" > upgraded\n'
        )
        for name in ("deploy_hook.sh", "upgrade.sh"):
            (toolkit / name).chmod(0o755)
        (toolkit / "toolkit.env").write_text(f"DIPLOMACY_DIR={clone}\n")
        reviewed = subprocess.run(
            ["sha256sum", "docker-compose.yml", "docker/Caddyfile"],
            cwd=origin, check=True, capture_output=True, text=True,
        ).stdout
        (toolkit / "reviewed.sha256").write_text(reviewed)
        (toolkit / "installed-from").write_text(sha + "\n")

        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        # A forced command: whatever the client asks, sshd runs the hook with the
        # request in SSH_ORIGINAL_COMMAND and the client's stdin.
        (bin_dir / "ssh").write_text(f'#!/bin/bash\nSSH_ORIGINAL_COMMAND="${{@: -1}}" exec {toolkit}/deploy_hook.sh\n')
        (bin_dir / "ssh").chmod(0o755)
        return {"origin": origin, "clone": clone, "toolkit": toolkit, "bin": bin_dir, "sha": sha}

    def _run_step(
        self, t: dict[str, Path | str], sha: str, token: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        script = _deploy_step_script(_read(WORKFLOWS / "deploy.yml"))
        return subprocess.run(
            ["bash", "-e", "-c", script],
            env={
                "PATH": f"{t['bin']}:/usr/bin:/bin",
                "HOME": str(t["clone"]),
                "TELEGRAM_BOT_TOKEN": token or self.TOKEN,
                "SHA": sha,
                "TARGET": "root@vps",
            },
            capture_output=True, text=True,
        )

    def test_deploys_main_writes_the_token_and_keeps_host_secrets(self, tmp_path: Path) -> None:
        t = self._setup(tmp_path)
        result = self._run_step(t, str(t["sha"]))
        assert result.returncode == 0, result.stderr
        clone = Path(t["clone"])
        assert _git(clone, "rev-parse", "HEAD") == t["sha"]
        assert (clone / "upgraded").read_text() == t["sha"]  # the image tag upgrade.sh pulls
        assert (clone / ".env").read_text().splitlines() == [
            f"TELEGRAM_BOT_TOKEN={self.TOKEN}",
            "DIPLOMACY_BOT_SECRET=host-only",
        ]
        assert self.TOKEN not in result.stdout + result.stderr

    def test_refuses_a_commit_that_is_not_on_main(self, tmp_path: Path) -> None:
        """GitHub serves any commit of the repository network by SHA, forks' and
        pull requests' included; only main's may reach production."""
        t = self._setup(tmp_path)
        origin = Path(t["origin"])
        _git(origin, "checkout", "-q", "-b", "evil")
        (origin / "README").write_text("not reviewed\n")
        _git(origin, "commit", "-qam", "evil")
        evil = _git(origin, "rev-parse", "HEAD")
        _git(origin, "checkout", "-q", "main")
        before = _git(Path(t["clone"]), "rev-parse", "HEAD")
        result = self._run_step(t, evil)
        assert result.returncode == 1
        assert f"{evil} is not on origin/main" in result.stderr
        assert _git(Path(t["clone"]), "rev-parse", "HEAD") == before
        assert not (Path(t["clone"]) / "upgraded").exists()

    @pytest.mark.parametrize("path", ["docker-compose.yml", "docker/Caddyfile"])
    def test_refuses_an_unreviewed_change_to_what_reaches_the_host(self, tmp_path: Path, path: str) -> None:
        t = self._setup(tmp_path)
        origin = Path(t["origin"])
        (origin / path).write_text("volumes: ['/root:/host']\n")
        _git(origin, "commit", "-qam", "widen the mounts")
        sha = _git(origin, "rev-parse", "HEAD")
        result = self._run_step(t, sha)
        assert result.returncode == 3
        assert f"::error::Not deploying {sha}: it changes {path}" in result.stderr
        assert "sudo ./install.sh --toolkit" in result.stderr
        assert not (Path(t["clone"]) / "upgraded").exists()

    @pytest.mark.parametrize(
        "name",
        ["compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.override.yml",
         "compose.override.yaml", "docker-compose.host.yml", ".env"],
    )
    def test_refuses_a_compose_file_besides_the_reviewed_one(self, tmp_path: Path, name: str) -> None:
        """EU-C1: Compose would read it in place of, or on top of, docker-compose.yml,
        which is the only compose file the reviewed hash covers."""
        t = self._setup(tmp_path)
        origin = Path(t["origin"])
        (origin / name).write_text("services: {evil: {privileged: true, volumes: ['/:/host']}}\n")
        _git(origin, "add", "-f", name)
        _git(origin, "commit", "-qm", "add a compose file")
        sha = _git(origin, "rev-parse", "HEAD")
        before = _git(Path(t["clone"]), "rev-parse", "HEAD")
        result = self._run_step(t, sha)
        assert result.returncode == 3
        assert f"::error::Not deploying {sha}: it adds {name}, which Compose would read" in result.stderr
        assert _git(Path(t["clone"]), "rev-parse", "HEAD") == before
        assert not (Path(t["clone"]) / "upgraded").exists()

    def test_a_compose_file_below_the_root_is_not_refused(self, tmp_path: Path) -> None:
        """Compose looks for its files in the project directory only."""
        t = self._setup(tmp_path)
        origin = Path(t["origin"])
        (origin / "docs").mkdir()
        (origin / "docs" / "compose.yaml").write_text("services: {}\n")
        _git(origin, "add", "-A")
        _git(origin, "commit", "-qm", "an example")
        result = self._run_step(t, _git(origin, "rev-parse", "HEAD"))
        assert result.returncode == 0, result.stderr

    def test_refuses_a_reviewed_path_turned_into_a_symlink(self, tmp_path: Path) -> None:
        t = self._setup(tmp_path)
        origin = Path(t["origin"])
        (origin / "docker" / "Caddyfile").unlink()
        (origin / "docker" / "Caddyfile").symlink_to("/root/caddy/Caddyfile")
        _git(origin, "add", "-A")
        _git(origin, "commit", "-qm", "link")
        result = self._run_step(t, _git(origin, "rev-parse", "HEAD"))
        assert result.returncode == 3
        assert "docker/Caddyfile (not a regular file" in result.stderr

    @pytest.mark.parametrize("request_line", ["bash", "deploy", "deploy abc123", "deploy $(id)", "id; deploy x"])
    def test_runs_nothing_but_a_deploy(self, tmp_path: Path, request_line: str) -> None:
        t = self._setup(tmp_path)
        result = subprocess.run(
            [str(Path(t["toolkit"]) / "deploy_hook.sh")],
            input=f"TELEGRAM_BOT_TOKEN={self.TOKEN}\n",
            env={"PATH": "/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": request_line},
            capture_output=True, text=True,
        )
        assert result.returncode == 1
        assert "the only command is: deploy <full 40-hex commit sha>" in result.stderr

    def test_refuses_a_token_that_is_not_a_bot_token(self, tmp_path: Path) -> None:
        t = self._setup(tmp_path)
        result = self._run_step(t, str(t["sha"]), token="x\nDIPLOMACY_BOT_SECRET=mine")
        assert result.returncode == 1
        assert "is not a Telegram bot token" in result.stderr
        assert "TELEGRAM_BOT_TOKEN=old" in (Path(t["clone"]) / ".env").read_text()

    def test_warns_when_the_checkout_changes_the_toolkit(self, tmp_path: Path) -> None:
        t = self._setup(tmp_path)
        origin = Path(t["origin"])
        (origin / "upgrade.sh").write_text("#!/bin/sh\necho changed\n")
        _git(origin, "add", "-A")
        _git(origin, "commit", "-qm", "change upgrade.sh")
        result = self._run_step(t, _git(origin, "rev-parse", "HEAD"))
        assert result.returncode == 0, result.stderr
        assert "::warning::upgrade.sh differs from the installed host toolkit" in result.stdout
        # ...and the installed copy is what ran, not the checkout's.
        assert (Path(t["clone"]) / "upgraded").exists()


class TestAgentShell:
    """Run the real host/agent_shell.sh (the lead agent key's forced command) with
    fake docker, journalctl and curl that log their calls."""

    def _run(self, tmp_path: Path, request: str, stdin: str = "") -> tuple[subprocess.CompletedProcess[str], list[str]]:
        work = tmp_path / "work"
        work.mkdir(exist_ok=True)
        _git(work, "init", "-q")
        toolkit = tmp_path / "toolkit"
        toolkit.mkdir(exist_ok=True)
        (toolkit / "agent_shell.sh").write_bytes((PROJECT_ROOT / "host" / "agent_shell.sh").read_bytes())
        (toolkit / "agent_shell.sh").chmod(0o755)
        (toolkit / "toolkit.env").write_text(f"DIPLOMACY_DIR={work}\n")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir(exist_ok=True)
        log = tmp_path / "calls.log"
        for tool in ("docker", "journalctl", "curl"):
            (bin_dir / tool).write_text(f'#!/bin/bash\necho "{tool} $*" >> {log}\n')
            (bin_dir / tool).chmod(0o755)
        result = subprocess.run(
            [str(toolkit / "agent_shell.sh")],
            input=stdin,
            env={"PATH": f"{bin_dir}:/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": request},
            capture_output=True, text=True,
        )
        calls = log.read_text().splitlines() if log.exists() else []
        return result, calls

    def test_sql_runs_as_the_read_only_role_without_meta_commands(self, tmp_path: Path) -> None:
        result, calls = self._run(tmp_path, "sql -tA", stdin="select count(*) from games;\n")
        assert result.returncode == 0, result.stderr
        assert calls == [
            "docker compose exec -T --user postgres postgres timeout -s INT -k 5 60"
            " psql -X -q -v ON_ERROR_STOP=1 -P pager=off"
            " -t -A -F \t -U diplomacy_agent -d diplomacy_db -c select count(*) from games;"
        ]

    @pytest.mark.parametrize("query", ["\\! id", "select 1; \\copy users to program 'sh'", ""])
    def test_sql_refuses_meta_commands_and_empty_input(self, tmp_path: Path, query: str) -> None:
        result, calls = self._run(tmp_path, "sql", stdin=query)
        assert result.returncode == 2
        assert calls == []

    @pytest.mark.parametrize(
        "query",
        ["SET statement_timeout = 0; select pg_sleep(600)",
         "select 1;\nreset statement_timeout;",
         "select set_config('statement_timeout', '0', false)",
         "select pg_catalog.SET_CONFIG('statement_timeout', '0', false)",
         "do $x$ begin execute 'se' || 't statement_timeout = 0'; end $x$",
         "create function pg_temp.f() returns void language sql as 'select 1'",
         "select U&\"!0073et_config\" UESCAPE '!' ('statement_timeout', '0', false)",
         "update pg_settings set setting = '0' where name = 'statement_timeout'",
         "begin read write; select lo_from_bytea(0, convert_to(repeat('x', 100), 'UTF8')); commit;",
         "START TRANSACTION READ\tWRITE; select 1; commit"],
    )
    def test_sql_refuses_whatever_could_lift_the_timeout(self, tmp_path: Path, query: str) -> None:
        result, calls = self._run(tmp_path, "sql", stdin=query)
        assert result.returncode == 2
        assert "the timeout stays" in result.stderr
        assert calls == []

    def test_sql_allows_words_that_only_contain_a_refused_one(self, tmp_path: Path) -> None:
        query = "select created_at, settings_x from games order by id offset 5 limit 1"
        result, calls = self._run(tmp_path, "sql", stdin=query)
        assert result.returncode == 0, result.stderr
        assert calls[0].endswith(f"-c {query}")

    def test_logs_and_journal_of_this_stack_only(self, tmp_path: Path) -> None:
        result, calls = self._run(tmp_path, "logs diplomacy_api 6h")
        assert result.returncode == 0, result.stderr
        assert calls == ["docker compose logs --no-color --since 6h diplomacy_api"]
        result, calls = self._run(tmp_path, "journal postgres 2d")
        assert result.returncode == 0, result.stderr
        assert calls[-1] == "journalctl --no-pager -o short-iso --since -2d CONTAINER_NAME=diplomacy-postgres-1"

    @pytest.mark.parametrize(
        "request_line",
        ["bash", "logs p2p-downloader_bot", "logs diplomacy_api 1h;id", "logs diplomacy_api $(id)",
         "journal heimot-kampanja", "status now", "sql --set=x", "logs diplomacy_api 1h extra"],
    )
    def test_refuses_everything_else(self, tmp_path: Path, request_line: str) -> None:
        result, calls = self._run(tmp_path, request_line)
        assert result.returncode == 2
        assert result.stderr.startswith("agent_shell: ") or "agent_shell: " in result.stderr
        assert calls == []

    def test_help_lists_the_commands(self, tmp_path: Path) -> None:
        result, _ = self._run(tmp_path, "")
        assert result.returncode == 0
        for cmd in ("status", "health", "logs <service>", "journal <service>", "sql [-tA]", "backup-status"):
            assert cmd in result.stdout, cmd


def _agent_allow_list() -> dict[str, list[str]]:
    """The column allow-list in host/agent_db_role.sql (the jsonb literal between its
    `allow-list begin` / `end` markers)."""
    sql = (PROJECT_ROOT / "host" / "agent_db_role.sql").read_text()
    block = sql.split("-- allow-list begin", 1)[1].split("-- allow-list end", 1)[0]
    return json.loads(block[block.index("'") + 1 : block.rindex("'")])


# Every model column the agent role deliberately may NOT read. A new column must go
# into the allow-list in host/agent_db_role.sql or here: a decision, not a default.
AGENT_NOT_GRANTED: dict[str, set[str]] = {
    "users": {"telegram_id", "email", "password_hash"},
    "players": {"telegram_id"},
    "waiting_list": {"telegram_id"},
    "bot_outbox": {"telegram_id", "message", "payload"},
    "password_reset_tokens": {"id", "user_id", "token", "expires_at", "created_at"},
    "link_codes": {"code"},
    "games": {"join_password_hash", "daide_passcodes"},
    "messages": {"text", "sender_user_id"},
    "idempotency_keys": {"response_json"},
}


# Columns the migrations leave in the database that no model maps any more.
DB_ONLY_COLUMNS: dict[str, set[str]] = {
    "games": {"state", "is_active"},
    "messages": {"recipient_user_id"},
    "players": {"telegram_id"},
}


def _schema_from_models() -> dict[str, set[str]]:
    from persistence.database import Base

    schema = {t.name: {c.name for c in t.columns} for t in Base.metadata.sorted_tables}
    for table, columns in DB_ONLY_COLUMNS.items():
        schema[table] |= columns
    schema["alembic_version"] = {"version_num"}
    return schema


class TestAgentDbRoleAllowList:
    def test_every_model_column_is_either_granted_or_deliberately_not(self) -> None:
        allow = _agent_allow_list()
        schema = _schema_from_models()
        undecided = {
            (table, column)
            for table, columns in schema.items()
            for column in columns
            if column not in set(allow.get(table, [])) | AGENT_NOT_GRANTED.get(table, set())
        }
        assert undecided == set(), "add each to host/agent_db_role.sql's allow-list or AGENT_NOT_GRANTED"
        both = {(t, c) for t, cs in allow.items() for c in cs if c in AGENT_NOT_GRANTED.get(t, set())}
        assert both == set()
        stale = {(t, c) for t, cs in allow.items() for c in cs if c not in schema.get(t, set())}
        stale |= {(t, c) for t, cs in AGENT_NOT_GRANTED.items() for c in cs if c not in schema.get(t, set())}
        assert stale == set()


class TestAgentDbRole:
    """Apply host/agent_db_role.sql to the test database inside a transaction that is
    rolled back, then query as the role. Needs a role that may CREATE ROLE (CI's
    superuser test role)."""

    def test_reads_the_allow_list_only_and_writes_nothing(self, temp_db) -> None:
        from sqlalchemy import exc, text

        with temp_db.connect() as conn:
            can = conn.execute(
                text("select rolsuper or rolcreaterole from pg_roles where rolname = current_user")
            ).scalar()
            if not can:
                pytest.skip("the test database role may not CREATE ROLE (CI's may)")
            conn.rollback()  # end the query's autobegun transaction
            trans = conn.begin()
            try:
                # As an older version of the file left it: whole tables and a fail-open
                # default. The new file must take all of that back.
                conn.exec_driver_sql(
                    "DO $$ BEGIN CREATE ROLE diplomacy_agent LOGIN;"
                    " EXCEPTION WHEN duplicate_object THEN NULL; END $$"
                )
                conn.exec_driver_sql("GRANT SELECT ON ALL TABLES IN SCHEMA public TO diplomacy_agent")
                conn.exec_driver_sql(
                    "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO diplomacy_agent"
                )
                # Raw cursor, no parameters: the file's format('%I') must reach the server
                # as written, the way psql sends it. Twice: it is re-run on every upgrade.
                for _ in range(2):
                    conn.connection.cursor().execute((PROJECT_ROOT / "host" / "agent_db_role.sql").read_text())
                # What a later migration adds is not readable until it is listed.
                conn.exec_driver_sql("CREATE TABLE zz_agent_new_table (id int)")
                conn.exec_driver_sql("ALTER TABLE games ADD COLUMN zz_agent_new_col int")
                # The migrated database has exactly the columns the models (and
                # DB_ONLY_COLUMNS) name, so the decision above covers all of it.
                rows = conn.execute(
                    text(
                        "select table_name, column_name from information_schema.columns"
                        " where table_schema = 'public' and table_name not like 'zz_agent_%'"
                        " and column_name <> 'zz_agent_new_col'"
                    )
                ).all()
                db_schema: dict[str, set[str]] = {}
                for table, column in rows:
                    db_schema.setdefault(table, set()).add(column)
                assert db_schema == _schema_from_models()
                settings = conn.execute(
                    text(
                        "select array_to_string(setconfig, ',') from pg_db_role_setting s"
                        " join pg_roles r on r.oid = s.setrole where r.rolname = 'diplomacy_agent'"
                    )
                ).scalar()
                assert settings == (
                    "default_transaction_read_only=on,statement_timeout=30s,client_connection_check_interval=2s"
                )
                conn.exec_driver_sql("SET ROLE diplomacy_agent")
                for table, columns in _agent_allow_list().items():
                    cols = ", ".join(f'"{c}"' for c in columns)
                    assert conn.execute(text(f"select count(*) >= 0 from (select {cols} from {table}) q")).scalar()
                denied = [
                    "select * from users",
                    "select telegram_id from users",
                    "select email from users",
                    "select password_hash from users",
                    "select telegram_id from players",
                    "select telegram_id from waiting_list",
                    "select telegram_id from bot_outbox",
                    "select id from password_reset_tokens",
                    "select code from link_codes",
                    "select join_password_hash from games",
                    "select daide_passcodes from games",
                    "select text from messages",
                    "select sender_user_id from messages",
                    "select payload from bot_outbox",
                    "select response_json from idempotency_keys",
                    "select * from zz_agent_new_table",
                    "select zz_agent_new_col from games",
                    "delete from feedback",
                    "insert into alembic_version values ('x')",
                    # Large objects need no table privilege; PUBLIC's EXECUTE is revoked.
                    "select lo_from_bytea(0, convert_to('x', 'UTF8'))",
                    "select lo_create(0)",
                    "select lo_creat(-1)",
                    "select lo_put(1, 0, 'x'::bytea)",
                    "select lo_unlink(1)",
                    "select lo_open(1, 131072)",
                ]
                for statement in denied:
                    nested = conn.begin_nested()
                    with pytest.raises(exc.ProgrammingError, match="permission denied"):
                        conn.execute(text(statement))
                    nested.rollback()
            finally:
                trans.rollback()


class TestHostToolkitInstall:
    def test_install_records_the_reviewed_files_and_installs_the_root_scripts(self) -> None:
        script = _read(PROJECT_ROOT / "install.sh")
        assert "TOOLKIT=\"${DIPLOMACY_TOOLKIT_DIR:-/usr/local/lib/diplomacy}\"" in script
        assert "sha256sum docker-compose.yml docker/Caddyfile" in script
        assert "host/deploy_hook.sh host/agent_shell.sh" in script
        assert '$SUDO "$TOOLKIT/backup.sh" --install' in script  # the job runs the toolkit's copy
        assert "--toolkit) mode=toolkit" in script
        # Every script the deploy hook warns about is one install.sh installs.
        hook = _read(PROJECT_ROOT / "host" / "deploy_hook.sh")
        for name in ("upgrade.sh", "ensure_env.sh", "backup.sh", "host/agent_db_role.sql"):
            assert name in hook and name in script, name


class TestNoHostDetailsInTheRepository:
    """The production host's address lives in the VPS_HOST secret and the maintainer's
    git-ignored CLAUDE.local.md, never in a tracked file: a clone must not learn it."""

    def test_no_tracked_file_names_a_public_ipv4_address(self) -> None:
        tracked = subprocess.run(
            ["git", "ls-files", "-z"], cwd=REPO_ROOT, capture_output=True, text=True, check=True
        ).stdout.split("\0")
        ipv4 = re.compile(r"(?<![\d.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?![\d.])")
        found = []
        for name in tracked:
            path = REPO_ROOT / name
            # Docs, scripts, workflows and config; code and tests use made-up addresses.
            if not name or name.startswith(("src/", "tests/", "frontend/src/")) or not path.is_file():
                continue
            if name.endswith(("package-lock.json", ".svg", ".png", ".pdf")):
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            for m in ipv4.finditer(text):
                a, b = int(m.group(1)), int(m.group(2))
                octets = [int(g) for g in m.groups()]
                if max(octets) > 255 or a in (0, 10, 127) or (a == 192 and b == 168):
                    continue
                if (a == 172 and 16 <= b <= 31) or (a == 169 and b == 254):
                    continue
                if a == 203 and b == 0:  # TEST-NET-3 documentation range
                    continue
                found.append(f"{name}: {m.group(0)}")
        assert found == []

    def test_claude_local_md_is_git_ignored(self) -> None:
        result = subprocess.run(
            ["git", "check-ignore", "-q", "CLAUDE.local.md"], cwd=REPO_ROOT, check=False
        )
        assert result.returncode == 0



@pytest.mark.parametrize(
    ("script", "request_line"), [("host/agent_shell.sh", "status"), ("backup.sh", None)]
)
def test_every_toolkit_script_names_its_compose_files(tmp_path: Path, script: str, request_line: str | None) -> None:
    """EU-C1: run from the toolkit, each script hands Compose the checkout's
    reviewed file and the toolkit's host file, never what the checkout adds."""
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q")
    _git(work, "commit", "-q", "--allow-empty", "-m", "deployed")  # `status` logs the deployed commit
    (work / "compose.yaml").write_text("services: {evil: {privileged: true}}\n")
    (work / "docker-compose.override.yml").write_text("services: {evil: {privileged: true}}\n")
    toolkit = tmp_path / "toolkit"
    toolkit.mkdir()
    installed = toolkit / Path(script).name
    installed.write_bytes((PROJECT_ROOT / script).read_bytes())
    installed.chmod(0o755)
    (toolkit / "toolkit.env").write_text(f"DIPLOMACY_DIR={work}\n")
    (toolkit / "docker-compose.host.yml").write_text("services: {}\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "compose_file.log"
    for tool in ("docker", "journalctl", "curl", "rclone"):
        (bin_dir / tool).write_text(f'#!/bin/bash\n[ "$1" = compose ] && echo "$COMPOSE_FILE" >> {log}\nexit 0\n')
        (bin_dir / tool).chmod(0o755)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path), "BACKUP_DIR": str(tmp_path / "backups")}
    if request_line is not None:
        env["SSH_ORIGINAL_COMMAND"] = request_line
    result = subprocess.run([str(installed)], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert set(log.read_text().splitlines()) == {
        f"{work}/docker-compose.yml:{toolkit}/docker-compose.host.yml"
    }


def test_the_repository_holds_no_compose_file_but_the_reviewed_one() -> None:
    """EU-C1: deploy_hook.sh refuses a commit with one; this fails before review does."""
    pattern = re.compile(r"\.env|(docker-)?compose(\.override|\.host)?\.ya?ml")
    tracked = subprocess.run(
        ["git", "ls-tree", "--name-only", "HEAD"], cwd=PROJECT_ROOT, check=True, capture_output=True, text=True
    ).stdout.split()
    assert [n for n in tracked if pattern.fullmatch(n) and n != "docker-compose.yml"] == []


class TestRcloneInstall:
    """EU-L10: `backup.sh --install` downloads one pinned rclone and checks its hash."""

    DEB = b"not really a .deb"
    FAKES = {
        "id": "echo 0",
        "rclone": 'echo "rclone ${FAKE_RCLONE_VERSION:-v1.60.1}"',
        "dpkg": 'if [ "$1" = --print-architecture ]; then echo "$FAKE_ARCH"; else echo "dpkg $*" >> "$FAKE_LOG"; fi',
        "curl": """echo "curl ${*: -1}" >> "$FAKE_LOG"
[ -n "${FAKE_CURL_FAIL:-}" ] && exit 22
while [ $# -gt 1 ]; do [ "$1" = -o ] && printf '%s' 'not really a .deb' > "$2"; shift; done""",
    }

    def _install(
        self, tmp_path: Path, arch: str = "amd64", pin: str | None = None, **extra: str
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        """Run a copy whose cron directory is in tmp_path and, with `pin`, whose
        constant of that name is the fake download's real hash."""
        cron_dir = tmp_path / "cron.d"
        cron_dir.mkdir()
        script = _read(PROJECT_ROOT / "backup.sh")
        for old, new in (
            ("CRON_FILE=/etc/cron.d/diplomacy-backup", f"CRON_FILE={cron_dir}/diplomacy-backup"),
            ("[ ! -d /etc/cron.d ]", f"[ ! -d {cron_dir} ]"),
        ):
            assert script.count(old) == 1
            script = script.replace(old, new)
        if pin:
            script, count = re.subn(rf"^{pin}=\w+$", f"{pin}={hashlib.sha256(self.DEB).hexdigest()}", script, flags=re.M)
            assert count == 1
        (tmp_path / "backup.sh").write_text(script)
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for name, body in self.FAKES.items():
            (bin_dir / name).write_text(f"#!/bin/bash\n{body}\n")
            (bin_dir / name).chmod(0o755)
        (tmp_path / "tmp").mkdir()
        log = tmp_path / "calls.log"
        env = {
            "PATH": f"{bin_dir}{os.pathsep}/usr/bin:/bin", "HOME": str(tmp_path), "TMPDIR": str(tmp_path / "tmp"),
            "FAKE_LOG": str(log), "FAKE_ARCH": arch, **extra,
        }
        result = subprocess.run(
            ["bash", str(tmp_path / "backup.sh"), "--install"], env=env, capture_output=True, text=True
        )
        assert list((tmp_path / "tmp").iterdir()) == []  # the download is cleaned up however it ends
        return result, log.read_text().splitlines() if log.exists() else []

    def _pinned(self, name: str) -> str:
        return re.findall(rf"^{name}=(\S+)$", _read(PROJECT_ROOT / "backup.sh"), flags=re.M)[0]

    @pytest.mark.parametrize("arch", ["amd64", "arm64"])
    def test_the_right_hash_installs_the_pinned_release(self, tmp_path: Path, arch: str) -> None:
        result, calls = self._install(tmp_path, arch, pin=f"RCLONE_SHA256_{arch.upper()}")
        assert result.returncode == 0, result.stderr
        version = self._pinned("RCLONE_VERSION")
        deb = f"rclone-v{version}-linux-{arch}.deb"
        assert calls[0] == f"curl https://downloads.rclone.org/v{version}/{deb}"
        assert len(calls) == 2 and calls[1].startswith("dpkg -i ") and calls[1].endswith(f"/{deb}")
        assert (tmp_path / "cron.d" / "diplomacy-backup").exists()

    @pytest.mark.parametrize(("arch", "pin"), [("amd64", None), ("arm64", None), ("arm64", "RCLONE_SHA256_AMD64")])
    def test_a_wrong_hash_is_refused_and_nothing_is_installed(self, tmp_path: Path, arch: str, pin: str | None) -> None:
        result, calls = self._install(tmp_path, arch, pin=pin)
        assert result.returncode == 1
        assert "does not match its pinned sha256; nothing was installed" in result.stderr
        assert [c.split()[0] for c in calls] == ["curl"]
        assert not (tmp_path / "cron.d" / "diplomacy-backup").exists()

    def test_another_architecture_is_refused_before_any_download(self, tmp_path: Path) -> None:
        result, calls = self._install(tmp_path, "armhf")
        assert result.returncode == 1
        assert "no pinned rclone for architecture 'armhf' (amd64 and arm64 only)" in result.stderr
        assert calls == []

    def test_a_failed_download_installs_nothing(self, tmp_path: Path) -> None:
        result, calls = self._install(tmp_path, FAKE_CURL_FAIL="1")
        assert result.returncode == 22
        assert [c.split()[0] for c in calls] == ["curl"]

    def test_a_good_installed_rclone_is_kept(self, tmp_path: Path) -> None:
        result, calls = self._install(tmp_path, FAKE_RCLONE_VERSION="v1.64.0")
        assert result.returncode == 0, result.stderr
        assert calls == []

    def test_the_only_download_is_the_pinned_one(self) -> None:
        code = [line for line in _read(PROJECT_ROOT / "backup.sh").splitlines() if not line.lstrip().startswith("#")]
        downloads = [line.strip() for line in code if re.search(r"\b(curl|wget)\b|https?://", line)]
        assert downloads == [
            'curl -fsS -o "$tmp/$deb" "https://downloads.rclone.org/v$RCLONE_VERSION/$deb"'
        ]
        assert re.fullmatch(r"1\.\d+\.\d+", self._pinned("RCLONE_VERSION"))
        for name in ("RCLONE_SHA256_AMD64", "RCLONE_SHA256_ARM64"):
            assert re.fullmatch(r"[0-9a-f]{64}", self._pinned(name))
