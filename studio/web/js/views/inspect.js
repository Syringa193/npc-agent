/** 调试模式：事件流、回合、变化、用量、提交与角色历史/记录。 */

import {
  findRequestForTurn,
  findStepForTurn,
  roleName,
  roleOptions,
  selectionMatches,
  stepLabel,
  turnSelectionKey,
} from "./helpers.js";
import {
  badge,
  button,
  checkbox,
  el,
  empty,
  formatNumber,
  formatTime,
  hint,
  input,
  jsonText,
  kv,
  panel,
  select,
  toast,
} from "../ui.js";

function estimateTokens(value) {
  const text = String(value || "");
  if (!text) return 0;
  let cjk = 0;
  for (const char of text) {
    if (/[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]/u.test(char)) {
      cjk += 1;
    }
  }
  return Math.ceil(cjk * 1.5 + (text.length - cjk) / 4);
}

function modelRequests(data) {
  return (data.trace || []).filter((item) => item.name === "model_request");
}

function messageText(message) {
  const content = message?.content;
  if (typeof content === "string") return content;
  if (content === null || content === undefined) return "";
  return jsonText(content);
}

async function copyPrompt(messages) {
  const text = messages
    .map((message) => `[${message.role || "unknown"}]\n${messageText(message)}`)
    .join("\n\n");
  try {
    await navigator.clipboard.writeText(text);
    toast("Prompt 已复制");
  } catch {
    toast("复制失败；浏览器未授权剪贴板", true);
  }
}

function messageCard(message, index) {
  const card = el("article", "message-card");
  const head = el("div", "message-head");
  const role = String(message?.role || "unknown");
  head.append(
    badge(role, role === "system" ? "blue" : role === "assistant" ? "green" : "subtle"),
    el("span", "message-meta", `#${index + 1} · 约 ${estimateTokens(messageText(message))} tok`),
  );
  if (message?.tool_call_id) {
    head.append(el("span", "message-meta", `call ${message.tool_call_id}`));
  }
  card.append(head);
  const text = messageText(message);
  if (text) {
    if (text.length > 1200) {
      const details = el("details", "advanced message-long");
      details.append(el("summary", "", `展开全文 · ${text.length} 字符`));
      details.append(el("pre", "message-text", text));
      card.append(details);
    } else {
      card.append(el("pre", "message-text", text));
    }
  }
  if (message?.tool_calls?.length) {
    const details = el("details", "advanced");
    details.append(el("summary", "", `工具调用 · ${message.tool_calls.length}`));
    details.append(el("pre", "json-block compact", jsonText(message.tool_calls)));
    card.append(details);
  }
  return card;
}

const TRACE_ISSUE_KINDS = new Set([
  "input_dropped",
  "inbound_event_dropped",
  "effect_dropped",
  "route_drop",
  "route_middleware_error",
  "route_middleware_invalid",
  "action_rejected",
  "turn_aborted",
  "runtime_error",
  "output_failed",
  "compensation_needed",
  "model_error",
  "model_partial",
  "meeting_interrupted",
]);

function isTraceIssue(item) {
  if (TRACE_ISSUE_KINDS.has(item.name)) return true;
  if (item.name === "activation_decided" && item.data?.activated === false) {
    return true;
  }
  if (item.name === "effect_result" && item.data?.accepted === false) {
    return true;
  }
  if (item.name === "action_result" && item.data?.ok === false) {
    return true;
  }
  return false;
}

function shortId(value, length = 10) {
  const text = String(value || "");
  return text.length > length ? `${text.slice(0, length)}…` : text || "—";
}

function traceTurnInfo(data, turnId) {
  const step = findStepForTurn(data, turnId);
  if (!step) return { label: "未关联回合", role: "", seq: null };
  const role = roleName(data.project.roles, step.role_id);
  return {
    label: `运行回合 #${step.turn_seq || "?"} · ${role}`,
    role,
    seq: Number.isFinite(step.turn_seq) ? step.turn_seq : null,
  };
}

function formatTraceId(value) {
  const text = String(value || "").replace(/^trace:/, "");
  return text ? `trace ${shortId(text)}` : "";
}

function traceGroupTitle(data, group) {
  if (!group.traceId) return `无 trace 事件（${group.items.length}）`;
  const infos = [...group.turns.keys()]
    .filter((turnId) => turnId && turnId !== "__none__")
    .map((turnId) => traceTurnInfo(data, turnId));
  const roles = [...new Set(infos.map((info) => info.role).filter(Boolean))];
  const turnCount = [...group.turns.keys()].filter(
    (turnId) => turnId && turnId !== "__none__",
  ).length;
  if (roles.length) {
    if (turnCount === 1 && infos[0]?.seq !== null) {
      return `${roles.join("、")} · 运行回合 #${infos[0].seq}`;
    }
    return `${roles.join("、")} · ${turnCount || 1} 个运行回合`;
  }
  return turnCount ? "系统事件" : "trace 事件";
}

