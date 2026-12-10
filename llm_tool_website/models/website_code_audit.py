"""Append-only audit log for website code management MCP tools."""

import logging

from odoo import api, fields, models

_logger = logging.getLogger(__name__)


class WebsiteToolCodeAudit(models.Model):
    _name = "website.tool.code.audit"
    _description = "Website Code MCP Tool Audit Log"
    _order = "create_date desc, id desc"

    user_id = fields.Many2one(
        "res.users",
        string="Actor",
        required=True,
        readonly=True,
        index=True,
        default=lambda self: self.env.user,
    )
    website_id = fields.Many2one(
        "website",
        string="Website",
        required=True,
        readonly=True,
        index=True,
        ondelete="cascade",
    )
    tool_name = fields.Char(required=True, readonly=True, index=True)
    operation = fields.Char(required=True, readonly=True)
    resource_type = fields.Selection(
        [("view", "QWeb View"), ("asset", "Frontend Asset")],
        required=True,
        readonly=True,
        index=True,
    )
    target_model = fields.Char(readonly=True)
    target_id = fields.Integer(readonly=True)
    target_ref = fields.Char(readonly=True)
    before_revision = fields.Char(readonly=True)
    after_revision = fields.Char(readonly=True)
    status = fields.Selection(
        [
            ("preview", "Preview"),
            ("applied", "Applied"),
            ("rejected", "Rejected"),
            ("error", "Error"),
        ],
        required=True,
        readonly=True,
        index=True,
    )
    summary = fields.Text(readonly=True)
    diff_preview = fields.Text(readonly=True)

    @api.model
    def record_event(
        self,
        *,
        website_id,
        tool_name,
        operation,
        resource_type,
        status,
        target_model=None,
        target_id=0,
        target_ref=None,
        before_revision=None,
        after_revision=None,
        summary=None,
        diff_preview=None,
    ):
        """Record an append-only audit entry and emit a structured log line."""
        vals = {
            "user_id": self.env.uid,
            "website_id": website_id,
            "tool_name": tool_name,
            "operation": operation,
            "resource_type": resource_type,
            "target_model": target_model or "",
            "target_id": int(target_id or 0),
            "target_ref": target_ref or "",
            "before_revision": before_revision or "",
            "after_revision": after_revision or "",
            "status": status,
            "summary": summary or "",
            "diff_preview": (diff_preview or "")[:16000],
        }
        _logger.info(
            "website_code_audit actor=%s website_id=%s tool=%s op=%s type=%s "
            "model=%s target_id=%s ref=%s before=%s after=%s status=%s summary=%s",
            vals["user_id"],
            vals["website_id"],
            vals["tool_name"],
            vals["operation"],
            vals["resource_type"],
            vals["target_model"],
            vals["target_id"],
            vals["target_ref"],
            vals["before_revision"],
            vals["after_revision"],
            vals["status"],
            vals["summary"],
        )
        return self.create(vals)
