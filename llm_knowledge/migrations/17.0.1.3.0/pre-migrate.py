import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    """Idempotently prepare llm_resource for the 3-column unique_resource_reference constraint."""
    cr.execute("SELECT to_regclass('public.llm_resource')")
    if not cr.fetchone()[0]:
        return

    cr.execute(
        """
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'llm_resource'
          AND column_name = 'security_scope'
        """
    )
    if not cr.fetchone():
        cr.execute(
            """
            ALTER TABLE llm_resource
            ADD COLUMN security_scope VARCHAR NOT NULL DEFAULT 'default'
            """
        )
    else:
        cr.execute(
            """
            UPDATE llm_resource
            SET security_scope = 'default'
            WHERE security_scope IS NULL OR security_scope = ''
            """
        )

    cr.execute(
        """
        SELECT conname, pg_get_constraintdef(oid)
        FROM pg_constraint
        WHERE conrelid = 'llm_resource'::regclass
          AND conname = 'llm_resource_unique_resource_reference'
        """
    )
    row = cr.fetchone()
    if row and "security_scope" not in (row[1] or ""):
        _logger.info(
            "Dropping legacy two-column constraint %s (%s) on llm_resource",
            row[0],
            row[1],
        )
        cr.execute(
            "ALTER TABLE llm_resource DROP CONSTRAINT llm_resource_unique_resource_reference"
        )