function traceGroups(items) {
  const groups = new Map();
  for (const item of items) {
    const data = item.data || {};
    const traceId = typeof data.trace_id === "string" ? data.trace_id : "";
    const turnId = typeof data.turn_id === "string" ? data.turn_id : "";
    const groupKey = traceId || "__none__";
    let group = groups.get(groupKey);
    if (!group) {
      group = { key: groupKey, traceId, items: [], turns: new Map() };
      groups.set(groupKey, group);
    }
    group.items.push(item);
    const turnKey = turnId || "__none__";
    let turn = group.turns.get(turnKey);
    if (!turn) {
      turn = { turnId, items: [] };
      group.turns.set(turnKey, turn);
    }
    turn.items.push(item);
  }
  return [...groups.values()];
}

function traceRow(item, snapshot, state, actions) {
  const row = button(
    "",
    selectionMatches(state.selection, "trace", item.sequence)
      ? "select-row active"
      : "select-row",
    () => actions.select("trace", item.sequence),
  );
  const payload = item.data || {};
  row.dataset.kind = item.name;
  row.dataset.issue = isTraceIssue(item) ? "1" : "";
  row.dataset.search = (
    `${item.name} #${item.sequence} ${payload.trace_id || ""} ` +
    `${payload.turn_id || ""} ${jsonText(payload).slice(0, 400)}`
  ).toLowerCase();
  const text = el("div", "select-row-text");
  const turn = payload.turn_id
    ? traceTurnInfo(snapshot, payload.turn_id)
    : null;
  text.append(
    el("strong", "", item.name),
    el(
      "small",
      "",
      `#${item.sequence}${
        payload.turn_id ? ` · ${turn?.label || "回合"}` : ""
      }`,
    ),
  );
  if (payload.turn_id) row.title = payload.turn_id;
  row.append(text);
  if (isTraceIssue(item)) row.append(badge("异常", "warn"));
  return row;
}

