import sys
import os
sys.path.append(os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
from logging.config import fileConfig

from sqlalchemy import engine_from_config
from sqlalchemy import pool

from alembic import context

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config


# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    # Keep loggers that already exist: a test that runs a migration in-process
    # must not silence the app's loggers for the rest of the session.
    fileConfig(config.config_file_name, disable_existing_loggers=False)
    
# Load environment variables from .env file if it exists
env_file = os.path.join(os.path.dirname(os.path.dirname(__file__)), '.env')
if os.path.exists(env_file):
    with open(env_file, 'r') as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                key, value = line.split('=', 1)
                if os.environ.get("PYTEST_XDIST_WORKER"):
                    # A pytest-xdist worker's own database (tests/conftest.py) must
                    # win over .env, or all workers end up on the .env database.
                    os.environ.setdefault(key, value)
                else:
                    os.environ[key] = value

# Set sqlalchemy.url from environment variable
db_url = os.environ.get("SQLALCHEMY_DATABASE_URL")
if not db_url:
    # Fallback: construct URL from individual components
    db_user = os.environ.get("db_username", "diplomacy")
    db_pass = os.environ.get("db_password", "diplomacy")
    db_name = os.environ.get("db_name", "diplomacy")
    db_host = "localhost"
    db_port = "5432"
    db_url = f"postgresql+psycopg2://{db_user}:{db_pass}@{db_host}:{db_port}/{db_name}"

config.set_main_option("sqlalchemy.url", db_url)

# add your model's MetaData object here
# for 'autogenerate' support
# from myapp import mymodel
# target_metadata = mymodel.Base.metadata
# Fix relative import issue by using absolute import
import sys
import os
# Add src directory to path so we can import engine modules
base_dir = os.path.dirname(os.path.dirname(__file__))
src_dir = os.path.join(base_dir, 'src')
if os.path.exists(src_dir):
    sys.path.insert(0, src_dir)
else:
    # Fallback: add base directory if src doesn't exist
    sys.path.insert(0, base_dir)
from persistence.database import Base  # type: ignore

# Use the Base.metadata for autogenerate
# target_metadata = None
target_metadata = Base.metadata

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode.

    In this scenario we need to create an Engine
    and associate a connection with the context.

    """
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection, target_metadata=target_metadata
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
