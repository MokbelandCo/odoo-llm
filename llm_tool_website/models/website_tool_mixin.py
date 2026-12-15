"""Shared helpers for website LLM tools and strict website-scoped code tools."""

import ast
import difflib
import hashlib
import logging
import os
import re
import shutil
import subprocess
import tempfile

from lxml import etree

from odoo import _, models
from odoo.exceptions import AccessError, UserError

_logger = logging.getLogger(__name__)

REDIRECT_TYPES = {
    "permanent": "301",
    "temporary": "302",
    "rewrite": "308",
    "not_found": "404",
}

REDIRECT_TYPE_LABELS = {v: k for k, v in REDIRECT_TYPES.items()}

IMAGE_MIMETYPES = {
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/svg+xml",
    "image/webp",
}

MEDIA_TYPE_DOMAINS = {
    "image": [("mimetype", "=like", "image/%")],
    "document": [
        (
            "mimetype",
            "in",
            (
                "application/pdf",
                "application/msword",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "application/vnd.ms-excel",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ),
        )
    ],
    "video": [("mimetype", "=like", "video/%")],
}

# Allowlisted frontend & native theme variable bundles for website code tools.
ALLOWED_FRONTEND_BUNDLES = (
    "web.assets_frontend",
    "web.assets_frontend_minimal",
    "web.assets_frontend_lazy",
    "web._assets_primary_variables",
    "web._assets_secondary_variables",
    "web._assets_frontend_helpers",
    "website.assets_wysiwyg",
    "website.assets_all_wysiwyg",
)

ASSET_FILE_TYPES = ("js", "scss", "css")

ASSET_MIMETYPES = {
    "js": "text/javascript",
    "scss": "text/scss",
    "css": "text/css",
}

ASSET_DIRECTIVES = ("append", "prepend", "before", "after", "replace")
ASSET_DIRECTIVES_REQUIRING_TARGET = ("before", "after", "replace")

# Matches Odoo 19 website.assets._match_asset_file_url_regex so custom files
# are recognized by Odoo's native Website Resource Editor.
CUSTOM_ASSET_URL_RE = re.compile(
    r"^/_custom/(?P<bundle>[a-zA-Z0-9_.-]+)/(?P<module>\w+)/(?P<rel_path>[/\w]+\.(?:js|scss|css))$"
)
RELATIVE_ASSET_PATH_RE = re.compile(
    r"^/(?P<module>\w+)/(?P<rel_path>[/\w.-]+\.(?:js|scss|css))$"
)
SAFE_CUSTOM_REL_PATH_RE = re.compile(r"^[/\w]+\.(?:js|scss|css)$")

COMPILED_OR_MINIFIED_RE = re.compile(
    r"(^/web/assets/|(?:\.min\.|\.bundle\.|\.map$))", re.IGNORECASE
)

# QWeb attributes that evaluate Python expressions.
QWEB_EXPR_ATTRS = {
    "t-esc",
    "t-out",
    "t-raw",
    "t-if",
    "t-elif",
    "t-foreach",
    "t-value",
    "t-att",
    "t-options",
    "t-call-options",
    "t-field",
    "t-cache",
    "t-nocache",
}

FORBIDDEN_QWEB_ATTRS = {"t-debug", "t-log"}

FORBIDDEN_AST_CALL_NAMES = {
    "eval",
    "exec",
    "compile",
    "__import__",
    "open",
    "getattr",
    "setattr",
    "delattr",
    "globals",
    "locals",
    "vars",
    "breakpoint",
    "input",
    "memoryview",
    "type",
}

FORBIDDEN_AST_ATTRS = {
    "sudo",
    "with_user",
    "cr",
    "_cr",
    "pool",
    "registry",
    "__class__",
    "__bases__",
    "__mro__",
    "__subclasses__",
    "__globals__",
    "__builtins__",
    "__import__",
    "__code__",
    "__closure__",
    "__dict__",
    "__init__",
    "__new__",
    "__reduce__",
    "__reduce_ex__",
    "__getattribute__",
    "__setattr__",
    "__delattr__",
    "__loader__",
    "__spec__",
}

