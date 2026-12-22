"""Read-time recovery of assistant messages stored before ``markdown_render``.

Older rows hold markdown2 output without tables, with emoji turned into
shortcodes, or HTML escaped by ``message_post``. The original Markdown is gone,
so this rebuilds what the stored HTML still shows and never writes it back.
Anything that is not clearly one of those cases is returned as it is.
"""

import html
import re

from lxml import etree
from lxml import html as lxml_html
from markupsafe import Markup

from odoo.tools import html_sanitize

from .markdown_render import (
    BODY_CLASS,
    emoji_for_alias,
    markdown_to_html,
    replace_emoji,
)

ESCAPED_HTML_RE = re.compile(
    r"^\s*(?:<p>)?\s*&lt;(?:p|h[1-6]|ul|ol|pre|blockquote|table|div|hr)\b[^<]*?&gt;"
)
OTHER_TAG_RE = re.compile(r"<(?!/?(?:p|br)\b)[a-zA-Z/]")
TABLE_DELIMITER = r"\|?[ \t]*:?-{2,}:?[ \t]*(?:\|[ \t]*:?-{2,}:?[ \t]*)*\|?"
TABLE_RE = re.compile(
    rf"^[^\n]*\|[^\n]*\n[ \t]*(?=[^\n]*\|){TABLE_DELIMITER}[ \t]*(?:\n|$)", re.MULTILINE
)
RAW_MARKDOWN_RE = re.compile(
    r"^#{1,6} \S|^(?:```|~~~)|^ {0,3}(?:[-*+]|1[.)]) \S|\*\*\S[^*\n]*\*\*", re.MULTILINE
)
SHORTCODE_HINT_RE = re.compile(r":[a-z0-9_+\-]+(?:</?em>|:)")
SHORTCODE_START_RE = re.compile(r":[a-z0-9_]+$")
SHORTCODE_END_RE = re.compile(r"^[a-z0-9_]*:")

INLINE_MARKERS = {"strong": "**", "b": "**", "em": "*", "i": "*", "code": "`"}
LITERAL_TAGS = ("pre", "code", "kbd", "samp")


def recover_legacy_body(body):
    """Return a readable version of a legacy body, or ``body`` itself."""
    source = str(body or "")
    if not source or BODY_CLASS in source:
        return body
    changed = False
    if ESCAPED_HTML_RE.match(source) and not OTHER_TAG_RE.search(source):
        source = str(html_sanitize(html.unescape(re.sub(r"</?p>|<br\s*/?>", "", source))))
        changed = True
    if not (
        "|" in source
        or SHORTCODE_HINT_RE.search(source)
        or (not OTHER_TAG_RE.search(source) and RAW_MARKDOWN_RE.search(_text(source)))
    ):
        return _wrap(source) if changed else body

    if not OTHER_TAG_RE.search(source):
        text = _text(source)
        if RAW_MARKDOWN_RE.search(text) or TABLE_RE.search(text):
            return markdown_to_html(text)

    root = lxml_html.fragment_fromstring(source, create_parent="div")
    for paragraph in list(root.iter("p")):
        changed |= _recover_table(paragraph)
    changed |= _recover_shortcodes(root)
    if not changed:
        return body
    return _wrap(_inner_html(root))


def _wrap(content):
    return Markup('<div class="%s">%s</div>') % (BODY_CLASS, Markup(content))


def _inner_html(root):
    markup = etree.tostring(root, encoding="unicode", method="html", with_tail=False)
    return markup[markup.index(">") + 1 : markup.rindex("</")]


def _text(source):
    """Text of a body made only of paragraphs and line breaks."""
    text = re.sub(r"<br\s*/?>\n?", "\n", source)
    text = re.sub(r"</p>\s*", "\n\n", text)
    return html.unescape(re.sub(r"<p\b[^>]*>", "", text)).replace("\xa0", " ").strip()


def _recover_table(paragraph):
    if "|" not in paragraph.text_content():
        return False
    markdown = _inline_markdown(paragraph).strip()
    if not TABLE_RE.search(markdown):
        return False
    rendered = lxml_html.fragment_fromstring(str(markdown_to_html(markdown)))
    if rendered.find(".//table") is None:
        return False
    parent = paragraph.getparent()
    position = parent.index(paragraph)
    children = list(rendered)
    children[-1].tail = paragraph.tail
    parent.remove(paragraph)
    for offset, child in enumerate(children):
        parent.insert(position + offset, child)
    return True


def _inline_markdown(element):
    parts = [_escape(element.text)]
    for child in element:
        if child.tag == "br":
            parts.append("" if (child.tail or "").startswith("\n") else "\n")
        elif child.tag == "code":
            parts.append(f"`{child.text_content()}`")
        elif child.tag == "a" and child.get("href"):
            parts.append(f"[{_inline_markdown(child)}](<{child.get('href')}>)")
        else:
            marker = INLINE_MARKERS.get(child.tag, "")
            parts.append(f"{marker}{_inline_markdown(child)}{marker}")
        parts.append(_escape(child.tail))
    return "".join(parts)


def _escape(text):
    return re.sub(r"([*`<])", r"\\\1", (text or "").replace("\xa0", " "))


def _recover_shortcodes(root):
    changed = False
    # Underscores of a shortcode were read as emphasis: `:a<em>b</em>c:`.
    for em in list(root.iter("em")):
        if len(em) or any(node.tag in LITERAL_TAGS for node in em.iterancestors()):
            continue
        previous = em.getprevious()
        parent = em.getparent()
        before = (parent.text if previous is None else previous.tail) or ""
        start = SHORTCODE_START_RE.search(before)
        end = SHORTCODE_END_RE.match(em.tail or "")
        if not start or not end:
            continue
        alias = f"{start.group()}_{em.text or ''}_{end.group()}"
        symbol = emoji_for_alias(alias.strip(":"))
        if not symbol:
            continue
        text = before[: start.start()] + symbol + em.tail[end.end() :]
        parent.remove(em)
        if previous is None:
            parent.text = text
        else:
            previous.tail = text
        changed = True
    for node in root.iter():
        if not isinstance(node.tag, str):
            continue
        literal = node.tag in LITERAL_TAGS or any(
            ancestor.tag in LITERAL_TAGS for ancestor in node.iterancestors()
        )
        if node.text and not literal:
            text = replace_emoji(node.text)
            changed |= text != node.text
            node.text = text
        if node.tail and node is not root:
            if any(ancestor.tag in LITERAL_TAGS for ancestor in node.iterancestors()):
                continue
            text = replace_emoji(node.tail)
            changed |= text != node.tail
            node.tail = text
    return changed
