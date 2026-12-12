/** 结构化属性编辑器：对象/数组/标量逐项编辑，避免作者手写 JSON。 */

import { button, el, input, select, textarea } from "./ui.js";

const TYPE_OPTIONS = [
  { value: "string", label: "文本" },
  { value: "number", label: "数字" },
  { value: "boolean", label: "布尔" },
  { value: "null", label: "空值" },
  { value: "object", label: "对象" },
  { value: "array", label: "数组" },
];

function typeOf(value) {
  if (value === null || value === undefined) return "null";
  if (Array.isArray(value)) return "array";
  if (typeof value === "object") return "object";
  if (typeof value === "number") return "number";
  if (typeof value === "boolean") return "boolean";
  return "string";
}

function typeLabel(type) {
  return TYPE_OPTIONS.find((item) => item.value === type)?.label || type;
}

function emptyValue(type) {
  if (type === "number") return 0;
  if (type === "boolean") return false;
  if (type === "null") return null;
  if (type === "object") return {};
  if (type === "array") return [];
  return "";
}

function scalarEditor(value) {
  const type = typeOf(value);
  const node = el("div", "prop-scalar");
  if (type === "boolean") {
    const box = input({ type: "checkbox" });
    box.checked = Boolean(value);
    node.append(box);
    return { node, getValue: () => box.checked };
  }
  if (type === "null") {
    node.append(el("span", "hint", "空值"));
    return { node, getValue: () => null };
  }
  if (type === "number") {
    const field = input({
      type: "number",
      step: "any",
      value: Number.isFinite(value) ? value : 0,
    });
    node.append(field);
    return {
      node,
      getValue: () => {
        const number = Number(field.value);
        if (!Number.isFinite(number)) {
          throw new Error("数字属性必须是有效数字");
        }
        return number;
      },
    };
  }
  const field = textarea({ value: String(value ?? ""), rows: 2 });
  node.append(field);
  return { node, getValue: () => field.value };
}

function nestedEditor(value, label) {
  const editor =
    typeOf(value) === "object"
      ? objectEditor(value)
      : typeOf(value) === "array"
        ? arrayEditor(value)
        : scalarEditor(value);
  if (typeOf(value) !== "object" && typeOf(value) !== "array") {
    return editor;
  }
  const details = el("details", "prop-nested");
  const summary = el("summary", "");
  const size =
    typeOf(value) === "object"
      ? Object.keys(value).length
      : value.length;
  summary.textContent = `${label} · ${size} 项`;
  details.append(summary, editor.node);
  return { node: details, getValue: editor.getValue, setValue: editor.setValue };
}

function objectEditor(value) {
  const root = el("div", "prop-editor");
  const list = el("div", "prop-list");
  const entries = [];

  const addEntry = (key, item) => {
    const row = el("div", "prop-row");
    const head = el("div", "prop-row-head");
    const keyInput = input({
      value: key,
      placeholder: "属性名",
    });
    keyInput.className = "prop-key";
    const type = select(TYPE_OPTIONS, typeOf(item));
    type.className = "prop-type";
    const remove = button("×", "prop-remove", () => {
      const index = entries.findIndex((entry) => entry.row === row);
      if (index >= 0) entries.splice(index, 1);
      row.remove();
    });
    remove.title = "移除属性";
    head.append(keyInput, type, remove);
    const valueWrap = el("div", "prop-value");
    let editor = nestedEditor(item, typeLabel(type.value));
    valueWrap.append(editor.node);
    type.addEventListener("change", () => {
      editor = nestedEditor(
        emptyValue(type.value),
        typeLabel(type.value),
      );
      valueWrap.replaceChildren(editor.node);
    });
    row.append(head, valueWrap);
    list.append(row);
    entries.push({
      row,
      keyInput,
      get type() {
        return type.value;
      },
      get editor() {
        return editor;
      },
    });
  };

  const build = (data) => {
    list.replaceChildren();
    entries.length = 0;
    for (const [key, item] of Object.entries(data || {})) {
      addEntry(key, item);
    }
  };
  build(value);

  const add = button("添加属性", "link-button", () => addEntry("", ""));
  add.type = "button";
  root.append(list, add);

  const getValue = (path = "") => {
    const result = {};
    const seen = new Set();
    for (const entry of entries) {
      const key = entry.keyInput.value.trim();
      if (!key) throw new Error("属性名不能为空");
      if (seen.has(key)) throw new Error(`属性名重复: ${key}`);
      seen.add(key);
      const label = path ? `${path}.${key}` : key;
      result[key] = entry.editor.getValue(label);
    }
    return result;
  };

  return { node: root, getValue, setValue: build };
}

function arrayEditor(value) {
  const root = el("div", "prop-editor");
  const list = el("div", "prop-list");
  const entries = [];

  const addItem = (item) => {
    const row = el("div", "prop-row");
    const head = el("div", "prop-row-head");
    const type = select(TYPE_OPTIONS, typeOf(item));
    type.className = "prop-type";
    const remove = button("×", "prop-remove", () => {
      const index = entries.findIndex((entry) => entry.row === row);
      if (index >= 0) entries.splice(index, 1);
      row.remove();
    });
    remove.title = "移除数组项";
    head.append(el("span", "prop-index", String(entries.length + 1)), type, remove);
    const valueWrap = el("div", "prop-value");
    let editor = nestedEditor(item, typeLabel(type.value));
    valueWrap.append(editor.node);
    type.addEventListener("change", () => {
      editor = nestedEditor(
        emptyValue(type.value),
        typeLabel(type.value),
      );
      valueWrap.replaceChildren(editor.node);
    });
    row.append(head, valueWrap);
    list.append(row);
    entries.push({
      row,
      get editor() {
        return editor;
      },
    });
  };

  const build = (items) => {
    list.replaceChildren();
    entries.length = 0;
    for (const item of items || []) addItem(item);
  };
  build(value);

  const add = button("添加项", "link-button", () => addItem(""));
  add.type = "button";
  root.append(list, add);

  const getValue = (path = "") => {
    return entries.map((entry, index) =>
      entry.editor.getValue(`${path}[${index}]`),
    );
  };

  return { node: root, getValue, setValue: build };
}

export function propertyEditor(value) {
  const type = typeOf(value);
  if (type === "object") return objectEditor(value);
  if (type === "array") return arrayEditor(value);
  const editor = scalarEditor(value);
  return {
    node: editor.node,
    getValue: () => editor.getValue(),
    setValue: () => {},
  };
}
