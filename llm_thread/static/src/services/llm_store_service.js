/** @odoo-module **/

import { browser } from "@web/core/browser/browser";
import { _t } from "@web/core/l10n/translation";
import { Deferred } from "@web/core/utils/concurrency";
import { reactive } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { escape } from "@web/core/utils/strings";

const CHUNK_INTERVAL = 80;

/**
 * LLM Store Service - Integrates with existing mail.store
 * Provides LLM-specific functionality without breaking mail components
 */
export const llmStoreService = {
  dependencies: [
    "orm",
    "bus_service",
    "mail.store",
    "mail.thread",
    "mail.message",
    "mail.messaging",
    "notification",
    "company",
  ],

  start(
    env,
    {
      orm,
      bus_service,
      "mail.store": mailStore,
      "mail.thread": threadService,
      "mail.message": messageService,
      "mail.messaging": messaging,
      notification,
      company,
    }
  ) {
    const llmStore = reactive({
      // NOTE: Threads are now loaded via standard mail.store, no need for separate Map
      // Map<id, LLMModel>
      llmModels: new Map(),
      // Map<id, LLMProvider>
      llmProviders: new Map(),
      // Map<id, LLMTool>
      llmTools: new Map(),
      // Set<threadId> currently streaming
      streamingThreads: new Set(),
      // Map<threadId, { timer, message }>: last chunk shown, newest chunk waiting
      _chunkWindows: new Map(),
      // Map<threadId, Message>: sent text shown before the server confirms it
      _pendingUserMessages: new Map(),
      // Map<threadId, EventSource>
      eventSources: new Map(),
      // Resolves when LLM data is loaded
      isReady: new Deferred(),
      // Pending AI chat open from client action (bypasses unreliable bus)
      // { threadId, model, resId, autoGenerate }
      pendingOpenInChatter: null,

      // Computed properties - using mailStore as source of truth
      get activeLLMThread() {
        // Check if current active thread in mail.store is an LLM thread
        const activeThread = mailStore.discuss?.thread;
        return activeThread?.model === "llm.thread" ? activeThread : null;
      },

      get isLLMThread() {
        return this.activeLLMThread !== null;
      },

      get llmThreadList() {
        // Get all LLM threads from mailStore
        const allThreads = Object.values(mailStore.Thread.records || {});
        return allThreads
          .filter((thread) => thread.model === "llm.thread")
          .sort(
            (a, b) => new Date(b.write_date || 0) - new Date(a.write_date || 0)
          );
      },

      _many2oneValue(value) {
        if (!value) {
          return false;
        }
        if (Array.isArray(value)) {
          return { id: value[0], name: value[1] };
        }
        if (typeof value === "object" && value.id) {
          return value;
        }
        return { id: value };
      },

      _isChatCapableModel(model) {
        return ["chat", "multimodal"].includes(model?.model_use);
      },

      _modelProviderId(model) {
        return this._many2oneValue(model?.provider_id)?.id;
      },

      formatLLMThread(record) {
        const toolIds = (record.tool_ids || []).map((tool) => {
          if (typeof tool === "object" && tool.id) {
            return tool;
          }
          return { id: tool };
        });
        return {
          id: record.id,
          model: "llm.thread",
          name: record.name,
          write_date: record.write_date,
          type: "llm_chat",
          res_model: record.model || record.res_model || false,
          res_id: record.res_id || false,
          provider_id: this._many2oneValue(record.provider_id),
          model_id: this._many2oneValue(record.model_id),
          tool_ids: toolIds,
          assistant_id: this._many2oneValue(record.assistant_id),
          prompt_id: this._many2oneValue(record.prompt_id),
        };
      },

      insertLLMThread(record) {
        return mailStore.Thread.insert(this.formatLLMThread(record));
      },

      async loadUserThreads() {
        try {
          const records = await orm.searchRead(
            "llm.thread",
            [["active", "=", true]],
            [
              "id",
              "name",
              "write_date",
              "model",
              "res_id",
              "provider_id",
              "model_id",
              "tool_ids",
            ]
          );
          records.forEach((record) => this.insertLLMThread(record));
        } catch (error) {
          console.warn("Could not load LLM threads:", error.message);
        }
      },

      async refreshThreadRecord(thread, fields) {
        if (!thread?.id) {
          return;
        }
        const requested = fields?.length
          ? fields
          : [
              "name",
              "write_date",
              "model",
              "res_id",
              "provider_id",
              "model_id",
              "tool_ids",
            ];
        const [data] = await orm.read("llm.thread", [thread.id], requested);
        if (!data) {
          return;
        }
        Object.assign(thread, this.formatLLMThread({ ...thread, ...data }));
      },

      insertMailMessage(messageData) {
        if (!messageData || typeof messageData !== "object") {
          return null;
        }
        const { _store_data: _ignoredStoreData, ...messageValues } = messageData;
        return mailStore.Message.insert(messageValues, { html: true });
      },

      _reconcileThreadMessages(threadId) {
        const thread = mailStore.Thread.get({
          model: "llm.thread",
          id: threadId,
        });
        if (thread && typeof thread.fetchMessages === "function") {
          thread.fetchMessages().catch((error) => {
            console.warn(`Failed to reconcile messages for thread ${threadId}:`, error);
          });
        }
      },

      async ensureThreadLoaded(threadId) {
        let thread = mailStore.Thread.get({
          model: "llm.thread",
          id: threadId,
        });
        if (thread) {
          return thread;
        }
        try {
          const [record] = await orm.searchRead(
            "llm.thread",
            [["id", "=", threadId]],
            [
              "id",
              "name",
              "write_date",
              "model",
              "res_id",
              "provider_id",
              "model_id",
              "tool_ids",
            ]
          );
          if (record) {
            thread = this.insertLLMThread(record);
          }
        } catch (error) {
          console.warn(`Thread ${threadId} not found in mailStore:`, error);
        }
        return thread || null;
      },

      /**
       * Show a message at once. The confirmation travels on the answer stream,
       * which a proxy may hold back until the model has finished.
       */
      showPendingUserMessage(threadId, content, attachments = [], values = {}) {
        this.removePendingUserMessage(threadId);
        const thread = mailStore.Thread.get({ model: "llm.thread", id: threadId });
        if (!thread) {
          return;
        }
        const message = mailStore.Message.insert(
          {
            id: messageService.getNextTemporaryId(),
            attachments,
            author: mailStore.self,
            body: escape(content).replace(/\n/g, "<br>"),
            llm_role: "user",
            model: "llm.thread",
            res_id: threadId,
            ...values,
          },
          { html: true }
        );
        this._pendingUserMessages.set(threadId, message);
        thread.messages.push(message);
      },

      removePendingUserMessage(threadId) {
        const message = this._pendingUserMessages.get(threadId);
        this._pendingUserMessages.delete(threadId);
        if (message) {
          // Deleting the record would empty it while its component can still render.
          mailStore.Thread.get({ model: "llm.thread", id: threadId })?.messages.delete(message);
        }
      },

      /** The saved copy can also arrive by a refetch, before the confirmation. */
      replacePendingBySavedMessage(thread) {
        const pending = this._pendingUserMessages.get(thread.id);
        const isSaved =
          pending &&
          thread.messages.some(
            (message) =>
              Number.isInteger(message.id) &&
              message.id > pending.id &&
              message.llm_role === "user" &&
              message.author?.id === pending.author?.id
          );
        if (isSaved) {
          this.removePendingUserMessage(thread.id);
          this.eventSources.get(thread.id)?._llmSettlePost?.({ posted: true });
          this._settleUserPostAck(thread.id, { posted: true });
        }
      },

      /** After a stop or a lost connection only the server knows if it was saved. */
      async isPendingUserMessageSaved(threadId) {
        const thread = mailStore.Thread.get({ model: "llm.thread", id: threadId });
        if (!thread || !this._pendingUserMessages.has(threadId)) {
          return false;
        }
        const { hasLoadingFailed } = thread;
        await threadService.fetchNewMessages(thread);
        thread.hasLoadingFailed = hasLoadingFailed;
        return !this._pendingUserMessages.has(threadId);
      },

      _settleUserPostAck(threadId, result) {
        const pending = this._pendingUserPostAcks?.get(threadId);
        if (pending) {
          this._pendingUserPostAcks.delete(threadId);
          pending.resolve(result);
        }
      },

      async sendLLMMessage(threadId, content, attachmentIds = [], options = {}) {
        if (!threadId || (!content?.trim() && attachmentIds.length === 0)) {
          return { posted: false };
        }
        if (!this._pendingUserPostAcks) {
          this._pendingUserPostAcks = new Map();
        }
        // Close any previous stream before registering the new post ack
        this.stopStreaming(threadId);

        const ackPromise = new Promise((resolve) => {
          this._pendingUserPostAcks.set(threadId, { resolve });
        });

        try {
          const startResult = await this.startLLMStreaming(
            threadId,
            content,
            attachmentIds,
            options
          );
          if (startResult && typeof startResult.posted === "boolean") {
            this._settleUserPostAck(threadId, startResult);
            return startResult;
          }
          // If a subclass/patch overrode startLLMStreaming without returning an ack
          // (e.g. mh_llm_client_tools), wait for handleStreamMessage / stopStreaming.
          if (!this.eventSources.has(threadId) && this._pendingUserPostAcks.has(threadId)) {
            this._settleUserPostAck(threadId, { posted: false, error: "stream_not_started" });
          }
          return await ackPromise;
        } catch (error) {
          console.error("Error sending LLM message:", error);
          this._settleUserPostAck(threadId, {
            posted: false,
            error: error?.message || String(error),
          });
          notification.add(
            _t(
              "Could not send your message. Please check your connection and try again."
            ),
            { type: "danger" }
          );
          return { posted: false, error: error?.message || String(error) };
        }
      },

      generateStreamParams(threadId, message, attachmentIds = [], options = {}) {
        const params = new URLSearchParams({ thread_id: threadId });
        if (message) {
          params.set("message", message);
        }
        if (attachmentIds.length > 0) {
          params.set("attachment_ids", attachmentIds.join(","));
        }
        const companyIds = company.activeCompanyIds || [];
        if (companyIds.length) {
          params.set("allowed_company_ids", companyIds.join(","));
        }
        return params;
      },

      async startLLMStreaming(threadId, message, attachmentIds = [], options = {}) {
        this.stopStreaming(threadId);

        this.streamingThreads.add(threadId);
        const expectsUserPost = Boolean(message?.trim() || (attachmentIds && attachmentIds.length > 0));

        return new Promise((resolve) => {
          let settled = false;
          const settle = (value) => {
            if (!settled) {
              settled = true;
              resolve(value);
            }
          };

          try {
            const params = this.generateStreamParams(
              threadId,
              message,
              attachmentIds,
              options
            );
            const eventSource = new EventSource(`/llm/thread/generate?${params}`);
            eventSource._llmSettlePost = settle;

            this.eventSources.set(threadId, eventSource);

            eventSource.onmessage = (event) => {
              let data;
              try {
                data = JSON.parse(event.data);
              } catch (error) {
                console.error("Error parsing stream message:", error);
                this._reconcileThreadMessages(threadId);
                return;
              }
              try {
                this.handleStreamMessage(threadId, data);
              } catch (error) {
                console.error("Error handling stream message:", error);
                this._reconcileThreadMessages(threadId);
              }
              if (
                expectsUserPost &&
                data.type === "message_create" &&
                data.message?.llm_role === "user"
              ) {
                settle({ posted: true, message: data.message });
              } else if (data.type === "error") {
                settle({ posted: false, error: data.error || null });
              } else if (data.type === "done") {
                settle({ posted: !expectsUserPost });
              }
            };

            eventSource.onerror = (error) => {
              console.error("EventSource error:", error);
              settle({ posted: false, error: "connection_error" });
              this.stopStreaming(threadId);
              notification.add(
                _t(
                  "Lost connection to AI service. Please try sending your message again."
                ),
                {
                  type: "danger",
                }
              );
            };
          } catch (error) {
            console.error("Error starting stream:", error);
            settle({ posted: false, error: error?.message || String(error) });
            this.stopStreaming(threadId);
            notification.add(
              _t(
                "Could not start AI response. Please check your connection and try again."
              ),
              { type: "danger" }
            );
          }
        });
      },

      stopStreaming(threadId) {
        this._flushStreamedChunk(threadId);
        const eventSource = this.eventSources.get(threadId);
        if (eventSource) {
          if (typeof eventSource._llmSettlePost === "function") {
            eventSource._llmSettlePost({ posted: false, error: "stopped" });
          }
          eventSource.close();
          this.eventSources.delete(threadId);
          this._settleUserPostAck(threadId, { posted: false, error: "stopped" });
        }
        this.streamingThreads.delete(threadId);
      },

      _attachMessageToThread(threadId, message) {
        if (!message) {
          return;
        }
        // Add message to the correct thread's messages collection (not the active thread)
        const targetThread = mailStore.Thread.get({
          model: "llm.thread",
          id: threadId,
        });
        if (
          targetThread &&
          !targetThread.messages.some((m) => m.id === message.id)
        ) {
          targetThread.messages.push(message);
        }
      },

      _applyStreamedMessage(threadId, message) {
        let updatedMessage = null;
        try {
          updatedMessage = this.insertMailMessage(message);
        } catch (error) {
          console.error("Error updating streamed message:", error);
          this._reconcileThreadMessages(threadId);
        }
        this._attachMessageToThread(threadId, updatedMessage);
      },

      // Every chunk carries the whole message and re-renders the conversation,
      // so only the newest chunk of each interval is shown.
      _queueStreamedChunk(threadId, message) {
        const open = this._chunkWindows.get(threadId);
        if (open) {
          if (open.message && open.message.id !== message.id) {
            this._applyStreamedMessage(threadId, open.message);
          }
          open.message = message;
          return;
        }
        const chunkWindow = { message: null };
        chunkWindow.timer = browser.setTimeout(() => {
          this._chunkWindows.delete(threadId);
          if (chunkWindow.message) {
            this._queueStreamedChunk(threadId, chunkWindow.message);
          }
        }, CHUNK_INTERVAL);
        this._chunkWindows.set(threadId, chunkWindow);
        this._applyStreamedMessage(threadId, message);
      },

      _flushStreamedChunk(threadId) {
        const open = this._chunkWindows.get(threadId);
        if (!open) {
          return;
        }
        browser.clearTimeout(open.timer);
        this._chunkWindows.delete(threadId);
        if (open.message) {
          this._applyStreamedMessage(threadId, open.message);
        }
      },

      handleStreamMessage(threadId, data) {
        if (data.type === "message_chunk") {
          this._queueStreamedChunk(threadId, data.message);
          return;
        }
        this._flushStreamedChunk(threadId);
        switch (data.type) {
          case "message_create": {
            // Voice transcripts also arrive here, without a running stream.
            if (data.message?.llm_role === "user" && this.streamingThreads.has(threadId)) {
              this.removePendingUserMessage(threadId);
            }
            let createdMessage = null;
            try {
              createdMessage = this.insertMailMessage(data.message);
            } catch (error) {
              console.error("Error inserting streamed message:", error);
              this._reconcileThreadMessages(threadId);
            }
            if (data.message?.llm_role === "user") {
              this._settleUserPostAck(threadId, { posted: true, message: data.message });
            }
            this._attachMessageToThread(threadId, createdMessage);
            break;
          }

          case "message_update":
            this._applyStreamedMessage(threadId, data.message);
            break;

          case "error":
            console.error("Stream error:", data.error);
            this._settleUserPostAck(threadId, { posted: false, error: data.error || "stream_error" });
            this.stopStreaming(threadId);
            notification.add(data.error || _t("AI response error"), {
              type: "danger",
            });
            break;

          case "done":
            this._settleUserPostAck(threadId, { posted: false, error: "done_without_user_post" });
            this.stopStreaming(threadId);
            break;

          case "thread_title_updated":
            this.handleTitleUpdate(data);
            break;

          case "tool_called":
          case "tool_succeeded":
          case "tool_failed":
            // No-op: handled via message_update
            console.log("[LLM] no-op event:", data.type);
            break;

          default:
            console.warn("Unknown stream message type:", data.type);
            break;
        }
      },

      async loadLLMModels() {
        try {
          // Check if llm.model exists first - use correct field names
          const models = await orm.searchRead(
            "llm.model",
            [["active", "=", true]],
            ["id", "name", "provider_id", "default", "model_use"]
          );

          models.forEach((model) => {
            this.llmModels.set(model.id, model);
          });
        } catch (error) {
          console.warn(
            "LLM models not available - llm module may not be installed:",
            error.message
          );
          // Don't throw error, just log warning
        }
      },

      async loadLLMProviders() {
        try {
          // Check if llm.provider exists first - use correct field names
          const providers = await orm.searchRead(
            "llm.provider",
            [["active", "=", true]],
            ["id", "name", "service"]
          );

          providers.forEach((provider) => {
            this.llmProviders.set(provider.id, provider);
          });
        } catch (error) {
          console.warn(
            "LLM providers not available - llm module may not be installed:",
            error.message
          );
          // Don't throw error, just log warning
        }
      },

      async loadLLMTools() {
        // Optional tools only: Always Include tools are added by the server.
        const tools = await orm.searchRead(
          "llm.tool",
          [
            ["active", "=", true],
            ["always_include", "=", "no"],
          ],
          ["id", "name"]
        );

        tools.forEach((tool) => {
          this.llmTools.set(tool.id, tool);
        });
      },

      // Thread selection using standard Odoo patterns
      async selectThread(threadId) {
        try {
          // Ensure thread is loaded using standard fetchData
          const thread = await this.ensureThreadLoaded(threadId);
          if (!thread) {
            throw new Error("Thread not found or failed to load");
          }

          threadService.setDiscussThread(thread, false);
          return thread;
        } catch (error) {
          console.error("Error selecting thread:", error);
          notification.add(
            _t(
              "Could not load this conversation. It may have been deleted or you may not have access."
            ),
            { type: "danger" }
          );
          return null;
        }
      },

      // Create new thread with default provider and model
      async createNewThread({ recordModel, recordId, select = true } = {}) {
        await this.isReady;
        // Get first available provider and a chat-capable model
        const firstProvider = this.getFirstAvailableProvider();
        const firstModel = this.getFirstAvailableModel();

        // Check for null values and show notifications
        if (!firstProvider) {
          notification.add(
            _t(
              "No AI providers are configured. Please contact your administrator to set up an AI provider."
            ),
            { type: "danger" }
          );
          return;
        }

        if (!firstModel) {
          notification.add(
            _t(
              "No AI models are available. Please contact your administrator to configure AI models."
            ),
            { type: "danger" }
          );
          return;
        }

        // Create thread with auto-generated name
        const threadName = `Chat ${new Date().toLocaleString()}`;

        const threadData = {
          name: threadName,
          auto_name_pending: true,
          provider_id: firstProvider.id,
          model_id: firstModel.id,
        };

        // Auto-link to record if context provided (e.g., from chatter)
        if (recordModel && recordId) {
          threadData.model = recordModel;
          threadData.res_id = recordId;
        }

        const threadId = await orm.call("llm.thread", "create", [threadData]);
        const createdId = Array.isArray(threadId) ? threadId[0] : threadId;

        // Reload user threads and optionally select the new one
        await this.refreshThreadsAndSelect(createdId, { select });
        return createdId;
      },

      // Get first available provider
      getFirstAvailableProvider() {
        const providers = Array.from(this.llmProviders.values());
        return providers.length > 0 ? providers[0] : null;
      },

      // Get first chat/multimodal model (never embeddings)
      getFirstAvailableModel() {
        const chatModels = Array.from(this.llmModels.values()).filter((model) =>
          this._isChatCapableModel(model)
        );
        const provider = this.getFirstAvailableProvider();
        const forProvider = provider
          ? chatModels.filter(
              (model) => this._modelProviderId(model) === provider.id
            )
          : chatModels;
        const pool = forProvider.length ? forProvider : chatModels;
        return (
          pool.find((model) => model.default) ||
          pool.find((model) => model.model_use === "multimodal") ||
          pool[0] ||
          null
        );
      },

      // Refresh threads and optionally select specific thread
      async refreshThreadsAndSelect(threadId, { select = true } = {}) {
        await this.loadUserThreads();
        if (select) {
          await this.selectThread(threadId);
        }
        return this.ensureThreadLoaded(threadId);
      },

      // Link a record to a thread
      async linkRecordToThread(threadId, model, recordId) {
        try {
          // Update database
          await orm.write("llm.thread", [threadId], {
            model: model,
            res_id: recordId,
          });

          // Update the thread object in mailStore for immediate reactivity
          const thread = mailStore.Thread.get({
            model: "llm.thread",
            id: threadId,
          });

          if (thread) {
            Object.assign(thread, {
              res_model: model,
              res_id: recordId,
            });
          }

          notification.add(_t("Record linked to conversation successfully."), {
            type: "success",
          });
          return true;
        } catch (error) {
          console.error("Error linking record:", error);
          notification.add(
            _t(
              "Could not link the record to this conversation. Please try again."
            ),
            { type: "danger" }
          );
          return false;
        }
      },

      // Unlink record from a thread
      async unlinkRecordFromThread(threadId) {
        try {
          // Update database
          await orm.write("llm.thread", [threadId], {
            model: false,
            res_id: false,
          });

          // Update the thread object in mailStore for immediate reactivity
          const thread = mailStore.Thread.get({
            model: "llm.thread",
            id: threadId,
          });

          if (thread) {
            Object.assign(thread, {
              res_model: false,
              res_id: false,
            });
          }

          notification.add(
            _t("Record unlinked from conversation successfully."),
            {
              type: "success",
            }
          );
          return true;
        } catch (error) {
          console.error("Error unlinking record:", error);
          notification.add(
            _t(
              "Could not unlink the record from this conversation. Please try again."
            ),
            { type: "danger" }
          );
          return false;
        }
      },

      async getThreadMediaCapabilities(threadId) {
        if (!threadId) {
          return {};
        }
        return orm.call("llm.thread", "get_composer_media_capabilities", [
          [threadId],
        ]);
      },

      async transcribeVoiceNote(threadId, attachmentId, language = null) {
        if (!threadId || !attachmentId) {
          throw new Error("threadId and attachmentId are required");
        }
        return orm.call("llm.thread", "transcribe_voice_note", [[threadId]], {
          attachment_id: attachmentId,
          language: language || null,
          keep_recording: true,
        });
      },

      async markAnalyzeAudio(threadId, attachmentId) {
        if (!threadId || !attachmentId) {
          throw new Error("threadId and attachmentId are required");
        }
        return orm.call("llm.thread", "mark_attachment_analyze_audio", [
          [threadId],
        ], {
          attachment_id: attachmentId,
        });
      },

      // Helper methods for components
      isStreamingThread(threadId) {
        return this.streamingThreads.has(threadId);
      },

      getStreamingStatus() {
        const activeThread = mailStore.discuss?.thread;
        if (activeThread?.model === "llm.thread") {
          return this.isStreamingThread(activeThread.id);
        }
        return false;
      },

      // Pending open methods - used by client action to bypass unreliable bus
      setPendingOpenInChatter(data) {
        this.pendingOpenInChatter = data;
      },

      consumePendingOpenInChatter(model, resId) {
        const pending = this.pendingOpenInChatter;
        if (pending && pending.model === model && pending.resId === resId) {
          this.pendingOpenInChatter = null;
          return pending;
        }
        return null;
      },

      // Get list of data loaders - can be extended by patches
      getDataLoaders() {
        return [this.loadLLMProviders, this.loadLLMModels, this.loadLLMTools];
      },

      async initialize() {
        try {
          const loaders = this.getDataLoaders();
          await Promise.all(loaders.map((loader) => loader.call(this)));
          await this.loadUserThreads();
          this.isReady.resolve();
        } catch (error) {
          console.error("Error initializing LLM store:", error);
          this.isReady.reject(error);
        }
      },

      handleTitleUpdate(payload) {
        if (!payload || !payload.thread_id || typeof payload.name !== "string") {
          return false;
        }
        const name = payload.name.trim();
        if (!name) {
          return false;
        }
        const thread = mailStore.Thread.get({
          model: "llm.thread",
          id: payload.thread_id,
        });
        if (!thread) {
          return false;
        }
        thread.name = name;
        return true;
      },

      // Cleanup
      destroy() {
        this._chunkWindows.forEach(({ timer }) => browser.clearTimeout(timer));
        this._chunkWindows.clear();
        // Close all event sources
        this.eventSources.forEach((eventSource) => eventSource.close());
        this.eventSources.clear();
        this.streamingThreads.clear();
      },
    });

    bus_service.subscribe("llm_thread/title_updated", (payload) => {
      llmStore.handleTitleUpdate(payload);
    });
    bus_service.start();

    messaging.isReady.then(() => {
      llmStore.initialize();
    });

    // NOTE: No longer need thread subscription since threads load automatically via fetchData

    return llmStore;
  },
};

registry.category("services").add("llm.store", llmStoreService);
