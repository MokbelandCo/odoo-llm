# Website-Scoped QWeb & Frontend Asset MCP Tools (Odoo 19)

`llm_tool_website` provides six server-isolated MCP tools for searching, reading, creating, and editing website QWeb templates (`ir.ui.view`) and frontend JavaScript / SCSS / CSS assets (`ir.attachment` + `ir.asset`) on Odoo 19.

## Security & Multi-Website Isolation Guarantees

- **Explicit `website_id` required**: All six tools require an explicit positive integer `website_id` with zero fallback.
- **Native permissions & company isolation**: Callers must belong to `website.group_website_designer` ("Website / Editor and Designer") and have access to the target website's `company_id`. No broad `sudo()` escape hatches are used.
- **Cross-website rejection**: Foreign `view_id`, parent view ID/key, `asset_id`, and `attachment_id` belonging to another website are rejected even if the caller has access to both websites.
- **Native COW & keyless guard**: Updating a shared keyed view runs in explicit `website_id` context (never `no_cow=True`) so Odoo's native copy-on-write creates or reuses a site-specific override without mutating the shared original or other websites. Keyless shared views are rejected to prevent global key assignment.
- **QWeb expression safety**: XML is parsed with entity resolution and network access disabled. Unsafe QWeb expressions (`sudo()`, `with_user()`, `cr`, dunder attribute traversal, `eval`/`exec`/`__import__`, `<?python`, `t-debug`, sensitive models like `ir.config_parameter` / `res.users`) are rejected.
- **Allowlisted frontend bundles only**: Only frontend and theme-variable bundles (`web.assets_frontend`, `web.assets_frontend_minimal`, `web.assets_frontend_lazy`, `web._assets_primary_variables`, `web._assets_secondary_variables`, `web._assets_frontend_helpers`, `website.assets_wysiwyg`, `website.assets_all_wysiwyg`) are permitted. Backend bundles, remote URLs, path traversal, and compiled/minified files (`/web/assets/...`, `*.min.*`) are rejected.
- **Preview-first, optimistic concurrency, transactional rollback, and audit**: `website_save_view` and `website_save_asset` default to `confirm=False` (full validation inside a rolled-back savepoint returning a unified diff and `expected_revision`). Confirmed writes require a matching `expected_revision`, compile-check QWeb/JS/SCSS/CSS bundles before commit, invalidate website caches, and write an append-only audit entry to `website.tool.code.audit`.

---

## Tool Schemas & Sample Calls

### 1. `website_search_views` (read-only)

Search website QWeb views scoped strictly to `website_id`.

| Parameter | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `website_id` | `integer` | Yes | — | Positive integer website ID |
| `query` | `string` | No | `null` | Case-insensitive search across `name`, `key`, and `arch_db` |
| `page_url` | `string` | No | `null` | Page URL (e.g. `"/"`, `"/about"`) to restrict to page views, ancestors, and related views |
| `include_shared` | `boolean` | No | `true` | Include shared (`website_id=False`) views |
| `include_inactive` | `boolean` | No | `false` | Include inactive/archived views |
| `limit` | `integer` | No | `50` | Max results (1–200) |
| `offset` | `integer` | No | `0` | Pagination offset |

**Sample call:**
```json
{
  "tool": "website_search_views",
  "arguments": {
    "website_id": 5,
    "query": "header_text_element",
    "include_shared": true
  }
}
```

---

### 2. `website_get_view` (read-only)

Read raw XML source, effective view, inheritance hierarchy, linked pages, ownership, and revision token.

| Parameter | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `website_id` | `integer` | Yes | — | Positive integer website ID |
| `view_id` | `integer` | No* | `null` | Numeric `ir.ui.view` ID (*either `view_id` or `key` required) |
| `key` | `string` | No* | `null` | QWeb template key (e.g. `"website.header_text_element"`) |
| `include_inheritance` | `boolean` | No | `true` | Include `combined_arch`, `parent`, and effective `children` |
| `lang` | `string` | No | `null` | Language code (defaults to website default language) |

**Sample call:**
```json
{
  "tool": "website_get_view",
  "arguments": {
    "website_id": 5,
    "key": "website.header_text_element",
    "include_inheritance": true
  }
}
```

---

### 3. `website_save_view` (destructive, preview-first)

Preview (`confirm=False`) or persist (`confirm=True`) a site-scoped QWeb view creation or update.

