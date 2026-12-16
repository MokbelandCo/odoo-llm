"""Install-time llm_role column must not recompute historical messages."""

from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase, tagged
from odoo.tools.sql import table_columns

from odoo.addons.llm.hooks import ensure_llm_role_column, pre_init_hook


def _migrate_llm_role(cr, version):
    """Load the versioned pre-migration without importing it as a package."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "19.0.1.5.0"
        / "pre-migrate.py"
    )
    spec = importlib.util.spec_from_file_location("llm_role_pre_migrate", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.migrate(cr, version)


@tagged("post_install", "-at_install")
class TestLlmRoleColumn(TransactionCase):
    def _message(self, **extra):
        values = {
            "body": "<p>historical chatter</p>",
            "message_type": "comment",
        }
        values.update(extra)
        return self.env["mail.message"].create(values)

    def _identity(self, message):
        self.env.cr.execute(
            "SELECT ctid::text, xmin::text FROM mail_message WHERE id = %s",
            [message.id],
        )
        return self.env.cr.fetchone()

    def _sql_role(self, message):
        self.env.flush_all()
        self.env.cr.execute(
            "SELECT llm_role FROM mail_message WHERE id = %s",
            [message.id],
        )
        return self.env.cr.fetchone()[0]

    def test_ordinary_message_stores_null_and_computes_on_subtype_change(self):
        message = self._message()
        self.assertFalse(message.llm_role)
        self.assertIsNone(self._sql_role(message))

        roles = {
            "user": "llm.mt_user",
            "assistant": "llm.mt_assistant",
            "tool": "llm.mt_tool",
            "system": "llm.mt_system",
        }
        for role, xmlid in roles.items():
            message.write({"subtype_id": self.env.ref(xmlid).id})
            self.assertEqual(message.llm_role, role)
            self.assertEqual(self._sql_role(message), role)
            found = self.env["mail.message"].search(
                [("id", "=", message.id), ("llm_role", "=", role)]
            )
            self.assertEqual(found, message)

        message.write({"subtype_id": False})
        self.assertFalse(message.llm_role)
        self.assertIsNone(self._sql_role(message))
        self.assertFalse(
            self.env["mail.message"].search(
                [("id", "=", message.id), ("llm_role", "=", "user")]
            )
        )

    def test_pre_init_hook_skips_recompute_of_historical_rows(self):
        message = self._message()
        self.env.flush_all()
        before = self._identity(message)
        self.env.cr.execute("ALTER TABLE mail_message DROP COLUMN llm_role")

        pre_init_hook(self.env)
        self.env.invalidate_all()

        self.assertIsNone(self._sql_role(message))
        self.assertEqual(self._identity(message), before)

        field = self.env["mail.message"]._fields["llm_role"]
        columns = table_columns(self.env.cr, "mail_message")
        self.assertIn("llm_role", columns)
        self.assertEqual(columns["llm_role"]["udt_name"], "varchar")
        # update_db returns True only for a column it just created, which is
        # what puts the field on the historical compute queue.
        self.assertFalse(field.update_db(self.env["mail.message"], columns))
        self.assertFalse(self.env.is_to_compute(field, message))
        self.assertEqual(self._identity(message), before)

        self.env.invalidate_all()
        self.assertFalse(message.llm_role)

    def test_hook_is_idempotent_and_keeps_stored_roles(self):
        message = self._message(subtype_id=self.env.ref("llm.mt_assistant").id)
        self.assertEqual(message.llm_role, "assistant")
        self.env.flush_all()
        before = self._identity(message)

        pre_init_hook(self.env)
        ensure_llm_role_column(self.env.cr)

        self.assertEqual(message.llm_role, "assistant")
        self.assertEqual(self._sql_role(message), "assistant")
        self.assertEqual(self._identity(message), before)

    def test_hook_refuses_a_column_of_the_wrong_type(self):
        self.env.cr.execute("ALTER TABLE mail_message DROP COLUMN llm_role")
        self.env.cr.execute("ALTER TABLE mail_message ADD COLUMN llm_role text")
        with self.assertRaises(UserError):
            pre_init_hook(self.env)

    def test_pre_migration_adds_only_a_missing_column(self):
        message = self._message(subtype_id=self.env.ref("llm.mt_user").id)
        self.assertEqual(self._sql_role(message), "user")
        _migrate_llm_role(self.env.cr, "17.0.1.17.0")
        self.assertEqual(self._sql_role(message), "user")

        self.env.flush_all()
        before = self._identity(message)
        self.env.cr.execute("ALTER TABLE mail_message DROP COLUMN llm_role")
        _migrate_llm_role(self.env.cr, "17.0.1.17.0")
        self.assertIsNone(self._sql_role(message))
        self.assertEqual(self._identity(message), before)

        _migrate_llm_role(self.env.cr, None)
        self.env.cr.execute("ALTER TABLE mail_message DROP COLUMN llm_role")
        _migrate_llm_role(self.env.cr, None)
        self.env.cr.execute(
            """
            SELECT 1
              FROM pg_attribute
             WHERE attrelid = to_regclass('mail_message')
               AND attname = 'llm_role'
               AND NOT attisdropped
            """
        )
        self.assertFalse(self.env.cr.fetchone())

    def test_role_index_still_exists(self):
        from odoo.tools import sql

        index_name = sql.make_index_name("mail_message", "llm_role")
        self.env.cr.execute(
            "SELECT 1 FROM pg_indexes WHERE indexname = %s",
            [index_name],
        )
        self.assertTrue(
            self.env.cr.fetchone(),
            "registry index %s should still exist when the column is pre-created"
            % index_name,
        )
        pre_init_hook(self.env)
        self.env.cr.execute(
            "SELECT 1 FROM pg_indexes WHERE indexname = %s",
            [index_name],
        )
        self.assertTrue(self.env.cr.fetchone())
