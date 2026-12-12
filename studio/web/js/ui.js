/** 通用 DOM、表单、模态框与提示工具。所有文本都通过 textContent 写入。 */

let modalClose = null;

export function el(tag, className = "", text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

export function clear(node) {
  node.replaceChildren();
  return node;
}

export function button(label, variant = "", onClick = null, options = {}) {
  const node = el("button", `button ${variant}`.trim(), label);
  node.type = options.type || "button";
  if (options.title) node.title = options.title;
  if (options.disabled) node.disabled = true;
  if (onClick) {
    node.addEventListener("click", (event) => {
      try {
        const result = onClick(event);
        if (result && typeof result.catch === "function") {
          result.catch((error) => {
            if (!error._handled) toast(error.message || String(error), true);
          });
        }
      } catch (error) {
        if (!error._handled) toast(error.message || String(error), true);
      }
    });
  }
  return node;
}

export function input(options = {}) {
  const node = el("input");
  node.type = options.type || "text";
  if (options.value !== undefined && options.value !== null) {
    node.value = String(options.value);
  }
  if (options.placeholder) node.placeholder = options.placeholder;
  if (options.id) node.id = options.id;
  if (options.min !== undefined) node.min = String(options.min);
  if (options.max !== undefined) node.max = String(options.max);
  if (options.step !== undefined) node.step = String(options.step);
  if (options.disabled) node.disabled = true;
  if (options.required) node.required = true;
  return node;
}

export function textarea(options = {}) {
  const node = el("textarea");
  node.rows = options.rows || 3;
  if (options.value !== undefined && options.value !== null) {
    node.value = String(options.value);
  }
  if (options.placeholder) node.placeholder = options.placeholder;
  if (options.id) node.id = options.id;
  if (options.disabled) node.disabled = true;
  return node;
}

export function select(options, value, attrs = {}) {
  const node = el("select");
  if (attrs.id) node.id = attrs.id;
  if (attrs.multiple) node.multiple = true;
  if (attrs.size) node.size = attrs.size;
  if (attrs.disabled) node.disabled = true;
  for (const option of options) {
    const item = el("option", "", option.label);
    item.value = option.value;
    if (option.value === value) item.selected = true;
    node.append(item);
  }
  return node;
}

export function multiSelect(options, selected = [], size = 4) {
  const node = select(options, "", { multiple: true, size });
  const values = new Set(selected || []);
  for (const option of node.options) {
    option.selected = values.has(option.value);
  }
  return node;
}

export function selectedValues(node) {
  return [...node.selectedOptions].map((option) => option.value);
}

export function field(label, control, hint = "", className = "") {
  const wrap = el("label", `field ${className}`.trim());
  wrap.append(el("span", "field-label", label), control);
  if (control.multiple) {
    const row = el("small", "hint multi-hint");
    const count = el("span", "multi-count", "");
    const update = () => {
      count.textContent = `已选 ${control.selectedOptions.length} 项`;
    };
    const selectAll = el("button", "link-button", "全选");
    selectAll.type = "button";
    selectAll.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      for (const option of control.options) option.selected = true;
      control.dispatchEvent(new Event("change", { bubbles: true }));
      update();
    });
    const clear = el("button", "link-button", "清空");
    clear.type = "button";
    clear.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      for (const option of control.options) option.selected = false;
      control.dispatchEvent(new Event("change", { bubbles: true }));
      update();
    });
    control.addEventListener("change", update);
    row.append(
      el("span", "", "按住 Ctrl / Cmd 多选 · "),
      count,
      el("span", "multi-actions", ""),
    );
    row.lastChild.append(selectAll, clear);
    wrap.append(row);
    update();
  }
  if (hint) wrap.append(el("small", "hint", hint));
  return wrap;
}

export function checkbox(label, checked = false) {
  const wrap = el("label", "check-item");
  const node = input({ type: "checkbox" });
  node.checked = Boolean(checked);
  wrap.append(node, el("span", "", label));
  wrap.input = node;
  return wrap;
}

export function formGrid(...children) {
  const node = el("div", "form-grid");
  for (const child of children) if (child) node.append(child);
  return node;
}

export function formActions(...children) {
  const node = el("div", "form-actions");
  const group = el("div", "button-row");
  for (const child of children) if (child) group.append(child);
  node.append(group);
  return node;
}

export function empty(text) {
  return el("div", "empty", text);
}

export function badge(text, variant = "") {
  return el("span", `badge ${variant}`.trim(), text);
}

export function hint(text) {
  return el("p", "hint", text);
}

export function panel(title, extra = null) {
  const node = el("section", "panel");
  const head = el("div", "section-heading");
  head.append(el("h2", "", title));
  if (extra) head.append(extra);
  node.append(head);
  return node;
}

export function kv(label, value) {
  const row = el("div", "kv");
  row.append(el("span", "kv-label", label), el("span", "kv-value", value));
  return row;
}

export function progressBar(value, max) {
  const wrap = el("div", "progress");
  const fill = el("div", "progress-fill");
  const total = Math.max(0, max || 0);
  const ratio = total ? Math.min(1, Math.max(0, value / total)) : 0;
  fill.style.width = `${Math.round(ratio * 100)}%`;
  wrap.append(fill);
  return wrap;
}