| Parameter | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `website_id` | `integer` | Yes | — | Positive integer website ID |
| `operation` | `string` | Yes | — | `"create"` or `"update"` |
| `arch` | `string` | Yes | — | Validated XML/QWeb architecture |
| `view_id` | `integer` | No | `null` | Target view ID (for `"update"`) |
| `key` | `string` | No | `null` | Target key (for `"update"`) or unique new key (required for `"create"`) |
| `name` | `string` | No | `null` | View name (required for `"create"`) |
| `inherit_key` | `string` | No | `null` | Parent view key (optional for `"create"` inherited template) |
| `mode` | `string` | No | `null` | `"primary"` or `"extension"` (required when `inherit_key` is set) |
| `active` | `boolean` | No | `null` | Optional active flag |
| `priority` | `integer` | No | `null` | Optional view priority |
| `expected_revision` | `string` | No | `null` | Required when `confirm=true` on `"update"` |
| `confirm` | `boolean` | No | `false` | `false` = transactional preview, `true` = persist |

**Sample calls (preview → confirm COW on shared header):**
```json
{
  "tool": "website_save_view",
  "arguments": {
    "website_id": 5,
    "operation": "update",
    "key": "website.header_text_element",
    "arch": "<t t-name=\"website.header_text_element\"><span class=\"o_header_text\">Welcome to Site 5</span></t>",
    "confirm": false
  }
}
```
```json
{
  "tool": "website_save_view",
  "arguments": {
    "website_id": 5,
    "operation": "update",
    "key": "website.header_text_element",
    "arch": "<t t-name=\"website.header_text_element\"><span class=\"o_header_text\">Welcome to Site 5</span></t>",
    "expected_revision": "rev_a1b2c3d4e5f60708",
    "confirm": true
  }
}
```

---

### 4. `website_search_assets` (read-only)

Search frontend JS/SCSS/CSS assets in allowlisted bundles for `website_id`, distinguishing custom vs read-only module assets and excluding compiled cache files.

| Parameter | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `website_id` | `integer` | Yes | — | Positive integer website ID |
| `query` | `string` | No | `null` | Case-insensitive match across name, path, target, and bounded content |
| `file_type` | `string` | No | `null` | `"js"`, `"scss"`, or `"css"` |
| `bundle` | `string` | No | `null` | Allowlisted frontend bundle name |
| `custom_only` | `boolean` | No | `true` | `true` = custom assets only; `false` = include module assets |
| `limit` | `integer` | No | `50` | Max results (1–200) |
| `offset` | `integer` | No | `0` | Pagination offset |

**Sample call:**
```json
{
  "tool": "website_search_assets",
  "arguments": {
    "website_id": 5,
    "file_type": "scss",
    "bundle": "web.assets_frontend",
    "custom_only": true
  }
}
```

---

### 5. `website_get_asset` (read-only)

Read decoded UTF-8 source, paths, registration, ownership, and revision for an asset in `website_id`.

| Parameter | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `website_id` | `integer` | Yes | — | Positive integer website ID |
| `asset_id` | `integer` | No* | `null` | `ir.asset` record ID (*either `asset_id` or `path` required) |
| `path` | `string` | No* | `null` | Odoo asset path (module path or `/_custom/...`) |
| `bundle` | `string` | No | `"web.assets_frontend"` | Allowlisted frontend bundle |

**Sample call:**
```json
{
  "tool": "website_get_asset",
  "arguments": {
    "website_id": 5,
    "path": "/website/static/src/scss/options/user_values.scss",
    "bundle": "web.assets_frontend"
  }
}
```

---

### 6. `website_save_asset` (destructive, preview-first)

Preview (`confirm=False`) or persist (`confirm=True`) a site-scoped JS, SCSS, or CSS asset creation or override, validating syntax and full effective bundle compilation before committing.

| Parameter | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `website_id` | `integer` | Yes | — | Positive integer website ID |
| `operation` | `string` | Yes | — | `"create"` or `"update"` |
| `file_type` | `string` | Yes | — | `"js"`, `"scss"`, or `"css"` |
| `path` | `string` | Yes | — | Module path or `/_custom/<bundle>/...` path |
| `content` | `string` | Yes | — | Full UTF-8 source content |
| `bundle` | `string` | No | `"web.assets_frontend"` | Allowlisted frontend bundle |
| `directive` | `string` | No | `"append"` | For `"create"`: `"append"`, `"prepend"`, `"before"`, `"after"`, `"replace"` |
| `target` | `string` | No | `null` | Target asset path (required for `"before"`, `"after"`, `"replace"`) |
| `sequence` | `integer` | No | `16` | Optional `ir.asset` sequence |
| `expected_revision` | `string` | No | `null` | Required when `confirm=true` on `"update"` |
| `confirm` | `boolean` | No | `false` | `false` = transactional preview, `true` = persist |

**Sample call (create site-scoped CSS):**
```json
{
  "tool": "website_save_asset",
  "arguments": {
    "website_id": 5,
    "operation": "create",
    "file_type": "css",
    "path": "/website/static/src/css/site_custom_theme.css",
    "bundle": "web.assets_frontend",
    "content": ".o_header_text { font-weight: 600; }\n",
    "confirm": true
  }
}
```
