import logging

_logger = logging.getLogger("odoo.addons.llm.migrations")


def migrate(cr, version):
    """Add a missing llm_role column before ``_auto_init`` on upgrade.

    First installs use ``pre_init_hook`` instead (``version`` is empty and
    this file is not run). The column has been part of ``llm`` since the field
    was introduced, so a normal upgrade already has it and this is a no-op.
    When the column really is absent, historical messages stay NULL: the LLM
    subtypes are loaded with this module's data, after this script. Existing
    varchar values are not rewritten. Keep the SQL in sync with ``llm/hooks.py``.
    """
    if not version:
        return

    cr.execute("SELECT to_regclass(%s)", ["mail_message"])
    if not cr.fetchone()[0]:
        _logger.info("mail_message does not exist; skipping llm_role pre-migration")
        return

    cr.execute(
        """
        SELECT t.typname
          FROM pg_attribute a
          JOIN pg_type t ON t.oid = a.atttypid
         WHERE a.attrelid = to_regclass('mail_message')
           AND a.attname = 'llm_role'
           AND NOT a.attisdropped
        """
    )
    row = cr.fetchone()
    if row:
        if row[0] != "varchar":
            raise RuntimeError(
                "mail_message.llm_role exists as %s; expected varchar" % row[0]
            )
        _logger.info("mail_message.llm_role already exists; values left unchanged")
        return

    cr.execute(
        "ALTER TABLE mail_message ADD COLUMN IF NOT EXISTS llm_role VARCHAR"
    )
    _logger.info("Pre-migration added mail_message.llm_role VARCHAR NULL")