function traceView(container, data, state, actions) {
  const items = [...(data.trace || [])].reverse();
  const master = el("section", "master panel");
  const head = el("div", "section-heading");
  head.append(el("h2", "", "事件流"));
  head.append(el("span", "counter", String(data.trace_total || 0)));
  master.append(head);

  const toolbar = el("div", "list-toolbar");
  const kinds = [...new Set(items.map((item) => item.name))].sort();
  const kindFilter = select(
    [{ value: "", label: "全部事件" }, ...kinds.map((kind) => ({ value: kind, label: kind }))],
    "",
  );
  const search = input({ placeholder: "搜索事件、trace、turn 或载荷…" });
  const issues = checkbox("只看异常", Boolean(state.traceIssues));
  const issueCount = items.filter(isTraceIssue).length;
  toolbar.append(kindFilter, search, issues);
  if (issueCount) toolbar.append(badge(`${issueCount} 异常`, "warn"));
  master.append(toolbar);

  const list = el("div", "list-stack trace-list");
  const groups = traceGroups(items);
  groups.forEach((group, groupIndex) => {
    const groupNode = el("details", "trace-group advanced");
    groupNode.open = groupIndex === 0;
    const summary = el("summary", "");
    const title = el("div", "trace-group-title");
    title.append(el("strong", "", traceGroupTitle(data, group)));
    title.append(
      el(
        "small",
        "",
        group.traceId
          ? formatTraceId(group.traceId)
          : group.turns.size > 1
            ? "按运行回合分组"
            : "未关联 trace",
      ),
    );
    summary.append(
      title,
      badge(group.traceId ? "trace" : "无 trace", "subtle"),
      badge(`${group.items.length} 事件`, "subtle"),
    );
    groupNode.append(summary);
    for (const turn of group.turns.values()) {
      if (!turn.turnId || group.turns.size === 1) {
        for (const item of turn.items) {
          groupNode.append(traceRow(item, data, state, actions));
        }
        continue;
      }
      const turnNode = el("details", "trace-turn");
      const turnSummary = el("summary", "");
      const info = traceTurnInfo(data, turn.turnId);
      turnSummary.append(
        el("strong", "", info.label),
        badge(`${turn.items.length} 事件`, "subtle"),
      );
      turnSummary.title = turn.turnId;
      turnNode.append(turnSummary);
      for (const item of turn.items) {
        turnNode.append(traceRow(item, data, state, actions));
      }
      groupNode.append(turnNode);
    }
    list.append(groupNode);
  });
  const noMatch = empty("没有匹配的事件。");
  noMatch.hidden = true;
  if (!items.length) list.append(empty("还没有事件。"));
  master.append(list, noMatch);

  const applyFilter = () => {
    const kind = kindFilter.value;
    const query = search.value.trim().toLowerCase();
    const issuesOnly = issues.input.checked;
    state.traceIssues = issuesOnly;
    let visible = 0;
    for (const row of list.querySelectorAll(".select-row")) {
      const show =
        (!kind || row.dataset.kind === kind) &&
        (!query || row.dataset.search.includes(query)) &&
        (!issuesOnly || row.dataset.issue === "1");
      row.hidden = !show;
      if (show) visible += 1;
    }
    for (const group of list.querySelectorAll(
      "details.trace-group, details.trace-turn",
    )) {
      const hasVisible = [...group.querySelectorAll(".select-row")].some(
        (row) => !row.hidden,
      );
      group.hidden = !hasVisible;
      if (hasVisible && (kind || query || issuesOnly)) group.open = true;
    }
    noMatch.hidden = visible > 0 || (!kind && !query && !issuesOnly);
  };
  kindFilter.addEventListener("change", applyFilter);
  search.addEventListener("input", applyFilter);
  issues.input.addEventListener("change", applyFilter);

  const detail = el("section", "detail panel");
  const selected = (data.trace || []).find(
    (item) => state.selection?.type === "trace" && item.sequence === state.selection.id,
  );
  if (!selected) {
    detail.append(empty("选择一条事件查看原始载荷。"));
  } else {
    const detailHead = el("div", "section-heading");
    detailHead.append(el("h2", "", selected.name));
    detailHead.append(badge(`#${selected.sequence}`, "subtle"));
    detail.append(detailHead);
    const turnId = String(selected.data?.turn_id || "");
    const step = findStepForTurn(data, turnId);
    const request = findRequestForTurn(data, turnId);
    const actionRow = el("div", "button-row");
    if (selected.name === "model_request") {
      actionRow.append(
        button("打开请求视图", "primary small", () =>
          actions.goTo("inspect", "requests", {
            type: "request",
            id: selected.sequence,
          }),
        ),
      );
    }
    if (step) {
      actionRow.append(
        button("查看所属回合", "ghost small", () =>
          actions.goTo("inspect", "turns", {
            type: "turn",
            id: turnSelectionKey(step),
          }),
        ),
      );
    }
    if (request && selected.name !== "model_request") {
      actionRow.append(
        button("查看请求", "ghost small", () =>
          actions.goTo("inspect", "requests", {
            type: "request",
            id: request.sequence,
          }),
        ),
      );
    }
    if (actionRow.children.length) detail.append(actionRow);
    detail.append(el("pre", "json-block", jsonText(selected.data)));
  }
  const wrap = el("div", "master-detail");
  wrap.append(master, detail);
  container.append(wrap);
}

