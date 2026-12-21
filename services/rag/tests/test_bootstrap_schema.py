"""Unit tests for database bootstrap helpers (no live Postgres)."""

import io
import os
import re
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import AsyncMock, MagicMock, patch

sys.modules.setdefault("asyncpg", MagicMock())
sys.modules.setdefault("structlog", MagicMock())

RAG_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if RAG_ROOT not in sys.path:
    sys.path.insert(0, RAG_ROOT)

from data_embeddings_storage.database import bootstrap  # noqa: E402
from data_embeddings_storage.database.bootstrap import (  # noqa: E402
    APP_ROLE,
    APP_ROTATION_ROLES,
    PG_CRON_NOT_LOADED,
    PgCronNotLoadedError,
    ttl_function_sql,
    ensure_app_owner_role,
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



def _cleanup_candidates(sql, names):
    """Applies the cleanup's table-name filters, as written in its SQL, to names."""
    pattern = re.search(r"tablename ~ '([^']+)'", sql).group(1).replace("{{", "{").replace("}}", "}")
    skips_emb = "tablename !~ '^emb'" in sql
    protected = set(re.findall(r"'([a-z0-9_]+)'", re.search(r"ARRAY\[(.*?)\]", sql).group(1)))
    return {
        name for name in names
        if re.fullmatch(pattern, name) and not (skips_emb and name.startswith("emb")) and name not in protected
    }


class EmbeddingsCleanupTests(unittest.IsolatedAsyncioTestCase):
    def test_only_unprotected_request_tables_are_candidates(self):
        sql = ttl_function_sql(["reference_wa", "embeddings_cms_regs"])
        names = {
            "0b5c_expired_md", "req_42_tn",
            "embeddings_cms_regs", "embeddings_contract_wa", "emb_42_cfr_part_438", "reference_wa",
            "embeddings", "notes", "req_42_tenn",
        }
        self.assertEqual(_cleanup_candidates(sql, names), {"0b5c_expired_md", "req_42_tn"})

    def test_empty_protected_list_still_renders_an_array(self):
        self.assertIn("<> ALL (ARRAY[]::text[])", ttl_function_sql([]))

    def test_rejects_unsafe_protected_names(self):
        for name in ("x'); DROP TABLE y; --", "Upper_wa", ""):
            with self.assertRaises(ValueError):
                ttl_function_sql([name])

    def test_main_exit_codes(self):
        cases = ((None, 0), (PgCronNotLoadedError(), PG_CRON_NOT_LOADED), (RuntimeError("boom"), 1))
        for error, code in cases:
            with self.subTest(error=error), \
                    patch.object(bootstrap, "bootstrap_database", AsyncMock(side_effect=error)), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(bootstrap.main(), code)
        self.assertEqual(PG_CRON_NOT_LOADED, 75)

    async def _run_bootstrap(self, preload):
        connection = MagicMock()
        connection.execute = AsyncMock()
        connection.close = AsyncMock()
        connection.fetchval = AsyncMock(return_value=preload)
        helpers = {
            name: AsyncMock()
            for name in (
                "ensure_app_role", "ensure_app_owner_role", "_execute_format",
                "migrate_public_embeddings_tables", "reassign_schema_objects",
                "grant_app_role_privileges", "role_exists",
            )
        }
        env = {"PGDATABASE": "vectordb", "PGHOST": "h", "PGPASSWORD": "p", "PGPORT": "5432",
               "PGUSER": "master", "APP_PASSWORD": "a"}
        with patch.dict(os.environ, env), \
                patch.object(bootstrap.asyncpg, "connect", AsyncMock(return_value=connection)), \
                patch.multiple(bootstrap, **helpers, embeddings_tables_to_bootstrap=MagicMock(return_value=[])), \
                patch.object(bootstrap.Helper, "get_embeddings_table_name", MagicMock(return_value="embeddings")), \
                patch.object(bootstrap.Helper, "get_common_embeddings_table_name",
                             MagicMock(return_value="embeddings_cms_regs")):
            await bootstrap.bootstrap_database()
        return [call.args[0] for call in connection.execute.await_args_list]

    async def test_schedules_cleanup_as_app_role(self):
        statements = await self._run_bootstrap("pg_stat_statements,pg_cron")
        schedule = next(i for i, s in enumerate(statements) if "cron.schedule" in s)
        self.assertEqual(statements[schedule - 1], f"SET LOCAL ROLE {APP_ROLE}")
        self.assertIn("'drop-old-tables', '@weekly'", statements[schedule])
        function_sql = next(s for s in statements if "drop_old_tables(dry_run" in s)
        self.assertIn("'embeddings', 'embeddings_cms_regs'", function_sql)

    async def test_requests_reboot_when_pg_cron_is_not_loaded(self):
        with self.assertRaises(PgCronNotLoadedError):
            await self._run_bootstrap("pg_stat_statements")


if __name__ == "__main__":
    unittest.main()
