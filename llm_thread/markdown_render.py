"""Provider-neutral Markdown for assistant messages.

One parser configuration (CommonMark, GFM tables and strikethrough, plus the
extensions in ``docs/MARKDOWN.md``) produces both the chat HTML and the plain
text used by channels that cannot show rich text.

The input is untrusted model output. Raw HTML is escaped; only the tags in
``INLINE_TAGS`` and ``<details><summary>`` are recognised, without attributes.
The HTML is sanitized again by the ``mail.message.body`` field.
"""

import re
import time
from functools import lru_cache

import emoji
from markdown_it import MarkdownIt
from markdown_it.common.utils import escapeHtml
from markdown_it.token import Token
from markupsafe import Markup
from mdit_py_plugins.footnote import footnote_plugin

BODY_CLASS = "o_llm_md"
MATH_CLASS = "o_llm_md_math"
MATH_DISPLAY_CLASS = "o_llm_md_math_display"

INLINE_TAGS = ("u", "ins", "sub", "sup", "kbd", "mark")
INLINE_TAG_RE = re.compile(r"<(%s)>" % "|".join(INLINE_TAGS), re.IGNORECASE)
INLINE_TAG_MAX_LENGTH = 2000
HTML_TAG_RE = re.compile(r"</?[a-zA-Z][^<>]*>")
BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)

DETAILS_OPEN_RE = re.compile(
    r"^<details(?:\s+open)?>\s*(?:<summary>(.*?)</summary>)?\s*$", re.IGNORECASE
)
SUMMARY_RE = re.compile(r"^<summary>(.*?)</summary>\s*$", re.IGNORECASE)
DETAILS_CLOSE_RE = re.compile(r"^</details>\s*$", re.IGNORECASE)
LIST_MARKER_RE = re.compile(r"(?:[-*+]|\d{1,9}[.)]) (?=\S)")
ORDERED_ITEM_RE = re.compile(r"^ {0,20}\d{1,9}[.)] ", re.MULTILINE)
INDENTED_ITEM_RE = re.compile(r"^ {2,20}(?:[-*+]|\d{1,9}[.)]) ", re.MULTILINE)
FENCE_RE = re.compile(r"^(`{3,}|~{3,})")

# [[odoo-ref:ID|text]] and [[cite:ID]] tokens are resolved after rendering.
LITERAL_TOKEN_RE = re.compile(r"\[\[[a-z][\w-]*:[^\[\]\n]{0,300}\]\]")
# A pipe inside a token must not split a table cell.
PIPE_PLACEHOLDER = "\ue000"

EMOJI_RE = re.compile(r":([a-zA-Z0-9][a-zA-Z0-9_+\-’()&.]{0,60}|[+\-]1):")
# `:check_mark_button:` written by the old demojize step, after Markdown or
# html2plaintext turned the inner underscores into emphasis.
BROKEN_EMOJI_RE = re.compile(r":([a-z0-9]+)([*/])([a-z0-9]+)\2([a-z0-9_]+):")
BROKEN_CHECK_RE = re.compile(r":check([*/])mark\1(?!\w)")

BARE_URL_RE = re.compile(r"://[^\s<>\"`|\\^{}\ue000]+", re.IGNORECASE)
URL_SCHEME_RE = re.compile(r"(?:^|[^A-Za-z0-9])(https?)$", re.IGNORECASE)

SAFE_SCHEME_RE = re.compile(r"^(?:https?://|mailto:|tel:)", re.IGNORECASE)
ANY_SCHEME_RE = re.compile(r"^[^/?#]*:")
EXTERNAL_RE = re.compile(r"^https?://", re.IGNORECASE)
LOCAL_IMAGE_RE = re.compile(r"^/web/(?:image|content)/[^\\]*$")
LANGUAGE_RE = re.compile(r"^[\w+#.-]{1,30}$")

MATH_CHARS_RE = re.compile(r"[\\^_={}<>+]")
MATH_SYMBOL_RE = re.compile(r"^[^\W\d_]'?$")
MATH_MAX_LENGTH = 4000

