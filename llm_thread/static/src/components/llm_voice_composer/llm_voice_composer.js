/** @odoo-module **/

import { _t } from "@web/core/l10n/translation";
import { Component, onWillUnmount, onWillUpdateProps, useState } from "@odoo/owl";
import { useService } from "@web/core/utils/hooks";

/**
 * Record → upload → transcribe → editable transcript flow for LLM chat.
 * Live duplex voice is MH-1330 and is intentionally not implemented here.
 */
export class LLMVoiceComposer extends Component {
  static template = "llm_thread.LLMVoiceComposer";
  static props = {
    threadId: { type: Number },
    composer: { type: Object },
    mediaCapabilities: { type: Object, optional: true },
    voiceState: { type: Object, optional: true },
    voiceControl: { type: Object, optional: true },
  };

  setup() {
    this.notification = useService("notification");
    this.orm = useService("orm");
    this.llmStore = useService("llm.store");
    this.state = useState({
      phase: "idle", // idle | recording | uploading | transcribing | preview | error
      error: null,
      objectUrl: null,
      durationMs: 0,
      canAnalyze: false,
      canRetry: false,
    });
    this._mediaRecorder = null;
    this._mediaStream = null;
    this._chunks = [];
    this._startedAt = 0;
    this._tickTimer = null;
    this._captureToken = 0;
    this._unsentAttachmentId = null;
    this._transcribedAttachmentId = null;

    if (this.props.voiceControl) {
      this.props.voiceControl.resetAfterSend = (sentAttachmentIds) =>
        this.resetAfterSend(sentAttachmentIds);
    }

    onWillUpdateProps((nextProps) => {
      if (nextProps.voiceControl && nextProps.voiceControl !== this.props.voiceControl) {
        nextProps.voiceControl.resetAfterSend = (sentAttachmentIds) =>
          this.resetAfterSend(sentAttachmentIds);
      }
      if (nextProps.threadId !== this.props.threadId) {
        this._resetLocalState({ unlinkUnsent: false });
      }
    });

    onWillUnmount(() => {
      if (this.props.voiceControl) {
        this.props.voiceControl.resetAfterSend = null;
      }
      this._captureToken += 1;
      this._setBusy(false);
      this._cleanupCapture({ revokeUrl: true });
    });
  }

  get isBusy() {
    return ["recording", "uploading", "transcribing"].includes(this.state.phase);
  }

  get showAnalyze() {
    return Boolean(
      this.props.mediaCapabilities?.direct_audio_chat &&
        this.props.mediaCapabilities?.chat_endpoint !== "responses"
    );
  }

  _setPhase(phase) {
    this.state.phase = phase;
    this._setBusy(["recording", "uploading", "transcribing"].includes(phase));
  }

  _setBusy(busy) {
    if (this.props.voiceState) {
      this.props.voiceState.busy = Boolean(busy);
    }
  }

  resetAfterSend(sentAttachmentIds = null) {
    if (
      sentAttachmentIds &&
      this._unsentAttachmentId &&
      !sentAttachmentIds.includes(this._unsentAttachmentId)
    ) {
      return;
    }
    // Keep sent original recording on the server for playback/audit; clear local UI only.
    this._resetLocalState({ unlinkUnsent: false });
  }

  _resetLocalState({ unlinkUnsent = false } = {}) {
    this._captureToken += 1;
    const unsentId = this._unsentAttachmentId;
    this._unsentAttachmentId = null;
    this._transcribedAttachmentId = null;
    this._cleanupCapture({ revokeUrl: true });
    this._setPhase("idle");
    this.state.error = null;
    this.state.durationMs = 0;
    this.state.canRetry = false;
    if (unlinkUnsent && unsentId) {
      this._removeComposerAttachment(unsentId);
      this._unlinkAttachmentQuietly(unsentId);
    }
  }

  _removeComposerAttachment(attachmentId) {
    const list = this.props.composer?.attachments;
    if (!list || !attachmentId) {
      return;
    }
    for (let i = list.length - 1; i >= 0; i--) {
      if (list[i]?.id === attachmentId) {
        list.splice(i, 1);
      }
    }
  }

  async _unlinkAttachmentQuietly(attachmentId) {
    if (!attachmentId) {
      return;
    }
    try {
      await this.orm.call("ir.attachment", "unlink", [[attachmentId]]);
    } catch (_error) {
      // Attachment may already be deleted or linked.
    }
  }

