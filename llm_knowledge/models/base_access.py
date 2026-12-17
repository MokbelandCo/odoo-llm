from odoo import models


class BaseAccess(models.AbstractModel):
    """Odoo 17 names for the access helpers Odoo 18+ provides on ``BaseModel``.

    On Odoo 18 and 19 these methods already exist, and this override delegates
    to them. Field names, xml ids, and the call sites stay the same on both
    series.
    """

    _inherit = "base"

    def has_access(self, operation):
        parent = getattr(super(), "has_access", None)
        if parent is not None:
            return parent(operation)
        return self.check_access_rights(operation, raise_exception=False)

    def check_access(self, operation):
        parent = getattr(super(), "check_access", None)
        if parent is not None:
            return parent(operation)
        self.check_access_rights(operation)
        return self.check_access_rule(operation)

    def _filtered_access(self, operation):
        parent = getattr(super(), "_filtered_access", None)
        if parent is not None:
            return parent(operation)
        if not self or not self.has_access(operation):
            return self.browse()
        return self._filter_access_rules(operation)