TABLE_ROW_RE = re.compile(r"^\s{0,3}\|.*\S")
PARTIAL_DELIMITER_RE = re.compile(r"^\s{0,3}\|?[\s|:\-]*$")

STREAM_ALWAYS_RENDER = 2000
STREAM_MIN_INTERVAL = 0.1


# ---------------------------------------------------------------------------
# Emoji
# ---------------------------------------------------------------------------


@lru_cache(maxsize=4096)
def emoji_for_alias(name):
    """Return the emoji for an alias without colons, or ``None``."""
    shortcode = f":{name}:"
    for candidate in (shortcode, shortcode.lower()):
        value = emoji.emojize(candidate, language="alias")
        if value != candidate:
            return value
    return None


def match_emoji(text, pos):
    """Return ``(emoji, end)`` for a shortcode starting at ``text[pos]``."""
    match = EMOJI_RE.match(text, pos)
    if match:
        name = match.group(1)
        value = emoji_for_alias(name)
        if value:
            before = text[pos - 1 : pos] if pos else ""
            after = text[match.end() : match.end() + 1]
            # `10:100:20` and `a:x:b` are ordinary text.
            if "_" in name or not (
                re.match(r"[\w:/]", before) or re.match(r"\w", after)
            ):
                return value, match.end()
        return None
    match = BROKEN_EMOJI_RE.match(text, pos)
    if match:
        value = emoji_for_alias("_".join(match.group(1, 3, 4)))
        if value:
            return value, match.end()
    match = BROKEN_CHECK_RE.match(text, pos)
    if match:
        end = match.end() + (text[match.end() : match.end() + 1] == ":")
        return "✅", end
    return None


def replace_emoji(text):
    """Replace shortcodes in text that is already known not to be code."""
    parts = []
    position = 0
    while True:
        start = text.find(":", position)
        if start < 0:
            break
        found = match_emoji(text, start)
        parts.append(text[position:start])
        if found:
            parts.append(found[0])
            position = found[1]
        else:
            parts.append(":")
            position = start + 1
    parts.append(text[position:])
    return "".join(parts)


# ---------------------------------------------------------------------------
# Inline rules
# ---------------------------------------------------------------------------


def _emoji_rule(state, silent):
    if state.src[state.pos] != ":":
        return False
    found = match_emoji(state.src, state.pos)
    if not found or found[1] > state.posMax:
        return False
    if not silent:
        state.push("text", "", 0).content = found[0]
    state.pos = found[1]
    return True


def _literal_token_rule(state, silent):
    if not state.src.startswith("[[", state.pos):
        return False
    match = LITERAL_TOKEN_RE.match(state.src, state.pos, state.posMax)
    if not match:
        return False
    if not silent:
        token = state.push("literal_token", "", 0)
        token.content = match.group()
    state.pos = match.end()
    return True


def _trim_url(url):
    while url:
        if url[-1] in "?!.,:;*_~'\"»”’…":
            url = url[:-1]
        elif url[-1] in ")]" and url.count(url[-1]) > url.count(
            "(" if url[-1] == ")" else "["
        ):
            url = url[:-1]
        else:
            break
    return url


def _bare_url_rule(state, silent):
    if state.src[state.pos] != ":" or state.linkLevel > 0:
        return False
    match = BARE_URL_RE.match(state.src, state.pos, state.posMax)
    if not match:
        return False
    scheme = URL_SCHEME_RE.search(state.pending)
    if not scheme:
        return False
    rest = _trim_url(match.group())
    if len(rest) <= 3:
        return False
    url = scheme.group(1) + rest
    if not state.md.validateLink(url):
        return False
    if not silent:
        state.pending = state.pending[: -len(scheme.group(1))]
        token = state.push("link_open", "a", 1)
        token.attrs = {"href": state.md.normalizeLink(url)}
        token.markup = "linkify"
        token.info = "auto"
        state.push("text", "", 0).content = url
        token = state.push("link_close", "a", -1)
        token.markup = "linkify"
        token.info = "auto"
    state.pos += len(rest)
    return True


