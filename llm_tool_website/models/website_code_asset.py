"""Website-scoped frontend JS/SCSS/CSS asset search, read, and save MCP tools."""

import base64
import logging
from typing import Optional

from odoo import _, models
from odoo.exceptions import AccessError, UserError

from odoo.addons.llm_tool.decorators import llm_tool

from .website_tool_mixin import (
    ALLOWED_FRONTEND_BUNDLES,
    ASSET_DIRECTIVES,
    ASSET_DIRECTIVES_REQUIRING_TARGET,
    ASSET_FILE_TYPES,
    ASSET_MIMETYPES,
    CUSTOM_ASSET_URL_RE,
    RELATIVE_ASSET_PATH_RE,
    SAFE_CUSTOM_REL_PATH_RE,
    _PreviewRollback,
)

_logger = logging.getLogger(__name__)

MAX_SEARCH_CONTENT_BYTES = 65536


class WebsiteToolCodeAsset(models.Model):
    _name = "website.tool.code.asset"
    _inherit = "website.tool.mixin"
    _description = "LLM tools for website-scoped frontend JS/SCSS/CSS asset management"

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _find_site_attachment(self, ws, custom_url):
        """Return site-specific ir.attachment for (ws, custom_url), strictly scoped."""
        return (
            self.env["ir.attachment"]
            .with_context(**self._website_context(ws))
            .search(
                [
                    ("type", "=", "binary"),
                    ("url", "=", custom_url),
                    ("website_id", "=", ws.id),
                ],
                order="id asc",
                limit=1,
            )
        )

    def _find_shared_attachment(self, custom_url):
        """Return shared (website_id=False) ir.attachment for custom_url, if any."""
        return self.env["ir.attachment"].search(
            [
                ("type", "=", "binary"),
                ("url", "=", custom_url),
                ("website_id", "=", False),
            ],
            order="id asc",
            limit=1,
        )

    def _find_site_asset_rec(self, ws, path, bundle=None):
        """Return site-specific ir.asset for (ws, path[, bundle])."""
        domain = [
            ("path", "=", path),
            ("website_id", "=", ws.id),
        ]
        if bundle:
            domain.append(("bundle", "=", bundle))
        return (
            self.env["ir.asset"]
            .with_context(active_test=False)
            .search(domain, order="sequence asc, id asc", limit=1)
        )

    def _find_scoped_asset_rec(self, ws, path, bundle=None):
        """Return site-specific or shared ir.asset for path (preferring site-specific)."""
        domain = [
            ("path", "=", path),
            ("website_id", "in", [False, ws.id]),
        ]
        if bundle:
            domain.append(("bundle", "=", bundle))
        return (
            self.env["ir.asset"]
            .with_context(active_test=False)
            .search(domain, order="website_id asc, sequence asc, id asc", limit=1)
        )

    def _get_bundle_entries(self, ws, bundle):
        """Return native Odoo resolved asset entries for bundle on website ws.

        Each entry is (path, full_path, source_bundle, last_modified).
        """
        ws_ctx = self._website_context(ws)
        IrAsset = self.env["ir.asset"].with_context(**ws_ctx)
        return IrAsset._get_asset_paths(bundle, {"website_id": ws.id})

    def _read_effective_asset_bytes(self, ws, path, full_path=None):
        """Read effective source bytes for a verified bundle asset path.

        Uses site-specific ir.attachment first, then shared ir.attachment, then
        Odoo's native website.assets._get_content_from_url for module files.
        Never reads arbitrary filesystem paths.
        """
        ws_ctx = self._website_context(ws)
        site_att = self._find_site_attachment(ws, path)
        if site_att:
            return base64.b64decode(site_att.datas or b""), site_att, "site_custom"

        shared_att = self._find_shared_attachment(path)
        if shared_att:
            return base64.b64decode(shared_att.datas or b""), shared_att, "shared_custom"

        # Module file on disk (already verified to belong to an allowlisted bundle)
        AssetsUtils = self.env["web_editor.assets"].with_context(**ws_ctx)
        if path.startswith("/_custom/"):
            raise UserError(
                _("Custom asset '%s' has no backing attachment for website %s.")
                % (path, ws.id)
            )
        url_info = AssetsUtils._get_data_from_url(path)
        if url_info:
            raw = AssetsUtils._get_content_from_url(path, url_info=url_info)
            if raw is not False and raw is not None:
                return raw, self.env["ir.attachment"], "module"

        # Fallback for module files whose filename contains characters like '-'
        # not matched by website.assets._match_asset_file_url_regex, using Odoo's
        # native file_open (which restricts to registered addons and EXTENSIONS).
        from odoo.addons.base.models.assetsbundle import EXTENSIONS
        from odoo.tools import misc

        try:
            with misc.file_open(path.lstrip("/"), "rb", filter_ext=EXTENSIONS) as fp:
                return fp.read(), self.env["ir.attachment"], "module"
        except Exception as exc:
            raise UserError(
                _("Unable to read asset source for '%s': %s") % (path, str(exc))
            ) from exc

    def _extract_original_path(self, path, asset_rec=None):
        """Extract the original module path if path is a /_custom/... URL."""
        if asset_rec and asset_rec.directive == "replace" and asset_rec.target:
            return asset_rec.target
        match = CUSTOM_ASSET_URL_RE.match(path or "")
        if match:
            return f"/{match.group('module')}/{match.group('rel_path')}"
        return path

    def _normalize_new_custom_url(self, path, bundle, file_type):
        """Normalize a new custom file path into Odoo's native /_custom/<bundle>/... format."""
        clean = self._validate_asset_path(path, file_type=file_type)
        if clean.startswith("/_custom/"):
            match = CUSTOM_ASSET_URL_RE.match(clean)
            if not match:
                raise UserError(
                    _(
                        "Custom asset path '%s' must follow "
                        "'/_custom/<bundle>/<module>/<alnum_or_underscore_path>.%s' "
                        "so Odoo's native Website Resource Editor recognizes it."
                    )
                    % (clean, file_type)
                )
            if match.group("bundle") != bundle:
                raise UserError(
                    _(
                        "Custom asset path bundle '%s' does not match requested bundle '%s'."
                    )
                    % (match.group("bundle"), bundle)
                )
            return clean

        rel_match = RELATIVE_ASSET_PATH_RE.match(clean)
        if not rel_match:
            raise UserError(
                _(
                    "New asset path '%s' must be '/<module>/<path>.%s' or "
                    "'/_custom/%s/<module>/<path>.%s'."
                )
                % (clean, file_type, bundle, file_type)
            )
        module = rel_match.group("module")
        rel_path = rel_match.group("rel_path")
        if not SAFE_CUSTOM_REL_PATH_RE.match(rel_path):
            raise UserError(
                _(
                    "New custom asset path '%s' may only use letters, digits, "
                    "underscores, and '/' in the path segment so Odoo's native "
                    "resource editor recognizes it."
                )
                % clean
            )
        return f"/_custom/{bundle}/{module}/{rel_path}"

    # ------------------------------------------------------------------
    # MCP Tool 4: website_search_assets
    # ------------------------------------------------------------------

    @llm_tool(read_only_hint=True, idempotent_hint=True, destructive_hint=False)
    def website_search_assets(
        self,
        website_id: int,
        query: Optional[str] = None,
        file_type: Optional[str] = None,
        bundle: Optional[str] = None,
        custom_only: bool = True,
        limit: int = 50,
        offset: int = 0,
    ) -> dict:
        """Search website frontend JS/SCSS/CSS assets scoped strictly to one website.

        Distinguishes custom site-scoped assets from read-only module assets,
        excludes compiled cache files, and never exposes foreign website assets.

        Args:
            website_id: Explicit positive integer ID of the target website (required)
            query: Optional case-insensitive search across name, path, and bounded content
            file_type: Optional filter: "js", "scss", or "css"
            bundle: Optional allowlisted frontend bundle (defaults to web.assets_frontend + site custom bundles)
            custom_only: If True, return only custom assets; if False, include read-only module assets (default: True)
            limit: Maximum results to return, 1..200 (default: 50)
            offset: Result offset for pagination (default: 0)

        Returns:
            Dictionary with website_id, total_count, count, and matching assets
        """
        ws = self._resolve_explicit_website(website_id, require_code_editor=True)
        if file_type is not None:
            self._validate_file_type(file_type)
        if bundle is not None:
            self._validate_bundle(bundle)
            target_bundles = [bundle]
        else:
            target_bundles = list(ALLOWED_FRONTEND_BUNDLES)

        limit = max(1, min(int(limit or 50), 200))
        offset = max(0, int(offset or 0))
        query_lower = (query or "").strip().lower()

        # Preload all ir.asset records scoped to ws/shared in target_bundles
        scoped_assets = (
            self.env["ir.asset"]
            .with_context(active_test=False)
            .search(
                [
                    ("bundle", "in", target_bundles),
                    ("website_id", "in", [False, ws.id]),
                ],
                order="website_id asc, sequence asc, id asc",
            )
        )
        asset_by_path_bundle = {}
        for rec in scoped_assets:
            if rec.website_id and rec.website_id.id != ws.id:
                continue
            key_pb = (rec.path, rec.bundle)
            if key_pb not in asset_by_path_bundle or rec.website_id.id == ws.id:
                asset_by_path_bundle[key_pb] = rec

        # Preload site & shared custom attachments
        site_atts = self.env["ir.attachment"].search(
            [("type", "=", "binary"), ("website_id", "=", ws.id), ("url", "!=", False)]
        )
        site_att_by_url = {a.url: a for a in site_atts}
        shared_atts = self.env["ir.attachment"].search(
            [
                ("type", "=", "binary"),
                ("website_id", "=", False),
                ("url", "=like", "/_custom/%"),
            ]
        )
        shared_att_by_url = {a.url: a for a in shared_atts}

        seen = set()
        matches = []

        # Collect effective bundle entries
        bundles_to_scan = [bundle] if bundle else ["web.assets_frontend"]
        # Also include any other allowlisted bundle that has custom ir.asset entries for ws
        if not bundle:
            for rec in scoped_assets:
                if rec.bundle in ALLOWED_FRONTEND_BUNDLES and rec.bundle not in bundles_to_scan:
                    bundles_to_scan.append(rec.bundle)

        for bname in bundles_to_scan:
            try:
                entries = self._get_bundle_entries(ws, bname)
            except Exception as exc:
                _logger.warning("Failed to resolve asset paths for %s: %s", bname, exc)
                continue

            for path, _full_path, source_bundle, _last_mod in entries:
                if self._is_compiled_or_minified_path(path):
                    continue
                ext = path.rpartition(".")[2].lower()
                if ext not in ASSET_FILE_TYPES:
                    continue
                if file_type and ext != file_type:
                    continue

                dedup_key = (path, source_bundle)
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)

                asset_rec = asset_by_path_bundle.get((path, source_bundle)) or asset_by_path_bundle.get(
                    (path, bname)
                )
                site_att = site_att_by_url.get(path)
                shared_att = shared_att_by_url.get(path)

                is_site_custom = bool(
                    site_att or (asset_rec and asset_rec.website_id.id == ws.id)
                )
                is_shared_custom = bool(
                    not is_site_custom
                    and (shared_att or path.startswith("/_custom/"))
                )
                is_custom = is_site_custom or is_shared_custom
                if custom_only and not is_custom:
                    continue

                att = site_att or shared_att
                if is_site_custom:
                    origin = "site_custom"
                    ownership = "site_specific"
                    is_readonly = False
                elif is_shared_custom:
                    origin = "shared_custom"
                    ownership = "shared"
                    is_readonly = True
                else:
                    origin = "module"
                    ownership = "module"
                    is_readonly = True

                name = (
                    (asset_rec.name if asset_rec else "")
                    or (att.name if att else "")
                    or path.rsplit("/", 1)[-1]
                )

                snippet = ""
                if query_lower:
                    meta_match = (
                        query_lower in name.lower()
                        or query_lower in path.lower()
                        or query_lower in (asset_rec.target or "").lower()
                        if asset_rec
                        else (query_lower in name.lower() or query_lower in path.lower())
                    )
                    if not meta_match:
                        try:
                            raw_bytes, _a, _o = self._read_effective_asset_bytes(ws, path)
                            text = raw_bytes[:MAX_SEARCH_CONTENT_BYTES].decode(
                                "utf-8", errors="replace"
                            )
                            idx = text.lower().find(query_lower)
                            if idx == -1:
                                continue
                            start = max(0, idx - 60)
                            end = min(len(text), idx + len(query_lower) + 100)
                            snippet = text[start:end]
                        except Exception:
                            continue

                matches.append(
                    {
                        "asset_id": asset_rec.id if asset_rec else None,
                        "attachment_id": att.id if att else None,
                        "name": name,
                        "path": path,
                        "original_path": self._extract_original_path(path, asset_rec),
                        "bundle": source_bundle or bname,
                        "directive": asset_rec.directive if asset_rec else "append",
                        "target": (asset_rec.target or "") if asset_rec else "",
                        "sequence": asset_rec.sequence if asset_rec else 16,
                        "file_type": ext,
                        "website_id": (
                            att.website_id.id
                            if att and att.website_id
                            else (asset_rec.website_id.id if asset_rec and asset_rec.website_id else None)
                        ),
                        "ownership": ownership,
                        "origin": origin,
                        "is_custom": is_custom,
                        "is_readonly": is_readonly,
                        "snippet": snippet,
                    }
                )

        total_count = len(matches)
        page_items = matches[offset : offset + limit]
        return {
            "website_id": ws.id,
            "website_name": ws.name,
            "assets": page_items,
            "count": len(page_items),
            "total_count": total_count,
            "limit": limit,
            "offset": offset,
        }

    # ------------------------------------------------------------------
    # MCP Tool 5: website_get_asset
    # ------------------------------------------------------------------

    @llm_tool(read_only_hint=True, idempotent_hint=True, destructive_hint=False)
    def website_get_asset(
        self,
        website_id: int,
        asset_id: Optional[int] = None,
        path: Optional[str] = None,
        bundle: Optional[str] = None,
    ) -> dict:
        """Read the effective source and registration of a website frontend asset.

        Uses Odoo's native asset resolver in explicit website context. Rejects
        foreign website asset IDs, backend bundles, arbitrary filesystem paths,
        and compiled cache files.

        Args:
            website_id: Explicit positive integer ID of the target website (required)
            asset_id: Optional ir.asset record ID
            path: Optional Odoo asset path (e.g. "/website/static/src/scss/options/user_values.scss" or "/_custom/...")
            bundle: Optional allowlisted frontend bundle (default: "web.assets_frontend" when using path)

        Returns:
            Dictionary with decoded source, paths, registration, ownership, and revision
        """
        ws = self._resolve_explicit_website(website_id, require_code_editor=True)

        if not asset_id and not path:
            raise UserError(_("Either asset_id or path must be provided."))

        asset_rec = self.env["ir.asset"]
        effective_bundle = bundle or "web.assets_frontend"
        effective_path = ""

        if asset_id is not None:
            if isinstance(asset_id, bool) or not isinstance(asset_id, int) or asset_id <= 0:
                raise UserError(_("asset_id must be a positive integer."))
            asset_rec = (
                self.env["ir.asset"]
                .with_context(active_test=False)
                .browse(asset_id)
                .exists()
            )
            if not asset_rec:
                raise UserError(_("Asset with ID %s not found.") % asset_id)
            if asset_rec.website_id and asset_rec.website_id.id != ws.id:
                raise AccessError(
                    _(
                        "Cross-website access denied: asset %s belongs to website %s, "
                        "not website %s."
                    )
                    % (asset_id, asset_rec.website_id.id, ws.id)
                )
            self._validate_bundle(asset_rec.bundle)
            effective_bundle = asset_rec.bundle
            effective_path = self._validate_asset_path(asset_rec.path)
        else:
            self._validate_bundle(effective_bundle)
            requested_path = self._validate_asset_path(path)
            # Check if a site-specific custom override already exists for a module path
            entries = self._get_bundle_entries(ws, effective_bundle)
            bundle_paths = {p for p, _fp, _sb, _lm in entries}
            custom_candidate = self.env["web_editor.assets"]._make_custom_asset_url(
                requested_path, effective_bundle
            )

            if requested_path in bundle_paths:
                effective_path = requested_path
            elif custom_candidate in bundle_paths:
                effective_path = custom_candidate
            else:
                # Also allow reading an inactive/registered site-specific custom ir.asset
                site_asset = self._find_site_asset_rec(ws, requested_path, effective_bundle)
                if site_asset:
                    asset_rec = site_asset
                    effective_path = requested_path
                else:
                    raise UserError(
                        _(
                            "Asset '%s' is not registered in bundle '%s' for website %s."
                        )
                        % (requested_path, effective_bundle, ws.id)
                    )
            if not asset_rec:
                asset_rec = self._find_scoped_asset_rec(ws, effective_path, effective_bundle)

        raw_bytes, att, origin = self._read_effective_asset_bytes(ws, effective_path)
        # Verify attachment ownership if present
        if att and att.website_id and att.website_id.id != ws.id:
            raise AccessError(
                _("Cross-website access denied: attachment %s belongs to another website.")
                % att.id
            )

        content = raw_bytes.decode("utf-8", errors="replace")
        file_type = effective_path.rpartition(".")[2].lower()
        original_path = self._extract_original_path(effective_path, asset_rec)
        custom_path = (
            effective_path
            if effective_path.startswith("/_custom/")
            else self.env["web_editor.assets"]._make_custom_asset_url(
                original_path, effective_bundle
            )
        )
        revision = self._compute_asset_revision(
            attachment=att,
            asset_rec=asset_rec,
            content_bytes=raw_bytes,
            path=effective_path,
            bundle=effective_bundle,
        )

        ownership = (
            "site_specific"
            if origin == "site_custom"
            else ("shared" if origin == "shared_custom" else "module")
        )

        return {
            "website_id": ws.id,
            "website_name": ws.name,
            "asset_id": asset_rec.id if asset_rec else None,
            "attachment_id": att.id if att else None,
            "path": effective_path,
            "original_path": original_path,
            "custom_path": custom_path,
            "bundle": effective_bundle,
            "file_type": file_type,
            "directive": asset_rec.directive if asset_rec else "append",
            "target": (asset_rec.target or "") if asset_rec else "",
            "sequence": asset_rec.sequence if asset_rec else 16,
            "ownership": ownership,
            "origin": origin,
            "is_custom": origin in ("site_custom", "shared_custom"),
            "revision": revision,
            "content": content,
        }

    # ------------------------------------------------------------------
    # MCP Tool 6: website_save_asset
    # ------------------------------------------------------------------

    @llm_tool(destructive_hint=True)
    def website_save_asset(
        self,
        website_id: int,
        operation: str,
        file_type: str,
        path: str,
        content: str,
        bundle: str = "web.assets_frontend",
        directive: Optional[str] = None,
        target: Optional[str] = None,
        sequence: Optional[int] = None,
        expected_revision: Optional[str] = None,
        confirm: bool = False,
    ) -> dict:
        """Preview or apply a website-scoped JS/SCSS/CSS asset create or update.

        Uses native website.assets.save_asset for customizing existing SCSS/JS
        module assets, and follows the exact native editor-compatible
        ir.attachment + ir.asset mechanism for CSS and new custom files.
        Validates syntax and full effective bundle compilation inside a
        savepoint, rolling back on preview (confirm=False) or any error.

        Args:
            website_id: Explicit positive integer ID of the target website (required)
            operation: "create" or "update"
            file_type: "js", "scss", or "css"
            path: Target asset path (original module path or /_custom/... path)
            content: Full UTF-8 source content of the asset
            bundle: Allowlisted frontend bundle (default: "web.assets_frontend")
            directive: Asset directive for create ("append", "prepend", "before", "after", "replace"; default: "append")
            target: Target asset path when directive is "before", "after", or "replace"
            sequence: Optional ir.asset sequence integer (default: 16)
            expected_revision: Optimistic-concurrency revision token (required when confirm=True on update)
            confirm: False for transactional preview (default), True to persist

        Returns:
            Dictionary with preview/applied status, asset/attachment IDs, revisions, and diff
        """
        ws = self._resolve_explicit_website(
            website_id, require_code_editor=True, require_write=True
        )
        if operation not in ("create", "update"):
            raise UserError(_("operation must be 'create' or 'update'."))
        self._validate_file_type(file_type)
        self._validate_bundle(bundle)
        clean_path = self._validate_asset_path(path, file_type=file_type)

        if file_type == "js":
            self._validate_js_syntax(content)
        else:
            self._validate_scss_or_css_content(content, file_type)

        if operation == "create":
            return self._save_asset_create(
                ws=ws,
                file_type=file_type,
                path=clean_path,
                content=content,
                bundle=bundle,
                directive=directive or "append",
                target=target,
                sequence=sequence,
                confirm=bool(confirm),
            )
        return self._save_asset_update(
            ws=ws,
            file_type=file_type,
            path=clean_path,
            content=content,
            bundle=bundle,
            sequence=sequence,
            expected_revision=expected_revision,
            confirm=bool(confirm),
        )

    def _save_asset_create(
        self,
        *,
        ws,
        file_type,
        path,
        content,
        bundle,
        directive,
        target,
        sequence,
        confirm,
    ):
        Audit = self.env["website.tool.code.audit"]
        ws_ctx = self._website_context(ws)

        if directive not in ASSET_DIRECTIVES:
            raise UserError(
                _("Invalid directive '%s'. Allowed: %s")
                % (directive, ", ".join(ASSET_DIRECTIVES))
            )

        entries = self._get_bundle_entries(ws, bundle)
        bundle_paths = {p for p, _fp, _sb, _lm in entries}

        if directive in ASSET_DIRECTIVES_REQUIRING_TARGET:
            if not target:
                raise UserError(
                    _("Directive '%s' requires a 'target' asset path.") % directive
                )
            clean_target = self._validate_asset_path(target)
            if clean_target not in bundle_paths:
                raise UserError(
                    _("Target asset '%s' is not in bundle '%s' for website %s.")
                    % (clean_target, bundle, ws.id)
                )
        else:
            clean_target = False

        custom_url = self._normalize_new_custom_url(path, bundle, file_type)

        # Prevent duplicate site-specific attachment or asset registration
        if self._find_site_attachment(ws, custom_url) or self._find_site_asset_rec(
            ws, custom_url, bundle
        ):
            raise UserError(
                _(
                    "Custom asset '%s' already exists for website %s. "
                    "Use operation='update' to modify it."
                )
                % (custom_url, ws.id)
            )

        seq_val = 16 if sequence is None else int(sequence)
        datas = base64.b64encode((content or "\n").encode("utf-8"))
        file_name = custom_url.rsplit("/", 1)[-1]
        result_payload = {}

        try:
            with self.env.cr.savepoint():
                att = (
                    self.env["ir.attachment"]
                    .with_context(**ws_ctx)
                    .create(
                        {
                            "name": file_name,
                            "type": "binary",
                            "mimetype": ASSET_MIMETYPES[file_type],
                            "datas": datas,
                            "url": custom_url,
                            "public": True,
                            "website_id": ws.id,
                        }
                    )
                )
                asset_bundle = (
                    self.env["ir.asset"]
                    .with_context(**ws_ctx)
                    ._get_related_bundle(clean_target, bundle)
                    if clean_target
                    else bundle
                )
                asset_rec = (
                    self.env["ir.asset"]
                    .with_context(**ws_ctx)
                    .create(
                        {
                            "name": f"{bundle}: {directive} {file_name}",
                            "bundle": asset_bundle,
                            "directive": directive,
                            "target": clean_target or False,
                            "path": custom_url,
                            "sequence": seq_val,
                            "website_id": ws.id,
                        }
                    )
                )

                # Scope & duplicate checks
                if att.website_id.id != ws.id or asset_rec.website_id.id != ws.id:
                    raise UserError(
                        _("Post-create isolation check failed for website %s.") % ws.id
                    )

                # Compile and validate full effective bundle for ws
                self._compile_and_validate_bundle(ws, bundle, file_type)

                after_bytes = base64.b64decode(att.datas or b"")
                after_revision = self._compute_asset_revision(
                    attachment=att,
                    asset_rec=asset_rec,
                    content_bytes=after_bytes,
                    path=custom_url,
                    bundle=asset_bundle,
                )
                diff_text = self._build_unified_diff(
                    "",
                    content,
                    fromfile="/dev/null",
                    tofile=custom_url,
                )

                result_payload = {
                    "status": "applied" if confirm else "preview",
                    "persisted": confirm,
                    "operation": "create",
                    "website_id": ws.id,
                    "website_name": ws.name,
                    "asset_id": asset_rec.id if confirm else None,
                    "attachment_id": att.id if confirm else None,
                    "path": custom_url,
                    "bundle": asset_bundle,
                    "file_type": file_type,
                    "directive": directive,
                    "target": clean_target or "",
                    "sequence": seq_val,
                    "before_revision": "",
                    "revision": after_revision if confirm else "",
                    "preview_after_revision": after_revision,
                    "effective_source": content,
                    "diff": diff_text,
                }

                if not confirm:
                    raise _PreviewRollback()
        except _PreviewRollback:
            self.env.registry.clear_cache("assets")
            Audit.record_event(
                website_id=ws.id,
                tool_name="website_save_asset",
                operation="create",
                resource_type="asset",
                status="preview",
                target_model="ir.asset",
                target_id=0,
                target_ref=custom_url,
                before_revision="",
                after_revision=result_payload.get("preview_after_revision", ""),
                summary=f"Previewed creation of {file_type} asset {custom_url}",
                diff_preview=result_payload.get("diff", ""),
            )
            return result_payload
        except Exception as exc:
            self.env.registry.clear_cache("assets")
            Audit.record_event(
                website_id=ws.id,
                tool_name="website_save_asset",
                operation="create",
                resource_type="asset",
                status="error",
                target_model="ir.asset",
                target_id=0,
                target_ref=custom_url,
                before_revision="",
                summary=f"Failed creation of {file_type} asset {custom_url}: {exc}",
            )
            raise

        self._invalidate_website_asset_cache(ws, bundle)
        Audit.record_event(
            website_id=ws.id,
            tool_name="website_save_asset",
            operation="create",
            resource_type="asset",
            status="applied",
            target_model="ir.asset",
            target_id=result_payload["asset_id"],
            target_ref=custom_url,
            before_revision="",
            after_revision=result_payload["revision"],
            summary=f"Created {file_type} asset {custom_url} (asset={result_payload['asset_id']}, att={result_payload['attachment_id']})",
            diff_preview=result_payload.get("diff", ""),
        )
        return result_payload

    def _save_asset_update(
        self,
        *,
        ws,
        file_type,
        path,
        content,
        bundle,
        sequence,
        expected_revision,
        confirm,
    ):
        Audit = self.env["website.tool.code.audit"]
        ws_ctx = self._website_context(ws)
        AssetsUtils = self.env["web_editor.assets"].with_context(**ws_ctx)

        entries = self._get_bundle_entries(ws, bundle)
        bundle_paths = {p for p, _fp, _sb, _lm in entries}

        is_custom_path = path.startswith("/_custom/")
        if is_custom_path:
            site_att = self._find_site_attachment(ws, path)
            site_asset = self._find_site_asset_rec(ws, path)
            if not site_att:
                # Never mutate a shared or foreign site's custom attachment
                raise UserError(
                    _(
                        "Site-specific custom asset '%s' not found for website %s. "
                        "Shared or foreign custom attachments cannot be modified directly."
                    )
                    % (path, ws.id)
                )
            effective_bundle = site_asset.bundle if site_asset else bundle
            self._validate_bundle(effective_bundle)
            before_bytes = base64.b64decode(site_att.datas or b"")
            before_revision = self._compute_asset_revision(
                attachment=site_att,
                asset_rec=site_asset,
                content_bytes=before_bytes,
                path=path,
                bundle=effective_bundle,
            )
            original_path = self._extract_original_path(path, site_asset)
            custom_url = path
            mode_kind = "update_site_custom"
        else:
            # Customizing an existing module asset (or updating its existing site override)
            custom_url = AssetsUtils._make_custom_asset_url(path, bundle)
            if path not in bundle_paths and custom_url not in bundle_paths:
                raise UserError(
                    _("Asset '%s' is not a member of bundle '%s' for website %s.")
                    % (path, bundle, ws.id)
                )
            site_att = self._find_site_attachment(ws, custom_url)
            site_asset = self._find_site_asset_rec(ws, custom_url)
            if site_att:
                before_bytes = base64.b64decode(site_att.datas or b"")
                effective_bundle = site_asset.bundle if site_asset else bundle
                before_revision = self._compute_asset_revision(
                    attachment=site_att,
                    asset_rec=site_asset,
                    content_bytes=before_bytes,
                    path=custom_url,
                    bundle=effective_bundle,
                )
            else:
                before_bytes, _att, _origin = self._read_effective_asset_bytes(ws, path)
                effective_bundle = bundle
                before_revision = self._compute_asset_revision(
                    attachment=None,
                    asset_rec=self._find_scoped_asset_rec(ws, path, bundle),
                    content_bytes=before_bytes,
                    path=path,
                    bundle=bundle,
                )
            original_path = path
            mode_kind = "override_module_asset"

        before_text = before_bytes.decode("utf-8", errors="replace")

        # Optimistic concurrency validation
        if confirm:
            if not expected_revision:
                Audit.record_event(
                    website_id=ws.id,
                    tool_name="website_save_asset",
                    operation="update",
                    resource_type="asset",
                    status="rejected",
                    target_model="ir.asset",
                    target_id=site_asset.id if site_asset else 0,
                    target_ref=custom_url,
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
            if expected_revision != before_revision:
                Audit.record_event(
                    website_id=ws.id,
                    tool_name="website_save_asset",
                    operation="update",
                    resource_type="asset",
                    status="rejected",
                    target_model="ir.asset",
                    target_id=site_asset.id if site_asset else 0,
                    target_ref=custom_url,
                    before_revision=before_revision,
                    summary=f"Stale revision: expected {expected_revision}, actual {before_revision}",
                )
                raise UserError(
                    _(
                        "Stale revision: expected '%s', but current asset revision "
                        "is '%s'. Re-read or re-preview before confirming."
                    )
                    % (expected_revision, before_revision)
                )
        elif expected_revision and expected_revision != before_revision:
            raise UserError(
                _(
                    "Stale revision: expected '%s', but current asset revision is '%s'."
                )
                % (expected_revision, before_revision)
            )

        datas = base64.b64encode((content or "\n").encode("utf-8"))
        result_payload = {}

        try:
            with self.env.cr.savepoint():
                if mode_kind == "update_site_custom":
                    site_att.with_context(**ws_ctx).write(
                        {
                            "datas": datas,
                            "mimetype": ASSET_MIMETYPES[file_type],
                        }
                    )
                    if site_asset and sequence is not None:
                        site_asset.with_context(**ws_ctx).write(
                            {"sequence": int(sequence)}
                        )
                    written_att = site_att
                    written_asset = site_asset
                elif file_type in ("scss", "js"):
                    # Use native Odoo website.assets.save_asset in explicit website context
                    AssetsUtils.save_asset(original_path, bundle, content, file_type)
                    written_att = self._find_site_attachment(ws, custom_url)
                    written_asset = self._find_site_asset_rec(ws, custom_url)
                    if written_att and not written_att.public:
                        written_att.with_context(**ws_ctx).write({"public": True})
                    if written_asset and sequence is not None:
                        written_asset.with_context(**ws_ctx).write(
                            {"sequence": int(sequence)}
                        )
                else:
                    # Native-compatible CSS override with mimetype='text/css'
                    if site_att:
                        site_att.with_context(**ws_ctx).write(
                            {"datas": datas, "mimetype": "text/css"}
                        )
                        written_att = site_att
                        written_asset = site_asset
                    else:
                        written_att = (
                            self.env["ir.attachment"]
                            .with_context(**ws_ctx)
                            .create(
                                {
                                    "name": original_path.rsplit("/", 1)[-1],
                                    "type": "binary",
                                    "mimetype": "text/css",
                                    "datas": datas,
                                    "url": custom_url,
                                    "public": True,
                                    "website_id": ws.id,
                                }
                            )
                        )
                        IrAsset = self.env["ir.asset"].with_context(**ws_ctx)
                        related_bundle = IrAsset._get_related_bundle(
                            original_path, bundle
                        )
                        written_asset = IrAsset.create(
                            {
                                "name": f"{bundle}: replace {custom_url.rsplit('/', 1)[-1]}",
                                "bundle": related_bundle,
                                "directive": "replace",
                                "target": original_path,
                                "path": custom_url,
                                "sequence": 16 if sequence is None else int(sequence),
                                "website_id": ws.id,
                            }
                        )

                # Scope & duplicate checks
                if not written_att or written_att.website_id.id != ws.id:
                    raise UserError(
                        _("Post-save isolation check failed: attachment not scoped to website %s.")
                        % ws.id
                    )
                if written_asset and written_asset.website_id.id != ws.id:
                    raise UserError(
                        _("Post-save isolation check failed: ir.asset not scoped to website %s.")
                        % ws.id
                    )
                dup_assets = self.env["ir.asset"].search_count(
                    [("path", "=", custom_url), ("website_id", "=", ws.id)]
                )
                if dup_assets > 1:
                    raise UserError(
                        _("Duplicate ir.asset registrations detected for '%s' on website %s.")
                        % (custom_url, ws.id)
                    )

                # Validate full effective bundle compilation
                self._compile_and_validate_bundle(ws, bundle, file_type)

                after_bytes = base64.b64decode(written_att.datas or b"")
                final_bundle = written_asset.bundle if written_asset else bundle
                after_revision = self._compute_asset_revision(
                    attachment=written_att,
                    asset_rec=written_asset,
                    content_bytes=after_bytes,
                    path=custom_url,
                    bundle=final_bundle,
                )
                diff_text = self._build_unified_diff(
                    before_text,
                    content,
                    fromfile=f"{path} (before)",
                    tofile=f"{custom_url} (after)",
                )

                result_payload = {
                    "status": "applied" if confirm else "preview",
                    "persisted": confirm,
                    "operation": "update",
                    "website_id": ws.id,
                    "website_name": ws.name,
                    "asset_id": written_asset.id if (confirm and written_asset) else (site_asset.id if site_asset else None),
                    "attachment_id": written_att.id if confirm else (site_att.id if site_att else None),
                    "path": custom_url,
                    "original_path": original_path,
                    "bundle": final_bundle,
                    "file_type": file_type,
                    "directive": written_asset.directive if written_asset else "replace",
                    "target": (written_asset.target or "") if written_asset else original_path,
                    "before_revision": before_revision,
                    "expected_revision": before_revision,
                    "revision": after_revision if confirm else before_revision,
                    "preview_after_revision": after_revision,
                    "effective_source": content,
                    "diff": diff_text,
                }

                if not confirm:
                    raise _PreviewRollback()
        except _PreviewRollback:
            self.env.registry.clear_cache("assets")
            Audit.record_event(
                website_id=ws.id,
                tool_name="website_save_asset",
                operation="update",
                resource_type="asset",
                status="preview",
                target_model="ir.asset",
                target_id=site_asset.id if site_asset else 0,
                target_ref=custom_url,
                before_revision=before_revision,
                after_revision=result_payload.get("preview_after_revision", ""),
                summary=f"Previewed update for {file_type} asset {custom_url}",
                diff_preview=result_payload.get("diff", ""),
            )
            return result_payload
        except Exception as exc:
            self.env.registry.clear_cache("assets")
            Audit.record_event(
                website_id=ws.id,
                tool_name="website_save_asset",
                operation="update",
                resource_type="asset",
                status="error",
                target_model="ir.asset",
                target_id=site_asset.id if site_asset else 0,
                target_ref=custom_url,
                before_revision=before_revision,
                summary=f"Failed update for {file_type} asset {custom_url}: {exc}",
            )
            raise

        self._invalidate_website_asset_cache(ws, bundle)
        Audit.record_event(
            website_id=ws.id,
            tool_name="website_save_asset",
            operation="update",
            resource_type="asset",
            status="applied",
            target_model="ir.asset",
            target_id=result_payload.get("asset_id") or 0,
            target_ref=custom_url,
            before_revision=before_revision,
            after_revision=result_payload["revision"],
            summary=f"Applied update for {file_type} asset {custom_url}",
            diff_preview=result_payload.get("diff", ""),
        )
        return result_payload
