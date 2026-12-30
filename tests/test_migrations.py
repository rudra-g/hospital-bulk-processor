from alembic import command
from alembic.config import Config


def test_migrations_match_the_models(postgres):
    """Fails if a table changes without a migration."""
    command.check(Config("alembic.ini"))
