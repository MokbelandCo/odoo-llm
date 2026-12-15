"""Install-time user_vote column must not rewrite historical messages."""

from odoo.exceptions import UserError, ValidationError
from odoo.tests.common import TransactionCase, tagged
from odoo.tools.sql import table_columns

from odoo.addons.llm_thread.hooks import ensure_user_vote_column, pre_init_hook


def _migrate_user_vote(cr, version):
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "19.0.1.5.0"
        / "pre-migrate.py"
    )
    spec = importlib.util.spec_from_file_location("user_vote_pre_migrate", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.migrate(cr, version)


@tagged("post_install", "-at_install")
class TestUserVoteColumn(TransactionCase):
    def _message(self, role=None):
        values = {
            "body": "<p>vote target</p>",
            "message_type": "comment",
        }
        if role:
            values["subtype_id"] = self.env.ref("llm.mt_%s" % role).id
        return self.env["mail.message"].create(values)

    def _identity(self, message):
        self.env.cr.execute(
            "SELECT ctid::text, xmin::text FROM mail_message WHERE id = %s",
            [message.id],
        )
        return self.env.cr.fetchone()

    def _sql_vote(self, message):
        self.env.flush_all()
        self.env.cr.execute(
            "SELECT user_vote FROM mail_message WHERE id = %s",
            [message.id],
        )
        return self.env.cr.fetchone()[0]

    def _db_default(self):
        self.env.cr.execute(
            """
            SELECT pg_get_expr(d.adbin, d.adrelid)
              FROM pg_attrdef d
              JOIN pg_attribute a
                ON a.attrelid = d.adrelid
               AND a.attnum = d.adnum
             WHERE a.attrelid = to_regclass('mail_message')
               AND a.attname = 'user_vote'
               AND NOT a.attisdropped
            """
        )
        row = self.env.cr.fetchone()
        return row[0] if row else None

    def test_votes_round_trip_and_new_messages_start_at_zero(self):
        assistant = self._message("assistant")
        tool = self._message("tool")
        ordinary = self._message()
        self.assertEqual(assistant.user_vote, 0)
        self.assertEqual(self._sql_vote(assistant), 0)

        assistant.set_user_vote(1)
        tool.set_user_vote(-1)
        self.assertEqual(assistant.user_vote, 1)
        self.assertEqual(tool.user_vote, -1)
        assistant.set_user_vote(0)
        self.assertEqual(self._sql_vote(assistant), 0)

        with self.assertRaises(ValidationError):
            assistant.set_user_vote(2)
        with self.assertRaises(UserError):
            ordinary.set_user_vote(1)
        self.assertEqual(ordinary.user_vote, 0)

        fresh = self._message("assistant")
        self.assertEqual(fresh.user_vote, 0)

    def test_pre_init_hook_does_not_rewrite_historical_rows(self):
        message = self._message()
        self.env.flush_all()
        before = self._identity(message)
        self.env.cr.execute("ALTER TABLE mail_message DROP COLUMN user_vote")

        pre_init_hook(self.env)
        self.env.invalidate_all()

        self.assertEqual(self._sql_vote(message), 0)
        self.assertEqual(self._identity(message), before)
        self.assertEqual(self._db_default(), "0")

        columns = table_columns(self.env.cr, "mail_message")
        field = self.env["mail.message"]._fields["user_vote"]
        self.assertEqual(columns["user_vote"]["udt_name"], "int4")
        # Column already exists, so init does not take the new-column branch
        # that would UPDATE every NULL.
        self.assertFalse(field.update_db(self.env["mail.message"], columns))
        self.assertEqual(self._identity(message), before)
        self.env.invalidate_all()
        self.assertEqual(message.user_vote, 0)

    def test_hook_does_not_reset_an_existing_vote(self):
        message = self._message("assistant")
        message.set_user_vote(-1)
        self.env.flush_all()
        before = self._identity(message)

        pre_init_hook(self.env)
        ensure_user_vote_column(self.env.cr)
        field = self.env["mail.message"]._fields["user_vote"]
        columns = table_columns(self.env.cr, "mail_message")
        field.update_db(self.env["mail.message"], columns)

        self.assertEqual(message.user_vote, -1)
        self.assertEqual(self._sql_vote(message), -1)
        self.assertEqual(self._identity(message), before)

    def test_hook_refuses_a_column_of_the_wrong_type(self):
        self.env.cr.execute("ALTER TABLE mail_message DROP COLUMN user_vote")
        self.env.cr.execute(
            "ALTER TABLE mail_message ADD COLUMN user_vote varchar"
        )
        with self.assertRaises(UserError):
            pre_init_hook(self.env)

    def test_pre_migration_adds_only_a_missing_column(self):
        message = self._message("tool")
        message.set_user_vote(1)
        _migrate_user_vote(self.env.cr, "17.0.1.15.0")
        self.assertEqual(self._sql_vote(message), 1)

        self.env.flush_all()
        self.env.invalidate_all()
        before = self._identity(message)
        self.env.cr.execute("ALTER TABLE mail_message DROP COLUMN user_vote")
        _migrate_user_vote(self.env.cr, "17.0.1.15.0")
        self.assertEqual(self._sql_vote(message), 0)
        self.assertEqual(self._identity(message), before)
        self.assertEqual(self._db_default(), "0")

        self.env.cr.execute("ALTER TABLE mail_message DROP COLUMN user_vote")
        _migrate_user_vote(self.env.cr, None)
        self.env.cr.execute(
            """
            SELECT 1
              FROM pg_attribute
             WHERE attrelid = to_regclass('mail_message')
               AND attname = 'user_vote'
               AND NOT attisdropped
            """
        )
        self.assertFalse(self.env.cr.fetchone())
