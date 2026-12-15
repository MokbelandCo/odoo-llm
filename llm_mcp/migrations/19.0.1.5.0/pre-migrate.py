def migrate(cr, version):
    """Default res_groups.source before this module creates its vault group.

    user_permissions adds that column as NOT NULL. This module is loaded
    before user_permissions, so the ORM field and its Python default are not
    on res.groups yet. An INSERT that omits source then fails. A column
    default lets PostgreSQL fill it. Databases without the column are unchanged.
    """
    cr.execute(
        """
        SELECT column_default
          FROM information_schema.columns
         WHERE table_schema = current_schema()
           AND table_name = 'res_groups'
           AND column_name = 'source'
        """
    )
    row = cr.fetchone()
    if row and not row[0]:
        cr.execute("ALTER TABLE res_groups ALTER COLUMN source SET DEFAULT 'odoo'")
