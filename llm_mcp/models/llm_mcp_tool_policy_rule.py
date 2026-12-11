import re

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

PORTAL_REACHING_ALWAYS_INCLUDE = frozenset({"portal", "authenticated", "always"})

TRI_STATE_SELECTION = [
    ("unchanged", "Leave Unchanged"),
    ("true", "Set True"),
    ("false", "Set False"),
]

ALWAYS_INCLUDE_POLICY_SELECTION = [
    ("unchanged", "Leave Unchanged"),
    ("no", "No"),
    ("internal", "Internal Users Only"),
    ("portal", "Portal Users Only"),
    ("authenticated", "Authenticated Users (Portal + Internal)"),
    ("always", "Always"),
]


class LLMMCPToolPolicyRule(models.Model):
    """Ordered tool-name policy rule applied when MCP tools are discovered or refreshed.

    Evaluation semantics:
    * Rules belong to a single ``llm.mcp.server`` and are evaluated in
      ``sequence ASC, id ASC`` order. Only ``active=True`` rules are evaluated.
    * The **first matching rule wins in its entirety** (no cascading into
      subsequent rules). Any flag set to ``'unchanged'`` on the winning rule
      leaves that flag untouched (preserving Odoo defaults on initial create,
      or manual overrides on subsequent refresh).
    * Any flag explicitly set on the winning rule (including ``'false'`` or
      ``'no'``) overwrites the corresponding flag on ``llm.tool`` on both
      initial discovery and subsequent refreshes.
    * When no active rule matches a tool, initial discovery uses ``llm.tool``
      defaults and refreshes preserve existing manual overrides.
    * ``match_target`` controls whether ``pattern`` is matched against the raw
      remote tool name advertised by the MCP server (``'remote'``, default) or
      the final Odoo ``llm.tool.name`` including ``tool_name_prefix`` or any
      collision suffix (``'local'``).
    """

    _name = "llm.mcp.tool.policy.rule"
    _description = "MCP Tool Discovery Policy Rule"
    _order = "sequence asc, id asc"

    server_id = fields.Many2one(
        "llm.mcp.server",
        string="MCP Client",
        required=True,
        ondelete="cascade",
        index=True,
    )
    sequence = fields.Integer(
        string="Sequence",
        default=10,
        required=True,
        help="Rules are evaluated in ascending sequence order (tie-break by ID). "
        "The first matching active rule wins in its entirety.",
    )
    active = fields.Boolean(string="Active", default=True)
    name = fields.Char(
        string="Rule Name",
        help="Optional human-readable label explaining this rule.",
    )
    match_type = fields.Selection(
        [
            ("exact", "Exact Name"),
            ("regex", "Regular Expression"),
        ],
        string="Match Type",
        default="exact",
        required=True,
    )
    match_target = fields.Selection(
        [
            ("remote", "Remote Tool Name (Raw)"),
            ("local", "Local Tool Name (Prefixed)"),
        ],
        string="Match Against",
        default="remote",
        required=True,
        help="Remote: match the raw tool name advertised by the MCP server "
        "before any tool_name_prefix is applied. Local: match the final Odoo "
        "llm.tool name after prefixing and collision suffixes.",
    )
    pattern = fields.Char(
        string="Pattern",
        required=True,
        help="Exact tool name (for Exact Name) or Python regular expression "
        "evaluated with re.search() (for Regular Expression, e.g. '^kb_' or '.*').",
    )
    set_default = fields.Selection(
        TRI_STATE_SELECTION,
        string="Default Selected",
        default="unchanged",
        required=True,
        help="Configure llm.tool.default on matching tools.",
    )
    set_always_include = fields.Selection(
        ALWAYS_INCLUDE_POLICY_SELECTION,
        string="Always Include",
        default="unchanged",
        required=True,
        help="Configure llm.tool.always_include audience on matching tools.",
    )
    set_portal_ai_safe = fields.Selection(
        TRI_STATE_SELECTION,
        string="Portal-safe",
        default="unchanged",
        required=True,
        help="Configure llm.tool.portal_ai_safe on matching tools (when portal_ai is installed).",
    )

    @api.constrains("match_type", "pattern")
    def _check_pattern(self):
        for rule in self:
            if not (rule.pattern or "").strip():
                raise ValidationError(_("Policy rule pattern cannot be empty."))
            if rule.match_type == "regex":
                try:
                    re.compile(rule.pattern)
                except re.error as exc:
                    raise ValidationError(
                        _("Invalid regular expression '%(pattern)s': %(error)s")
                        % {"pattern": rule.pattern, "error": str(exc)}
                    ) from exc

    @api.constrains("set_always_include", "set_portal_ai_safe")
    def _check_portal_safety(self):
        """Preserve portal safety: portal-reaching Always Include requires portal_ai_safe=True."""
        for rule in self:
            if (
                rule.set_always_include in PORTAL_REACHING_ALWAYS_INCLUDE
                and rule.set_portal_ai_safe != "true"
            ):
                raise ValidationError(
                    _(
                        "Policy rule '%(rule)s' sets Always Include to '%(audience)s', "
                        "which reaches portal/public users, so Portal-safe must explicitly "
                        "be set to True."
                    )
                    % {
                        "rule": rule.name or rule.pattern,
                        "audience": rule.set_always_include,
                    }
                )

    def _matches_tool(self, remote_name, local_name):
        """Return True when this active rule matches the given tool names."""
        self.ensure_one()
        if not self.active:
            return False
        target = local_name if self.match_target == "local" else remote_name
        target = target or ""
        if self.match_type == "exact":
            return target == self.pattern
        return bool(re.search(self.pattern, target))

    def _to_tool_flag_vals(self, tool_model, existing_tool=None):
        """Build the dict of llm.tool flag updates specified by this rule.

        Fields left as ``'unchanged'`` are omitted so existing values or Odoo
        defaults are preserved. Enforces portal safety constraints when
        ``portal_ai_safe`` exists on ``llm.tool``.
        """
        self.ensure_one()
        vals = {}
        if self.set_default != "unchanged":
            vals["default"] = self.set_default == "true"
        if self.set_always_include != "unchanged":
            vals["always_include"] = self.set_always_include
        has_portal_field = "portal_ai_safe" in tool_model._fields
        if self.set_portal_ai_safe != "unchanged" and has_portal_field:
            vals["portal_ai_safe"] = self.set_portal_ai_safe == "true"

        if has_portal_field:
            effective_always = vals.get(
                "always_include",
                existing_tool.always_include if existing_tool else "no",
            )
            effective_portal_safe = vals.get(
                "portal_ai_safe",
                bool(existing_tool.portal_ai_safe) if existing_tool else False,
            )
            if (
                effective_always in PORTAL_REACHING_ALWAYS_INCLUDE
                and not effective_portal_safe
            ):
                raise ValidationError(
                    _(
                        "Cannot apply MCP tool policy rule '%(rule)s': Always Include "
                        "'%(audience)s' requires Portal-safe to be True."
                    )
                    % {
                        "rule": self.name or self.pattern,
                        "audience": effective_always,
                    }
                )
        return vals
