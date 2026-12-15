import logging

_logger = logging.getLogger("odoo.addons.llm_thread.migrations")


def migrate(cr, version):
    """Add a missing user_vote column before ``_auto_init`` on upgrade.

    First installs use ``pre_init_hook`` instead. A normal upgrade already has
    the column and this is a no-op. ``INTEGER DEFAULT 0`` does not rewrite
    existing rows on PostgreSQL 11+. An existing column is not altered, so
    stored votes stay as they are. Keep the SQL in sync with
    ``llm_thread/hooks.py``.
    """
    if not version:
        return

    cr.execute("SELECT to_regclass(%s)", ["mail_message"])
    if not cr.fetchone()[0]:
        _logger.info("mail_message does not exist; skipping user_vote pre-migration")
        return

    cr.execute(
        """
        SELECT t.typname
          FROM pg_attribute a
          JOIN pg_type t ON t.oid = a.atttypid
         WHERE a.attrelid = to_regclass('mail_message')
           AND a.attname = 'user_vote'
           AND NOT a.attisdropped
        """
    )
    row = cr.fetchone()
    if row:
        if row[0] != "int4":
            raise RuntimeError(
                "mail_message.user_vote exists as %s; expected integer" % row[0]
            )
        _logger.info("mail_message.user_vote already exists; votes left unchanged")
        return

    cr.execute(
        """
        ALTER TABLE mail_message
        ADD COLUMN IF NOT EXISTS user_vote INTEGER DEFAULT 0
        """
    )
    _logger.info(
        "Pre-migration added mail_message.user_vote INTEGER DEFAULT 0 "
        "without a table rewrite"
    )