def _inline_tag_rule(state, silent):
    if state.src[state.pos] != "<":
        return False
    match = BR_RE.match(state.src, state.pos, state.posMax)
    if match:
        if not silent:
            state.push("hardbreak", "br", 0)
        state.pos = match.end()
        return True
    match = INLINE_TAG_RE.match(state.src, state.pos, state.posMax)
    if not match:
        return False
    tag = match.group(1).lower()
    depth = 1
    close = None
    for item in re.compile(rf"<(/?){tag}>", re.IGNORECASE).finditer(
        state.src, match.end(), min(state.posMax, match.end() + INLINE_TAG_MAX_LENGTH)
    ):
        depth += -1 if item.group(1) else 1
        if not depth:
            close = item
            break
    if close is None:
        return False
    if not silent:
        maximum = state.posMax
        state.push("safe_tag_open", tag, 1)
        state.pos = match.end()
        state.posMax = close.start()
        state.md.inline.tokenize(state)
        state.push("safe_tag_close", tag, -1)
        state.posMax = maximum
    state.pos = close.end()
    return True


def _looks_like_math(content, closing):
    # Escaped brackets around ordinary words are Markdown, not formulas.
    content = content.strip()
    return bool(
        MATH_CHARS_RE.search(content)
        or (closing == "\\)" and MATH_SYMBOL_RE.match(content))
    )


def _find_unescaped(text, needle, start, end):
    position = text.find(needle, start, end)
    while position > 0:
        backslashes = 0
        while text[position - 1 - backslashes] == "\\":
            backslashes += 1
        if backslashes % 2 == 0:
            break
        position = text.find(needle, position + 1, end)
    return position


def _math_rule(state, silent):
    src, pos, end = state.src, state.pos, state.posMax
    display = False
    if src.startswith("$$", pos):
        start, closing, display = pos + 2, "$$", True
        stop = _find_unescaped(src, closing, start, end)
        if stop < 0 or not src[start:stop].strip():
            return False
    elif src[pos] == "$":
        start, closing = pos + 1, "$"
        if (pos and (src[pos - 1].isalnum() or src[pos - 1] == "$")) or src[
            start : start + 1
        ].strip() == "":
            return False
        stop = _find_unescaped(src, closing, start, end)
        if stop <= start or src[stop - 1].isspace():
            return False
        after = src[stop + 1 : stop + 2]
        content = src[start:stop]
        if after.isalnum() or after == "$":
            return False
        # `$5 to $10$`: an amount opens math only with a real operator.
        if content[0].isdigit() and not re.search(r"[\\^_={]", content):
            return False
        if len(content.split()) > 1 and not MATH_CHARS_RE.search(content):
            return False
    elif src.startswith("\\(", pos) or src.startswith("\\[", pos):
        display = src[pos + 1] == "["
        start, closing = pos + 2, "\\]" if display else "\\)"
        stop = src.find(closing, start, end)
        if stop < 0 or not _looks_like_math(src[start:stop], closing):
            return False
    else:
        return False
    content = src[start:stop]
    if len(content) > MATH_MAX_LENGTH:
        return False
    if not silent:
        token = state.push("math_inline", "", 0)
        token.content = content.strip()
        token.meta = {"display": display}
    state.pos = stop + len(closing)
    return True


# ---------------------------------------------------------------------------
# Block rules
# ---------------------------------------------------------------------------


def _line(state, number):
    return state.src[
        state.bMarks[number] + state.tShift[number] : state.eMarks[number]
    ]