function requestsView(container, data, state, actions) {
  const requests = modelRequests(data);
  const master = el("section", "master panel");
  const head = el("div", "section-heading");
  head.append(el("h2", "", "请求上下文"));
  head.append(el("span", "counter", String(requests.length)));
  master.append(head);

  const toolbar = el("div", "list-toolbar");
  const roleFilter = select(
    [
      { value: "", label: "全部角色" },
      ...roleOptions(data.project.roles),
    ],
    "",
  );
  const search = input({ placeholder: "搜索请求内容…" });
  toolbar.append(roleFilter, search);
  master.append(toolbar);

  const list = el("div", "list-stack");
  for (const item of [...requests].reverse()) {
    const payload = item.data || {};
    const messages = Array.isArray(payload.messages) ? payload.messages : [];
    const roleId = String(payload.role_id || "");
    const row = button(
      "",
      selectionMatches(state.selection, "request", item.sequence)
        ? "select-row active"
        : "select-row",
      () => actions.select("request", item.sequence),
    );
    row.dataset.role = roleId;
    row.dataset.search = `${roleId} ${payload.model || ""} ${messages
      .slice(-2)
      .map(messageText)
      .join("\n")}`.toLowerCase();
    const text = el("div", "select-row-text");
    const last = [...messages].reverse().find((message) => message.role === "user");
    const summary = last
      ? messageText(last).split("\n")[0].slice(0, 80)
      : `${messages.length} 条消息`;
    text.append(
      el("strong", "", `${roleName(data.project.roles, roleId)} · #${item.sequence}`),
      el("small", "", summary),
    );
    row.append(text, badge(payload.model || "model", "subtle"));
    list.append(row);
  }
  const noMatch = empty("没有匹配的请求。");
  noMatch.hidden = true;
  if (!list.children.length) list.append(empty("还没有模型请求。运行一个故事步骤后会出现。"));
  master.append(list, noMatch);

  const applyFilter = () => {
    const roleId = roleFilter.value;
    const query = search.value.trim().toLowerCase();
    let visible = 0;
    for (const row of list.children) {
      if (!row.dataset.search) continue;
      const show =
        (!roleId || row.dataset.role === roleId) &&
        (!query || row.dataset.search.includes(query));
      row.hidden = !show;
      if (show) visible += 1;
    }
    noMatch.hidden = visible > 0 || (!roleId && !query);
  };
  roleFilter.addEventListener("change", applyFilter);
  search.addEventListener("input", applyFilter);

  const detail = el("section", "detail panel");
  const selected = requests.find(
    (item) =>
      state.selection?.type === "request" && item.sequence === state.selection.id,
  );
  if (!selected) {
    detail.append(empty("选择一条请求查看最终消息。"));
  } else {
    const payload = selected.data || {};
    const messages = Array.isArray(payload.messages) ? payload.messages : [];
    const actionsCount = messages.reduce(
      (total, message) => total + (message.tool_calls?.length || 0),
      0,
    );
    const detailHead = el("div", "section-heading");
    detailHead.append(
      el("h2", "", `${roleName(data.project.roles, payload.role_id)} · 请求 #${selected.sequence}`),
      badge(payload.model || "model", "subtle"),
    );
    detail.append(detailHead);
    const body = el("div", "detail-body");
    const step = findStepForTurn(data, payload.turn_id);
    const linkRow = el("div", "button-row");
    if (step) {
      linkRow.append(
        button("查看所属回合", "ghost small", () =>
          actions.goTo("inspect", "turns", {
            type: "turn",
            id: turnSelectionKey(step),
          }),
        ),
      );
    }
    linkRow.append(
      button("复制 Prompt", "ghost small", () => copyPrompt(messages)),
    );
    body.append(linkRow);
    body.append(
      kv("turn", payload.turn_id || "—"),
      kv("模型", payload.model || "provider 默认"),
      kv("温度 / max_tokens", `${payload.temperature ?? "—"} / ${payload.max_tokens ?? "—"}`),
      kv(
        "消息 / 估算",
        `${messages.length} 条 · 约 ${formatNumber(
          messages.reduce((total, message) => total + estimateTokens(messageText(message)), 0),
        )} tok`,
      ),
      kv("工具声明 / 调用", `${payload.tools?.length || 0} / ${actionsCount}`),
      hint("这里是发给模型的最终消息，按 model_request 记录原样展示。"),
    );
    for (let index = 0; index < messages.length; index += 1) {
      body.append(messageCard(messages[index], index));
    }
    if (!messages.length) body.append(empty("这个请求没有消息。"));
    const raw = el("details", "advanced");
    raw.append(el("summary", "", "原始请求 JSON"));
    raw.append(el("pre", "json-block compact", jsonText(payload)));
    body.append(raw);
    detail.append(body);
  }

  const wrap = el("div", "master-detail wide-detail");
  wrap.append(master, detail);
  container.append(wrap);
}

function turnKey(step) {
  return `${step.role_id}:${step.turn_id}:${step.step_index}`;
}

