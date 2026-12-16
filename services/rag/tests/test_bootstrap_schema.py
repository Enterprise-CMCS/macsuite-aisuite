"""Unit tests for database bootstrap helpers (no live Postgres)."""

import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock

sys.modules.setdefault("asyncpg", MagicMock())
sys.modules.setdefault("structlog", MagicMock())

RAG_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if RAG_ROOT not in sys.path:
    sys.path.insert(0, RAG_ROOT)

from data_embeddings_storage.database.bootstrap import (  # noqa: E402
    APP_ROLE,
    APP_ROTATION_ROLES,
    TTL_JOB_NAME,
    TTL_SCHEDULE,
    bootstrap_database,
    ensure_app_owner_role,
    ensure_ttl_cleanup,
    grant_app_role_privileges,
    migrate_public_embeddings_tables,
    reassign_schema_objects,
)
from data_embeddings_storage.database.embeddings_schema import (  # noqa: E402
    APP_OWNER_ROLE,
    APP_SCHEMA,
    SEARCH_PATH_SQL,
    qualified_embeddings_table,
)


class BootstrapHelpersTests(unittest.IsolatedAsyncioTestCase):
    def test_rotation_roles_include_primary_and_clone(self):
        self.assertEqual(APP_ROTATION_ROLES, (APP_ROLE, "aisuite_app_clone"))

    def test_qualified_table_and_search_path(self):
        self.assertEqual(
            qualified_embeddings_table("embeddings_tn_6756_tenncare"),
            'aisuite_schema."embeddings_tn_6756_tenncare"',
        )
        self.assertEqual(SEARCH_PATH_SQL, "SET search_path TO aisuite_schema, public")

    async def test_migrate_public_embeddings_moves_each_table(self):
        connection = AsyncMock()
        connection.fetch = AsyncMock(
            return_value=[
                {"tablename": "embeddings_me_0002_nemt"},
                {"tablename": "embeddings_tn_6756_tenncare"},
            ]
        )
        connection.fetchval = AsyncMock(
            side_effect=[False, "ALTER TABLE ...", False, "ALTER TABLE ..."],
        )
        connection.execute = AsyncMock()

        await migrate_public_embeddings_tables(connection, APP_SCHEMA)

        self.assertEqual(connection.execute.await_count, 2)

    async def test_migrate_public_embeddings_skips_existing_target_tables(self):
        connection = AsyncMock()
        connection.fetch = AsyncMock(
            return_value=[
                {"tablename": "embeddings"},
                {"tablename": "embeddings_tn_6756_tenncare"},
            ]
        )
        connection.fetchval = AsyncMock(side_effect=[True, False, "ALTER TABLE ..."])
        connection.execute = AsyncMock()

        await migrate_public_embeddings_tables(connection, APP_SCHEMA)

        self.assertEqual(connection.execute.await_count, 1)

    async def test_grant_app_role_privileges_executes_grants(self):
        connection = AsyncMock()
        connection.fetchval = AsyncMock(return_value="SQL")
        connection.execute = AsyncMock()

        await grant_app_role_privileges(
            connection,
            "vectordb",
            APP_ROLE,
            APP_SCHEMA,
        )

        self.assertEqual(connection.execute.await_count, 9)

    async def test_ensure_app_owner_role_grants_current_user_and_existing_roles(self):
        connection = AsyncMock()
        connection.fetchval = AsyncMock(
            side_effect=[
                False,  # owner does not exist -> CREATE
                "CREATE ROLE aisuite_app_owner NOLOGIN",
                "GRANT aisuite_app_owner TO aisuite_admin",
                True,  # aisuite_app exists
                "GRANT aisuite_app TO aisuite_admin",
                "GRANT aisuite_app_owner TO aisuite_app",
                "ALTER ROLE aisuite_app INHERIT",
                False,  # aisuite_app_clone missing
            ]
        )
        connection.execute = AsyncMock()

        await ensure_app_owner_role(connection)

        executed = [c.args[0] for c in connection.execute.await_args_list]
        self.assertIn("CREATE ROLE aisuite_app_owner NOLOGIN", executed)
        self.assertIn("GRANT aisuite_app_owner TO aisuite_admin", executed)
        self.assertIn("GRANT aisuite_app TO aisuite_admin", executed)
        self.assertIn("GRANT aisuite_app_owner TO aisuite_app", executed)
        self.assertIn("ALTER ROLE aisuite_app INHERIT", executed)
        self.assertFalse(
            any("aisuite_app_clone" in str(stmt) for stmt in executed),
        )

    async def test_ensure_app_owner_role_grants_clone_to_current_user(self):
        connection = AsyncMock()
        connection.fetchval = AsyncMock(
            side_effect=[
                True,  # owner exists
                "GRANT aisuite_app_owner TO aisuite_admin",
                True,  # aisuite_app exists
                "GRANT aisuite_app TO aisuite_admin",
                "GRANT aisuite_app_owner TO aisuite_app",
                "ALTER ROLE aisuite_app INHERIT",
                True,  # aisuite_app_clone exists
                "GRANT aisuite_app_clone TO aisuite_admin",
                "GRANT aisuite_app_owner TO aisuite_app_clone",
                "ALTER ROLE aisuite_app_clone INHERIT",
            ]
        )
        connection.execute = AsyncMock()

        await ensure_app_owner_role(connection)

        executed = [c.args[0] for c in connection.execute.await_args_list]
        self.assertIn("GRANT aisuite_app_clone TO aisuite_admin", executed)
        self.assertIn("GRANT aisuite_app_owner TO aisuite_app_clone", executed)
        self.assertIn("ALTER ROLE aisuite_app_clone INHERIT", executed)

    async def test_reassign_schema_objects_alters_tables_and_sequences(self):
        connection = AsyncMock()
        connection.fetch = AsyncMock(
            side_effect=[
                [
                    {"tablename": "embeddings"},
                    {"tablename": "embeddings_tn_6756_tenncare"},
                ],
                [
                    {"seqname": "embeddings_id_seq"},
                    {"seqname": "embeddings_tn_6756_tenncare_id_seq"},
                ],
            ]
        )
        connection.fetchval = AsyncMock(
            side_effect=[
                "ALTER SCHEMA aisuite_schema OWNER TO aisuite_app_owner",
                "ALTER TABLE aisuite_schema.embeddings OWNER TO aisuite_app_owner",
                (
                    "ALTER TABLE aisuite_schema.embeddings_tn_6756_tenncare "
                    "OWNER TO aisuite_app_owner"
                ),
                (
                    "ALTER SEQUENCE aisuite_schema.embeddings_id_seq "
                    "OWNER TO aisuite_app_owner"
                ),
                (
                    "ALTER SEQUENCE aisuite_schema.embeddings_tn_6756_tenncare_id_seq "
                    "OWNER TO aisuite_app_owner"
                ),
            ]
        )
        connection.execute = AsyncMock()

        await reassign_schema_objects(connection, APP_SCHEMA)

        self.assertEqual(connection.execute.await_count, 5)
        self.assertEqual(APP_OWNER_ROLE, "aisuite_app_owner")

    async def test_ensure_ttl_cleanup_creates_function_and_named_schedule(self):
        connection = AsyncMock()
        connection.execute = AsyncMock()

        await ensure_ttl_cleanup(connection, APP_SCHEMA)

        calls = connection.execute.await_args_list
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0].args, ("CREATE SCHEMA IF NOT EXISTS cron_jobs",))
        self.assertIn("CREATE OR REPLACE FUNCTION cron_jobs.drop_old_tables(", calls[1].args[0])
        self.assertIn("WHERE schemaname = 'aisuite_schema'", calls[1].args[0])
        self.assertIn("obj_description(", calls[1].args[0])
        self.assertIn("created_at AT TIME ZONE ''UTC''", calls[1].args[0])
        self.assertIn("embeddings_cms_regs", calls[1].args[0])
        self.assertEqual(
            calls[2].args,
            (
                "SELECT cron.schedule($1::text, $2::text, $3::text)",
                TTL_JOB_NAME,
                TTL_SCHEDULE,
                "SELECT cron_jobs.drop_old_tables()",
            ),
        )

    async def test_bootstrap_database_installs_ttl_after_schema_setup(self):
        from unittest.mock import patch

        connection = MagicMock()
        connection.execute = AsyncMock()
        connection.fetchval = AsyncMock(return_value="SQL")
        connection.close = AsyncMock()
        tx = MagicMock()
        tx.__aenter__ = AsyncMock(return_value=None)
        tx.__aexit__ = AsyncMock(return_value=False)
        connection.transaction.return_value = tx

        order = []

        def record(name):
            order.append(name)

        env = {
            "PGDATABASE": "vectordb",
            "APP_PASSWORD": "pw",
            "PGHOST": "localhost",
            "PGPASSWORD": "pw",
            "PGPORT": "5432",
            "PGUSER": "aisuite_admin",
        }
        with (
            patch.dict(os.environ, env),
            patch(
                "data_embeddings_storage.database.bootstrap.asyncpg.connect",
                new=AsyncMock(return_value=connection),
            ),
            patch(
                "data_embeddings_storage.database.bootstrap.ensure_app_role",
                new=AsyncMock(),
            ),
            patch(
                "data_embeddings_storage.database.bootstrap.ensure_app_owner_role",
                new=AsyncMock(),
            ),
            patch(
                "data_embeddings_storage.database.bootstrap.migrate_public_embeddings_tables",
                new=AsyncMock(),
            ),
            patch(
                "data_embeddings_storage.database.bootstrap.embeddings_tables_to_bootstrap",
                return_value=[],
            ),
            patch(
                "data_embeddings_storage.database.bootstrap.reassign_schema_objects",
                new=AsyncMock(side_effect=lambda *_a: record("reassign")),
            ),
            patch(
                "data_embeddings_storage.database.bootstrap.role_exists",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "data_embeddings_storage.database.bootstrap.grant_app_role_privileges",
                new=AsyncMock(side_effect=lambda *_a: record("grant")),
            ),
            patch(
                "data_embeddings_storage.database.bootstrap.ensure_ttl_cleanup",
                new=AsyncMock(side_effect=lambda *_a: record("ttl")),
            ),
        ):
            await bootstrap_database()

        self.assertEqual(order, ["reassign", "grant", "ttl"])
        executed = [c.args[0] for c in connection.execute.await_args_list]
        self.assertIn("CREATE EXTENSION IF NOT EXISTS pg_cron", executed)


if __name__ == "__main__":
    unittest.main()