def _math_block_rule(state, start_line, end_line, silent):
    if state.is_code_block(start_line):
        return False
    first = _line(state, start_line).rstrip()
    if first.startswith("$$"):
        closing = "$$"
    elif first.startswith("\\["):
        closing = "\\]"
    else:
        return False
    head = first[2:]
    if head.endswith(closing) and head[: -len(closing)].strip():
        content, last = head[: -len(closing)], start_line
        if closing == "\\]" and not _looks_like_math(content, closing):
            return False
        if closing in content:
            return False
        closed = True
    else:
        if closing in head:
            return False
        lines = [head]
        closed = False
        last = start_line
        for number in range(start_line + 1, min(end_line, start_line + 200)):
            text = _line(state, number).rstrip()
            if state.sCount[number] < state.blkIndent and text:
                break
            last = number
            if text.endswith(closing):
                lines.append(text[: -len(closing)])
                closed = True
                break
            if closing in text:
                return False
            lines.append(text)
        content = "\n".join(lines)
        if not closed and (head.strip() or closing == "\\]" and not content.strip()):
            return False
        if closed and closing == "\\]" and not _looks_like_math(content, closing):
            return False
    if not content.strip() and closed:
        return False
    if len(content) > MATH_MAX_LENGTH:
        return False
    if silent:
        return True
    token = state.push("math_block" if closed else "math_open", "", 0)
    token.content = content.strip()
    token.map = [start_line, last + 1]
    token.block = True
    state.line = last + 1
    return True


def _details_rule(state, start_line, end_line, silent):
    if state.is_code_block(start_line):
        return False
    match = DETAILS_OPEN_RE.match(_line(state, start_line))
    if not match:
        return False
    if silent:
        return True
    summary = match.group(1)
    content_line = start_line + 1
    if summary is None and content_line < end_line:
        summary_match = SUMMARY_RE.match(_line(state, content_line))
        if summary_match:
            summary = summary_match.group(1)
            content_line += 1

    depth = 1
    fence = None
    close_line = end_line
    for number in range(content_line, end_line):
        text = _line(state, number)
        if fence:
            if text.startswith(fence) and not text.strip(fence[0] + " "):
                fence = None
            continue
        fence_match = FENCE_RE.match(text)
        if fence_match:
            fence = fence_match.group(1)
        elif DETAILS_OPEN_RE.match(text):
            depth += 1
        elif DETAILS_CLOSE_RE.match(text):
            depth -= 1
            if not depth:
                close_line = number
                break

    token = state.push("details_open", "details", 1)
    token.map = [start_line, close_line]
    token.block = True
    state.push("summary_open", "summary", 1).block = True
    token = state.push("inline", "", 0)
    token.content = (summary or "").strip() or "…"
    token.map = [start_line, content_line]
    token.children = []
    state.push("summary_close", "summary", -1).block = True

    parent_type, line_max = state.parentType, state.lineMax
    state.parentType = "details"
    state.lineMax = close_line
    state.md.block.tokenize(state, content_line, close_line)
    state.parentType, state.lineMax = parent_type, line_max

    state.push("details_close", "details", -1).block = True
    state.line = min(close_line + 1, end_line)
    return True


# ---------------------------------------------------------------------------
# Core rules
# ---------------------------------------------------------------------------


def _prepare_source_rule(state):
    source = LITERAL_TOKEN_RE.sub(
        lambda match: match.group().replace("|", PIPE_PLACEHOLDER),
        state.src.replace(PIPE_PLACEHOLDER, ""),
    )
    state.src = indent_nested_lists(source)


def indent_nested_lists(source):
    """Indent list items that models nest with too few spaces.

    CommonMark requires children of ``1. item`` at three columns and of
    ``10. item`` at four; models often write two. Only items nested by two or
    more spaces, but less than required, move (with their own children).
    """
    if not (ORDERED_ITEM_RE.search(source) and INDENTED_ITEM_RE.search(source)):
        return source
    lines = source.split("\n")
    stack = []  # (indent, content offset, shift)
    fence = None
    for number, line in enumerate(lines):
        text = line.lstrip(" ")
        if not text or line.startswith("\t"):
            continue
        indent = len(line) - len(text)
        marker = None if fence else LIST_MARKER_RE.match(text)
        if not fence and (marker or not indent):
            while stack and stack[-1][0] >= indent:
                stack.pop()
        shift = next((item[2] for item in reversed(stack) if item[0] < indent), 0)
        if marker:
            if stack and indent - stack[-1][0] >= 2:
                parent_indent, offset, parent_shift = stack[-1]
                shift = max(
                    parent_shift, parent_indent + parent_shift + offset - indent
                )
            stack.append((indent, len(marker.group()), shift))
        fence_match = FENCE_RE.match(text)
        if fence_match and not fence:
            fence = fence_match.group(1)
        elif fence and text.startswith(fence):
            fence = None
        if shift > 0:
            lines[number] = " " * shift + line
    return "\n".join(lines)