function turnsView(container, data, state, actions) {
  const steps = [...(data.steps || [])].reverse();
  const master = el("section", "master panel");
  const head = el("div", "section-heading");
  head.append(el("h2", "", "回合步骤"));
  head.append(el("span", "counter", String(data.steps_total || 0)));
  master.append(head);

  const toolbar = el("div", "list-toolbar");
  const roleFilter = select(
    [{ value: "", label: "全部角色" }, ...roleOptions(data.project.roles)],
    "",
  );
  const search = input({ placeholder: "搜索台词或回合…" });
  toolbar.append(roleFilter, search);
  master.append(toolbar);

  const list = el("div", "list-stack");
  for (const step of steps) {
    const key = turnKey(step);
    const row = button(
      "",
      selectionMatches(state.selection, "turn", key)
        ? "select-row active"
        : "select-row",
      () => actions.select("turn", key),
    );
    row.dataset.role = step.role_id;
    row.dataset.search = `${step.role_id} ${step.turn_id} ${step.say || ""} ${step.partial || ""}`.toLowerCase();
    const text = el("div", "select-row-text");
    text.append(
      el("strong", "", `${roleName(data.project.roles, step.role_id)} · step ${step.step_index}`),
      el("small", "", step.say || step.partial || `${step.action_count} 动作 / ${step.effect_count} 效果`),
    );
    row.append(text);
    list.append(row);
  }
  const noMatch = empty("没有匹配的回合步骤。");
  noMatch.hidden = true;
  if (!list.children.length) list.append(empty("还没有回合步骤。"));
  master.append(list, noMatch);

  const applyFilter = () => {
    const roleId = roleFilter.value;
    const query = search.value.trim().toLowerCase();
    let visible = 0;
    for (const row of list.children) {
      if (!row.dataset.search) continue;
      const show =
        (!roleId || row.dataset.role === roleId) &&
        (!query || row.dataset.search.includes(query));
      row.hidden = !show;
      if (show) visible += 1;
    }
    noMatch.hidden = visible > 0 || (!roleId && !query);
  };
  roleFilter.addEventListener("change", applyFilter);
  search.addEventListener("input", applyFilter);

  const detail = el("section", "detail panel");
  const selected = (data.steps || []).find(
    (step) => state.selection?.type === "turn" && turnKey(step) === state.selection.id,
  );
  if (!selected) {
    detail.append(empty("选择一个步骤查看指标与输出。"));
  } else {
    const detailHead = el("div", "section-heading");
    detailHead.append(
      el("h2", "", `${roleName(data.project.roles, selected.role_id)} · step ${selected.step_index}`),
      badge(selected.aborted ? "已中止" : "已提交", selected.aborted ? "warn" : "green"),
    );
    detail.append(detailHead);
    const body = el("div", "detail-body");
    if (selected.say) {
      body.append(el("p", "output-text", selected.say));
    } else if (selected.partial) {
      body.append(hint(`部分结果：${selected.partial}`));
    }
    body.append(
      kv("turn", selected.turn_id || "—"),
      kv("trace", selected.trace_id || "—"),
      kv("模型", selected.model || "—"),
      kv(
        "tokens",
        formatNumber(selected.usage?.total_tokens || 0) +
          (selected.usage?.cache_read_tokens
            ? ` · cache ${formatNumber(selected.usage.cache_read_tokens)}`
            : ""),
      ),
      kv("动作 / 效果", `${selected.action_count} / ${selected.effect_count}`),
    );
    const request = [...modelRequests(data)]
      .reverse()
      .find((item) => item.data?.turn_id === selected.turn_id);
    if (request) {
      const row = el("div", "button-row");
      row.append(
        button("查看请求上下文", "primary small", () =>
          actions.goTo("inspect", "requests", {
            type: "request",
            id: request.sequence,
          }),
        ),
      );
      body.append(row);
    }

    const related = (data.trace || []).filter(
      (item) => item.data?.turn_id === selected.turn_id,
    );
    if (related.length) {
      const relatedHead = el("div", "section-heading");
      relatedHead.append(
        el("h2", "", "本回合事件"),
        el("span", "counter", String(related.length)),
      );
      body.append(relatedHead);
      const relatedList = el("div", "list-stack");
      for (const item of [...related].reverse().slice(0, 40)) {
        const row = button(
          "",
          "select-row",
          () =>
            actions.goTo("inspect", "trace", {
              type: "trace",
              id: item.sequence,
            }),
        );
        const text = el("div", "select-row-text");
        text.append(el("strong", "", item.name), el("small", "", `#${item.sequence}`));
        row.append(text);
        relatedList.append(row);
      }
      body.append(relatedList);
    }
    const raw = el("details", "advanced");
    raw.append(el("summary", "", "原始步骤 JSON"));
    raw.append(el("pre", "json-block compact", jsonText(selected)));
    body.append(raw);
    detail.append(body);
  }
  const wrap = el("div", "master-detail wide-detail");
  wrap.append(master, detail);
  container.append(wrap);
}

function changesView(container, data) {
  const panelNode = panel("角色变化", el("span", "counter", String(data.changes_total || 0)));
  const list = el("div", "list-stack");
  for (const change of [...(data.changes || [])].reverse()) {
    const row = el("div", "select-row static");
    const text = el("div", "select-row-text");
    text.append(
      el("strong", "", change.role_id),
      el("small", "", `${change.field} · ${change.accepted ? "已提交" : `拒绝 ${change.reason || ""}`}`),
    );
    row.append(text);
    row.append(badge(change.accepted ? "已提交" : "拒绝", change.accepted ? "green" : "danger"));
    list.append(row);
  }
  if (!list.children.length) list.append(empty("还没有角色变化。"));
  panelNode.append(list);
  container.append(panelNode);
}

function usageView(container, data) {
  const usage = data.session?.usage || {};
  const summary = usage.session || usage;
  const panelNode = panel("用量", el("span", "counter", formatNumber(summary.total_tokens || 0)));
  const stats = el("div", "stat-grid");
  const entries = [
    ["Prompt", summary.prompt_tokens],
    ["Completion", summary.completion_tokens],
    ["Total", summary.total_tokens],
    ["Cache Read", summary.cache_read_tokens],
    ["Cost", summary.cost],
  ];
  for (const [label, value] of entries) {
    const card = el("div", "stat-card static");
    card.append(el("span", "", label), el("strong", "", formatNumber(value)));
    stats.append(card);
  }
  panelNode.append(stats);
  const roleUsage = usage.roles || {};
  const list = el("div", "list-stack");
  for (const [roleId, item] of Object.entries(roleUsage)) {
    const row = el("div", "select-row static");
    const text = el("div", "select-row-text");
    text.append(
      el("strong", "", roleName(data.project.roles, roleId)),
      el("small", "", `turns ${item.turns || 0} · tokens ${formatNumber(item.total_tokens || 0)}`),
    );
    row.append(text);
    list.append(row);
  }
  if (!list.children.length) list.append(empty("还没有可汇总的用量。"));
  panelNode.append(list);
  container.append(panelNode);
}

