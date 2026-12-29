-- agent_db_role.sql -- the lead agent's read-only database role (agent_shell.sh `sql`).
--
-- Idempotent; upgrade.sh applies it after every start, as the database owner. The
-- role logs in only through the container's local socket (`docker compose exec`);
-- it has no password.
--
-- An ALLOW-LIST: the role may SELECT exactly the columns named below and nothing
-- else. Each run first revokes everything, then grants the list, so a table or
-- column added by a later migration is NOT readable until it is added here (there
-- are no default privileges). Personal data stays out: emails, password hashes,
-- reset tokens, link codes, join-password hashes, DAIDE passcodes, private message
-- text, notification bodies, every Telegram id (each names a real account), and
-- messages.sender_user_id (it unmasks rumour senders).
-- tests/test_deployment_infrastructure.py compares this list with the SQLAlchemy
-- models: a new column must be added here or to that test's not-granted list.
--
-- statement_timeout and read-only are role defaults, which a session could lift
-- with SET or BEGIN READ WRITE; agent_shell.sh refuses any batch that could, and
-- bounds the whole call to 60 s (see its `sql`). The large-object functions that
-- write are revoked from PUBLIC: Postgres grants them to everyone, and they would
-- write to disk with no table privilege at all. The application connects as the
-- owner and uses no large objects.

DO $$
BEGIN
    CREATE ROLE diplomacy_agent LOGIN;
EXCEPTION WHEN duplicate_object THEN
    NULL;
END
$$;

ALTER ROLE diplomacy_agent SET default_transaction_read_only = on;
ALTER ROLE diplomacy_agent SET statement_timeout = '30s';
ALTER ROLE diplomacy_agent SET client_connection_check_interval = '2s';

DO $$
DECLARE
    f regprocedure;
BEGIN
    FOR f IN
        SELECT p.oid::regprocedure FROM pg_proc p
         WHERE p.pronamespace = 'pg_catalog'::regnamespace
           AND p.proname IN ('lo_from_bytea', 'lo_create', 'lo_creat', 'lo_import',
                             'lo_put', 'lowrite', 'lo_truncate', 'lo_truncate64',
                             'lo_unlink', 'lo_open', 'lo_export')
    LOOP
        EXECUTE format('REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC', f);
    END LOOP;
END
$$;

DO $$
DECLARE
    -- allow-list begin
    allow constant jsonb := '{
        "alembic_version": ["version_num"],
        "bot_outbox": ["id", "kind", "created_at", "delivered_at", "attempts", "last_error"],
        "feedback": ["id", "user_id", "source", "game_id", "phase_code", "text", "created_at"],
        "games": ["id", "map_name", "state", "is_active", "deadline", "game_id", "current_turn",
                  "current_year", "phase_code", "status", "created_at", "updated_at",
                  "channel_id", "channel_settings", "state_json", "pending_orders",
                  "last_resolution", "order_history", "draw_votes", "phase_started_at",
                  "phase_length_seconds", "resolution_history", "pending_deadline_proposal",
                  "dummy_powers", "created_by_user_id", "auto_process", "wait_flags",
                  "deadline_schedule", "anonymous", "random_powers", "daide",
                  "reminded_deadline", "start_announced_at"],
        "game_turn_history": ["id", "game_id", "turn_number", "phase_code", "orders",
                              "resolution", "created_at"],
        "idempotency_keys": ["key", "endpoint", "status_code", "created_at"],
        "link_codes": ["id", "user_id", "expires_at", "created_at"],
        "map_snapshots": ["id", "game_id", "turn_number", "phase_code", "units",
                          "supply_centers", "map_image_path", "created_at", "state_json"],
        "messages": ["id", "game_id", "recipient_power", "timestamp", "recipient_user_id",
                     "phase_code", "anonymous"],
        "players": ["id", "game_id", "power_name", "user_id", "is_active", "is_eliminated",
                    "home_supply_centers", "controlled_supply_centers", "orders_submitted",
                    "last_order_time", "created_at"],
        "users": ["id", "nickname", "is_active", "created_at", "updated_at", "token_version"],
        "waiting_list": ["id", "joined_at"]
    }';
    -- allow-list end
    t text;
    cols text;
BEGIN
    -- Start from nothing: whatever an earlier version of this file granted, its
    -- table-level grants and the old fail-open default privilege included.
    ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM diplomacy_agent;
    REVOKE ALL ON ALL TABLES IN SCHEMA public FROM diplomacy_agent;
    REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM diplomacy_agent;
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO diplomacy_agent', current_database());
    GRANT USAGE ON SCHEMA public TO diplomacy_agent;

    FOR t IN SELECT jsonb_object_keys(allow) LOOP
        CONTINUE WHEN to_regclass(format('public.%I', t)) IS NULL;
        -- Only the listed columns that exist (a downgraded schema may lack one).
        SELECT string_agg(quote_ident(column_name), ', ' ORDER BY ordinal_position)
          INTO cols
          FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = t
           AND allow -> t ? column_name;
        IF cols IS NOT NULL THEN
            EXECUTE format('GRANT SELECT (%s) ON public.%I TO diplomacy_agent', cols, t);
        END IF;
    END LOOP;
END
$$;
