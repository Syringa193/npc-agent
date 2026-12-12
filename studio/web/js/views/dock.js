/** 底部运行坞：输出、事件、回合与用量的紧凑窗口。 */

import { roleName } from "./helpers.js";
import {
  badge,
  button,
  clear,
  el,
  empty,
  formatNumber,
  jsonText,
} from "../ui.js";

const TABS = [
  { id: "output", label: "输出" },
  { id: "trace", label: "事件" },
  { id: "turns", label: "回合" },
  { id: "usage", label: "用量" },
];

function outputBody(data) {
  const list = el("div", "dock-list");
  const outputs = (data.outputs || []).slice(-30).reverse();
  if (!outputs.length) return empty("还没有输出。");
  for (const output of outputs) {
    const row = el("div", "dock-row");
    row.append(
      el("strong", "", roleName(data.project.roles, output.role_id)),
      el("span", "dock-text", output.text || `动作：${output.action_type || ""}`),
    );
    list.append(row);
  }
  return list;
}

function traceBody(data) {
  const list = el("div", "dock-list");
  const events = (data.trace || []).slice(-40).reverse();
  if (!events.length) return empty("还没有事件。");
  for (const item of events) {
    const row = el("div", "dock-row");
    row.append(
      el("span", "dock-seq", `#${item.sequence}`),
      el("strong", "", item.name),
      el("span", "dock-text", jsonText(item.data).slice(0, 180)),
    );
    list.append(row);
  }
  return list;
}

function turnsBody(data) {
  const list = el("div", "dock-list");
  const steps = (data.steps || []).slice(-30).reverse();
  if (!steps.length) return empty("还没有回合步骤。");
  for (const step of steps) {
    const row = el("div", "dock-row");
    row.append(
      el("strong", "", `${roleName(data.project.roles, step.role_id)} · ${step.step_index}`),
      el("span", "dock-text", step.say || step.partial || `${step.action_count} 动作 / ${step.effect_count} 效果`),
      badge(`${formatNumber(step.usage?.total_tokens || 0)} tok`, "subtle"),
    );
    list.append(row);
  }
  return list;
}

function usageBody(data) {
  const usage = data.session?.usage || {};
  const summary = usage.session || usage;
  const list = el("div", "dock-list");
  const rows = [
    ["Prompt", summary.prompt_tokens],
    ["Completion", summary.completion_tokens],
    ["Total", summary.total_tokens],
    ["Cache read", summary.cache_read_tokens],
    ["Cost", summary.cost],
  ];
  for (const [label, value] of rows) {
    const row = el("div", "dock-row");
    row.append(el("strong", "", label), el("span", "dock-text", formatNumber(value)));
    list.append(row);
  }
  return list;
}

export function renderDock(container, data, state, actions) {
  clear(container);
  container.classList.toggle("collapsed", Boolean(state.dockCollapsed));
  const head = el("div", "dock-head");
  const tabs = el("div", "dock-tabs");
  for (const tab of TABS) {
    tabs.append(
      button(tab.label, state.dockTab === tab.id ? "dock-tab active" : "dock-tab", () =>
        actions.setDockTab(tab.id),
      ),
    );
  }
  head.append(tabs);
  const counts = {
    output: data.outputs_total,
    trace: data.trace_total,
    turns: data.steps_total,
  };
  if (counts[state.dockTab] !== undefined) {
    head.append(el("span", "counter", String(counts[state.dockTab] || 0)));
  }
  head.append(
    button(state.dockCollapsed ? "展开" : "收起", "ghost small", () =>
      actions.toggleDock(),
    ),
  );
  container.append(head);
  if (state.dockCollapsed) return;
  const body = el("div", "dock-body");
  if (state.dockTab === "trace") body.append(traceBody(data));
  else if (state.dockTab === "turns") body.append(turnsBody(data));
  else if (state.dockTab === "usage") body.append(usageBody(data));
  else body.append(outputBody(data));
  container.append(body);
}