function submissionsView(container, data) {
  const panelNode = panel("提交", el("span", "counter", String(data.submissions_total || 0)));
  const list = el("div", "list-stack");
  for (const item of [...(data.submissions || [])].reverse()) {
    const row = el("div", "select-row static");
    const text = el("div", "select-row-text");
    text.append(
      el("strong", "", stepLabel(data.project, item.audience)),
      el("small", "", `${formatTime(item.created_at)} · ${item.event_count} 事件 · ${item.output_count} 输出`),
    );
    row.append(text);
    row.append(badge(item.status, item.status === "completed" ? "green" : "subtle"));
    list.append(row);
  }
  if (!list.children.length) list.append(empty("还没有提交。"));
  panelNode.append(list);
  container.append(panelNode);
}

function rolesView(container, data, state, actions) {
  const roleId = state.selection?.type === "roleTrace"
    ? state.selection.id
    : data.project.roles[0]?.id;
  const kind = state.roleTrace?.roleId === roleId ? state.roleTrace.kind : "history";
  const head = el("div", "inspect-toolbar");
  const options = roleOptions(data.project.roles);
  const roleSelect = select(options, roleId);
  roleSelect.addEventListener("change", () => {
    actions.loadRoleTrace(roleSelect.value, kind);
  });
  head.append(
    el("span", "field-label", "角色"),
    roleSelect,
  );
  const kindRow = el("div", "button-row");
  kindRow.append(
    button("历史", kind === "history" ? "primary small" : "ghost small", () =>
      actions.loadRoleTrace(roleId, "history"),
    ),
    button("记录流", kind === "records" ? "primary small" : "ghost small", () =>
      actions.loadRoleTrace(roleId, "records"),
    ),
  );
  head.append(kindRow);
  container.append(head);

  const trace = state.roleTrace;
  if (!trace || trace.roleId !== roleId) {
    container.append(empty("选择历史或记录流以加载角色数据。"));
    return;
  }
  const panelNode = panel(
    kind === "history" ? "角色历史" : "角色记录流",
    el("span", "counter", String((trace.entries || []).length)),
  );
  const list = el("div", "list-stack");
  for (const entry of trace.entries || []) {
    const row = el("div", "record-card");
    const pre = el("pre", "json-block compact", jsonText(entry));
    row.append(pre);
    list.append(row);
  }
  if (!list.children.length) list.append(empty("没有记录。"));
  panelNode.append(list);
  container.append(panelNode);
}