  async startRecording() {
    if (this.isBusy) {
      return;
    }
    // Replace any previous unsent recording cleanly without touching other attachments or typed text.
    if (this._unsentAttachmentId) {
      const previousId = this._unsentAttachmentId;
      this._unsentAttachmentId = null;
      this._transcribedAttachmentId = null;
      this._removeComposerAttachment(previousId);
      this._unlinkAttachmentQuietly(previousId);
    }
    const token = ++this._captureToken;
    this.state.error = null;
    this.state.canRetry = false;
    this._cleanupCapture({ revokeUrl: true });

    if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === "undefined") {
      this._setPhase("error");
      this.state.error = _t(
        "This browser does not support microphone recording. Type your message or use a supported browser."
      );
      return;
    }

    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (error) {
      if (token !== this._captureToken) {
        return;
      }
      this._setPhase("error");
      if (error?.name === "NotAllowedError" || error?.name === "PermissionDeniedError") {
        this.state.error = _t(
          "Microphone permission was denied. Allow the microphone, then try again. Your typed draft was kept."
        );
      } else if (error?.name === "NotFoundError") {
        this.state.error = _t("No microphone was found on this device.");
      } else {
        this.state.error =
          _t("Could not open the microphone.") +
          (error?.message ? ` ${error.message}` : "");
      }
      return;
    }

    if (token !== this._captureToken) {
      for (const track of stream.getTracks()) {
        track.stop();
      }
      return;
    }
    this._mediaStream = stream;

    const mimeType = this._preferredMimeType();
    try {
      this._mediaRecorder = mimeType
        ? new MediaRecorder(this._mediaStream, { mimeType })
        : new MediaRecorder(this._mediaStream);
    } catch (error) {
      this._cleanupCapture({ revokeUrl: true });
      this._setPhase("error");
      this.state.error =
        _t("Could not start the recorder.") +
        (error?.message ? ` ${error.message}` : "");
      return;
    }

