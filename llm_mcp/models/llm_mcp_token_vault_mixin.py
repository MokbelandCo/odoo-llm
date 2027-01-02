from odoo import _, api, models
from odoo.exceptions import AccessError

TOKEN_VAULT_GROUP = "llm_mcp.group_llm_mcp_token_vault"


class LLMMCPTokenVaultMixin(models.AbstractModel):
    """Keeps the encrypted fields of the token vault group away from every user.

    The group has no members. Modules that scope groups by company can answer a
    group check made without a record with yes, so the vault group is checked on
    the user here.
    """

    _name = "llm.mcp.token.vault.mixin"
    _description = "LLM MCP Token Vault Fields"

    @api.model
    def user_has_groups(self, groups):
        if groups == TOKEN_VAULT_GROUP:
            return self.env.user.has_group(TOKEN_VAULT_GROUP)
        return super().user_has_groups(groups)

    @api.model
    def check_field_access_rights(self, operation, field_names):
        names = super().check_field_access_rights(operation, field_names)
        if self or self.env.su or self.env.user.has_group(TOKEN_VAULT_GROUP):
            return names
        vault = {n for n, f in self._fields.items() if f.groups == TOKEN_VAULT_GROUP}
        if not field_names:
            return [name for name in names if name not in vault]
        denied = vault.intersection(field_names)
        if denied:
            raise AccessError(
                _("The token fields %s cannot be accessed.", ", ".join(sorted(denied)))
            )
        return names
