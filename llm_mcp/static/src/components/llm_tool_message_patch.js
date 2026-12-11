/** @odoo-module **/

import { _t } from "@web/core/l10n/translation";
import { LLMToolMessage } from "@llm_thread/components/llm_tool_message/llm_tool_message";
import { patch } from "@web/core/utils/patch";
import { useService } from "@web/core/utils/hooks";
import { useState } from "@odoo/owl";

patch(LLMToolMessage.prototype, {
  setup() {
    super.setup(...arguments);
    this.mcpLlmStore = useService("llm.store");
    this.mcpCardState = useState({ busy: false, error: "" });
  },

  get mcpConnectionRequest() {
    return this.toolData.mcp_connection_request || null;
  },

  get isMcpConnectionPending() {
    return (
      Boolean(this.mcpConnectionRequest) &&
      this.status === "mcp_auth_pending" &&
      ["pending", "authorizing"].includes(this.mcpConnectionRequest.state)
    );
  },

  get mcpInstallRequest() {
    return this.toolData.mcp_install_request || null;
  },

  get isMcpInstallPending() {
    return (
      Boolean(this.mcpInstallRequest) &&
      this.status === "mcp_install_pending" &&
      this.mcpInstallRequest.state === "pending"
    );
  },

  get mcpThreadId() {
    return this.props.message.res_id;
  },

  async onClickMcpConnect() {
    const token = this.mcpConnectionRequest?.token;
    if (!token || this.mcpCardState.busy) {
      return;
    }
    this.mcpCardState.busy = true;
    this.mcpCardState.error = "";
    try {
      await this.mcpLlmStore.mcpConnectRequest(token);
    } catch (error) {
      this.mcpCardState.error =
        error?.data?.message || error?.message || _t("Could not start MCP connection.");
    } finally {
      this.mcpCardState.busy = false;
    }
  },

  async onClickMcpDenyConnection() {
    const token = this.mcpConnectionRequest?.token;
    if (!token || this.mcpCardState.busy) {
      return;
    }
    this.mcpCardState.busy = true;
    this.mcpCardState.error = "";
    try {
      await this.mcpLlmStore.mcpDenyConnectionRequest(this.mcpThreadId, token);
    } catch (error) {
      this.mcpCardState.error =
        error?.data?.message || error?.message || _t("Could not decline MCP connection.");
    } finally {
      this.mcpCardState.busy = false;
    }
  },

  async onClickMcpConfirmInstall() {
    const token = this.mcpInstallRequest?.token;
    if (!token || this.mcpCardState.busy) {
      return;
    }
    this.mcpCardState.busy = true;
    this.mcpCardState.error = "";
    try {
      await this.mcpLlmStore.mcpConfirmInstallRequest(this.mcpThreadId, token);
    } catch (error) {
      this.mcpCardState.error =
        error?.data?.message || error?.message || _t("Could not install MCP plugin.");
    } finally {
      this.mcpCardState.busy = false;
    }
  },

  async onClickMcpDenyInstall() {
    const token = this.mcpInstallRequest?.token;
    if (!token || this.mcpCardState.busy) {
      return;
    }
    this.mcpCardState.busy = true;
    this.mcpCardState.error = "";
    try {
      await this.mcpLlmStore.mcpDenyInstallRequest(this.mcpThreadId, token);
    } catch (error) {
      this.mcpCardState.error =
        error?.data?.message || error?.message || _t("Could not decline MCP installation.");
    } finally {
      this.mcpCardState.busy = false;
    }
  },
});
