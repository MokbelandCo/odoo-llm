"""Website-scoped QWeb view search, read, and save MCP tools."""

import logging
from typing import Optional

from lxml import etree

from odoo import _, models
from odoo.exceptions import AccessError, UserError

from odoo.addons.llm_tool.decorators import llm_tool

from .website_tool_mixin import _PreviewRollback

_logger = logging.getLogger(__name__)


class WebsiteToolCodeView(models.Model):
    _name = "website.tool.code.view"
    _inherit = "website.tool.mixin"
    _description = "LLM tools for website-scoped QWeb template code management"

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _find_site_override(self, ws, key):
        """Return the site-specific ir.ui.view for (ws, key), including inactive."""
        if not key:
            return self.env["ir.ui.view"]
        return (
            self.env["ir.ui.view"]
            .with_context(active_test=False)
            .search(
                [
                    ("type", "=", "qweb"),
                    ("key", "=", key),
                    ("website_id", "=", ws.id),
                ],
                limit=1,
            )
        )

    def _serialize_page_refs(self, view, ws):
        """Return page references linked to view that are visible to ws."""
        pages = (
            self.env["website.page"]
            .with_context(active_test=False, website_id=ws.id)
            .search(
                [
                    ("view_id", "=", view.id),
                    ("website_id", "in", [False, ws.id]),
                ],
                order="website_id asc, id asc",
            )
        )
        return [
            {
                "id": p.id,
                "name": p.name,
                "url": p.url,
                "is_published": p.is_published,
                "website_id": p.website_id.id or None,
            }
            for p in pages
        ]

    def _view_effective_info(self, view, ws, override_by_key=None):
        """Compute ownership, effective status, and effective_view_id for view on ws."""
        if view.website_id:
            return "site_specific", True, view.id
        override = (
            override_by_key.get(view.key)
            if override_by_key is not None and view.key
            else self._find_site_override(ws, view.key)
        )
        if override:
            return "shared", False, override.id
        return "shared", True, view.id

    def _resolve_scoped_view(
        self, ws, *, view_id=None, key=None, lang=None, allow_inactive=True
    ):
        """Resolve a QWeb view strictly within website ws (site-specific or shared)."""
        if not view_id and not key:
            raise UserError(_("Either view_id or key must be provided."))

        ws_ctx = self._website_context(ws, lang=lang)
        if allow_inactive:
            ws_ctx["active_test"] = False
        View = self.env["ir.ui.view"].with_context(**ws_ctx)

        view_by_id = View.browse()
        if view_id is not None:
            if isinstance(view_id, bool) or not isinstance(view_id, int) or view_id <= 0:
                raise UserError(_("view_id must be a positive integer."))
            view_by_id = View.browse(view_id).exists()
            if not view_by_id:
                raise UserError(_("View with ID %s not found.") % view_id)
            if view_by_id.type != "qweb":
                raise UserError(
                    _("View %s is type '%s'; only QWeb views are supported.")
                    % (view_id, view_by_id.type)
                )
            if view_by_id.website_id and view_by_id.website_id.id != ws.id:
                raise AccessError(
                    _(
                        "Cross-website access denied: view %s belongs to website %s, "
                        "not website %s."
                    )
                    % (view_id, view_by_id.website_id.id, ws.id)
                )

        view_by_key = View.browse()
        if key:
            # Prefer site-specific view over shared view for the same key
            view_by_key = View.search(
                [
                    ("type", "=", "qweb"),
                    ("key", "=", key),
                    ("website_id", "in", [False, ws.id]),
                ],
                order="website_id asc, id asc",
                limit=1,
            )
            if not view_by_key:
                raise UserError(
                    _("QWeb view with key '%s' not found for website %s.")
                    % (key, ws.id)
                )

        if view_by_id and view_by_key:
            if view_by_id.id != view_by_key.id and view_by_id.key != view_by_key.key:
                raise UserError(
                    _(
                        "Provided view_id (%s) and key ('%s') refer to different views."
                    )
                    % (view_id, key)
                )
            return view_by_id
        return view_by_id or view_by_key

    def _validate_view_compilation(self, view, ws):
        """Validate combined XML architecture and QWeb compilation in website context."""
        ws_ctx = self._website_context(ws)
        scoped_view = view.with_context(**ws_ctx)
        # Validate XML & inheritance via Odoo's native combined arch resolution
        scoped_view.get_combined_arch()
        # Validate QWeb compilation as the calling user (no sudo) when view is active
        if scoped_view.active and scoped_view.mode == "primary":
            qweb = self.env["ir.qweb"].with_context(**ws_ctx)
            qweb._get_template(scoped_view.id)
        elif scoped_view.active and scoped_view.inherit_id:
            # Compile top-level primary ancestor to ensure inheritance applies cleanly
            ancestor = scoped_view
            visited = {ancestor.id}
            while ancestor.inherit_id and ancestor.inherit_id.id not in visited:
                ancestor = ancestor.inherit_id
                visited.add(ancestor.id)
            if ancestor.active and ancestor.type == "qweb":
                qweb = self.env["ir.qweb"].with_context(**ws_ctx)
                qweb._get_template(ancestor.id)

    def _validate_xpath_nodes(self, root):
        """Ensure any <xpath> nodes have valid XPath syntax."""
        for node in root.xpath(".//xpath") + ([root] if root.tag == "xpath" else []):
            expr = (node.get("expr") or "").strip()
            if not expr:
                raise UserError(_("<xpath> element requires a non-empty 'expr' attribute."))
            try:
                etree.XPath(expr)
            except etree.XPathSyntaxError as exc:
                raise UserError(
                    _("Invalid XPath expression '%s': %s") % (expr, str(exc))
                ) from exc

    # ------------------------------------------------------------------
    # MCP Tool 1: website_search_views
    # ------------------------------------------------------------------

    @llm_tool(read_only_hint=True, idempotent_hint=True, destructive_hint=False)
    def website_search_views(
        self,
        website_id: int,
        query: Optional[str] = None,
        page_url: Optional[str] = None,
        include_shared: bool = True,
        include_inactive: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> dict:
        """Search website QWeb views/templates scoped strictly to one website.

        Searches view name, key, and XML arch, optionally filtered to views
        related to a specific page URL (including ancestors and inherited views).
        Never returns views belonging to another website.

        Args:
            website_id: Explicit positive integer ID of the target website (required)
            query: Optional case-insensitive text search across name, key, and XML arch
            page_url: Optional page URL (e.g. "/" or "/about") to filter to related views
            include_shared: Include shared (website_id=False) views (default: True)
            include_inactive: Include inactive/archived views (default: False)
            limit: Maximum results to return, 1..200 (default: 50)
            offset: Result offset for pagination (default: 0)

        Returns:
            Dictionary with website_id, total_count, count, and matching views
        """
        ws = self._resolve_explicit_website(website_id, require_code_editor=True)
        limit = max(1, min(int(limit or 50), 200))
        offset = max(0, int(offset or 0))

        ws_ctx = self._website_context(ws)
        ws_ctx["active_test"] = not bool(include_inactive)
        View = self.env["ir.ui.view"].with_context(**ws_ctx)

        domain = [("type", "=", "qweb")]
        if include_shared:
            domain.append(("website_id", "in", [False, ws.id]))
        else:
            domain.append(("website_id", "=", ws.id))

        if page_url:
            normalized_url = page_url if page_url.startswith("/") else f"/{page_url}"
            pages = (
                self.env["website.page"]
                .with_context(**ws_ctx)
                .search(
                    [
                        ("url", "=", normalized_url),
                        ("website_id", "in", [False, ws.id]),
                    ]
                )
            )
            if not pages:
                return {
                    "website_id": ws.id,
                    "website_name": ws.name,
                    "views": [],
                    "count": 0,
                    "total_count": 0,
                }
            related_ids = set()
            for page_rec in pages:
                v = page_rec.view_id
                if not v or (v.website_id and v.website_id.id != ws.id):
                    continue
                related_ids.add(v.id)
                # Walk ancestors
                curr = v
                while curr.inherit_id:
                    curr = curr.inherit_id
                    if not curr.website_id or curr.website_id.id == ws.id:
                        related_ids.add(curr.id)
                # Related views via Odoo's native resolver in explicit website context
                if v.key:
                    try:
                        rel_views = View.with_context(
                            is_customization_code=False
                        ).get_related_views(v.key, bundles=False)
                        for rv in rel_views:
                            if not rv.website_id or rv.website_id.id == ws.id:
                                related_ids.add(rv.id)
                    except Exception:
                        pass
            # Also include direct inheriting children scoped to ws/shared
            if related_ids:
                child_views = View.search(
                    [
                        ("type", "=", "qweb"),
                        ("inherit_id", "in", list(related_ids)),
                        ("website_id", "in", [False, ws.id]),
                    ]
                )
                related_ids.update(child_views.ids)
            domain.append(("id", "in", list(related_ids)))

        if query:
            domain.extend(
                [
                    "|",
                    "|",
                    ("name", "ilike", query),
                    ("key", "ilike", query),
                    ("arch_db", "ilike", query),
                ]
            )

        total_count = View.search_count(domain)
        views = View.search(
            domain,
            limit=limit,
            offset=offset,
            order="website_id asc, priority asc, id asc",
        )

        # Preload site-specific overrides for any shared keys in the result batch
        shared_keys = [v.key for v in views if not v.website_id and v.key]
        override_by_key = {}
        if shared_keys:
            overrides = (
                self.env["ir.ui.view"]
                .with_context(active_test=False)
                .search(
                    [
                        ("type", "=", "qweb"),
                        ("website_id", "=", ws.id),
                        ("key", "in", shared_keys),
                    ]
                )
            )
            override_by_key = {ov.key: ov for ov in overrides}

        items = []
        for view in views:
            # Defense-in-depth: never leak foreign website views
            if view.website_id and view.website_id.id != ws.id:
                continue
            ownership, is_effective, effective_id = self._view_effective_info(
                view, ws, override_by_key=override_by_key
            )
            items.append(
                {
                    "id": view.id,
                    "key": view.key or "",
                    "name": view.name,
                    "website_id": view.website_id.id or None,
                    "ownership": ownership,
                    "is_effective": is_effective,
                    "effective_view_id": effective_id,
                    "inherit_id": view.inherit_id.id or None,
                    "inherit_key": view.inherit_id.key or "" if view.inherit_id else "",
                    "inherit_name": view.inherit_id.name if view.inherit_id else "",
                    "mode": view.mode or "primary",
                    "priority": view.priority,
                    "active": view.active,
                    "page_references": self._serialize_page_refs(view, ws),
                    "revision": self._compute_view_revision(view),
                }
            )

        return {
            "website_id": ws.id,
            "website_name": ws.name,
            "views": items,
            "count": len(items),
            "total_count": total_count,
            "limit": limit,
            "offset": offset,
        }

    # ------------------------------------------------------------------
    # MCP Tool 2: website_get_view
    # ------------------------------------------------------------------

    @llm_tool(read_only_hint=True, idempotent_hint=True, destructive_hint=False)
    def website_get_view(
        self,
        website_id: int,
        view_id: Optional[int] = None,
        key: Optional[str] = None,
        include_inheritance: bool = True,
        lang: Optional[str] = None,
    ) -> dict:
        """Read a website QWeb view with effective hierarchy, pages, and revision.

        Resolves the view in explicit website and language context even outside
        an HTTP website request. Rejects views belonging to another website.

        Args:
            website_id: Explicit positive integer ID of the target website (required)
            view_id: Optional numeric ID of the ir.ui.view
            key: Optional QWeb template key (e.g. "website.header_text_element")
            include_inheritance: Include combined arch, parent, and effective children (default: True)
            lang: Optional language code (e.g. "fr_FR"); defaults to website default language

        Returns:
            Dictionary with raw XML arch, effective view info, inheritance tree, pages, and revision
        """
        ws = self._resolve_explicit_website(website_id, require_code_editor=True)

        effective_lang = lang or ws.default_lang_id.code or self.env.lang or "en_US"
        if lang:
            lang_rec = self.env["res.lang"].search(
                [("code", "=", lang), ("active", "=", True)], limit=1
            )
            if not lang_rec:
                raise UserError(_("Language '%s' is not installed or active.") % lang)

        view = self._resolve_scoped_view(
            ws, view_id=view_id, key=key, lang=effective_lang, allow_inactive=True
        )
        ownership, is_effective, effective_id = self._view_effective_info(view, ws)

        ws_ctx = self._website_context(ws, lang=effective_lang)
        effective_view = (
            self.env["ir.ui.view"]
            .with_context(**ws_ctx, active_test=False)
            .browse(effective_id)
        )

        parent_info = None
        if view.inherit_id:
            parent_v = view.inherit_id
            if not parent_v.website_id or parent_v.website_id.id == ws.id:
                parent_info = {
                    "id": parent_v.id,
                    "key": parent_v.key or "",
                    "name": parent_v.name,
                    "website_id": parent_v.website_id.id or None,
                    "ownership": "site_specific" if parent_v.website_id else "shared",
                    "active": parent_v.active,
                }

        children_info = []
        combined_arch = ""
        if include_inheritance:
            raw_children = (
                self.env["ir.ui.view"]
                .with_context(**ws_ctx, active_test=False)
                .search(
                    [
                        ("type", "=", "qweb"),
                        ("inherit_id", "=", effective_view.id),
                        ("website_id", "in", [False, ws.id]),
                    ],
                    order="priority asc, id asc",
                )
            )
            filtered_children = raw_children.with_context(**ws_ctx).filter_duplicate()
            for child in filtered_children:
                if child.website_id and child.website_id.id != ws.id:
                    continue
                children_info.append(
                    {
                        "id": child.id,
                        "key": child.key or "",
                        "name": child.name,
                        "website_id": child.website_id.id or None,
                        "ownership": "site_specific" if child.website_id else "shared",
                        "mode": child.mode or "extension",
                        "priority": child.priority,
                        "active": child.active,
                        "revision": self._compute_view_revision(child),
                    }
                )
            try:
                combined_arch = effective_view.with_context(**ws_ctx).get_combined_arch()
            except Exception as exc:
                combined_arch = ""
                _logger.warning(
                    "Could not compute combined_arch for view %s on website %s: %s",
                    effective_view.id,
                    ws.id,
                    exc,
                )

        return {
            "website_id": ws.id,
            "website_name": ws.name,
            "id": view.id,
            "key": view.key or "",
            "name": view.name,
            "active": view.active,
            "mode": view.mode or "primary",
            "priority": view.priority,
            "website_owner_id": view.website_id.id or None,
            "ownership": ownership,
            "is_effective": is_effective,
            "effective_view_id": effective_view.id,
            "effective_revision": self._compute_view_revision(effective_view),
            "revision": self._compute_view_revision(view),
            "lang": effective_lang,
            "arch": view.arch_db or "",
            "effective_arch": effective_view.arch_db or "",
            "combined_arch": combined_arch if include_inheritance else "",
            "parent": parent_info,
            "children": children_info if include_inheritance else [],
            "pages": self._serialize_page_refs(effective_view, ws),
        }

    # ------------------------------------------------------------------
    # MCP Tool 3: website_save_view
    # ------------------------------------------------------------------

    @llm_tool(destructive_hint=True)
    def website_save_view(
        self,
        website_id: int,
        operation: str,
        arch: str,
        view_id: Optional[int] = None,
        key: Optional[str] = None,
        name: Optional[str] = None,
        inherit_key: Optional[str] = None,
        mode: Optional[str] = None,
        active: Optional[bool] = None,
        priority: Optional[int] = None,
        expected_revision: Optional[str] = None,
        confirm: bool = False,
    ) -> dict:
        """Preview or apply a website-scoped QWeb view create or update.

        Uses native Odoo copy-on-write (COW) when updating a shared keyed view,
        reusing any existing site-specific override. Keyless shared views are
        rejected to prevent global key mutation. Preview (confirm=False) runs
        full XML/XPath/QWeb validation inside a rolled-back savepoint and
        returns a diff and expected revision.

        Args:
            website_id: Explicit positive integer ID of the target website (required)
            operation: "create" or "update"
            arch: Full XML/QWeb architecture string
            view_id: Target view ID (for update)
            key: View key (for update lookup or required unique key on create)
            name: View name (required on create, optional on update)
            inherit_key: Parent view key (optional on create for inherited view)
            mode: "primary" or "extension" (required when inherit_key is set on create)
            active: Optional active flag
            priority: Optional integer view priority
            expected_revision: Optimistic-concurrency revision token (required when confirm=True on update)
            confirm: False for transactional preview (default), True to persist

        Returns:
            Dictionary with preview/applied status, effective view ID, revisions, and diff
        """
        ws = self._resolve_explicit_website(
            website_id, require_code_editor=True, require_write=True
        )
        if operation not in ("create", "update"):
            raise UserError(_("operation must be 'create' or 'update'."))

        root = self._validate_qweb_arch(arch)
        self._validate_xpath_nodes(root)

        if operation == "update":
            return self._save_view_update(
                ws=ws,
                arch=arch,
                view_id=view_id,
                key=key,
                name=name,
                active=active,
                priority=priority,
                expected_revision=expected_revision,
                confirm=bool(confirm),
            )
        return self._save_view_create(
            ws=ws,
            arch=arch,
            key=key,
            name=name,
            inherit_key=inherit_key,
            mode=mode,
            active=active,
            priority=priority,
            confirm=bool(confirm),
        )

    def _save_view_update(
        self,
        *,
        ws,
        arch,
        view_id,
        key,
        name,
        active,
        priority,
        expected_revision,
        confirm,
    ):
        Audit = self.env["website.tool.code.audit"]
        ws_ctx = self._website_context(ws)
        requested_view = self._resolve_scoped_view(
            ws, view_id=view_id, key=key, allow_inactive=True
        )

        # Resolve effective target: if shared keyed view already has an override, reuse it
        effective_target = requested_view
        if not requested_view.website_id:
            if not requested_view.key:
                Audit.record_event(
                    website_id=ws.id,
                    tool_name="website_save_view",
                    operation="update",
                    resource_type="view",
                    status="rejected",
                    target_model="ir.ui.view",
                    target_id=requested_view.id,
                    target_ref="",
                    summary="Rejected update on keyless shared view to prevent global key mutation.",
                )
                raise UserError(
                    _(
                        "View %s is a shared view without a 'key'. Updating it directly "
                        "would assign a global key on the shared record. Create a "
                        "site-specific inherited view instead."
                    )
                    % requested_view.id
                )
            existing_override = self._find_site_override(ws, requested_view.key)
            if existing_override:
                effective_target = existing_override

        before_revision = self._compute_view_revision(effective_target)
        requested_revision = self._compute_view_revision(requested_view)

        # Optimistic concurrency validation
        if confirm:
            if not expected_revision:
                Audit.record_event(
                    website_id=ws.id,
                    tool_name="website_save_view",
                    operation="update",
                    resource_type="view",
                    status="rejected",
                    target_model="ir.ui.view",
                    target_id=effective_target.id,
                    target_ref=effective_target.key or "",
                    before_revision=before_revision,
                    summary="Rejected confirm without expected_revision.",
                )
                raise UserError(
                    _(
                        "expected_revision is required when confirm=True. "
                        "Run with confirm=False first to obtain revision '%s'."
                    )
                    % before_revision
                )
            if expected_revision not in (before_revision,):
                Audit.record_event(
                    website_id=ws.id,
                    tool_name="website_save_view",
                    operation="update",
                    resource_type="view",
                    status="rejected",
                    target_model="ir.ui.view",
                    target_id=effective_target.id,
                    target_ref=effective_target.key or "",
                    before_revision=before_revision,
                    summary=f"Stale revision: expected {expected_revision}, actual {before_revision}",
                )
                raise UserError(
                    _(
                        "Stale revision: expected '%s', but current effective view "
                        "revision is '%s'. Re-read or re-preview before confirming."
                    )
                    % (expected_revision, before_revision)
                )
        elif expected_revision and expected_revision not in (
            before_revision,
            requested_revision,
        ):
            raise UserError(
                _(
                    "Stale revision: expected '%s', but current effective view "
                    "revision is '%s'."
                )
                % (expected_revision, before_revision)
            )

        before_arch = effective_target.arch_db or ""
        target_key = effective_target.key or ""
        was_shared = not bool(effective_target.website_id)
        shared_snapshot = (
            (
                effective_target.key,
                effective_target.arch_db,
                effective_target.name,
                effective_target.active,
            )
            if was_shared
            else None
        )

        write_vals = {"arch_db": arch}
        if name is not None:
            write_vals["name"] = name
        if active is not None:
            write_vals["active"] = bool(active)
        if priority is not None:
            write_vals["priority"] = int(priority)

        result_payload = {}
        try:
            with self.env.cr.savepoint():
                # Execute write in explicit website context (never no_cow=True)
                effective_target.with_context(**ws_ctx).write(write_vals)

                # Re-resolve actual written site-specific view after COW
                if was_shared:
                    written_view = self._find_site_override(ws, target_key)
                else:
                    written_view = (
                        self.env["ir.ui.view"]
                        .with_context(**ws_ctx, active_test=False)
                        .browse(effective_target.id)
                    )

                if not written_view or written_view.website_id.id != ws.id:
                    raise UserError(
                        _(
                            "Post-COW isolation check failed: written view is not "
                            "scoped to website %s."
                        )
                        % ws.id
                    )

                # Verify shared original was not mutated
                if was_shared:
                    orig = (
                        self.env["ir.ui.view"]
                        .with_context(active_test=False)
                        .browse(effective_target.id)
                    )
                    orig.invalidate_recordset()
                    if (orig.key, orig.arch_db, orig.name, orig.active) != shared_snapshot:
                        raise UserError(
                            _(
                                "Isolation guard triggered: shared original view %s "
                                "was unexpectedly modified."
                            )
                            % orig.id
                        )

                # Validate combined arch & QWeb compilation
                self._validate_view_compilation(written_view, ws)

                after_arch = written_view.arch_db or ""
                after_revision = self._compute_view_revision(written_view)
                diff_text = self._build_unified_diff(
                    before_arch,
                    after_arch,
                    fromfile=f"view/{target_key or effective_target.id} (before)",
                    tofile=f"view/{target_key or written_view.id} (after)",
                )

                result_payload = {
                    "status": "applied" if confirm else "preview",
                    "persisted": confirm,
                    "operation": "update",
                    "website_id": ws.id,
                    "website_name": ws.name,
                    "requested_view_id": requested_view.id,
                    "effective_view_id": written_view.id if confirm else effective_target.id,
                    "key": written_view.key or "",
                    "name": written_view.name,
                    "cow_triggered": was_shared,
                    "reused_override": (not bool(requested_view.website_id)) and (not was_shared),
                    "before_revision": before_revision,
                    "expected_revision": before_revision,
                    "revision": after_revision if confirm else before_revision,
                    "preview_after_revision": after_revision,
                    "effective_source": after_arch,
                    "diff": diff_text,
                }

                if not confirm:
                    raise _PreviewRollback()
        except _PreviewRollback:
            Audit.record_event(
                website_id=ws.id,
                tool_name="website_save_view",
                operation="update",
                resource_type="view",
                status="preview",
                target_model="ir.ui.view",
                target_id=effective_target.id,
                target_ref=target_key,
                before_revision=before_revision,
                after_revision=result_payload.get("preview_after_revision", ""),
                summary=f"Previewed update for view {target_key or effective_target.id} (COW={was_shared})",
                diff_preview=result_payload.get("diff", ""),
            )
            return result_payload
        except Exception as exc:
            Audit.record_event(
                website_id=ws.id,
                tool_name="website_save_view",
                operation="update",
                resource_type="view",
                status="error",
                target_model="ir.ui.view",
                target_id=effective_target.id,
                target_ref=target_key,
                before_revision=before_revision,
                summary=f"Failed update for view {target_key or effective_target.id}: {exc}",
            )
            raise

        # Committed successfully
        self.env.registry.clear_cache("templates")
        Audit.record_event(
            website_id=ws.id,
            tool_name="website_save_view",
            operation="update",
            resource_type="view",
            status="applied",
            target_model="ir.ui.view",
            target_id=result_payload["effective_view_id"],
            target_ref=target_key,
            before_revision=before_revision,
            after_revision=result_payload["revision"],
            summary=f"Applied update for view {target_key or result_payload['effective_view_id']} (COW={was_shared})",
            diff_preview=result_payload.get("diff", ""),
        )
        return result_payload

    def _save_view_create(
        self,
        *,
        ws,
        arch,
        key,
        name,
        inherit_key,
        mode,
        active,
        priority,
        confirm,
    ):
        Audit = self.env["website.tool.code.audit"]
        ws_ctx = self._website_context(ws)

        if not name or not name.strip():
            raise UserError(_("name is required when creating a new view."))
        if not key or not key.strip():
            raise UserError(_("A unique key is required when creating a new view."))
        clean_key = key.strip()

        # Check key uniqueness within ws and globally (avoid shadowing existing views)
        conflict = (
            self.env["ir.ui.view"]
            .with_context(active_test=False)
            .search(
                [
                    ("key", "=", clean_key),
                    ("website_id", "in", [False, ws.id]),
                ],
                limit=1,
            )
        )
        if conflict:
            raise UserError(
                _(
                    "A view with key '%s' already exists (ID %s). "
                    "Use operation='update' or choose a unique key."
                )
                % (clean_key, conflict.id)
            )

        parent_view = self.env["ir.ui.view"]
        if inherit_key:
            if mode not in ("extension", "primary"):
                raise UserError(
                    _(
                        "Inherited templates require an explicit mode: "
                        "'extension' or 'primary'."
                    )
                )
            # Support parent lookup by key (or reject numeric ID belonging to another site)
            if isinstance(inherit_key, str) and inherit_key.isdigit():
                parent_view = self._resolve_scoped_view(
                    ws, view_id=int(inherit_key), allow_inactive=False
                )
            else:
                parent_view = self._resolve_scoped_view(
                    ws, key=inherit_key, allow_inactive=False
                )
            if not parent_view.active:
                raise UserError(
                    _("Parent view '%s' is inactive and not eligible for inheritance.")
                    % inherit_key
                )
        else:
            if mode and mode != "primary":
                raise UserError(
                    _("Standalone templates must use mode='primary' (got '%s').") % mode
                )
            mode = "primary"

        create_vals = {
            "name": name.strip(),
            "key": clean_key,
            "type": "qweb",
            "mode": mode,
            "arch_db": arch,
            "website_id": ws.id,
            "active": True if active is None else bool(active),
        }
        if parent_view:
            create_vals["inherit_id"] = parent_view.id
        if priority is not None:
            create_vals["priority"] = int(priority)

        result_payload = {}
        try:
            with self.env.cr.savepoint():
                created = (
                    self.env["ir.ui.view"]
                    .with_context(**ws_ctx)
                    .create(create_vals)
                )
                if created.website_id.id != ws.id:
                    raise UserError(
                        _(
                            "Post-create isolation check failed: created view is not "
                            "scoped to website %s."
                        )
                        % ws.id
                    )

                self._validate_view_compilation(created, ws)

                after_arch = created.arch_db or ""
                after_revision = self._compute_view_revision(created)
                diff_text = self._build_unified_diff(
                    "",
                    after_arch,
                    fromfile="/dev/null",
                    tofile=f"view/{clean_key}",
                )

                result_payload = {
                    "status": "applied" if confirm else "preview",
                    "persisted": confirm,
                    "operation": "create",
                    "website_id": ws.id,
                    "website_name": ws.name,
                    "effective_view_id": created.id if confirm else None,
                    "key": clean_key,
                    "name": created.name,
                    "mode": created.mode,
                    "inherit_id": parent_view.id or None,
                    "inherit_key": parent_view.key or "" if parent_view else "",
                    "before_revision": "",
                    "revision": after_revision if confirm else "",
                    "preview_after_revision": after_revision,
                    "effective_source": after_arch,
                    "diff": diff_text,
                }

                if not confirm:
                    raise _PreviewRollback()
        except _PreviewRollback:
            Audit.record_event(
                website_id=ws.id,
                tool_name="website_save_view",
                operation="create",
                resource_type="view",
                status="preview",
                target_model="ir.ui.view",
                target_id=0,
                target_ref=clean_key,
                before_revision="",
                after_revision=result_payload.get("preview_after_revision", ""),
                summary=f"Previewed creation of view {clean_key}",
                diff_preview=result_payload.get("diff", ""),
            )
            return result_payload
        except Exception as exc:
            Audit.record_event(
                website_id=ws.id,
                tool_name="website_save_view",
                operation="create",
                resource_type="view",
                status="error",
                target_model="ir.ui.view",
                target_id=0,
                target_ref=clean_key,
                before_revision="",
                summary=f"Failed creation of view {clean_key}: {exc}",
            )
            raise

        self.env.registry.clear_cache("templates")
        Audit.record_event(
            website_id=ws.id,
            tool_name="website_save_view",
            operation="create",
            resource_type="view",
            status="applied",
            target_model="ir.ui.view",
            target_id=result_payload["effective_view_id"],
            target_ref=clean_key,
            before_revision="",
            after_revision=result_payload["revision"],
            summary=f"Created site-specific view {clean_key} (ID {result_payload['effective_view_id']})",
            diff_preview=result_payload.get("diff", ""),
        )
        return result_payload
