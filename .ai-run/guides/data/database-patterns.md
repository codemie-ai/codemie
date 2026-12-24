# Database Patterns

## SQLModel And Sessions

Use existing SQLModel/session helpers and keep transaction boundaries visible.

| Avoid | Prefer |
|---|---|
| Raw SQL string interpolation | SQLModel/SQLAlchemy expressions and parameters |
| Long-lived sessions in global state | Scoped sessions through existing clients/helpers |

Evidence: SQLModel and sessions are used in base API models at `src/codemie/rest_api/models/base.py:27`; PostgreSQL dependencies are declared at `pyproject.toml:56`.

## Migrations

Use Alembic for schema changes and keep migration files under the existing external Alembic tree.

| Avoid | Prefer |
|---|---|
| Runtime schema creation for persistent tables | Alembic migration in `src/external/alembic/versions/` |
| Hand-editing migration history without checking heads | Inspect Alembic state before changing migration chains |
| Adding a table model that `env.py` never imports | Import the model in `src/external/alembic/env.py` so `SQLModel.metadata` sees it |
| Writing the migration first, then rebasing past someone else's | Write it last, on the current head; after each rebase run `make check-alembic` and, on two heads, set its `down_revision` to the new head |

Evidence: README directs migrations through `src/external/alembic` at `README.md:90`; model imports feed `target_metadata` at `src/external/alembic/env.py:94` and `src/external/alembic/env.py:130`.
