import sys
import os
from logging.config import fileConfig
from sqlalchemy import engine_from_config
from sqlalchemy import pool
from alembic import context

# 1. On donne accès à Alembic au dossier racine du projet
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

# 2. On importe la Base et TOUS tes modèles pour qu'Alembic les lise
from db.database import Base
import models.user          # noqa
import models.squad         # noqa
import models.apero         # noqa
import models.apero_excuse_reaction  # noqa
import models.gamification  # noqa
import models.websocket_ticket # noqa
import models.beer_call_job # noqa
import models.realtime_event # noqa
import models.avatar_render_job # noqa
import models.photo_comment # noqa
import models.apero_invitation # noqa
import models.reaction_ledger # noqa
import models.chat_message_notification # noqa
import models.bardex         # noqa
config = context.config

# ==========================================
# 3. LE GESTIONNAIRE D'ENVIRONNEMENT (DEV vs PROD)
# ==========================================
# On essaie de lire l'URL de production. S'il n'y en a pas, on prend celle du alembic.ini
db_url = os.getenv("DATABASE_URL", config.get_main_option("sqlalchemy.url"))

# Patch pour certains hébergeurs cloud (postgres:// -> postgresql://)
if db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql+psycopg://", 1)
elif db_url.startswith("postgresql://") and not db_url.startswith("postgresql+psycopg://"):
    db_url = db_url.replace("postgresql://", "postgresql+psycopg://", 1)

# On force Alembic à utiliser l'URL finale
config.set_main_option("sqlalchemy.url", db_url)
# ==========================================

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# 4. On lie les métadonnées de tes modèles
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
    ini_section = config.get_section(config.config_ini_section, {})
    ini_section["url"] = config.get_main_option("sqlalchemy.url")

    connectable = engine_from_config(
        ini_section,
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