const TOAST_LIMIT = 4;

export function clearToasts() {
  const root = document.getElementById("toast-root");
  if (root) root.replaceChildren();
}

export function toast(message, isError = false) {
  const root = document.getElementById("toast-root");
  if (!root) return;
  const text = String(message ?? "").trim();
  if (!text) return;
  for (const existing of [...root.children]) {
    if (existing.dataset.message === text) existing.remove();
  }
  const node = el("div", isError ? "toast error" : "toast");
  node.dataset.message = text;
  node.setAttribute("role", isError ? "alert" : "status");
  const close = el("button", "toast-close", "×");
  close.type = "button";
  close.title = "关闭提示";
  node.append(el("span", "toast-text", text), close);
  const dismiss = () => {
    window.clearTimeout(timer);
    node.remove();
  };
  close.addEventListener("click", dismiss);
  const timer = window.setTimeout(dismiss, isError ? 8000 : 3500);
  root.append(node);
  while (root.children.length > TOAST_LIMIT) root.firstElementChild.remove();
}

function appendBody(container, body) {
  if (!body) return;
  if (Array.isArray(body)) {
    for (const item of body) appendBody(container, item);
    return;
  }
  if (body instanceof Node) {
    container.append(body);
    return;
  }
  container.append(el("p", "", String(body)));
}

export function openModal({
  title,
  body,
  submitLabel = "保存",
  cancelLabel = "取消",
  onSubmit = null,
  onCancel = null,
  onReady = null,
  wide = false,
  danger = false,
}) {
  closeModal();
  const root = document.getElementById("modal-root");
  const backdrop = el("div", "modal-backdrop");
  const card = el("div", `modal${wide ? " wide" : ""}`);
  const head = el("div", "modal-head");
  head.append(el("h2", "", title));
  const close = button("×", "ghost icon", () => requestClose());
  head.append(close);
  const form = el("form", "modal-form");
  const bodyNode = el("div", "modal-body");
  appendBody(bodyNode, body);
  const errorNode = el("p", "modal-error");
  errorNode.hidden = true;
  const footer = el("div", "modal-actions");
  const cancel = button(cancelLabel, "ghost", () => requestClose());
  const submit = button(submitLabel, danger ? "danger" : "primary", null, {
    type: "submit",
  });
  footer.append(cancel, submit);
  form.append(bodyNode, errorNode, footer);
  card.append(head, form);
  backdrop.append(card);
  root.append(backdrop);

  let settled = false;
  function requestClose(cancelled = true) {
    if (settled) return;
    settled = true;
    document.removeEventListener("keydown", onKey);
    backdrop.remove();
    modalClose = null;
    if (cancelled && onCancel) onCancel();
  }
  function onKey(event) {
    if (event.key === "Escape") requestClose();
  }
  modalClose = requestClose;
  document.addEventListener("keydown", onKey);
  backdrop.addEventListener("click", (event) => {
    if (event.target === backdrop) requestClose();
  });
  const setSubmittable = (allowed, reason = "") => {
    submit.disabled = !allowed;
    if (reason) submit.title = reason;
    else submit.removeAttribute("title");
  };
  const setError = (message = "") => {
    errorNode.textContent = message;
    errorNode.hidden = !message;
  };
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    if (!onSubmit) {
      requestClose(false);
      return;
    }
    setError("");
    submit.disabled = true;
    cancel.disabled = true;
    try {
      await onSubmit();
      requestClose(false);
    } catch (error) {
      setError(error.message || String(error));
      submit.disabled = false;
      cancel.disabled = false;
    }
  });
  if (onReady) {
    onReady({ submit, form, card, setError, setSubmittable });
  }
  window.setTimeout(() => {
    const first = card.querySelector("input,textarea,select");
    if (first) first.focus();
  }, 0);
  return { close: requestClose, setError, setSubmittable };
}

export function closeModal() {
  if (modalClose) modalClose(false);
}

export function confirmDialog(message, options = {}) {
  return new Promise((resolve) => {
    let answered = false;
    openModal({
      title: options.title || "确认",
      body: el("p", "confirm-text", message),
      submitLabel: options.confirmLabel || "确认",
      danger: options.danger !== false,
      onSubmit: () => {
        answered = true;
        resolve(true);
      },
      onCancel: () => {
        if (!answered) resolve(false);
      },
    });
  });
}

export function jsonText(value) {
  if (value === null || value === undefined) return "";
  return JSON.stringify(value, null, 2);
}

export function idsFromText(text) {
  return String(text || "")
    .split(/[,\n]/)
    .map((item) => item.trim())
    .filter(Boolean);
}

export function textFromIds(values) {
  return (values || []).join(", ");
}

export function formatTime(timestamp) {
  if (!timestamp) return "—";
  const date = new Date(timestamp * 1000);
  return date.toLocaleString("zh-CN", { hour12: false });
}

export function formatNumber(value) {
  const number = Number(value || 0);
  return number.toLocaleString("zh-CN");
}
