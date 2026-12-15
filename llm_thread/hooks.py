import logging

from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

_TABLE = "mail_message"
_COLUMN = "user_vote"
# fields.Integer. PostgreSQL 11+ stores a constant DEFAULT without rewriting rows.
_EXPECTED_TYPE = "int4"


def pre_init_hook(env):
    """Create ``mail_message.user_vote`` before registry schema initialization.

    ``_init_column`` updates every NULL on a new non-boolean column that has a
    default. ``DEFAULT 0`` is a non-volatile constant, so PostgreSQL 11+ adds
    the column without rewriting historical rows, and Odoo then finds the
    column already present and skips that update. An existing column, including
    any stored 1 or -1 votes, is left untouched.
    """
    ensure_user_vote_column(env.cr)


def ensure_user_vote_column(cr):
    """Add ``user_vote integer default 0`` when the column is missing.

    Safe to run more than once. A column of any other type aborts the install
    or upgrade instead of being converted. The database default is kept so a
    raw insert and the ORM default of 0 agree. ``SET DEFAULT`` is not applied
    to a column that already exists.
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
                "mail_message.user_vote exists as %s; expected integer. "
                "Install stopped so existing votes are not converted."
                % typname
            )
        _logger.info(
            "mail_message.user_vote already exists; leaving stored votes unchanged"
        )
        return
    cr.execute(
        """
        ALTER TABLE mail_message
        ADD COLUMN IF NOT EXISTS user_vote INTEGER DEFAULT 0
        """
    )
    _logger.info(
        "Pre-created mail_message.user_vote INTEGER DEFAULT 0 "
        "without rewriting historical rows"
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
