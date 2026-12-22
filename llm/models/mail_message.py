import base64
import logging

from odoo import _, api, fields, models, tools

from .llm_image_utils import (
    ALL_SUPPORTED_IMAGE_MIMETYPES,
    HEIF_IMAGE_MIMETYPES,
    IMAGE_MAGIC_BYTES,
    STANDARD_IMAGE_MIMETYPES,
    detect_image_mimetype,
    prepare_image_bytes,
)
from .llm_media_capabilities import (
    DEFAULT_MAX_IMAGE_BYTES,
    MediaCapabilities,
    attachment_media_role,
)

_logger = logging.getLogger(__name__)

IMAGE_MIMETYPES = STANDARD_IMAGE_MIMETYPES

PDF_MIMETYPES = ("application/pdf",)

# Key of ``body_json`` holding the Markdown an assistant message was written in.
MARKDOWN_SOURCE_KEY = "llm_markdown"

# Audio mimetypes - only supported by OpenAI gpt-4o-audio-preview models
AUDIO_MIMETYPES = (
    "audio/wav",
    "audio/x-wav",
    "audio/mpeg",
    "audio/mp3",
    "audio/ogg",
    "audio/flac",
    "audio/webm",
    "audio/mp4",
    "audio/m4a",
    "audio/x-m4a",
)

# Video mimetypes - NOT supported by any LLM provider
VIDEO_MIMETYPES = (
    "video/mp4",
    "video/webm",
    "video/quicktime",
    "video/x-msvideo",
    "video/x-matroska",
    "video/ogg",
)

# Office document mimetypes - NOT supported via chat API
OFFICE_MIMETYPES = (
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-powerpoint",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
)

TEXT_MIMETYPES = (
    "text/plain",
    "text/markdown",
    "text/csv",
    "text/html",
    "text/css",
    "text/javascript",
    "text/xml",
    "text/x-python",
    "application/json",
    "application/xml",
    "application/javascript",
    "application/x-python-code",
)

SUPPORTED_IMAGE_MIMETYPES = ALL_SUPPORTED_IMAGE_MIMETYPES


def _detect_image_mimetype(raw_bytes):
    """Detect the real image mimetype from magic bytes (including HEIC/HEIF)."""
    return detect_image_mimetype(raw_bytes)


def _detect_audio_format(raw_bytes):
    """Detect audio format from magic bytes for OpenAI API.

    Args:
        raw_bytes: The raw audio bytes

    Returns:
        The format string for OpenAI API (wav, mp3, flac, ogg) or None
    """
    # WAV: RIFF....WAVE
    if raw_bytes[:4] == b"RIFF" and len(raw_bytes) >= 12:
        if raw_bytes[8:12] == b"WAVE":
            return "wav"
    # MP3: ID3 tag or sync bytes
    if raw_bytes[:3] == b"ID3" or raw_bytes[:2] == b"\xff\xfb":
        return "mp3"
    # FLAC
    if raw_bytes[:4] == b"fLaC":
        return "flac"
    # OGG
    if raw_bytes[:4] == b"OggS":
        return "ogg"
    # M4A/MP4 audio
    if raw_bytes[4:8] == b"ftyp":
        return "mp4"
    return None


