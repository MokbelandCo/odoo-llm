/** @odoo-module **/

import { messageActionsRegistry } from "@mail/core/common/message_actions";
import { _t } from "@web/core/l10n/translation";
import { copyBody, copyText } from "./markdown_copy";

async function copyWithNotice(component, copy) {
  const notification = component.env.services.notification;
  try {
    await copy();
    notification.add(_t("Copied to clipboard."), { type: "success" });
  } catch {
    notification.add(_t("Your browser did not allow copying."), { type: "warning" });
  }
}

messageActionsRegistry
  .add("llm-copy", {
    condition: (component) =>
      component.isLLMAssistantText && !component.isCompactToolOnlyMessage,
    icon: "fa-clone",
    title: _t("Copy"),
    onClick: (component) =>
      copyWithNotice(component, () => copyBody(component.props.message.body)),
    sequence: 24,
  })
  .add("llm-copy-markdown", {
    condition: (component) =>
      component.isLLMAssistantText && Boolean(component.props.message.llm_markdown),
    icon: "fa-code",
    title: _t("Copy Markdown"),
    onClick: (component) =>
      copyWithNotice(component, () => copyText(component.props.message.llm_markdown)),
    sequence: 25,
  });