FORBIDDEN_AST_ROOT_NAMES = {
    "os",
    "sys",
    "subprocess",
    "importlib",
    "shutil",
    "socket",
    "urllib",
    "requests",
    "builtins",
    "__builtins__",
    "odoo",
}

SENSITIVE_MODELS = {
    "ir.config_parameter",
    "res.users",
    "res.users.apikeys",
    "ir.actions.server",
    "ir.cron",
    "base.automation",
    "ir.rule",
    "ir.model.access",
    "ir.mail_server",
    "fetchmail.server",
    "payment.provider",
    "payment.token",
    "auth.oauth.provider",
    "website.tool.code.audit",
}

QWEB_INTERPOLATION_RE = re.compile(r"(?:#\{([^}]+)\}|\{\{([^}]+)\}\})")
FORBIDDEN_CSS_IMPORT_RE = re.compile(
    r"@import\s+(?:url\s*\(\s*)?['\"]?\s*(?:https?:|//|\.\.|/|~)", re.IGNORECASE
)


class _PreviewRollback(Exception):
    """Internal control-flow exception used to roll back preview savepoints."""


class WebsiteToolMixin(models.AbstractModel):
    _name = "website.tool.mixin"
    _description = "Shared helpers for website LLM tools"

    # ------------------------------------------------------------------
    # Legacy / compatible resolvers (hardened for multi-website safety)
    # ------------------------------------------------------------------

    def _resolve_website(self, identifier=None):
        """Resolve a website by name, ID, or None (current/first)."""
        Website = self.env["website"]
        if not identifier:
            ws = self._get_current_website()
        elif isinstance(identifier, int) or (
            isinstance(identifier, str) and identifier.isdigit()
        ):
            ws = Website.browse(int(identifier)).exists()
            if not ws:
                raise UserError(_("Website with ID %s not found") % identifier)
        else:
            ws = Website.search([("name", "ilike", identifier)], limit=1)
            if not ws:
                raise UserError(_("Website '%s' not found") % identifier)
        self._check_website_company_access(ws)
        return ws

    def _check_website_company_access(self, ws):
        """Verify caller is allowed to access the website's company."""
        if not ws.company_id:
            return
        if ws.company_id not in self.env.user.company_ids:
            raise AccessError(
                _("Access denied: website '%s' belongs to an unauthorized company.")
                % ws.name
            )
        allowed_company_ids = self.env.context.get("allowed_company_ids")
        if allowed_company_ids and ws.company_id.id not in allowed_company_ids:
            raise AccessError(
                _("Access denied: website '%s' company is outside allowed companies.")
                % ws.name
            )

    def _resolve_page(self, identifier, website=None):
        """Resolve a page by URL (starts with /) or name, preferring site-specific."""
        if website is None:
            website = self._get_current_website()
        Page = self.env["website.page"].with_context(website_id=website.id)
        domain = list(website.website_domain())
        if identifier.startswith("/"):
            domain.append(("url", "=", identifier))
        else:
            domain.append(("name", "ilike", identifier))
        # Order website_id ASC so non-null (site-specific) comes before NULL (shared)
        page = Page.search(domain, order="website_id asc, id asc", limit=1)
        if not page:
            raise UserError(_("Page '%s' not found") % identifier)
        return page

    def _resolve_menu(self, identifier, website=None):
        """Resolve a menu item by name or ID."""
        if website is None:
            website = self._get_current_website()
        Menu = self.env["website.menu"]
        if isinstance(identifier, int) or (
            isinstance(identifier, str) and identifier.isdigit()
        ):
            menu = Menu.browse(int(identifier)).exists()
            if not menu:
                raise UserError(_("Menu with ID %s not found") % identifier)
            if menu.website_id and menu.website_id != website:
                raise UserError(
                    _("Menu '%s' belongs to website '%s'")
                    % (menu.name, menu.website_id.name)
                )
            return menu
        menu = Menu.search(
            [("website_id", "=", website.id), ("name", "ilike", identifier)],
            limit=1,
        )
        if not menu:
            raise UserError(_("Menu '%s' not found") % identifier)
        return menu

    def _resolve_attachment(self, identifier, website=None, require_exact_website=False):
        """Resolve an attachment by ID or name, optionally enforcing website scope."""
        Attachment = self.env["ir.attachment"]
        if isinstance(identifier, int) or (
            isinstance(identifier, str) and identifier.isdigit()
        ):
            att = Attachment.browse(int(identifier)).exists()
            if not att:
                raise UserError(_("Attachment with ID %s not found") % identifier)
        else:
            domain = [("name", "ilike", identifier)]
            if website is not None:
                domain = list(website.website_domain()) + domain
            att = Attachment.search(domain, limit=1)
            if not att:
                raise UserError(_("Attachment '%s' not found") % identifier)
        if website is not None:
            if require_exact_website:
                if att.website_id != website:
                    raise AccessError(
                        _(
                            "Attachment %s is not owned by website %s."
                        )
                        % (att.id, website.id)
                    )
            elif att.website_id and att.website_id != website:
                raise AccessError(
                    _("Attachment %s belongs to a different website.") % att.id
                )
        return att

    def _resolve_groups(self, identifiers):
        """Resolve comma-separated group XML IDs to res.groups recordset."""
        groups = self.env["res.groups"]
        for xml_id in identifiers.split(","):
            xml_id = xml_id.strip()
            if not xml_id:
                continue
            group = self.env.ref(xml_id, raise_if_not_found=False)
            if not group:
                raise UserError(_("Group '%s' not found") % xml_id)
            groups |= group
        return groups

    def _get_current_website(self):
        """Get the current website with fallback to first."""
        Website = self.env["website"]
        try:
            ws = Website.get_current_website()
        except Exception:
            ws = Website.browse()
        if not ws:
            ws = Website.search([], limit=1)
        if not ws:
            raise UserError(_("No website found"))
        return ws

    # ------------------------------------------------------------------
    # Strict explicit website scoping for code management tools
    # ------------------------------------------------------------------

    def _resolve_explicit_website(
        self, website_id, *, require_code_editor=True, require_write=False
    ):
        """Strictly validate explicit positive integer website_id, permissions, and company."""
        if (
            website_id is None
            or isinstance(website_id, bool)
            or not isinstance(website_id, int)
            or website_id <= 0
        ):
            raise UserError(
                _("An explicit positive integer website_id is required (no fallback).")
            )

        if require_code_editor:
            if not self.env.user.has_group("website.group_website_designer"):
                raise AccessError(
                    _(
                        "Access denied: website code management requires "
                        "'Website / Editor and Designer' permissions."
                    )
                )
            self.env["ir.ui.view"].check_access_rights("read")
            if require_write:
                self.env["ir.ui.view"].check_access_rights("write")
                self.env["ir.asset"].check_access_rights("write")

        ws = self.env["website"].browse(website_id).exists()
        if not ws:
            raise UserError(_("Website with ID %s not found.") % website_id)

        self._check_website_company_access(ws)
        return ws

    def _website_context(self, ws, lang=None):
        """Return explicit website-scoped context dict; never sets no_cow=True."""
        ctx = {
            "website_id": ws.id,
            "no_cow": False,
            "lang": lang or ws.default_lang_id.code or self.env.lang or "en_US",
        }
        if ws.company_id:
            ctx["allowed_company_ids"] = [ws.company_id.id]
        return ctx

    # ------------------------------------------------------------------
    # Revision tokens & diff helpers
    # ------------------------------------------------------------------

    def _compute_view_revision(self, view):
        """Compute deterministic optimistic-concurrency revision token for a view."""
        if not view:
            return ""
        payload = "|".join(
            [
                str(view.id),
                str(view.website_id.id or 0),
                view.key or "",
                view.name or "",
                "1" if view.active else "0",
                str(view.inherit_id.id or 0),
                str(view.priority or 0),
                view.mode or "",
                str(view.write_date or ""),
                hashlib.sha256((view.arch_db or "").encode("utf-8")).hexdigest(),
            ]
        )
        return "rev_" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def _compute_asset_revision(
        self, *, attachment=None, asset_rec=None, content_bytes=b"", path="", bundle=""
    ):
        """Compute deterministic optimistic-concurrency revision token for an asset."""
        payload = "|".join(
            [
                str(attachment.id if attachment else 0),
                str(attachment.website_id.id if attachment and attachment.website_id else 0),
                str(attachment.write_date if attachment else ""),
                str(asset_rec.id if asset_rec else 0),
                str(asset_rec.website_id.id if asset_rec and asset_rec.website_id else 0),
                str(asset_rec.write_date if asset_rec else ""),
                str(asset_rec.directive if asset_rec else ""),
                str(asset_rec.sequence if asset_rec else ""),
                bundle or "",
                path or "",
                hashlib.sha256(content_bytes or b"").hexdigest(),
            ]
        )
        return "rev_" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def _build_unified_diff(self, before_text, after_text, fromfile, tofile):
        """Build a bounded unified diff string."""
        diff_lines = list(
            difflib.unified_diff(
                (before_text or "").splitlines(keepends=True),
                (after_text or "").splitlines(keepends=True),
                fromfile=fromfile,
                tofile=tofile,
                n=3,
            )
        )
        diff_text = "".join(diff_lines)
        if len(diff_text) > 16000:
            diff_text = diff_text[:16000] + "\n... [diff truncated]"
        return diff_text

    # ------------------------------------------------------------------
    # XML / QWeb security & syntax validation
    # ------------------------------------------------------------------

    def _validate_qweb_expression(self, expr_text, attr_name):
        """Validate a single Python expression inside a QWeb attribute."""
        expr = (expr_text or "").strip()
        if not expr:
            return
        try:
            tree = ast.parse(expr, mode="eval")
        except SyntaxError:
            # Some QWeb attributes (e.g. t-field, t-options) may use non-eval
            # syntax; still scan raw text for forbidden tokens.
            self._scan_raw_qweb_expression(expr, attr_name)
            return

        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                if node.id in FORBIDDEN_AST_ROOT_NAMES or node.id.startswith("__"):
                    raise UserError(
                        _(
                            "Unsafe QWeb expression in '%s': access to '%s' is forbidden."
                        )
                        % (attr_name, node.id)
                    )
            elif isinstance(node, ast.Attribute):
                if node.attr in FORBIDDEN_AST_ATTRS or node.attr.startswith("__"):
                    raise UserError(
                        _(
                            "Unsafe QWeb expression in '%s': attribute '.%s' is forbidden."
                        )
                        % (attr_name, node.attr)
                    )
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    if node.func.id in FORBIDDEN_AST_CALL_NAMES:
                        raise UserError(
                            _(
                                "Unsafe QWeb expression in '%s': call to '%s()' is forbidden."
                            )
                            % (attr_name, node.func.id)
                        )
                elif isinstance(node.func, ast.Attribute):
                    if node.func.attr in FORBIDDEN_AST_ATTRS:
                        raise UserError(
                            _(
                                "Unsafe QWeb expression in '%s': call to '.%s()' is forbidden."
                            )
                            % (attr_name, node.func.attr)
                        )
            elif isinstance(node, ast.Subscript):
                # Reject env['sensitive.model'] or request.env['sensitive.model']
                key_val = None
                if isinstance(node.slice, ast.Constant) and isinstance(
                    node.slice.value, str
                ):
                    key_val = node.slice.value
                if key_val in SENSITIVE_MODELS:
                    raise UserError(
                        _(
                            "Unsafe QWeb expression in '%s': access to sensitive model '%s' is forbidden."
                        )
                        % (attr_name, key_val)
                    )
                # Also reject dynamic model access on .env[...] for any string if
                # it looks like an admin/internal model (ir.*, base.*, res.users*)
                if key_val and isinstance(node.value, (ast.Attribute, ast.Name)):
                    target_name = (
                        node.value.attr
                        if isinstance(node.value, ast.Attribute)
                        else node.value.id
                    )
                    if target_name == "env" and (
                        key_val.startswith(("ir.", "base.", "res.users", "payment."))
                    ):
                        raise UserError(
                            _(
                                "Unsafe QWeb expression in '%s': direct env['%s'] access is forbidden."
                            )
                            % (attr_name, key_val)
                        )

    def _scan_raw_qweb_expression(self, expr, attr_name):
        """Fallback raw-token safety scan for QWeb expressions."""
        forbidden_patterns = (
            r"\.\s*sudo\s*\(",
            r"\.\s*with_user\s*\(",
            r"\.\s*_?cr\b",
            r"__[a-zA-Z0-9_]+__",
            r"\b(?:eval|exec|__import__|compile|open|subprocess|importlib)\s*\(",
        )
        for pat in forbidden_patterns:
            if re.search(pat, expr):
                raise UserError(
                    _("Unsafe QWeb expression detected in '%s'.") % attr_name
                )

    def _validate_qweb_arch(self, arch):
        """Parse XML safely (no XXE) and enforce QWeb security rules."""
        if not isinstance(arch, str) or not arch.strip():
            raise UserError(_("View architecture (arch) must be a non-empty XML string."))
        if "<?python" in arch.lower():
            raise UserError(_("Embedded Python processing instructions are forbidden in QWeb views."))

        parser = etree.XMLParser(
            resolve_entities=False,
            no_network=True,
            recover=False,
            remove_pis=False,
        )
        try:
            root = etree.fromstring(arch.encode("utf-8"), parser=parser)
        except etree.XMLSyntaxError as exc:
            raise UserError(_("Malformed XML in view arch: %s") % str(exc)) from exc

        for elem in root.iter():
            if isinstance(elem, etree._ProcessingInstruction):
                raise UserError(
                    _("XML processing instructions are forbidden in QWeb views.")
                )
            if not isinstance(elem.tag, str):
                continue
            for attr_name, attr_val in elem.attrib.items():
                if attr_name in FORBIDDEN_QWEB_ATTRS:
                    raise UserError(
                        _("Forbidden QWeb directive '%s' is not allowed.") % attr_name
                    )
                if attr_name in QWEB_EXPR_ATTRS or attr_name.startswith("t-att-"):
                    self._validate_qweb_expression(attr_val, attr_name)
                elif attr_name.startswith("t-attf-"):
                    for match in QWEB_INTERPOLATION_RE.finditer(attr_val or ""):
                        expr = match.group(1) or match.group(2) or ""
                        self._validate_qweb_expression(expr, attr_name)

        return root

    # ------------------------------------------------------------------
    # Asset bundle allowlist, path & syntax validation
    # ------------------------------------------------------------------

    def _validate_bundle(self, bundle):
        """Ensure bundle is in the allowlisted frontend/theme variable bundles."""
        if not bundle or not isinstance(bundle, str):
            raise UserError(_("A valid frontend bundle name is required."))
        if bundle not in ALLOWED_FRONTEND_BUNDLES:
            raise UserError(
                _(
                    "Bundle '%s' is not allowed. Allowed frontend bundles: %s"
                )
                % (bundle, ", ".join(ALLOWED_FRONTEND_BUNDLES))
            )
        return bundle

    def _validate_file_type(self, file_type):
        if file_type not in ASSET_FILE_TYPES:
            raise UserError(
                _("Invalid file_type '%s'. Allowed: %s")
                % (file_type, ", ".join(ASSET_FILE_TYPES))
            )
        return file_type

    def _is_compiled_or_minified_path(self, path):
        return bool(COMPILED_OR_MINIFIED_RE.search(path or ""))

    def _validate_asset_path(self, path, file_type=None):
        """Validate virtual asset path: no traversal, no remote URLs, no compiled/minified files."""
        if not path or not isinstance(path, str):
            raise UserError(_("Asset path is required."))
        clean = path.strip()
        if any(ch in clean for ch in ("\x00", "\n", "\r", "\t", " ", "\\", "?", "#")):
            raise UserError(_("Invalid characters in asset path '%s'.") % clean)
        if not clean.startswith("/") or clean.startswith("//"):
            raise UserError(
                _("Asset path must be a relative Odoo path starting with '/'.")
            )
        lowered = clean.lower()
        if any(
            lowered.startswith(prefix)
            for prefix in ("http:", "https:", "ftp:", "data:", "javascript:", "file:")
        ):
            raise UserError(_("External or remote asset URLs are forbidden."))
        if ".." in clean.split("/"):
            raise UserError(_("Path traversal ('..') is forbidden in asset paths."))
        if self._is_compiled_or_minified_path(clean):
            raise UserError(
                _("Compiled, generated, or minified asset paths cannot be edited: '%s'.")
                % clean
            )
        ext = clean.rpartition(".")[2].lower()
        if ext not in ASSET_FILE_TYPES:
            raise UserError(
                _("Asset path '%s' must end with .js, .scss, or .css.") % clean
            )
        if file_type and ext != file_type:
            raise UserError(
                _("Asset path extension '.%s' does not match file_type '%s'.")
                % (ext, file_type)
            )
        return clean

    def _find_node_binary(self):
        for candidate in ("node", "nodejs", "/exec-daemon/node"):
            resolved = shutil.which(candidate) if not candidate.startswith("/") else (
                candidate if os.path.isfile(candidate) and os.access(candidate, os.X_OK) else None
            )
            if resolved:
                return resolved
        return None

    def _validate_js_syntax(self, content):
        """Validate JavaScript syntax via node --check (when available) + pure-Python fallback."""
        if not isinstance(content, str):
            raise UserError(_("JavaScript content must be a string."))
        # Always run basic delimiter/string balance check first
        self._python_js_sanity_check(content)

        node_bin = self._find_node_binary()
        if not node_bin:
            return

        is_module = bool(
            "@odoo-module" in content
            or re.search(r"^\s*(?:import|export)\b", content, re.MULTILINE)
        )
        suffix = ".mjs" if is_module else ".cjs"
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=suffix, encoding="utf-8", delete=False
            ) as tmp:
                tmp.write(content)
                tmp_path = tmp.name
            proc = subprocess.run(
                [node_bin, "--check", tmp_path],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if proc.returncode != 0:
                err_msg = (proc.stderr or proc.stdout or "JavaScript syntax error").strip()
                err_msg = err_msg.replace(tmp_path, "<asset.js>")
                raise UserError(_("JavaScript syntax validation failed:\n%s") % err_msg[:1500])
        except subprocess.TimeoutExpired as exc:
            raise UserError(_("JavaScript syntax validation timed out.")) from exc
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _python_js_sanity_check(self, content):
        """Pure-Python JS bracket/string/comment balance checker."""
        stack = []
        pairs = {"(": ")", "[": "]", "{": "}"}
        closers = {")", "]", "}"}
        i = 0
        n = len(content)
        while i < n:
            ch = content[i]
            nxt = content[i + 1] if i + 1 < n else ""
            if ch == "/" and nxt == "/":
                i += 2
                while i < n and content[i] != "\n":
                    i += 1
                continue
            if ch == "/" and nxt == "*":
                end = content.find("*/", i + 2)
                if end == -1:
                    raise UserError(_("JavaScript syntax error: unterminated block comment."))
                i = end + 2
                continue
            if ch in ("'", '"', "`"):
                quote = ch
                i += 1
                while i < n:
                    if content[i] == "\\":
                        i += 2
                        continue
                    if content[i] == quote:
                        i += 1
                        break
                    if quote != "`" and content[i] == "\n":
                        raise UserError(_("JavaScript syntax error: unterminated string literal."))
                    i += 1
                else:
                    raise UserError(_("JavaScript syntax error: unterminated string literal."))
                continue
            if ch in pairs:
                stack.append(pairs[ch])
            elif ch in closers:
                if not stack or stack[-1] != ch:
                    raise UserError(
                        _("JavaScript syntax error: unexpected '%s'.") % ch
                    )
                stack.pop()
            i += 1
        if stack:
            raise UserError(
                _("JavaScript syntax error: unclosed delimiter(s), expected '%s'.")
                % stack[-1]
            )

    def _validate_scss_or_css_content(self, content, file_type):
        """Validate SCSS/CSS directives and forbid unsafe @import rules."""
        if not isinstance(content, str):
            raise UserError(_("Stylesheet content must be a string."))
        if FORBIDDEN_CSS_IMPORT_RE.search(content):
            raise UserError(
                _(
                    "Local or remote @import statements are forbidden in custom "
                    "website stylesheets. Register assets via ir.asset instead."
                )
            )
        # Validate balanced braces outside strings/comments
        depth = 0
        i = 0
        n = len(content)
        while i < n:
            ch = content[i]
            nxt = content[i + 1] if i + 1 < n else ""
            if ch == "/" and nxt == "*":
                end = content.find("*/", i + 2)
                if end == -1:
                    raise UserError(_("Stylesheet syntax error: unterminated comment."))
                i = end + 2
                continue
            if file_type == "scss" and ch == "/" and nxt == "/":
                while i < n and content[i] != "\n":
                    i += 1
                continue
            if ch in ("'", '"'):
                quote = ch
                i += 1
                while i < n:
                    if content[i] == "\\":
                        i += 2
                        continue
                    if content[i] == quote:
                        i += 1
                        break
                    i += 1
                else:
                    raise UserError(_("Stylesheet syntax error: unterminated string."))
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth < 0:
                    raise UserError(_("Stylesheet syntax error: unexpected '}'."))
            i += 1
        if depth != 0:
            raise UserError(_("Stylesheet syntax error: unclosed '{'."))

    def _compile_and_validate_bundle(self, ws, bundle, file_type):
        """Compile the effective bundle for website ws using Odoo's native AssetsBundle."""
        self.env.registry.clear_cache("assets")
        qweb = self.env["ir.qweb"].with_context(**self._website_context(ws))
        bundle_obj = qweb._get_asset_bundle(
            bundle,
            assets_params={"website_id": ws.id},
        )
        if file_type in ("scss", "css"):
            bundle_obj.css()
            if bundle_obj.css_errors:
                raise UserError(
                    _("Stylesheet bundle compilation failed for '%s':\n%s")
                    % (bundle, "\n".join(str(e) for e in bundle_obj.css_errors)[:2000])
                )
        elif file_type == "js":
            bundle_obj.js()
            if getattr(bundle_obj, "js_errors", None):
                raise UserError(
                    _("JavaScript bundle compilation failed for '%s':\n%s")
                    % (bundle, "\n".join(str(e) for e in bundle_obj.js_errors)[:2000])
                )

    def _invalidate_website_asset_cache(self, ws, bundle):
        """Invalidate Odoo's asset cache and clear compiled bundle attachments for ws."""
        self.env.registry.clear_cache("assets")
        compiled = self.env["ir.attachment"].search(
            [
                ("url", "=like", f"/web/assets/{ws.id}/%/{bundle}.%"),
            ]
        )
        if compiled:
            compiled.unlink()
