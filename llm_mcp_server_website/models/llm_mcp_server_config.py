from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError


class LLMMCPServerConfig(models.Model):
    _inherit = "llm.mcp.server.config"

    website_id = fields.Many2one(
        "website",
        string="Website Scope",
        required=False,
        default=False,
        ondelete="restrict",
        tracking=True,
        help="Optional website scope applied to MCP tool discovery and execution. "
        "Leave empty for no website filter so authenticated users access permitted "
        "content across all websites.",
    )

    def _check_website_scope_access(self, website_id):
        if not website_id or self.env.su:
            return
        website = self.env["website"].browse(website_id)
        website_sudo = website.sudo().exists()
        if not website_sudo:
            raise ValidationError(_("The selected website does not exist."))
        website.check_access_rights("read")
        website.check_access_rule("read")
        if (
            website_sudo.company_id
            and website_sudo.company_id not in self.env.user.company_ids
        ):
            raise AccessError(
                _("You do not have access to the selected website's company.")
            )

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get("website_id"):
                self._check_website_scope_access(vals["website_id"])
        return super().create(vals_list)

    def write(self, vals):
        if vals.get("website_id"):
            self._check_website_scope_access(vals["website_id"])
        return super().write(vals)

    @api.constrains("website_id")
    def _check_website_id(self):
        for config in self:
            if not config.website_id:
                continue
            if not config.website_id.sudo().exists():
                raise ValidationError(_("The selected website does not exist."))

    def _get_mcp_execution_context(self):
        ctx = super()._get_mcp_execution_context()
        self.ensure_one()
        config_sudo = self.sudo()
        config_sudo.flush_recordset(["website_id"])
        self.env.cr.execute(
            "SELECT website_id FROM llm_mcp_server_config WHERE id = %s",
            (self.id,),
        )
        row = self.env.cr.fetchone()
        raw_website_id = row[0] if row else None
        if raw_website_id:
            website = self.env["website"].sudo().browse(raw_website_id).exists()
            if not website:
                raise UserError(
                    _(
                        "MCP server '%s' is configured with an invalid or deleted website (ID %s)."
                    )
                    % (config_sudo.name, raw_website_id)
                )
            ctx["website_id"] = website.id
        else:
            ctx["website_id"] = False
        return ctx
