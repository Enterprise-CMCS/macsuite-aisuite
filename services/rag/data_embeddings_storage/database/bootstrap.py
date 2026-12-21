import asyncio
import os
import sys
import traceback

import asyncpg

from common.utils.helper import Helper
from data_embeddings_storage.database.embeddings_schema import (
    APP_OWNER_ROLE,
    APP_SCHEMA,
    validate_app_schema,
)
from data_embeddings_storage.database.table_objects import (
    ensure_indexes,
    ensure_table,
)


APP_ROLE = "aisuite_app"
APP_ROTATION_ROLES = (APP_ROLE, "aisuite_app_clone")

# Drops per-request tables, named <requestKey>_<state>, 30 days after their first row.
# Tables that start with "emb" or are named in the properties file are never dropped.
# The job runs as the master user, so app roles must not be able to run code in it: the function has
# its own schema, row security policies are off, and created_at must be a plain timestamp.
TTL_SCHEMA = "cron_jobs"
# Exit code that tells the deploy workflow to reboot RDS and run bootstrap again.
PG_CRON_NOT_LOADED = 75


def ttl_function_sql(protected_tables: list[str]) -> str:
    protected = ", ".join(f"'{Helper.validate_embeddings_table_name(name)}'" for name in protected_tables)
    return f"""
CREATE OR REPLACE FUNCTION {TTL_SCHEMA}.drop_old_tables(dry_run boolean DEFAULT false)
RETURNS SETOF text LANGUAGE plpgsql SET lock_timeout = '5s' SET row_security = off AS $$
DECLARE
    name    text;
    created timestamptz;
BEGIN
    -- Bootstrap alters every table it lists, so never drop one while it runs.
    IF NOT pg_try_advisory_xact_lock(hashtext('aisuite-database-bootstrap')) THEN
        RAISE WARNING 'embeddings TTL skipped: database bootstrap is running';
        RETURN;
    END IF;
    FOR name IN
        SELECT tablename FROM pg_tables
        WHERE schemaname = '{APP_SCHEMA}'
          AND tablename ~ '^[a-z0-9][a-z0-9_]*_[a-z]{{2}}$'
          AND tablename !~ '^emb'
          AND tablename <> ALL (ARRAY[{protected}]::text[])
    LOOP
        -- One bad or locked table must not stop the others.
        BEGIN
            -- Lock before checking, so the table cannot be swapped before it is read.
            EXECUTE format('LOCK TABLE {APP_SCHEMA}.%I IN ACCESS SHARE MODE', name);
            CONTINUE WHEN NOT EXISTS (
                SELECT 1 FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid
                WHERE c.oid = to_regclass(format('{APP_SCHEMA}.%I', name)) AND c.relkind = 'r'
                  AND a.attname = 'created_at' AND a.atttypid = 'timestamp'::regtype
            );
            EXECUTE format('SELECT created_at FROM {APP_SCHEMA}.%I LIMIT 1', name) INTO created;
            IF created < now() - interval '30 days' THEN
                IF NOT dry_run THEN
                    EXECUTE format('DROP TABLE {APP_SCHEMA}.%I', name);
                END IF;
                RETURN NEXT name;
            END IF;
        EXCEPTION WHEN OTHERS THEN
            RAISE WARNING 'embeddings TTL skipped %: %', name, SQLERRM;
        END;
    END LOOP;
END;
$$
"""


class PgCronNotLoadedError(RuntimeError):
    pass