function topologyGraph(data, topology, members) {
  const roles = data.project.roles || [];
  if (!roles.length) return empty("还没有角色。");
  const ns = "http://www.w3.org/2000/svg";
  const width = 640;
  const height = 320;
  const cx = width / 2;
  const cy = height / 2;
  const radius = Math.min(118, 66 + roles.length * 8);
  const positions = new Map();
  roles.forEach((role, index) => {
    const angle = -Math.PI / 2 + (2 * Math.PI * index) / roles.length;
    positions.set(role.id, {
      x: cx + radius * Math.cos(angle),
      y: cy + radius * Math.sin(angle),
    });
  });
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  svg.setAttribute("class", "topology-graph");
  const defs = document.createElementNS(ns, "defs");
  const marker = document.createElementNS(ns, "marker");
  marker.setAttribute("id", "topology-arrow");
  marker.setAttribute("viewBox", "0 0 8 8");
  marker.setAttribute("refX", "7");
  marker.setAttribute("refY", "4");
  marker.setAttribute("markerWidth", "5");
  marker.setAttribute("markerHeight", "5");
  marker.setAttribute("orient", "auto-start-reverse");
  const arrow = document.createElementNS(ns, "path");
  arrow.setAttribute("d", "M0,0 L8,4 L0,8 Z");
  arrow.setAttribute("class", "topology-arrow");
  marker.append(arrow);
  defs.append(marker);
  svg.append(defs);
  for (const edge of topology.edges || []) {
    const from = positions.get(edge.source);
    const to = positions.get(edge.target);
    if (!from || !to) continue;
    const dx = to.x - from.x;
    const dy = to.y - from.y;
    const length = Math.hypot(dx, dy) || 1;
    const line = document.createElementNS(ns, "line");
    line.setAttribute("x1", String(from.x + (dx / length) * 30));
    line.setAttribute("y1", String(from.y + (dy / length) * 30));
    line.setAttribute("x2", String(to.x - (dx / length) * 30));
    line.setAttribute("y2", String(to.y - (dy / length) * 30));
    line.setAttribute("class", "topology-edge");
    line.setAttribute("marker-end", "url(#topology-arrow)");
    const title = document.createElementNS(ns, "title");
    title.textContent = `${roleName(data.project.roles, edge.source)} → ${roleName(
      data.project.roles,
      edge.target,
    )}`;
    line.append(title);
    svg.append(line);
  }
  const slotState = new Map(
    (data.inspection?.roles || []).map((item) => [item.role_id, item.slot_state]),
  );
  const slotLabel = {
    idle: "空闲",
    pending: "待定",
    queued: "排队",
    running: "运行中",
  };
  for (const role of roles) {
    const position = positions.get(role.id);
    const group = document.createElementNS(ns, "g");
    group.setAttribute("class", "topology-node-group");
    const circle = document.createElementNS(ns, "circle");
    circle.setAttribute("cx", String(position.x));
    circle.setAttribute("cy", String(position.y));
    circle.setAttribute("r", "27");
    const state = slotState.get(role.id) || (members.has(role.id) ? "idle" : "offline");
    circle.setAttribute(
      "class",
      `topology-circle ${state === "offline" ? "unreached" : state}`,
    );
    const label = document.createElementNS(ns, "text");
    label.setAttribute("x", String(position.x));
    label.setAttribute("y", String(position.y + 4));
    label.setAttribute("text-anchor", "middle");
    label.setAttribute("class", "topology-label");
    const name = role.name || role.id;
    label.textContent = name.length > 9 ? `${name.slice(0, 9)}…` : name;
    const title = document.createElementNS(ns, "title");
    title.textContent = `${name} · ${slotLabel[state] || "未打开"}`;
    group.append(title, circle, label);
    svg.append(group);
  }
  return svg;
}

function topologyView(container, data) {
  const inspection = data.inspection || {};
  const topology = inspection.topology || { members: [], edges: [] };
  const members = new Set(topology.members || []);
  const graphPanel = panel(
    "角色拓扑",
    el(
      "span",
      "counter",
      `${(topology.members || []).length} 成员 · ${(topology.edges || []).length} 边`,
    ),
  );
  graphPanel.append(topologyGraph(data, topology, members));
  const grid = el("div", "topology-grid");
  for (const role of data.project.roles || []) {
    const node = el(
      "div",
      members.has(role.id)
        ? "topology-node"
        : "topology-node unreached",
    );
    node.append(
      el("strong", "", role.name || role.id),
      el("small", "", role.id),
      badge(members.has(role.id) ? "在线" : "未打开", members.has(role.id) ? "green" : "subtle"),
    );
    grid.append(node);
  }
  graphPanel.append(grid);
  container.append(graphPanel);

  const edgePanel = panel(
    "通道",
    el("span", "counter", String((topology.edges || []).length)),
  );
  const list = el("div", "list-stack");
  for (const edge of topology.edges || []) {
    const row = el("div", "select-row static");
    const text = el("div", "select-row-text");
    text.append(
      el("strong", "", `${roleName(data.project.roles, edge.source)} → ${roleName(data.project.roles, edge.target)}`),
      el("small", "", `${edge.source} → ${edge.target}`),
    );
    row.append(text);
    list.append(row);
  }
  if (!list.children.length) list.append(empty("还没有通道边。"));
  edgePanel.append(list);
  container.append(edgePanel);
}