def _task_list_rule(state):
    tokens = state.tokens
    for index in range(2, len(tokens)):
        inline = tokens[index]
        if (
            inline.type != "inline"
            or tokens[index - 1].type != "paragraph_open"
            or tokens[index - 2].type != "list_item_open"
        ):
            continue
        match = re.match(r"\[([ xX])\]\s+\S", inline.content)
        if not match or not inline.children or inline.children[0].type != "text":
            continue
        first = inline.children[0]
        if not first.content.startswith(match.group()[:3]):
            continue
        first.content = first.content[3:].lstrip()
        checkbox = Token("task_checkbox", "", 0)
        checkbox.meta = {"checked": match.group(1) != " "}
        inline.children.insert(0, checkbox)
        tokens[index - 2].attrSet("class", "o_llm_md_task")


def _closed_fence_rule(state):
    """Mark fences that have their closing marker; diagrams need it."""
    lines = None
    for token in state.tokens:
        if token.type != "fence" or not token.map:
            continue
        lines = lines if lines is not None else state.src.split("\n")
        start, end = token.map
        last = lines[end - 1].lstrip(" \t>") if end - start >= 2 else ""
        last = last.rstrip()
        token.meta["closed"] = (
            len(last) >= len(token.markup)
            and bool(last)
            and not last.strip(token.markup[0])
        )


# ---------------------------------------------------------------------------
# HTML output
# ---------------------------------------------------------------------------


def _validate_link(url):
    url = url.strip()
    if not url or "\\" in url or re.search(r"[\x00-\x1f\x7f]", url):
        return False
    if SAFE_SCHEME_RE.match(url):
        return True
    return not (ANY_SCHEME_RE.match(url) or url.startswith("//"))


def _is_local_image(url):
    return bool(LOCAL_IMAGE_RE.match(url)) and ".." not in url


def _render_link_open(self, tokens, idx, options, env):
    token = tokens[idx]
    if not token.attrGet("href"):
        return "<a>"  # Unsafe address: only the text of the link is shown.
    if EXTERNAL_RE.match(str(token.attrGet("href"))):
        token.attrSet("target", "_blank")
        token.attrSet("rel", "noopener noreferrer nofollow")
    return self.renderToken(tokens, idx, options, env)


def _render_image(self, tokens, idx, options, env):
    token = tokens[idx]
    src = str(token.attrGet("src") or "")
    alt = self.renderInlineAsText(token.children or [], options, env).strip()
    if _is_local_image(src):
        title = token.attrGet("title")
        return '<img class="o_llm_md_image" src="{}" alt="{}"{}>'.format(
            escapeHtml(src),
            escapeHtml(alt),
            f' title="{escapeHtml(str(title))}"' if title else "",
        )
    # Loading a remote image would tell that server who reads the chat.
    if not src or _inside_link(tokens, idx):
        return escapeHtml(alt or src)
    rel = (
        ' target="_blank" rel="noopener noreferrer nofollow"'
        if EXTERNAL_RE.match(src)
        else ""
    )
    return '<a class="o_llm_md_image_link" href="{}"{}>{}</a>'.format(
        escapeHtml(src), rel, escapeHtml(alt or src)
    )


def _inside_link(tokens, idx):
    level = 0
    for token in tokens[:idx]:
        level += (token.type == "link_open") - (token.type == "link_close")
    return level > 0


