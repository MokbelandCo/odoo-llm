import inspect
import json
import logging
from typing import Any, get_type_hints

from pydantic import create_model

from odoo import _, api, fields, models

from ..tool_result import normalize_tool_result

_logger = logging.getLogger(__name__)


class LLMTool(models.Model):
    _name = "llm.tool"
    _description = "LLM Tool"
    _inherit = ["mail.thread"]

    # Basic tool information
    name = fields.Char(
        required=True,
        tracking=True,
        help="The name of the tool. This will be used by the LLM to call the tool.",
    )
    description = fields.Text(
        required=True,
        tracking=True,
        help="A human-readable description of what the tool does. This will be sent to the LLM.",
    )
    implementation = fields.Selection(
        selection=lambda self: self._selection_implementation(),
        required=True,
        help="The implementation that provides this tool's functionality",
    )
    active = fields.Boolean(default=True)

    # Input schema
    input_schema = fields.Text(
        string="Input Schema",
        help="JSON Schema defining the expected parameters for the tool",
    )

    # Annotations (following the schema specification)
    title = fields.Char(string="Title", help="A human-readable title for the tool")
    read_only_hint = fields.Boolean(
        string="Read Only",
        default=False,
        help="If true, the tool does not modify its environment",
    )
    idempotent_hint = fields.Boolean(
        string="Idempotent",
        default=False,
        help="If true, calling the tool repeatedly with the same arguments will have no additional effect",
    )
    destructive_hint = fields.Boolean(
        string="Destructive",
        default=True,
        help="If true, the tool may perform destructive updates to its environment",
    )
    open_world_hint = fields.Boolean(
        string="Open World",
        default=True,
        help="If true, this tool may interact with an 'open world' of external entities",
    )

    # Implementation-specific fields
    server_action_id = fields.Many2one(
        "ir.actions.server",
        string="Related Server Action",
        help="The specific server action this tool will execute",
    )

    # Function implementation fields
    decorator_model = fields.Char(
        string="Decorator Model",
        readonly=True,
        help="Model name where the decorated method lives (e.g., 'sale.order'). "
        "Set automatically during registration.",
    )
    decorator_method = fields.Char(
        string="Decorator Method",
        readonly=True,
        help="Method name of the decorated tool (e.g., 'create_sales_quote'). "
        "Set automatically during registration.",
    )

    # User consent
    requires_user_consent = fields.Boolean(
        default=False,
        help="If true, the user must consent to the execution of this tool",
    )

    # Default tool flag
    default = fields.Boolean(
        default=False,
        tracking=True,
        help="Preselect this tool in new chats and new assistants. Users can "
        "remove it from a chat or an assistant; later changes to this flag "
        "do not change chats or assistants that already exist.",
    )

    always_include = fields.Selection(
        selection=[
            ("no", "No"),
            ("internal", "Internal Users Only"),
            ("portal", "Portal Users Only"),
            ("authenticated", "Authenticated Users (Portal + Internal)"),
            ("always", "Always"),
        ],
        string="Always Include",
        default="no",
        required=True,
        tracking=True,
        help="Add this active tool to chat requests for the chosen audience, "
        "including chats and assistants that already exist. It is hidden from "
        "the tool selectors and cannot be removed from a chat. Takes "
        "precedence over Default. Internal and portal mean an authenticated "
        "Odoo internal user and an authenticated portal user. Authenticated "
        "means either of those. Public and unauthenticated users are treated "
        "as portal users. Automation runs use the user the run executes as. "
        "A portal or public user only receives portal-safe tools, and that "
        "restriction overrides Always Include.",
    )

    # Auto-update flag for function tools
    auto_update = fields.Boolean(
        default=True,
        help="If true, tool metadata will be automatically updated from decorator on Odoo restart. "
        "Set to false to manually manage this tool's configuration.",
    )

    # Tool category, used by the record rules in security/llm_tool_rules.xml to
    # decide which tools a user may see. Bridge modules add their own values
    # with ``selection_add``.
    category = fields.Selection(
        [
            ("general", "General"),
            ("technical", "Technical"),
        ],
        string="Tool Category",
        default="general",
        help="Category determines which user groups can access this tool via "
        "Odoo Record Rules. Third-party modules should use `selection_add` to "
        "register additional categories.",
    )

    _sql_constraints = [
        (
            "unique_function_tool",
            "UNIQUE(decorator_model, decorator_method)",
            "A tool for this model and method combination already exists!",
        ),
        (
            "unique_tool_name",
            "UNIQUE(name)",
            "A tool with this name already exists! Tool names must be unique.",
        ),
    ]

    @api.model
    def _selection_implementation(self):
        """Get all available implementations from tool implementations"""
        implementations = []
        for implementation in self._get_available_implementations():
            implementations.append(implementation)
        return implementations

    @api.model
    def _get_available_implementations(self):
        """Hook method for registering tool services"""
        return [
            ("function", "Function"),
        ]

    # ``active`` is in both domains so inactive tools stay out even when the
    # caller's context carries ``active_test=False``. The search runs as the
    # current user, so llm.tool record rules apply.
    @api.model
    def _get_default_optional_tools(self):
        """Active Default tools to preselect in new chats and assistants."""
        return self.search(
            [
                ("active", "=", True),
                ("default", "=", True),
                ("always_include", "=", "no"),
            ]
        )

    # Which Always Include values apply to each kind of user.
    # Public and unauthenticated users are treated as portal users.
    _ALWAYS_INCLUDE_FOR_AUDIENCE = {
        "internal": ("internal", "authenticated", "always"),
        "portal": ("portal", "authenticated", "always"),
    }
    # Values that can be added to a portal or public request.
    _PORTAL_ALWAYS_INCLUDE = ("portal", "authenticated", "always")

    @api.model
    def _always_include_audience(self, user):
        """``internal`` for an authenticated internal user, otherwise ``portal``.

        An authenticated portal user is ``portal``. A public user, a missing
        user, or any other unauthenticated user is treated as portal too.
        """
        user = user.sudo() if user else user
        if user and user.exists() and not user._is_public() and user.has_group("base.group_user"):
            return "internal"
        return "portal"

    @api.model
    def _get_always_include_tools(self, user=None):
        """Active Always Include tools that apply to ``user`` (defaults to the current user).

        The search runs as the current user, so llm.tool record rules apply.
        ``user`` only chooses the audience.
        """
        user = user or self.env.user
        audience = self._always_include_audience(user)
        values = self._ALWAYS_INCLUDE_FOR_AUDIENCE[audience]
        return self.search(
            [("active", "=", True), ("always_include", "in", list(values))]
        )

    def _auto_init(self):
        """Convert the original boolean column before the selection column is created.

        ``true`` becomes ``always`` (the old flag meant every request) and
        ``false`` becomes ``no``. A fresh install has no column yet.
        """
        self.env.cr.execute(
            """
            SELECT data_type FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name = 'llm_tool'
              AND column_name = 'always_include'
            """
        )
        row = self.env.cr.fetchone()
        if row and row[0] == "boolean":
            self.env.cr.execute(
                """
                ALTER TABLE llm_tool
                    ALTER COLUMN always_include DROP DEFAULT,
                    ALTER COLUMN always_include TYPE varchar
                    USING CASE WHEN always_include THEN 'always' ELSE 'no' END
                """
            )
        return super()._auto_init()

    def get_pydantic_model_from_signature(self, method):
        """Create a Pydantic model from a method signature"""
        # include_extras keeps Annotated constraints (Field(ge=0), custom domain
        # types). Plain get_type_hints strips them, so runtime validation would
        # accept values the generated MCP schema rejects.
        type_hints = get_type_hints(method, include_extras=True)
        signature = inspect.signature(method)
        fields = {}

        for param_name, param in signature.parameters.items():
            if param_name == "self":
                continue
            fields[param_name] = (
                type_hints.get(param_name, Any),
                param.default if param.default != param.empty else ...,
            )

        return create_model("DynamicModel", **fields)

    def _get_decorated_method(self):
        """Get the actual decorated method for function tools"""
        self.ensure_one()

        if not self.decorator_model or not self.decorator_method:
            raise ValueError(
                f"Function tool {self.name} missing decorator_model or decorator_method"
            )

        # Get the model (let KeyError propagate if model doesn't exist)
        model_obj = self.env[self.decorator_model]
        model_class = type(model_obj)

        # Check the method exists on the class
        if not hasattr(model_class, self.decorator_method):
            raise AttributeError(
                f"Method {self.decorator_method} not found on model {self.decorator_model}"
            )

        # Return bound method from the instance (not unbound from class)
        return getattr(model_obj, self.decorator_method)

    def get_input_schema(self):
        """Get input schema - from stored field or generate from method signature

        Returns the tool's input schema. Priority:
        1. Use self.input_schema if set (manual override or stored from decorator)
        2. Generate from method signature using MCP SDK
        """
        self.ensure_one()

        # If schema is stored in DB, use it
        if self.input_schema:
            return json.loads(self.input_schema)

        # Generate schema from method signature
        method_func = self._get_implementation_method()

        # Use MCP SDK's func_metadata to generate proper schema
        from mcp.server.fastmcp.utilities.func_metadata import func_metadata

        func_meta = func_metadata(method_func)

        # Get MCP-compatible schema
        schema = func_meta.arg_model.model_json_schema(by_alias=True)
        return schema

    def execute(self, parameters):
        """Execute this tool with validated parameters.

        Returns plain JSON data; see ``llm_tool.tool_result``.
        """
        # Get the actual method to execute
        method = self._get_implementation_method()

        # Validate parameters against method signature
        model = self.get_pydantic_model_from_signature(method)
        validated = model(**parameters)

        # Execute the method
        return normalize_tool_result(method(**validated.model_dump()))

    @api.model
    def _unknown_outcome_text(self):
        """Explain a tool that ran to its end but whose result was lost."""
        return _(
            "The tool had already run. Its changes in Odoo were rolled back, but an "
            "action outside Odoo may have completed. Check before running it again."
        )

    def _get_implementation_method(self):
        """Get the actual method for this tool's implementation"""
        self.ensure_one()

        if self.implementation == "function":
            # For decorated tools, get the actual decorated method
            method = self._get_decorated_method()

            # Validate it's actually decorated (optional safety check)
            if not getattr(method, "_is_llm_tool", False):
                _logger.warning(
                    "Method '%s' on model '%s' is not decorated with @llm_tool",
                    self.decorator_method,
                    self.decorator_model,
                )

            return method
        else:
            # For other future implementations, use {implementation}_execute pattern
            impl_method_name = f"{self.implementation}_execute"
            if not hasattr(self, impl_method_name):
                raise NotImplementedError(
                    _("Implementation method %(method)s not found")
                    % {"method": impl_method_name}
                )
            return getattr(self, impl_method_name)

    # In-memory registries, populated by _register_hook (no DB access).
    _tool_registry = {}  # {(model_name, method_name): values_dict}
    _xml_managed_keys = set()  # {(model_name, method_name)} for xml-managed tools

    # Columns explicitly populated by _sync_tools_to_db() raw SQL INSERT.
    # Keep in sync with ORM field defaults on llm.tool (see maintenance note below).
    _SYNC_SQL_INSERT_COLUMNS = (
        "name",
        "implementation",
        "decorator_model",
        "decorator_method",
        "description",
        "active",
        "auto_update",
        "read_only_hint",
        "idempotent_hint",
        "destructive_hint",
        "open_world_hint",
        "requires_user_consent",
        "input_schema",
        "always_include",
        "default",
        "category",
        "create_date",
        "write_date",
        "create_uid",
        "write_uid",
    )
    # Documented llm.tool fields with ORM defaults intentionally omitted from raw SQL INSERT.
    _SYNC_SQL_OMITTED_DEFAULTS = {}

    @staticmethod
    def _extract_tool_values(model_name, method_name, method):
        """Build values dict from decorator metadata. No DB access."""
        tool_name = getattr(method, "_llm_tool_name", method_name)
        values = {
            "name": tool_name,
            "implementation": "function",
            "decorator_model": model_name,
            "decorator_method": method_name,
            "description": getattr(method, "_llm_tool_description", ""),
            "active": True,
        }
        metadata = getattr(method, "_llm_tool_metadata", {})
        for hint in (
            "read_only_hint",
            "idempotent_hint",
            "destructive_hint",
            "open_world_hint",
            "requires_user_consent",
        ):
            if hint in metadata:
                values[hint] = metadata[hint]
        if metadata.get("category"):
            values["category"] = metadata["category"]
        if hasattr(method, "_llm_tool_schema"):
            values["input_schema"] = json.dumps(method._llm_tool_schema, indent=2)
        return values

    def _get_valid_tool_categories(self):
        """Return valid Selection keys for ``category`` (including selection_add extensions)."""
        field = self._fields["category"]
        return set(field.get_values(self.env))

    def _get_default_tool_category(self):
        """Return the ORM default value for ``category`` (falls back to 'general')."""
        field = self._fields["category"]
        default = field.default
        if callable(default):
            default = default(self)
        return default or "general"

    def _resolve_sync_category(self, declared_category, valid_categories, default_category):
        """Resolve a valid category for INSERT or NULL-category reconciliation.

        Honors declared valid categories (including 'technical' and third-party
        ``selection_add`` values); falls back to the ORM default ('general')
        when omitted or invalid.
        """
        if declared_category:
            if declared_category in valid_categories:
                return declared_category
            _logger.warning(
                "Invalid @llm_tool category %r; falling back to default %r",
                declared_category,
                default_category,
            )
        return default_category

    # ------------------------------------------------------------------
    # Registration: _register_hook (scan) → _sync_tools_to_db (raw SQL)
    # ------------------------------------------------------------------

    @api.model
    def _register_hook(self):
        """Scan for @llm_tool decorated methods and sync to DB."""
        super()._register_hook()
        self._scan_tool_decorators()
        self._sync_tools_to_db()

    def _scan_tool_decorators(self):
        """Populate _tool_registry from @llm_tool decorated methods."""
        self._tool_registry.clear()
        self._xml_managed_keys.clear()

        for model_name in self.env.registry:
            try:
                model = self.env[model_name]
            except Exception:
                continue

            model_class = type(model)
            for attr_name in dir(model_class):
                if attr_name.startswith("_"):
                    continue
                try:
                    attr = getattr(model_class, attr_name, None)
                    if callable(attr) and getattr(attr, "_is_llm_tool", False):
                        key = (model_name, attr_name)
                        if getattr(attr, "_llm_tool_xml_managed", False):
                            self._xml_managed_keys.add(key)
                        else:
                            self._tool_registry[key] = self._extract_tool_values(
                                model_name, attr_name, attr
                            )
                except Exception:
                    continue

    @staticmethod
    def _raw_values_changed(db_row, values):
        """Compare in-memory values dict with a raw DB row dict.

        Category policy:
        - If the DB row has a missing (NULL/empty) category, report changed so
          controlled reconciliation repairs it to decorator metadata / default.
        - If the DB row already has a non-empty category, preserve it on update
          (do not overwrite manual admin reclassifications or extension categories).
        """
        if "category" in db_row and not db_row.get("category"):
            return True
        _skip = {"implementation", "decorator_model", "decorator_method", "category"}
        for key, new_val in values.items():
            if key in _skip:
                continue
            db_val = db_row.get(key)
            # Treat None/False/"" as equivalent
            if not db_val and not new_val:
                continue
            if db_val != new_val:
                return True
        return False

    # ==================================================================
    # MAINTENANCE WARNING — RAW SQL BYPASSES ODOO ORM DEFAULTS
    # ==================================================================
    # _sync_tools_to_db() intentionally uses raw SQL with an advisory lock
    # to avoid SerializationFailure during concurrent worker startup.
    # Because raw SQL bypasses ORM create()/default_get():
    #   1. Whenever you add or change ANY field or ORM default on llm.tool,
    #      you MUST review SELECT, INSERT, UPDATE, _raw_values_changed(),
    #      _SYNC_SQL_INSERT_COLUMNS, and _SYNC_SQL_OMITTED_DEFAULTS here.
    #   2. Never silently leave security-relevant defaults NULL (e.g.
    #      category='general', always_include='no', default=false,
    #      requires_user_consent=false).
    #   3. Never auto-enable portal exposure (e.g. portal_ai_safe must stay
    #      falsy unless explicitly configured by an authorized mechanism).
    #   4. Preserve manual overrides: never update rows with auto_update=false,
    #      and never overwrite an existing non-empty category on UPDATE.
    #   5. Add/update regression tests in tests/test_llm_tool_sync_category.py.
    # See also: .cursor/rules/llm-tool-raw-sql-sync.mdc
    # ==================================================================

    @api.model
    def _sync_tools_to_db(self):
        """Sync _tool_registry → DB via raw SQL.

        Acquires a database-specific advisory lock so exactly one worker
        performs the write.  Raw SQL bypasses the ORM cache, which avoids
        the SerializationFailure that occurs when load_modules calls
        flush_all() with dirty ORM state from concurrent workers.

        Category reconciliation policy:
        - INSERT: uses declared valid decorator ``category`` (including
          ``technical`` and third-party ``selection_add`` values), falling back
          to the ORM default (``general``).
        - UPDATE (only when ``auto_update`` is true): preserves any existing
          non-empty ``category`` so manual reclassifications are never clobbered
          on restart; repairs NULL/empty ``category`` on registry-managed rows
          using decorator metadata or the ORM default.
        - Records with ``auto_update=false``, XML-managed tools, and
          non-function tools are never reclassified.

        Called automatically from _register_hook on every startup, and
        can also be triggered manually via the "Sync Tools" button.

        Returns dict: {created: int, updated: int, deactivated: int}.
        """
        cr = self.env.cr

        # Database-specific advisory lock (transaction-scoped, auto-released)
        lock_key = hash(cr.dbname) & 0x7FFFFFFF
        cr.execute("SELECT pg_try_advisory_xact_lock(%s)", [lock_key])
        if not cr.fetchone()[0]:
            _logger.debug("Another worker is syncing tools, skipping")
            return {"created": 0, "updated": 0, "deactivated": 0}

        if not self._tool_registry:
            return {"created": 0, "updated": 0, "deactivated": 0}

        valid_categories = self._get_valid_tool_categories()
        default_category = self._get_default_tool_category()

        # Read existing function tools via raw SQL (bypasses ORM cache)
        cr.execute(
            "SELECT id, name, decorator_model, decorator_method, description,"
            "       active, auto_update, read_only_hint, idempotent_hint,"
            "       destructive_hint, open_world_hint, requires_user_consent,"
            "       input_schema, category"
            "  FROM llm_tool"
            " WHERE implementation = 'function'"
        )
        existing_by_key = {}
        for row in cr.dictfetchall():
            existing_by_key[(row["decorator_model"], row["decorator_method"])] = row

        now = fields.Datetime.now()
        uid = self.env.uid or 1
        created = updated = deactivated = 0

        for key, values in self._tool_registry.items():
            db_row = existing_by_key.pop(key, None)
            if db_row:
                if db_row["auto_update"] and self._raw_values_changed(db_row, values):
                    category = db_row["category"] or self._resolve_sync_category(
                        values.get("category"), valid_categories, default_category
                    )
                    cr.execute(
                        "UPDATE llm_tool"
                        "   SET name = %s, description = %s, active = %s,"
                        "       read_only_hint = %s, idempotent_hint = %s,"
                        "       destructive_hint = %s, open_world_hint = %s,"
                        "       requires_user_consent = %s,"
                        "       input_schema = %s, category = %s,"
                        "       write_date = %s, write_uid = %s"
                        " WHERE id = %s",
                        [
                            values["name"],
                            values.get("description", ""),
                            values.get("active", True),
                            values.get("read_only_hint", db_row["read_only_hint"]),
                            values.get("idempotent_hint", db_row["idempotent_hint"]),
                            values.get("destructive_hint", db_row["destructive_hint"]),
                            values.get("open_world_hint", db_row["open_world_hint"]),
                            values.get(
                                "requires_user_consent",
                                bool(db_row["requires_user_consent"]),
                            ),
                            values.get("input_schema", db_row["input_schema"]),
                            category,
                            now,
                            uid,
                            db_row["id"],
                        ],
                    )
                    updated += 1
            else:
                category = self._resolve_sync_category(
                    values.get("category"), valid_categories, default_category
                )
                cr.execute(
                    "INSERT INTO llm_tool"
                    "  (name, implementation, decorator_model, decorator_method,"
                    "   description, active, auto_update,"
                    "   read_only_hint, idempotent_hint,"
                    "   destructive_hint, open_world_hint,"
                    "   requires_user_consent,"
                    "   input_schema, always_include, \"default\", category,"
                    "   create_date, write_date, create_uid, write_uid)"
                    " VALUES (%s, 'function', %s, %s, %s, %s, true,"
                    "         %s, %s, %s, %s, %s, %s, 'no', false, %s, %s, %s, %s, %s)",
                    [
                        values["name"],
                        values["decorator_model"],
                        values["decorator_method"],
                        values.get("description", ""),
                        values.get("active", True),
                        values.get("read_only_hint", False),
                        values.get("idempotent_hint", False),
                        values.get("destructive_hint", True),
                        values.get("open_world_hint", True),
                        values.get("requires_user_consent", False),
                        values.get("input_schema"),
                        category,
                        now,
                        now,
                        uid,
                        uid,
                    ],
                )
                created += 1

        # Deactivate function tools no longer in registry (skip xml-managed)
        for key, db_row in existing_by_key.items():
            if db_row["active"] and key not in self._xml_managed_keys:
                cr.execute(
                    "UPDATE llm_tool SET active = false,"
                    "       write_date = %s, write_uid = %s"
                    " WHERE id = %s",
                    [now, uid, db_row["id"]],
                )
                deactivated += 1

        if created or updated or deactivated:
            self.invalidate_model()
            _logger.info(
                "Tool sync: %d created, %d updated, %d deactivated",
                created,
                updated,
                deactivated,
            )

        return {"created": created, "updated": updated, "deactivated": deactivated}

    # ------------------------------------------------------------------
    # UI action: manual sync button on list view
    # ------------------------------------------------------------------

    def action_sync_tools(self):
        """Manual sync button — wraps _sync_tools_to_db with UI notification."""
        Tool = self.env["llm.tool"]
        if not Tool._tool_registry:
            return {
                "type": "ir.actions.client",
                "tag": "display_notification",
                "params": {
                    "title": _("Nothing to sync"),
                    "message": _("Tool registry is empty. Restart the server first."),
                    "type": "warning",
                    "sticky": False,
                },
            }

        result = Tool._sync_tools_to_db()
        if not any(result.values()):
            return {
                "type": "ir.actions.client",
                "tag": "display_notification",
                "params": {
                    "title": _("Already in sync"),
                    "message": _("All tools are up to date."),
                    "type": "info",
                    "sticky": False,
                },
            }

        parts = []
        if result["created"]:
            parts.append(_("%d created", result["created"]))
        if result["updated"]:
            parts.append(_("%d updated", result["updated"]))
        if result["deactivated"]:
            parts.append(_("%d deactivated", result["deactivated"]))

        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Tools synced"),
                "message": ", ".join(str(p) for p in parts),
                "type": "success",
                "sticky": False,
                "next": {"type": "ir.actions.client", "tag": "reload"},
            },
        }

    # API methods for the Tool schema
    def get_tool_definition(self):
        """Returns MCP-compatible tool definition"""
        self.ensure_one()

        # For function tools, use docstring if no description in DB
        description = self.description
        if self.implementation == "function" and not description:
            try:
                method = self._get_decorated_method()
                description = inspect.getdoc(method) or ""
            except (ValueError, AttributeError, KeyError):
                pass  # Could not get method, use empty description

        # Get the input schema (respects stored field or generates)
        input_schema_data = self.get_input_schema()

        # Create MCP ToolAnnotations (only with non-None values)
        from mcp.types import Tool, ToolAnnotations

        # Build annotations dict with only non-None values
        annotations_data = {}
        if self.read_only_hint is not None:
            annotations_data["readOnlyHint"] = self.read_only_hint
        if self.idempotent_hint is not None:
            annotations_data["idempotentHint"] = self.idempotent_hint
        if self.destructive_hint is not None:
            annotations_data["destructiveHint"] = self.destructive_hint
        if self.open_world_hint is not None:
            annotations_data["openWorldHint"] = self.open_world_hint

        tool_annotations = (
            ToolAnnotations(**annotations_data) if annotations_data else None
        )

        # Create and validate MCP Tool instance
        mcp_tool = Tool(
            name=self.name,
            title=self.title
            if self.title
            else self.name,  # title goes to BaseMetadata, not ToolAnnotations
            description=self.description or "",
            inputSchema=input_schema_data,
            annotations=tool_annotations,
        )

        # Return plain dict following 'Models Return Plain Data' pattern
        return mcp_tool.model_dump(exclude_none=True)

    @api.onchange("implementation")
    def _onchange_implementation(self):
        """When implementation changes and input_schema is empty, populate it with the implementation schema"""
        if self.implementation and not self.input_schema:
            schema = self.get_input_schema()
            if schema:
                self.input_schema = json.dumps(schema, indent=2)

    def action_reset_input_schema(self):
        """Reset the input schema to the implementation schema"""
        for record in self:
            # Temporarily clear input_schema to force regeneration
            old_schema = record.input_schema
            record.input_schema = False
            try:
                schema = record.get_input_schema()
                if schema:
                    record.input_schema = json.dumps(schema, indent=2)
                else:
                    # If no schema generated, restore old one
                    record.input_schema = old_schema
            except Exception:
                # If regeneration fails, restore old schema and propagate error
                record.input_schema = old_schema
                raise
        # Return an action to reload the view
        return {
            "type": "ir.actions.client",
            "tag": "reload",
        }