def required_environment(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Required environment variable {name} is not set")
    return value


def embeddings_tables_to_bootstrap() -> list[str]:
    return Helper.list_embeddings_table_names()


async def ensure_embeddings_table(connection, table_name: str) -> None:
    await ensure_table(connection, table_name)
    await ensure_indexes(connection, table_name)


async def role_exists(connection, role_name: str) -> bool:
    return bool(
        await connection.fetchval(
            "SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname = $1)",
            role_name,
        )
    )


async def ensure_app_role(connection, app_password: str) -> None:
    exists = await role_exists(connection, APP_ROLE)
    role_action = "ALTER" if exists else "CREATE"
    role_statement = await connection.fetchval(
        f"SELECT format("
        f"'{role_action} ROLE %I WITH LOGIN PASSWORD %L', "
        "$1::text, $2::text"
        ")",
        APP_ROLE,
        app_password,
    )
    await connection.execute(role_statement)


async def ensure_app_owner_role(connection) -> None:
    if not await role_exists(connection, APP_OWNER_ROLE):
        await _execute_format(
            connection,
            "SELECT format('CREATE ROLE %I NOLOGIN', $1::text)",
            APP_OWNER_ROLE,
        )

    # RDS master is not superuser; membership is required to reassign ownership.
    await _execute_format(
        connection,
        "SELECT format('GRANT %I TO %I', $1::text, current_user::text)",
        APP_OWNER_ROLE,
    )

    for role_name in APP_ROTATION_ROLES:
        if not await role_exists(connection, role_name):
            continue
        # Master must be a member of each rotation login to reassign clone-owned objects.
        await _execute_format(
            connection,
            "SELECT format('GRANT %I TO %I', $1::text, current_user::text)",
            role_name,
        )
        await _execute_format(
            connection,
            "SELECT format('GRANT %I TO %I', $1::text, $2::text)",
            APP_OWNER_ROLE,
            role_name,
        )
        await _execute_format(
            connection,
            "SELECT format('ALTER ROLE %I INHERIT', $1::text)",
            role_name,
        )


async def reassign_schema_objects(connection, schema: str) -> None:
    await _execute_format(
        connection,
        "SELECT format('ALTER SCHEMA %I OWNER TO %I', $1::text, $2::text)",
        schema,
        APP_OWNER_ROLE,
    )

    tables = await connection.fetch(
        """
        SELECT tablename
        FROM pg_tables
        WHERE schemaname = $1
        ORDER BY tablename
        """,
        schema,
    )
    for row in tables:
        await _execute_format(
            connection,
            "SELECT format("
            "'ALTER TABLE %I.%I OWNER TO %I', $1::text, $2::text, $3::text)",
            schema,
            row["tablename"],
            APP_OWNER_ROLE,
        )

    sequences = await connection.fetch(
        """
        SELECT c.relname AS seqname
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = $1 AND c.relkind = 'S'
        ORDER BY c.relname
        """,
        schema,
    )
    for row in sequences:
        await _execute_format(
            connection,
            "SELECT format("
            "'ALTER SEQUENCE %I.%I OWNER TO %I', $1::text, $2::text, $3::text)",
            schema,
            row["seqname"],
            APP_OWNER_ROLE,
        )


async def _execute_format(connection, format_expr: str, *args) -> None:
    statement = await connection.fetchval(format_expr, *args)
    await connection.execute(statement)


async def grant_app_role_privileges(
    connection,
    database: str,
    role_name: str,
    schema: str,
) -> None:
    await _execute_format(
        connection,
        "SELECT format('GRANT CONNECT ON DATABASE %I TO %I', $1::text, $2::text)",
        database,
        role_name,
    )
    await _execute_format(
        connection,
        "SELECT format('GRANT USAGE ON SCHEMA public TO %I', $1::text)",
        role_name,
    )
    await _execute_format(
        connection,
        "SELECT format("
        "'GRANT USAGE, CREATE ON SCHEMA %I TO %I', $1::text, $2::text)",
        schema,
        role_name,
    )
    await _execute_format(
        connection,
        "SELECT format("
        "'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES "
        "IN SCHEMA %I TO %I', $1::text, $2::text)",
        schema,
        role_name,
    )
    await _execute_format(
        connection,
        "SELECT format("
        "'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA %I TO %I', "
        "$1::text, $2::text)",
        schema,
        role_name,
    )
    await _execute_format(
        connection,
        "SELECT format("
        "'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA %I TO %I', "
        "$1::text, $2::text)",
        schema,
        role_name,
    )
    await _execute_format(
        connection,
        "SELECT format("
        "'ALTER DEFAULT PRIVILEGES IN SCHEMA %I "
        "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I', "
        "$1::text, $2::text)",
        schema,
        role_name,
    )
    await _execute_format(
        connection,
        "SELECT format("
        "'ALTER DEFAULT PRIVILEGES IN SCHEMA %I "
        "GRANT USAGE, SELECT ON SEQUENCES TO %I', "
        "$1::text, $2::text)",
        schema,
        role_name,
    )
    await _execute_format(
        connection,
        "SELECT format("
        "'ALTER ROLE %I SET search_path TO %I, public', "
        "$1::text, $2::text)",
        role_name,
        schema,
    )


async def migrate_public_embeddings_tables(connection, schema: str) -> None:
    rows = await connection.fetch(
        """
        SELECT tablename
        FROM pg_tables
        WHERE schemaname = 'public'
          AND tablename LIKE 'embeddings%'
        ORDER BY tablename
        """,
    )
    for row in rows:
        table_name = row["tablename"]
        exists_in_target = await connection.fetchval(
            """
            SELECT EXISTS(
                SELECT 1
                FROM pg_tables
                WHERE schemaname = $1 AND tablename = $2
            )
            """,
            schema,
            table_name,
        )
        if exists_in_target:
            continue
        await _execute_format(
            connection,
            "SELECT format("
            "'ALTER TABLE public.%I SET SCHEMA %I', $1::text, $2::text)",
            table_name,
            schema,
        )


async def bootstrap_database() -> None:
    database = required_environment("PGDATABASE")
    app_password = required_environment("APP_PASSWORD")
    schema = validate_app_schema(APP_SCHEMA)
    connection = await asyncpg.connect(
        database=database,
        host=required_environment("PGHOST"),
        password=required_environment("PGPASSWORD"),
        port=int(required_environment("PGPORT")),
        ssl="require",
        user=required_environment("PGUSER"),
    )

    try:
        async with connection.transaction():
            await connection.execute(
                "SELECT pg_advisory_xact_lock("
                "hashtext('aisuite-database-bootstrap'))",
            )
            await connection.execute("CREATE EXTENSION IF NOT EXISTS vector")
            await connection.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")

            await ensure_app_role(connection, app_password)
            await ensure_app_owner_role(connection)
            await _execute_format(
                connection,
                "SELECT format('CREATE SCHEMA IF NOT EXISTS %I', $1::text)",
                schema,
            )
            await migrate_public_embeddings_tables(connection, schema)

            for table_name in embeddings_tables_to_bootstrap():
                await ensure_embeddings_table(connection, table_name)

            await reassign_schema_objects(connection, schema)

            for role_name in APP_ROTATION_ROLES:
                if role_name != APP_ROLE and not await role_exists(
                    connection,
                    role_name,
                ):
                    continue
                await grant_app_role_privileges(
                    connection,
                    database,
                    role_name,
                    schema,
                )

        if "pg_cron" not in await connection.fetchval("SELECT current_setting('shared_preload_libraries')"):
            raise PgCronNotLoadedError
        protected_tables = [*embeddings_tables_to_bootstrap(), Helper.get_common_embeddings_table_name()]
        # Separate transaction: a TTL failure must not roll back roles and grants.
        async with connection.transaction():
            await connection.execute("CREATE EXTENSION IF NOT EXISTS pg_cron")
            await connection.execute(f"CREATE SCHEMA IF NOT EXISTS {TTL_SCHEMA}")
            await connection.execute(ttl_function_sql([name for name in protected_tables if name]))
            await connection.execute(
                "SELECT cron.schedule('drop-old-tables', '@weekly', "
                f"'SELECT {TTL_SCHEMA}.drop_old_tables()')"
            )
    finally:
        await connection.close()


def main() -> int:
    try:
        asyncio.run(bootstrap_database())
    except PgCronNotLoadedError:
        print("pg_cron is not loaded: RDS needs a reboot.", file=sys.stderr)
        return PG_CRON_NOT_LOADED
    except Exception:
        print("Database bootstrap failed.", file=sys.stderr)
        traceback.print_exc()
        return 1

    print("Database bootstrap completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