def _render_code(content, language):
    css = f' class="language-{escapeHtml(language)}"' if language else ""
    return f'<pre class="o_llm_md_code"><code{css}>{escapeHtml(content)}</code></pre>\n'


def _render_fence(self, tokens, idx, options, env):
    token = tokens[idx]
    language = (token.info or "").strip().split(maxsplit=1)
    language = language[0] if language else ""
    if not LANGUAGE_RE.match(language):
        language = ""
    if language.lower() == "mermaid" and token.meta.get("closed"):
        return (
            '<div class="o_llm_md_diagram"><pre class="mermaid">'
            f"{escapeHtml(token.content)}</pre></div>\n"
        )
    return _render_code(token.content, language.lower())


def _render_code_block(self, tokens, idx, options, env):
    return _render_code(tokens[idx].content, "")


def _render_math_inline(self, tokens, idx, options, env):
    token = tokens[idx]
    content = escapeHtml(token.content)
    if token.meta["display"]:
        return (
            f'<span class="{MATH_CLASS} {MATH_DISPLAY_CLASS}">\\[{content}\\]</span>'
        )
    return f'<span class="{MATH_CLASS}">\\({content}\\)</span>'


def _render_math_block(self, tokens, idx, options, env):
    content = escapeHtml(tokens[idx].content)
    return f'<div class="{MATH_CLASS} {MATH_DISPLAY_CLASS}">\\[{content}\\]</div>\n'


def _render_math_open(self, tokens, idx, options, env):
    return _render_code(tokens[idx].content, "latex")


def _render_checkbox(self, tokens, idx, options, env):
    if tokens[idx].meta["checked"]:
        return '<span class="o_llm_md_checkbox o_llm_md_checked">☑</span> '
    return '<span class="o_llm_md_checkbox">☐</span> '


def _render_table_open(self, tokens, idx, options, env):
    return '<div class="o_llm_md_table" tabindex="0"><table>\n'


def _render_table_close(self, tokens, idx, options, env):
    return "</table></div>\n"


def _render_th_open(self, tokens, idx, options, env):
    tokens[idx].attrSet("scope", "col")
    return self.renderToken(tokens, idx, options, env)


def _footnote_number(token):
    return int(token.meta["id"]) + 1


def _render_footnote_ref(self, tokens, idx, options, env):
    number = _footnote_number(tokens[idx])
    return (
        f'<sup class="o_llm_md_footnote_ref" data-id="fnref{number}">'
        f'<a href="#fn{number}">{number}</a></sup>'
    )


def _render_footnote_block_open(self, tokens, idx, options, env):
    return '<section class="o_llm_md_footnotes"><hr><ol>\n'


def _render_footnote_block_close(self, tokens, idx, options, env):
    return "</ol></section>\n"


def _render_footnote_open(self, tokens, idx, options, env):
    return f'<li data-id="fn{_footnote_number(tokens[idx])}">'


def _render_footnote_close(self, tokens, idx, options, env):
    return "</li>\n"


def _render_footnote_anchor(self, tokens, idx, options, env):
    # One way back is enough when a note is referenced several times.
    if tokens[idx].meta.get("subId", 0) > 0:
        return ""
    number = _footnote_number(tokens[idx])
    return f' <a class="o_llm_md_footnote_back" href="#fnref{number}">↩\ufe0e</a>'


def _render_literal(self, tokens, idx, options, env):
    return escapeHtml(tokens[idx].content)


HTML_RULES = {
    "link_open": _render_link_open,
    "image": _render_image,
    "fence": _render_fence,
    "code_block": _render_code_block,
    "math_inline": _render_math_inline,
    "math_block": _render_math_block,
    "math_open": _render_math_open,
    "task_checkbox": _render_checkbox,
    "table_open": _render_table_open,
    "table_close": _render_table_close,
    "th_open": _render_th_open,
    "footnote_ref": _render_footnote_ref,
    "footnote_block_open": _render_footnote_block_open,
    "footnote_block_close": _render_footnote_block_close,
    "footnote_open": _render_footnote_open,
    "footnote_close": _render_footnote_close,
    "footnote_anchor": _render_footnote_anchor,
    "literal_token": _render_literal,
}


