import logging

from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

_TABLE = "mail_message"
_COLUMN = "llm_role"
# fields.Char without size or translate. False is stored as NULL.
_EXPECTED_TYPE = "varchar"


def pre_init_hook(env):
    """Create ``mail_message.llm_role`` before registry schema initialization.

    Odoo queues every existing row of a newly created stored computed column.
    On a first install the four LLM subtypes do not exist yet, so every
    historical message computes to False, which is SQL NULL. Creating the
    column here makes ``update_db`` treat it as already present and skip that
    queue. Values already stored in the column are left untouched.
    """
    ensure_llm_role_column(env.cr)


def ensure_llm_role_column(cr):
    """Add a nullable ``llm_role`` varchar when the column is missing.

    Safe to run more than once. A column of any other type aborts the install
    or upgrade instead of being converted.
    """
    if not _table_exists(cr, _TABLE):
        _logger.info(
            "Table %s does not exist yet; %s will be created with the table",
            _TABLE,
            _COLUMN,
        )
        return
    typname = _column_type(cr, _TABLE, _COLUMN)
    if typname:
        if typname != _EXPECTED_TYPE:
            raise UserError(
                "mail_message.llm_role exists as %s; expected varchar. "
                "Install stopped so existing values are not converted."
                % typname
            )
        _logger.info(
            "mail_message.llm_role already exists; leaving stored values unchanged"
        )
        return
    # No DEFAULT and no UPDATE. NULL is the stored form of an empty role.
    cr.execute(
        "ALTER TABLE mail_message ADD COLUMN IF NOT EXISTS llm_role VARCHAR"
    )
    _logger.info(
        "Pre-created mail_message.llm_role VARCHAR NULL; "
        "historical messages will not be recomputed"
    )


def _table_exists(cr, table):
    cr.execute("SELECT to_regclass(%s)", [table])
    return bool(cr.fetchone()[0])


def _column_type(cr, table, column):
    cr.execute(
        """
        SELECT t.typname
          FROM pg_attribute a
          JOIN pg_type t ON t.oid = a.atttypid
         WHERE a.attrelid = to_regclass(%s)
           AND a.attname = %s
           AND NOT a.attisdropped
        """,
        [table, column],
    )
    row = cr.fetchone()
    return row[0] if row else None