    this._chunks = [];
    this._mediaRecorder.ondataavailable = (event) => {
      if (token === this._captureToken && event.data && event.data.size > 0) {
        this._chunks.push(event.data);
      }
    };
    this._mediaRecorder.onstop = () => this._onRecorderStop(token);
    this._startedAt = Date.now();
    this.state.durationMs = 0;
    this._setPhase("recording");
    this._tickTimer = setInterval(() => {
      this.state.durationMs = Date.now() - this._startedAt;
    }, 200);
    this._mediaRecorder.start(250);
  }

  stopRecording() {
    if (this.state.phase !== "recording" || !this._mediaRecorder) {
      return;
    }
    if (this._tickTimer) {
      clearInterval(this._tickTimer);
      this._tickTimer = null;
    }
    this.state.durationMs = Date.now() - this._startedAt;
    this._mediaRecorder.stop();
  }

  discardRecording() {
    this._resetLocalState({ unlinkUnsent: true });
  }

  async _onRecorderStop(token) {
    const mimeType = this._mediaRecorder?.mimeType || this._preferredMimeType() || "audio/webm";
    this._stopTracks();
    const blob = new Blob(this._chunks, { type: mimeType });
    this._chunks = [];
    this._mediaRecorder = null;

    if (token !== this._captureToken) {
      return;
    }
    if (!blob.size) {
      this._setPhase("error");
      this.state.error = _t("The recording was empty. Hold the record button a moment longer.");
      return;
    }

    const targetThreadId = this.props.threadId;
    this.state.objectUrl = URL.createObjectURL(blob);
    this._setPhase("uploading");
    this.state.canRetry = false;

    let attachmentId = null;
    try {
      attachmentId = await this._uploadBlob(blob, mimeType, targetThreadId);
    } catch (error) {
      if (token !== this._captureToken || this.props.threadId !== targetThreadId) {
        return;
      }
      this._setPhase("error");
      this.state.error =
        error?.data?.message ||
        error?.message ||
        _t("Upload failed. Your typed draft was kept.");
      return;
    }

    if (token !== this._captureToken || this.props.threadId !== targetThreadId) {
      this._unlinkAttachmentQuietly(attachmentId);
      return;
    }

    this._unsentAttachmentId = attachmentId;
    this._attachToComposer(attachmentId, blob, mimeType);
    await this._runTranscription(attachmentId, targetThreadId, token);
  }

  async retryTranscription() {
    if (this.isBusy || !this._unsentAttachmentId) {
      return;
    }
    const token = ++this._captureToken;
    this.state.error = null;
    this.state.canRetry = false;
    await this._runTranscription(this._unsentAttachmentId, this.props.threadId, token);
  }

  async _runTranscription(attachmentId, targetThreadId, token) {
    this._setPhase("transcribing");
    try {
      const result = await this.llmStore.transcribeVoiceNote(targetThreadId, attachmentId);
      if (token !== this._captureToken || this.props.threadId !== targetThreadId) {
        return;
      }
      const transcript = (result?.text || "").trim();
      if (!transcript) {
        this._setPhase("error");
        this.state.canRetry = true;
        this.state.error = _t(
          "Speech-to-text returned an empty transcript. Retry, edit the draft, or discard and record again."
        );
        return;
      }
      if (this._transcribedAttachmentId !== attachmentId) {
        this._appendTranscript(transcript);
        this._transcribedAttachmentId = attachmentId;
      }
      this._setPhase("preview");
      this.state.canRetry = false;
      this.notification.add(_t("Transcript ready — review and edit before sending."), {
        type: "info",
      });
    } catch (error) {
      if (token !== this._captureToken || this.props.threadId !== targetThreadId) {
        return;
      }
      this._setPhase("error");
      this.state.canRetry = true;
      this.state.error =
        error?.data?.message ||
        error?.message ||
        _t("Transcription failed. Your typed draft and recording were kept.");
    }
  }

  async analyzeInstead() {
    if (!this.showAnalyze || !this.state.objectUrl) {
      return;
    }
    const attachments = this.props.composer.attachments || [];
    const audio =
      (this._unsentAttachmentId &&
        attachments.find((att) => att.id === this._unsentAttachmentId)) ||
      [...attachments].reverse().find((att) => (att.mimetype || "").startsWith("audio/"));
    if (!audio) {
      this.notification.add(_t("Record audio first, then choose Analyze audio."), {
        type: "warning",
      });
      return;
    }
    try {
      await this.llmStore.markAnalyzeAudio(this.props.threadId, audio.id);
      this.notification.add(
        _t("Audio marked for analysis. Add optional text, then send."),
        { type: "info" }
      );
      this._resetLocalState({ unlinkUnsent: false });
    } catch (error) {
      this.notification.add(
        error?.data?.message || error?.message || _t("Could not enable audio analysis."),
        { type: "danger" }
      );
    }
  }

  _appendTranscript(transcript) {
    const composer = this.props.composer;
    const current = composer.textInputContent || "";
    const separator = current && !current.endsWith("\n") && !current.endsWith(" ") ? " " : "";
    // Never silently replace typed text and never auto-submit.
    composer.textInputContent = `${current}${separator}${transcript}`;
  }

  _attachToComposer(id, blob, mimeType) {
    if (!this.props.composer?.attachments) {
      return;
    }
    if (this.props.composer.attachments.some((att) => att.id === id)) {
      return;
    }
    const cleanMime = mimeType.split(";")[0];
    const extension = (cleanMime.split("/")[1] || "webm").split(";")[0];
    this.props.composer.attachments.push({
      id,
      name: this._lastUploadedName || `voice-note.${extension}`,
      mimetype: cleanMime,
      size: blob.size,
    });
  }

  async _uploadBlob(blob, mimeType, threadId) {
    const buffer = await blob.arrayBuffer();
    const bytes = new Uint8Array(buffer);
    let binary = "";
    const chunk = 0x8000;
    for (let i = 0; i < bytes.length; i += chunk) {
      binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
    }
    const datas = btoa(binary);
    const cleanMime = mimeType.split(";")[0];
    const extension = (cleanMime.split("/")[1] || "webm").split(";")[0];
    const name = `voice-note-${Date.now()}.${extension}`;
    this._lastUploadedName = name;
    const attachmentId = await this.orm.call("ir.attachment", "create", [
      {
        name,
        datas,
        mimetype: cleanMime,
        res_model: "llm.thread",
        res_id: threadId,
        description: "llm_media_role=dictation",
      },
    ]);
    return Array.isArray(attachmentId) ? attachmentId[0] : attachmentId;
  }

  _preferredMimeType() {
    const candidates = [
      "audio/webm;codecs=opus",
      "audio/webm",
      "audio/ogg;codecs=opus",
      "audio/mp4",
    ];
    for (const type of candidates) {
      if (window.MediaRecorder?.isTypeSupported?.(type)) {
        return type;
      }
    }
    return "";
  }

  _stopTracks() {
    if (this._mediaStream) {
      for (const track of this._mediaStream.getTracks()) {
        track.stop();
      }
      this._mediaStream = null;
    }
  }

  _cleanupCapture({ revokeUrl = false } = {}) {
    if (this._tickTimer) {
      clearInterval(this._tickTimer);
      this._tickTimer = null;
    }
    if (this._mediaRecorder && this._mediaRecorder.state !== "inactive") {
      try {
        this._mediaRecorder.ondataavailable = null;
        this._mediaRecorder.onstop = null;
        this._mediaRecorder.stop();
      } catch (_error) {
        // Recorder may already be stopped.
      }
    }
    this._mediaRecorder = null;
    this._chunks = [];
    this._stopTracks();
    if (revokeUrl && this.state.objectUrl) {
      URL.revokeObjectURL(this.state.objectUrl);
      this.state.objectUrl = null;
    }
  }

  formatDuration(ms) {
    const total = Math.max(0, Math.floor((ms || 0) / 1000));
    const minutes = String(Math.floor(total / 60)).padStart(2, "0");
    const seconds = String(total % 60).padStart(2, "0");
    return `${minutes}:${seconds}`;
  }
}