@lru_cache(maxsize=1)
def _parser():
    # `breaks`: like GitHub comments, a single newline is kept as a line break.
    md = MarkdownIt(
        "commonmark", {"html": False, "breaks": True, "maxNesting": 100}
    ).enable(["table", "strikethrough"])
    md.use(footnote_plugin, inline=False)
    normalize_link = md.normalizeLink

    def safe_link(url):
        url = normalize_link(url)
        return url if _validate_link(url) else ""

    md.normalizeLink = safe_link
    md.validateLink = lambda url: not url or _validate_link(url)

    md.inline.ruler.before("escape", "llm_math", _math_rule)
    md.inline.ruler.before("link", "llm_literal_token", _literal_token_rule)
    md.inline.ruler.before("autolink", "llm_bare_url", _bare_url_rule)
    md.inline.ruler.after("llm_bare_url", "llm_emoji", _emoji_rule)
    md.inline.ruler.after("autolink", "llm_inline_tag", _inline_tag_rule)
    interrupts = {"alt": ["paragraph", "blockquote", "list"]}
    md.block.ruler.before("fence", "llm_math_block", _math_block_rule, interrupts)
    md.block.ruler.before("fence", "llm_details", _details_rule, interrupts)
    md.core.ruler.after("normalize", "llm_prepare_source", _prepare_source_rule)
    md.core.ruler.after("inline", "llm_task_list", _task_list_rule)
    md.core.ruler.push("llm_closed_fence", _closed_fence_rule)
    for name, rule in HTML_RULES.items():
        md.add_render_rule(name, rule)
    return md


def markdown_to_html(source):
    """Render Markdown to the HTML stored in ``mail.message.body``."""
    source = str(source or "")
    if not source.strip():
        return Markup("")
    html = _parser().render(source, {}).replace(PIPE_PLACEHOLDER, "|")
    # The parser escaped everything that is not one of its own tags.
    return Markup(f'<div class="{BODY_CLASS}">{html.strip()}</div>')  # nosec


def stabilize_partial(source):
    """Avoid showing a table as pipe text while its first lines arrive."""
    head, newline, last = source.rpartition("\n")
    if not TABLE_ROW_RE.match(last) and not PARTIAL_DELIMITER_RE.match(last):
        return source
    previous = head.rpartition("\n")[2] if newline else ""
    if "|" in last and not PARTIAL_DELIMITER_RE.match(last):
        # A first row alone may still become a table header.
        return source if "|" in previous else head
    if newline and TABLE_ROW_RE.match(previous) and "|" in previous.strip()[1:]:
        before = head.rpartition("\n")[0].rpartition("\n")[2]
        if "|" not in before:
            cells = _split_row(previous)
            return f"{head}\n|{'---|' * len(cells)}"
    return source


def _split_row(row):
    row = LITERAL_TOKEN_RE.sub("x", row.strip())
    row = re.sub(r"\\\|", "", row)
    return row.strip("|").split("|")


class StreamThrottle:
    """Limit how often a growing answer is parsed, stored and sent.

    Short answers render on every chunk. Longer ones wait at least
    ``STREAM_MIN_INTERVAL`` and four times the last rendering time, so the
    total work stays proportional to the stream duration.
    """

    def __init__(self):
        self._next = 0.0
        self._started = 0.0

    def due(self, length):
        now = time.monotonic()
        if length > STREAM_ALWAYS_RENDER and now < self._next:
            return False
        self._started = now
        return True

    def done(self):
        now = time.monotonic()
        self._next = now + max(STREAM_MIN_INTERVAL, 4 * (now - self._started))


# ---------------------------------------------------------------------------
# Plain text output
# ---------------------------------------------------------------------------