class MailMessage(models.Model):
    _inherit = "mail.message"

    LLM_XMLIDS = (
        "llm.mt_tool",
        "llm.mt_user",
        "llm.mt_assistant",
        "llm.mt_system",
    )

    llm_role = fields.Char(
        string="LLM Role",
        compute="_compute_llm_role",
        store=True,
        index=True,  # Add index for better query performance
        help="The LLM role for this message (user, assistant, tool, system)",
    )

    is_error = fields.Boolean(
        string="Is Error Message",
        default=False,
        index=True,
        help="Error messages are shown to users but excluded from LLM context",
    )

    body_json = fields.Json(
        string="JSON Body",
        help="JSON data for tool messages and other structured content",
    )

    llm_provider_state = fields.Json(
        string="LLM Provider State",
        copy=False,
        prefetch=False,
        groups="base.group_system",
        help="Opaque per-provider data needed to continue the conversation "
        "(e.g. encrypted reasoning items), keyed by provider. Server-side "
        "only: never sent to the browser; read and written with sudo.",
    )

    @api.depends("subtype_id")
    def _compute_llm_role(self):
        """Compute the LLM role for messages based on their subtype."""
        id_to_role, _ = self.get_llm_roles()

        for message in self:
            if message.subtype_id and message.subtype_id.id in id_to_role:
                message.llm_role = id_to_role[message.subtype_id.id]
            else:
                message.llm_role = False

    @tools.ormcache()
    def get_llm_roles(self):
        """Get cached mapping of LLM subtype IDs to clean role names and vice versa.

        Returns:
            tuple: (id_to_role_dict, role_to_id_dict) where:
                - id_to_role_dict: {subtype_id: 'user', subtype_id: 'assistant', ...}
                - role_to_id_dict: {'user': subtype_id, 'assistant': subtype_id, ...}
        """
        id_to_role = {}
        role_to_id = {}

        for xmlid in self.LLM_XMLIDS:
            subtype_id = self.env["ir.model.data"]._xmlid_to_res_id(
                xmlid,
                raise_if_not_found=False,
            )
            if subtype_id:
                # Extract clean role name (e.g., 'user' from 'llm.mt_user')
                role = xmlid.split(".")[-1][3:]  # Remove 'mt_' prefix
                id_to_role[subtype_id] = role
                role_to_id[role] = subtype_id

        return id_to_role, role_to_id

    def get_llm_role(self):
        """Get the LLM role for this message (ensure_one).

        DEPRECATED: Use the llm_role computed field instead.

        Returns:
            str or False: The role name ('user', 'assistant', 'tool', 'system') or False if not an LLM message
        """
        self.ensure_one()
        return self.llm_role

    def is_llm_message(self):
        """Check if messages are LLM messages using the stored field."""
        return {message: bool(message.llm_role) for message in self}

    def is_llm_user_message(self):
        """Check if messages are LLM user messages using the stored field."""
        return {message: message.llm_role == "user" for message in self}

    def is_llm_assistant_message(self):
        """Check if messages are LLM assistant messages using the stored field."""
        return {message: message.llm_role == "assistant" for message in self}

    def is_llm_tool_message(self):
        """Check if messages are LLM tool messages using the stored field."""
        return {message: message.llm_role == "tool" for message in self}

    def is_llm_system_message(self):
        """Check if messages are LLM system messages using the stored field."""
        return {message: message.llm_role == "system" for message in self}

    def _check_llm_role(self, role):
        """Check if messages match a specific LLM role using the stored field.

        Args:
            role (str): The role name ('user', 'assistant', 'tool', 'system')
        """
        return {message: message.llm_role == role for message in self}

    def _get_message_format_fields(self):
        fields_list = super()._get_message_format_fields()
        for extra in ("llm_role", "body_json"):
            if extra not in fields_list:
                fields_list.append(extra)
        return fields_list

    def message_format(self, format_reply=True, msg_vals=None):
        """Include LLM fields and note styling for the Odoo 17 mail store."""
        vals_list = super().message_format(
            format_reply=format_reply, msg_vals=msg_vals
        )
        messages_by_id = {message.id: message for message in self}
        for vals in vals_list:
            message = messages_by_id.get(vals.get("id"))
            if not message:
                continue
            vals["llm_role"] = message.llm_role
            body_json = message.body_json
            source = message._llm_markdown_source()
            if source:
                body_json = {
                    key: value
                    for key, value in body_json.items()
                    if key != MARKDOWN_SOURCE_KEY
                } or False
            vals["body_json"] = body_json
            vals["llm_markdown"] = source
            if message.llm_role:
                vals["is_note"] = True
        return vals_list

    def write(self, vals):
        """Forget the Markdown source of a message whose body is edited."""
        if "body" in vals and "body_json" not in vals:
            for message in self:
                if message._llm_markdown_source():
                    message.body_json = {
                        key: value
                        for key, value in message.body_json.items()
                        if key != MARKDOWN_SOURCE_KEY
                    } or False
        return super().write(vals)

    def _llm_markdown_source(self):
        """Markdown this assistant message was written in, or False."""
        self.ensure_one()
        body_json = self.body_json
        if self.llm_role != "assistant" or not isinstance(body_json, dict):
            return False
        source = body_json.get(MARKDOWN_SOURCE_KEY)
        return source if isinstance(source, str) and source else False

    def _llm_context_text(self):
        """Text of this message for a model: the exact Markdown when known.

        ``html2plaintext`` flattens tables and rewrites emphasis, so it is only
        the fallback for user messages and rows without a stored source.
        """
        self.ensure_one()
        source = self._llm_markdown_source()
        if source:
            return source
        return tools.html2plaintext(self.body) if self.body else ""

    def to_store_format(self):
        """Serialize a message for the Odoo 17 mail JS store / EventSource stream."""
        self.ensure_one()
        return self.message_format()[0]

    def _get_attachments_by_mimetype(self, mimetypes):
        """Get attachments filtered by mimetype.

        Base method for DRY attachment extraction. Returns raw attachment records
        filtered by the given mimetypes and having data.

        Args:
            mimetypes: Tuple of mimetype strings to filter by

        Returns:
            Filtered ir.attachment recordset
        """
        self.ensure_one()
        return self.attachment_ids.filtered(
            lambda att: att.mimetype and att.mimetype in mimetypes and att.datas,
        )

    @api.model
    def _prepare_attachment_image(self, attachment, max_bytes=DEFAULT_MAX_IMAGE_BYTES):
        """Safely validate and (if HEIC/HEIF) normalize one ir.attachment image.

        Never modifies the stored ir.attachment record. Reuses the bounded
        in-memory normalization cache keyed by (attachment.id, attachment.checksum).
        """
        if not attachment or not attachment.datas:
            return {
                "status": "error",
                "error_code": "empty",
                "reason": _("Image attachment is empty."),
            }
        try:
            raw_bytes = base64.b64decode(attachment.datas)
        except (ValueError, TypeError):
            return {
                "status": "error",
                "error_code": "invalid_base64",
                "reason": _("Image attachment could not be decoded."),
            }
        cache_key = (
            (attachment.id, attachment.checksum)
            if attachment.id and attachment.checksum
            else None
        )
        return prepare_image_bytes(
            raw_bytes,
            stored_mimetype=attachment.mimetype,
            max_bytes=max_bytes or DEFAULT_MAX_IMAGE_BYTES,
            cache_key=cache_key,
        )

    def _get_image_attachments(self, max_bytes=DEFAULT_MAX_IMAGE_BYTES):
        """Get validated and normalized image attachments (JPEG/PNG/GIF/WebP + HEIC/HEIF).

        Returns list of dicts with mimetype (provider-supported), data (base64),
        name, attachment_id, and normalized flag.
        """
        self.ensure_one()
        images = []
        for att in self.attachment_ids:
            mimetype = (att.mimetype or "").lower().split(";")[0].strip()
            if not att.datas:
                continue
            is_candidate = mimetype in SUPPORTED_IMAGE_MIMETYPES or mimetype.startswith(
                "image/"
            )
            if not is_candidate:
                # Sniff magic bytes in case upload had application/octet-stream for a real image
                try:
                    header = base64.b64decode(att.datas[:96])
                    if detect_image_mimetype(header) in SUPPORTED_IMAGE_MIMETYPES:
                        is_candidate = True
                except (ValueError, TypeError):
                    is_candidate = False
            if not is_candidate:
                continue
            prepared = self._prepare_attachment_image(att, max_bytes=max_bytes)
            if prepared.get("status") == "ready":
                images.append(
                    {
                        "attachment_id": att.id,
                        "mimetype": prepared["mimetype"],
                        "original_mimetype": prepared.get("original_mimetype")
                        or mimetype,
                        "data": prepared["data"],
                        "name": att.name or "image",
                        "normalized": bool(prepared.get("normalized")),
                        "width": prepared.get("width"),
                        "height": prepared.get("height"),
                    },
                )
            else:
                _logger.warning(
                    "Skipping unreadable image attachment id=%s code=%s",
                    att.id,
                    prepared.get("error_code"),
                )
        return images

    def _get_pdf_attachments(self):
        """Get PDF attachments as base64 data."""
        return [
            {
                "mimetype": att.mimetype,
                "data": att.datas.decode("utf-8"),
                "name": att.name or "document.pdf",
            }
            for att in self._get_attachments_by_mimetype(PDF_MIMETYPES)
        ]

    def _get_text_attachments(self):
        """Get text attachments with decoded content."""
        texts = []
        for att in self._get_attachments_by_mimetype(TEXT_MIMETYPES):
            try:
                raw_data = base64.b64decode(att.datas)
                content = raw_data.decode("utf-8")
                texts.append(
                    {
                        "mimetype": att.mimetype,
                        "content": content,
                        "name": att.name or "file.txt",
                    },
                )
            except (UnicodeDecodeError, ValueError) as e:
                _logger.warning("Failed to decode text attachment %s: %s", att.name, e)
        return texts

    def _get_audio_attachments(self, include_dictation=False):
        """Get audio attachments with detected format for OpenAI API.

        Returns list of dicts with format (wav, mp3, etc.), data (base64), and name.
        Dictation-source recordings are excluded by default so they are not
        resent as ``input_audio`` on every chat turn.
        """
        audios = []
        for att in self._get_attachments_by_mimetype(AUDIO_MIMETYPES):
            role = attachment_media_role(att)
            if role == "dictation" and not include_dictation:
                continue
            try:
                raw_bytes = base64.b64decode(att.datas)
                audio_format = _detect_audio_format(raw_bytes)
                if audio_format:
                    audios.append(
                        {
                            "format": audio_format,
                            "data": att.datas.decode("utf-8"),
                            "name": att.name or "audio",
                            "media_role": role,
                        },
                    )
                else:
                    _logger.warning("Could not detect audio format for %s", att.name)
            except (ValueError, TypeError) as e:
                _logger.warning(
                    "Failed to process audio attachment %s: %s",
                    att.name,
                    e,
                )
        return audios

    def _get_unsupported_attachments(
        self,
        provider_service,
        is_multimodal=False,
        media_capabilities=None,
    ):
        """Get list of attachments not supported by the current provider/model.

        This method supports both single messages and recordsets, which is essential
        for validating the ENTIRE conversation context before sending to the LLM.

        Why check the full context?
        ---------------------------
        When a user switches LLM models mid-conversation, previously valid attachments
        may become incompatible. For example:
        - User sends image to multimodal model → works
        - User switches to text-only model → images in context unsupported

        Supported file types:
        - Images (JPEG, PNG, GIF, WebP) - requires image capability
        - PDFs - requires pdf capability
        - Text files (plain text, markdown, code) - requires text_file capability
        - Analyze-mode audio - requires direct_audio_chat capability
        - Dictation-source audio - kept for audit; never sent to the chat model

        Unsupported (user is notified, file skipped):
        - Video files - not supported by any LLM
        - Office documents (Word, Excel, PPT) - must convert to PDF first
        - Raw/analyze audio on models/endpoints without direct audio chat

        The notification message has is_error=True so it's excluded from
        future LLM context, allowing the conversation to continue normally.

        Args:
            provider_service: The provider service name (e.g., 'anthropic', 'openai')
            is_multimodal: Legacy flag; used when media_capabilities is omitted
            media_capabilities: Optional dict from ``llm.model.get_media_capabilities()``

        Returns:
            List of dicts with name, mimetype, and reason for each unsupported attachment
        """
        if media_capabilities is None:
            media_capabilities = MediaCapabilities(
                image=bool(is_multimodal),
                pdf=bool(is_multimodal),
                text_file=True,
            ).to_dict()

        supports_image = bool(media_capabilities.get("image"))
        supports_pdf = bool(media_capabilities.get("pdf"))
        supports_text = bool(media_capabilities.get("text_file", True))
        supports_direct_audio = bool(media_capabilities.get("direct_audio_chat"))
        chat_endpoint = media_capabilities.get("chat_endpoint")
        max_image_bytes = (
            media_capabilities.get("max_image_bytes") or DEFAULT_MAX_IMAGE_BYTES
        )
        unsupported = []

        for message in self:
            for att in message.attachment_ids:
                mimetype = (att.mimetype or "").lower().split(";")[0].strip()
                reason = None
                media_role = attachment_media_role(att)

                if not att.datas:
                    reason = _("Attachment is empty and cannot be processed.")
                else:
                    # Video - never supported by any LLM
                    if mimetype in VIDEO_MIMETYPES or mimetype.startswith("video/"):
                        reason = _("Video files are not supported")

                    # Office documents - must convert to PDF
                    elif mimetype in OFFICE_MIMETYPES:
                        reason = _("Office documents must be converted to PDF first")

                    # Audio policy
                    elif mimetype in AUDIO_MIMETYPES or mimetype.startswith("audio/"):
                        if media_role == "dictation":
                            # Audit/playback only — never sent to the chat model.
                            reason = None
                        elif not supports_direct_audio:
                            if provider_service == "anthropic":
                                reason = _(
                                    "This model does not accept raw audio. "
                                    "Use voice dictation to transcribe first."
                                )
                            elif chat_endpoint == "responses":
                                reason = _(
                                    "Audio cannot be sent through the Responses endpoint. "
                                    "Use voice dictation, or switch to an audio-capable "
                                    "Chat Completions model and choose Analyze audio."
                                )
                            else:
                                reason = _(
                                    "This model does not support direct audio analysis. "
                                    "Use voice dictation to transcribe first."
                                )
                        elif media_role != "analyze":
                            reason = _(
                                "Attach audio with Analyze audio mode, or use voice "
                                "dictation to send a transcript instead."
                            )

                    # Images (standard, HEIC/HEIF, and any other image/* catch-all)
                    elif mimetype in SUPPORTED_IMAGE_MIMETYPES or mimetype.startswith(
                        "image/"
                    ):
                        if not supports_image:
                            reason = _("This model does not support images")
                        else:
                            prepared = self._prepare_attachment_image(
                                att, max_bytes=max_image_bytes
                            )
                            if prepared.get("status") != "ready":
                                reason = prepared.get("reason") or _(
                                    "Image file could not be processed."
                                )

                    elif mimetype in PDF_MIMETYPES:
                        if not supports_pdf:
                            reason = _("This model does not support PDFs")

                    elif mimetype in TEXT_MIMETYPES or mimetype.startswith("text/"):
                        if not supports_text:
                            reason = _(
                                "This model does not support text file attachments"
                            )
                        else:
                            try:
                                base64.b64decode(att.datas).decode("utf-8")
                            except (UnicodeDecodeError, ValueError):
                                reason = _(
                                    "Text file could not be decoded as UTF-8."
                                )

                    else:
                        # Catch-all: check if raw bytes are actually a supported image;
                        # otherwise explicitly surface unsupported file type so nothing is silently omitted.
                        prepared = self._prepare_attachment_image(
                            att, max_bytes=max_image_bytes
                        )
                        if prepared.get("status") == "ready":
                            if not supports_image:
                                reason = _("This model does not support images")
                        else:
                            reason = _(
                                "Unsupported file type (%(mimetype)s)."
                            ) % {"mimetype": mimetype or "unknown"}

                if reason:
                    unsupported.append(
                        {
                            "attachment_id": att.id,
                            "name": att.name or f"attachment-{att.id}",
                            "mimetype": mimetype or "application/octet-stream",
                            "reason": reason,
                        },
                    )

        return unsupported

    def _get_attachment_issues_for_llm(self, is_multimodal=False, is_audio_model=False):
        """Return per-file delivery issues for this message so formatters never omit silently."""
        self.ensure_one()
        if not self.attachment_ids:
            return []
        caps = MediaCapabilities(
            image=bool(is_multimodal),
            pdf=bool(is_multimodal),
            text_file=True,
            direct_audio_chat=bool(is_audio_model),
        ).to_dict()
        return self._get_unsupported_attachments(
            provider_service=None,
            is_multimodal=is_multimodal,
            media_capabilities=caps,
        )
