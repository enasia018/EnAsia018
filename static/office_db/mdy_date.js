/* Universal MM/DD/YYYY display for all <input type="date"> fields on EnAsia
 * Keeps underlying value as YYYY-MM-DD so forms, validation, and NeonDB work unchanged,
 * while always displaying MM/DD/YYYY regardless of Windows/browser language settings.
 */
(function initEnAsiaMDYDateInputs() {
  if (window.__enasiaMdyDateInit) return;
  window.__enasiaMdyDateInit = true;

  const style = document.createElement("style");
  style.textContent = `
    input[type="date"].enasia-mdy-date {
      position: relative;
      color: transparent !important;
      caret-color: transparent;
      min-width: 132px;
      cursor: pointer;
    }
    input[type="date"].enasia-mdy-date::-webkit-datetime-edit,
    input[type="date"].enasia-mdy-date::-webkit-datetime-edit-fields-wrapper,
    input[type="date"].enasia-mdy-date::-webkit-datetime-edit-text,
    input[type="date"].enasia-mdy-date::-webkit-datetime-edit-month-field,
    input[type="date"].enasia-mdy-date::-webkit-datetime-edit-day-field,
    input[type="date"].enasia-mdy-date::-webkit-datetime-edit-year-field {
      color: transparent !important;
    }
    input[type="date"].enasia-mdy-date::before {
      content: attr(data-mdy);
      position: absolute;
      left: 10px;
      top: 50%;
      transform: translateY(-50%);
      color: #231717;
      font-weight: 600;
      font-size: inherit;
      pointer-events: none;
      white-space: nowrap;
    }
    input[type="date"].enasia-mdy-date[data-mdy-empty="1"]::before {
      color: #8c7b77;
      font-weight: 400;
    }
    input[type="date"].enasia-mdy-date::-webkit-calendar-picker-indicator {
      position: relative;
      z-index: 2;
      cursor: pointer;
      opacity: 0.85;
    }
  `;
  document.head.appendChild(style);

  function toMDY(val) {
    if (!val) return "";
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(val).trim());
    return m ? `${m[2]}/${m[3]}/${m[1]}` : String(val);
  }

  function syncInput(el) {
    if (!el || el.type !== "date") return;
    if (!el.classList.contains("enasia-mdy-date")) {
      el.classList.add("enasia-mdy-date");
      el.addEventListener("input", () => syncInput(el));
      el.addEventListener("change", () => syncInput(el));
      el.addEventListener("click", () => {
        if (typeof el.showPicker === "function") {
          try { el.showPicker(); } catch (e) {}
        }
      });
    }
    const formatted = toMDY(el.value);
    if (formatted) {
      el.setAttribute("data-mdy", formatted);
      el.removeAttribute("data-mdy-empty");
    } else {
      el.setAttribute("data-mdy", "MM/DD/YYYY");
      el.setAttribute("data-mdy-empty", "1");
    }
  }

  function syncAll() {
    document.querySelectorAll('input[type="date"]').forEach(syncInput);
  }

  // Catch programmatic .value = 'YYYY-MM-DD' updates (e.g. End Date calculators)
  const desc = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value");
  if (desc && desc.set && desc.get) {
    Object.defineProperty(HTMLInputElement.prototype, "value", {
      configurable: true,
      get() { return desc.get.call(this); },
      set(v) {
        desc.set.call(this, v);
        if (this.type === "date") syncInput(this);
      },
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", syncAll);
  } else {
    syncAll();
  }
  window.addEventListener("load", syncAll);
  // Sync dynamically inserted dialogs/forms (e.g. Office Database)
  const obs = new MutationObserver(() => syncAll());
  if (document.body) {
    obs.observe(document.body, { childList: true, subtree: true });
  } else {
    document.addEventListener("DOMContentLoaded", () => obs.observe(document.body, { childList: true, subtree: true }));
  }
})();
