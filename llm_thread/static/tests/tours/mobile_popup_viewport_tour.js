/** @odoo-module **/

import { registry } from "@web/core/registry";

function assert(condition, message) {
  if (!condition) {
    throw new Error(`MH-1801 mobile popup assertion failed: ${message}`);
  }
}

registry.category("web_tour.tours").add("llm_thread_mobile_popup_viewport_tour", {
  test: true,
  steps: () => [
    {
      content: "Wait for AI systray toggler",
      trigger: ".o-llm-Systray-toggler",
      run: "click",
    },
    {
      content: "Wait for mobile AI popup window and composer",
      trigger: ".o-llm-ChatWindow.o-mobile .o-llm-composer-area textarea",
      run() {
        const win = document.querySelector(".o-llm-ChatWindow.o-mobile");
        const navbar = document.querySelector(".o_main_navbar");
        const composer = win.querySelector(".o-llm-composer-area");
        const textarea = composer.querySelector("textarea");
        const threadArea = win.querySelector(".o-llm-thread-area");

        assert(!win.classList.contains("h-100"), "Mobile popup must not carry .h-100");

        const vh = window.innerHeight;
        const navRect = navbar.getBoundingClientRect();
        const winRect = win.getBoundingClientRect();
        const compRect = composer.getBoundingClientRect();
        const taRect = textarea.getBoundingClientRect();
        const tol = 1;

        assert(
          winRect.top >= navRect.bottom - tol,
          `Popup top (${winRect.top}) overlaps navbar bottom (${navRect.bottom})`
        );
        assert(
          winRect.bottom <= vh + tol,
          `Popup bottom (${winRect.bottom}) extends beyond viewport height (${vh})`
        );
        assert(
          compRect.bottom <= winRect.bottom + tol,
          `Composer bottom (${compRect.bottom}) overflows popup bottom (${winRect.bottom})`
        );
        assert(
          compRect.bottom <= vh + tol,
          `Composer bottom (${compRect.bottom}) extends beyond viewport height (${vh})`
        );
        assert(
          taRect.top >= 0 && taRect.bottom <= vh + tol,
          `Textarea [${taRect.top}..${taRect.bottom}] is outside viewport height (${vh})`
        );

        threadArea.scrollTop = threadArea.scrollHeight;
        textarea.focus();
        assert(
          document.activeElement === textarea,
          "Composer textarea must be focusable in mobile popup"
        );
      },
    },
  ],
});
