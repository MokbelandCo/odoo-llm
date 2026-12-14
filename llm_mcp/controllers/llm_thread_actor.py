from odoo import http
from odoo.http import request

from odoo.addons.llm_thread.controllers.main import LLMThreadController

from ..models.llm_mcp_security import ACTOR_CONTEXT_KEY, sign_actor


class LLMThreadMCPActorController(LLMThreadController):
    """Carry the chat user into streamed generation as a signed actor.

    The response streams after the HTTP request is unbound, so per-user MCP
    connections could not otherwise prove who started the chat.
    """

    @http.route()
    def llm_thread_generate(
        self, thread_id, message=None, attachment_ids=None, **kwargs
    ):
        if request.session.uid and not request.env.user.share:
            request.update_context(
                **{ACTOR_CONTEXT_KEY: sign_actor(request.env, request.session.uid)}
            )
        return super().llm_thread_generate(
            thread_id, message=message, attachment_ids=attachment_ids, **kwargs
        )