function activityView(container, data) {
  const inspection = data.inspection || {};
  const roles = [...(inspection.roles || [])].sort((left, right) => {
    const order = { running: 0, queued: 1, pending: 2, idle: 3 };
    return (order[left.slot_state] ?? 4) - (order[right.slot_state] ?? 4);
  });
  const scheduler = inspection.scheduler || {};
  const summary = panel(
    "调度",
    el("span", "counter", `${scheduler.inflight ?? 0}/${scheduler.limit ?? 0}`),
  );
  summary.append(
    kv("占槽 / 上限", `${scheduler.inflight ?? 0} / ${scheduler.limit ?? 0}`),
    kv("排队", String((scheduler.queued || []).length)),
    kv("队列上限", scheduler.max_queued == null ? "不限" : String(scheduler.max_queued)),
    kv("背压策略", scheduler.queue_policy || "—"),
    kv("丢弃计数", String(scheduler.queue_dropped ?? 0)),
  );
  container.append(summary);

  const activityPanel = panel(
    "角色活动",
    el("span", "counter", String(roles.length)),
  );
  const list = el("div", "activity-grid");
  for (const entry of roles) {
    const card = el(
      "div",
      entry.slot_state === "running"
        ? "activity-card running"
        : entry.slot_state === "queued" || entry.slot_state === "pending"
          ? "activity-card waiting"
          : "activity-card",
    );
    const head = el("div", "activity-head");
    head.append(
      el("strong", "", roleName(data.project.roles, entry.role_id)),
      badge(entry.slot_state || "idle", entry.slot_state === "running" ? "warn" : "subtle"),
    );
    card.append(head);
    card.append(kv("相位", entry.phase || "—"));
    if (entry.turn_id) card.append(kv("Turn", entry.turn_id));
    if (entry.ticket_id) card.append(kv("票", entry.ticket_id));
    if (entry.pending) {
      card.append(
        kv(
          "pending",
          `${entry.pending.required ? "必跑" : "软待定"} · ${entry.pending.reason || "—"}`,
        ),
      );
    }
    card.append(kv("知识水位", String(entry.knowledge_upto ?? 0)));
    list.append(card);
  }
  if (!roles.length) list.append(empty("会话未启动或还没有角色活动。"));
  activityPanel.append(list);
  container.append(activityPanel);
}

function contextsView(container, data, state, actions) {
  const contexts = data.contexts || {};
  const roleId = state.selection?.type === "context"
    ? state.selection.id
    : data.project.roles?.[0]?.id || "";
  const toolbar = el("div", "inspect-toolbar");
  const roleSelect = select(roleOptions(data.project.roles), roleId);
  roleSelect.addEventListener("change", () => {
    actions.select("context", roleSelect.value);
  });
  toolbar.append(el("span", "field-label", "角色"), roleSelect);
  container.append(toolbar);

  const entry = contexts[roleId];
  const requests = modelRequests(data).filter(
    (item) => item.data?.role_id === roleId,
  );
  const latestRequest = requests[requests.length - 1];
  if (!entry && !latestRequest) {
    container.append(empty("这个角色还没有上下文构建或模型请求。"));
    return;
  }
  if (entry) {
    const contextPanel = panel(
      `上下文构建 · ${roleName(data.project.roles, roleId)}`,
      badge(`${entry.message_count ?? 0} 条消息`, "green"),
    );
    contextPanel.append(
      kv("字符", String(entry.char_count ?? 0)),
      kv("时间", formatTime(entry.received_at)),
      hint("这是最近一次实际构建的上下文；不是实时重建。"),
    );
    const plan = entry.plan || [];
    if (plan.length) {
      const planList = el("div", "list-stack");
      for (const item of plan) {
        const row = el("div", "select-row static");
        const text = el("div", "select-row-text");
        text.append(
          el("strong", "", item.source),
          el("small", "", `${item.tier} · ${item.position} · ${item.tokens} tok`),
        );
        row.append(text);
        row.append(
          badge(
            item.dropped ? "已丢弃" : item.mandatory ? "必选" : "可选",
            item.dropped ? "warn" : "subtle",
          ),
        );
        planList.append(row);
      }
      contextPanel.append(planList);
    }
    for (const block of entry.blocks || []) {
      const details = el("details", "advanced");
      details.append(
        el(
          "summary",
          "",
          `${block.source} · ${block.tier} · ${block.messages?.length || 0} 条`,
        ),
      );
      for (let index = 0; index < (block.messages || []).length; index += 1) {
        details.append(messageCard(block.messages[index], index));
      }
      contextPanel.append(details);
    }
    container.append(contextPanel);
    return;
  }
  const fallback = panel(
    `最近请求 · ${roleName(data.project.roles, roleId)}`,
    badge(`#${latestRequest.sequence}`, "subtle"),
  );
  fallback.append(
    hint("实时上下文缓存缺失，回退到最近一次 model_request 的实际消息。"),
  );
  for (let index = 0; index < (latestRequest.data?.messages || []).length; index += 1) {
    fallback.append(messageCard(latestRequest.data.messages[index], index));
  }
  container.append(fallback);
}

export function renderInspect(container, data, state, actions) {
  if (state.view === "topology") return topologyView(container, data);
  if (state.view === "activity") return activityView(container, data);
  if (state.view === "contexts") return contextsView(container, data, state, actions);
  if (state.view === "requests") return requestsView(container, data, state, actions);
  if (state.view === "turns") return turnsView(container, data, state, actions);
  if (state.view === "changes") return changesView(container, data);
  if (state.view === "usage") return usageView(container, data);
  if (state.view === "submissions") return submissionsView(container, data);
  if (state.view === "roles") return rolesView(container, data, state, actions);
  return traceView(container, data, state, actions);
}
