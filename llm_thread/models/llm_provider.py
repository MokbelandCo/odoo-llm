from odoo import models

from .. import record_links

RECORD_LINK_INSTRUCTION = (
    "Odoo record links: a tool result may contain a record reference with a "
    '"link_token" such as [[odoo-ref:AbCdEf123456]]. When your reply mentions '
    "that record, copy its link_token exactly where the link should appear. "
    "You may add link text after a vertical bar, for example "
    "[[odoo-ref:AbCdEf123456|Click here]]. Only use link_token values that "
    "appear in tool results of this conversation; never invent, guess or "
    "change them. Never write HTML, JavaScript or URLs to link Odoo records, "
    "and never put link tokens inside code blocks or inline code; the chat "
    "turns the token into the link."
)


# Set to "plain" by conversations delivered outside the web client.
OUTPUT_FORMAT_KEY = "llm_output_format"

MARKDOWN_INSTRUCTION = (
    "Formatting: the chat renders GitHub Flavored Markdown. Supported: headings, "
    "bold, italic, strikethrough, nested lists, task lists, quotes, tables written "
    "as pipe tables with a delimiter row, links, footnotes, inline code and fenced "
    "code with a language, <u>, <sub>, <sup>, <mark>, <kbd>, <details> with "
    "<summary>, and emoji. Math: $...$ or \\(...\\) inline, $$...$$ or \\[...\\] on "
    "its own lines. Images only show from this Odoo server (/web/image/...). Other "
    "HTML is shown as text. Use a table only for data with several columns."
)
DIAGRAM_INSTRUCTION = (
    "Diagrams: a fenced code block with the language mermaid is drawn as a "
    "diagram. Do not use %%{init}%% directives, click handlers, links or HTML "
    "labels in it."
)
PLAIN_TEXT_INSTRUCTION = (
    "Formatting: this conversation is delivered as plain text. Do not use "
    "Markdown, tables, HTML, formulas or diagrams. Write short sentences or "
    "one item per line."
)


class LLMProvider(models.Model):
    _inherit = "llm.provider"

    def _prepare_prepend_messages(self, prepend_messages, tools):
        """Tell the model what the surface showing its answer can display.

        Only requests started by the chat UI endpoint carry
        ``record_links.CONTEXT_KEY``; other callers of ``chat()`` (MCP,
        automation, prompt tests) never get these instructions.
        """
        prepend_messages = super()._prepare_prepend_messages(prepend_messages, tools)
        for instruction in self._get_output_instructions(tools):
            prepend_messages = self._append_system_instruction(
                prepend_messages, instruction
            )
        return prepend_messages

    def _get_output_instructions(self, tools):
        if self.env.context.get(OUTPUT_FORMAT_KEY) == "plain":
            return [PLAIN_TEXT_INSTRUCTION]
        if not self.env.context.get(record_links.CONTEXT_KEY):
            return []
        instructions = [MARKDOWN_INSTRUCTION]
        if self.env["llm.thread"]._llm_diagrams_available():
            instructions.append(DIAGRAM_INSTRUCTION)
        if tools:
            instructions.append(self._get_record_link_instruction())
        return instructions

    def _get_record_link_instruction(self):
        return RECORD_LINK_INSTRUCTION