def _inline_text(tokens):
    parts = []
    links = []
    for token in tokens or []:
        kind = token.type
        if kind == "text":
            parts.append(HTML_TAG_RE.sub("", token.content))
        elif kind in ("code_inline", "math_inline"):
            parts.append(token.content)
        elif kind in ("softbreak", "hardbreak"):
            parts.append("\n")
        elif kind == "image":
            src = str(token.attrGet("src") or "")
            alt = _inline_text(token.children)
            parts.append(
                f"{alt} ({src})".strip() if EXTERNAL_RE.match(src) else alt
            )
        elif kind == "task_checkbox":
            parts.append("☑ " if token.meta["checked"] else "☐ ")
        elif kind == "literal_token":
            label = token.content[2:-2].partition(PIPE_PLACEHOLDER)[2]
            parts.append(label.strip())
        elif kind == "footnote_ref":
            parts.append(f"[{_footnote_number(token)}]")
        elif kind == "link_open":
            links.append((len(parts), str(token.attrGet("href") or "")))
        elif kind == "link_close" and links:
            start, href = links.pop()
            label = "".join(parts[start:])
            target = re.sub(r"^(?:mailto|tel):", "", href)
            if SAFE_SCHEME_RE.match(href) and label.strip() not in (href, target):
                parts.append(f" ({target})")
    return "".join(parts)


def _table_text(rows):
    header, body = rows[0], rows[1:]
    if not body:
        return "\n".join(filter(None, header))
    if len(header) == 2:
        return "\n".join(
            ": ".join(filter(None, (cell.rstrip(" :") for cell in row)))
            for row in body
        )
    records = []
    for row in body:
        lines = [
            f"{label}: {value}" if label else value
            for label, value in zip(header, row)
            if value
        ]
        records.append("\n".join(lines))
    return "\n\n".join(records)


def markdown_to_text(source, diagram_label="[diagram]"):
    """Readable text for SMS and other channels without rich formatting.

    Tables become ``label: value`` lines; markers, HTML and diagrams are not
    written.
    """
    tokens = _parser().parse(str(source or ""), {})
    blocks = []  # (text, tight)
    lists = []
    prefix = ""
    rows = None

    def add(text, tight=False):
        nonlocal prefix
        text = text.strip("\n")
        if not text.strip() and not prefix:
            return
        indent = "  " * max(len(lists) - 1, 0)
        hang = indent + " " * len(prefix) if lists else ""
        lead = indent + prefix if prefix else hang
        lines = text.split("\n")
        blocks.append(
            ("\n".join([lead + lines[0], *(hang + line for line in lines[1:])]), tight)
        )
        prefix = ""

    for token in tokens:
        kind = token.type
        if kind in ("bullet_list_open", "ordered_list_open"):
            start = token.attrGet("start")
            lists.append(
                None if kind.startswith("bullet") else int(start if start else 1)
            )
        elif kind in ("bullet_list_close", "ordered_list_close"):
            lists.pop()
        elif kind == "list_item_open":
            if lists[-1] is None:
                prefix = "- "
            else:
                prefix = f"{lists[-1]}. "
                lists[-1] += 1
        elif kind == "footnote_open":
            prefix = f"[{_footnote_number(token)}] "
        elif kind == "table_open":
            rows = []
        elif kind == "tr_open":
            rows.append([])
        elif kind == "table_close":
            add(_table_text(rows))
            rows = None
        elif kind == "inline":
            text = _inline_text(token.children)
            if rows is not None:
                rows[-1].append(" ".join(text.split()))
            else:
                add(text, tight=bool(lists))
        elif kind == "fence":
            language = (token.info or "").strip().lower()
            add(diagram_label if language.startswith("mermaid") else token.content)
        elif kind in ("code_block", "math_block", "math_open"):
            add(token.content)

    text = ""
    previous_tight = False
    for block, tight in blocks:
        if text:
            text += "\n" if tight and previous_tight else "\n\n"
        text += block
        previous_tight = tight
    return re.sub(r"\n{3,}", "\n\n", text.replace(PIPE_PLACEHOLDER, "|")).strip()
