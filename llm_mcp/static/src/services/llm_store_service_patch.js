/** @odoo-module **/

import { llmStoreService } from "@llm_thread/services/llm_store_service";
import { patch } from "@web/core/utils/patch";

patch(llmStoreService, {
  start(env, services) {
    const llmStore = super.start(env, services);
    const originalHandleStreamMessage = llmStore.handleStreamMessage;
    const { bus_service: busService, action: actionService, notification } = services;

    const handleBusResolved = (payload) => {
      if (!payload) {
        return;
      }
      if (payload.message) {
        llmStore.insertMailMessage(payload.message);
      }
      if (
        payload.thread_id &&
        payload.thread_ready &&
        !llmStore.isStreamingThread(payload.thread_id)
      ) {
        llmStore.startLLMStreaming(payload.thread_id, null);
      }
    };

    if (busService && typeof busService.subscribe === "function") {
      busService.subscribe("llm_mcp/connection_resolved", handleBusResolved);
      busService.subscribe("llm_mcp/install_resolved", handleBusResolved);
    }

    Object.assign(llmStore, {
      handleStreamMessage(threadId, data) {
        if (
          data?.type === "mcp_connection_required" ||
          data?.type === "mcp_install_confirmation_required"
        ) {
          // The suspended tool message has already been inserted via message_create.
          return;
        }
        originalHandleStreamMessage.call(this, threadId, data);
      },

      async mcpConnectRequest(token) {
        const response = await env.services.rpc("/llm_mcp/connection_request/connect", {
          token,
        });
        if (response?.status === "redirect" && response.url) {
          const popup = window.open(
            response.url,
            "llm_mcp_oauth_connect",
            "width=620,height=720,noopener"
          );
          if (!popup) {
            window.location.href = response.url;
          }
        } else if (response?.status === "bearer_wizard" && response.action && actionService) {
          await actionService.doAction(response.action);
        }
        return response;
      },

      async mcpDenyConnectionRequest(threadId, token) {
        const response = await env.services.rpc("/llm_mcp/connection_request/deny", {
          token,
        });
        if (response?.message) {
          this.insertMailMessage(response.message);
        }
        if (response?.thread_ready && !this.isStreamingThread(threadId)) {
          this.startLLMStreaming(threadId, null);
        }
        return response;
      },

      async mcpConfirmInstallRequest(threadId, token) {
        const response = await env.services.rpc("/llm_mcp/install_request/confirm", {
          token,
        });
        if (response?.message) {
          this.insertMailMessage(response.message);
        }
        if (response?.status === "failed" && response?.error && notification) {
          notification.add(response.error, { type: "danger" });
        }
        if (response?.thread_ready && !this.isStreamingThread(threadId)) {
          this.startLLMStreaming(threadId, null);
        }
        return response;
      },

      async mcpDenyInstallRequest(threadId, token) {
        const response = await env.services.rpc("/llm_mcp/install_request/deny", {
          token,
        });
        if (response?.message) {
          this.insertMailMessage(response.message);
        }
        if (response?.thread_ready && !this.isStreamingThread(threadId)) {
          this.startLLMStreaming(threadId, null);
        }
        return response;
      },
    });

    return llmStore;
  },
});
