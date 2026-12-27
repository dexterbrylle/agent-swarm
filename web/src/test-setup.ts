import "@testing-library/jest-dom/vitest";

// jsdom has no HTMLDialogElement.showModal; emulate the small part the app needs.
if (typeof HTMLDialogElement !== "undefined") {
  if (typeof HTMLDialogElement.prototype.showModal !== "function") {
    Object.defineProperty(HTMLDialogElement.prototype, "showModal", {
      configurable: true,
      writable: true,
      value(this: HTMLDialogElement) {
        this.setAttribute("open", "");
        this.dispatchEvent(new Event("open"));
      },
    });
  }
  if (typeof HTMLDialogElement.prototype.close !== "function") {
    Object.defineProperty(HTMLDialogElement.prototype, "close", {
      configurable: true,
      writable: true,
      value(this: HTMLDialogElement) {
        if (!this.hasAttribute("open")) {
          return;
        }
        this.removeAttribute("open");
        this.dispatchEvent(new Event("close"));
      },
    });
  }
}
