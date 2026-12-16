from markupsafe import Markup

from odoo import _, http
from odoo.http import request


class LLMMCPClientOAuthController(http.Controller):
    @http.route(
        "/mcp/client/oauth/callback",
        type="http",
        auth="user",
        methods=["GET"],
        csrf=False,
        readonly=False,
    )
    def oauth_callback(self, **kwargs):
        result = request.env["llm.mcp.server"]._oauth_callback(kwargs, request.session)
        if result["status"] == "connected":
            if result.get("from_chat"):
                body = Markup(
                    "<!DOCTYPE html><html><head><meta charset='utf-8'/>"
                    "<title>%(title)s</title></head><body style='font-family:sans-serif;"
                    "max-width:40em;margin:4em auto'><h1>%(title)s</h1>"
                    "<p>%(message)s</p><p><a href='%(link)s'>%(back)s</a></p>"
                    "<script>if(window.opener){window.close();}</script></body></html>"
                ) % {
                    "title": _("MCP plugin connected"),
                    "message": _("Your account is connected. You may return to your chat."),
                    "link": result["redirect"],
                    "back": _("Return to chat"),
                }
                return request.make_response(
                    body,
                    headers=[
                        ("Content-Type", "text/html; charset=utf-8"),
                        ("Cache-Control", "no-store"),
                    ],
                )
            return request.redirect(result["redirect"])
        body = Markup(
            "<!DOCTYPE html><html><head><meta charset='utf-8'/>"
            "<title>%(title)s</title></head><body style='font-family:sans-serif;"
            "max-width:40em;margin:4em auto'><h1>%(title)s</h1><p>%(message)s</p>"
            "<p><a href='%(link)s'>%(back)s</a></p></body></html>"
        ) % {
            "title": _("MCP connection not completed"),
            "message": result["message"],
            "link": result["redirect"],
            "back": _("Back to Odoo"),
        }
        return request.make_response(
            body,
            headers=[
                ("Content-Type", "text/html; charset=utf-8"),
                ("Cache-Control", "no-store"),
            ],
            status=400,
        )
