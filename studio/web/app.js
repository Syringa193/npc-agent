const state = {
  data: null,
  busy: false,
  roleDirty: false,
};

const byId = (id) => document.getElementById(id);

async function api(path, options = {}) {
  const init = { ...options };
  if (init.body !== undefined) {
    init.headers = { "Content-Type": "application/json", ...(init.headers || {}) };
  }
  const response = await fetch(path, init);
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(payload.error || `请求失败（${response.status}）`);
  }
  return payload;
}

function notify(message, isError = false) {
  const toast = byId("toast");
  toast.textContent = message;
  toast.classList.toggle("error", isError);
  toast.classList.add("show");
  window.clearTimeout(notify.timer);
  notify.timer = window.setTimeout(() => toast.classList.remove("show"), 3200);
}

function setBusy(busy) {
  state.busy = busy;
  document.body.classList.toggle("busy", busy);
  document.querySelectorAll("button").forEach((button) => {
    button.disabled = busy;
  });
}

async function run(action) {
  if (state.busy) return;
  setBusy(true);
  try {
    await action();
  } catch (error) {
    notify(error.message || String(error), true);
  } finally {
    setBusy(false);
  }
}

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function replaceOptions(select, items, selected) {
  select.replaceChildren();
  for (const item of items) {
    const option = element("option", "", item.label);
    option.value = item.value;
    select.append(option);
  }
  if (selected !== undefined && items.some((item) => item.value === selected)) {
    select.value = selected;
  }
}

function splitList(value) {
  return value
    .split(/[,\n]/)
    .map((item) => item.trim())
    .filter(Boolean);
}

async function loadState() {
  state.data = await api("/api/state");
  render(state.data);
}

function render(data) {
  byId("project-title").textContent = data.project.name;
  byId("project-name").textContent = data.project.name;
  byId("project-description").textContent = data.project.description || "暂无项目描述。";
  byId("running-badge").textContent = data.running ? "运行中" : "已停止";
  byId("running-badge").classList.toggle("offline", !data.running);
  byId("dirty-badge").hidden = !data.project_dirty;

  const profiles = data.profile.catalog.map((profile) => ({
    value: profile.name,
    label: profile.label,
  }));
  replaceOptions(byId("profile-select"), profiles, data.profile.name);
  byId("profile-description").textContent = data.profile.description;

  const roles = data.project.roles || [];
  const roleItems = roles.map((role) => ({ value: role.id, label: role.name || role.id }));
  replaceOptions(byId("role-select"), roleItems, byId("role-select").value);
  replaceOptions(
    byId("audience-select"),
    [{ value: "all", label: "全部角色" }, ...roleItems],
    byId("audience-select").value,
  );

  renderRoles(roles);
  renderFacts(data.facts || []);
  renderScenes(data.project.scenes || []);
  renderReveals(data.project.facts || []);
  renderOutputs(data.outputs || [], data.outputs_total);
  renderEvents(data.events || [], data.events_total);
  renderSubmissions(data.submissions || []);

  if (!state.roleDirty) fillRoleEditor();
}

function renderRoles(roles) {
  const list = byId("role-list");
  list.replaceChildren();
  byId("role-count").textContent = String(roles.length);
  if (!roles.length) {
    list.append(element("div", "empty", "项目中还没有角色。"));
    return;
  }
  for (const role of roles) {
    const button = element("button", "list-item");
    button.type = "button";
    button.dataset.roleId = role.id;
    button.append(element("strong", "", role.name || role.id));
    button.append(element("p", "", role.persona || "尚未填写人设。"));
    const goals = element("small", "", role.goals?.length ? `目标：${role.goals.join("；")}` : "暂无目标");
    button.append(goals);
    list.append(button);
  }
}

function renderFacts(facts) {
  const list = byId("fact-list");
  list.replaceChildren();
  byId("fact-count").textContent = String(facts.length);
  if (!facts.length) {
    list.append(element("div", "empty", "还没有事实。提交输入时可创建场景来揭示信息。"));
    return;
  }
  for (const fact of facts) {
    const card = element("article", "list-item");
    card.append(element("strong", "", fact.id));
    card.append(element("p", "", fact.text));
    const holders = element("div", "holder-row");
    for (const holder of fact.holders || []) {
      holders.append(element("span", "tag visible", holder));
    }
    if (!fact.holders?.length) holders.append(element("span", "tag", "无人知晓"));
    card.append(holders);
    list.append(card);
  }
}

function renderScenes(scenes) {
  const list = byId("scene-list");
  list.replaceChildren();
  if (!scenes.length) {
    list.append(element("div", "empty", "还没有场景，可在下方创建。"));
    return;
  }
  for (const scene of scenes) {
    const button = element("button", "list-item");
    button.type = "button";
    button.dataset.sceneId = scene.id;
    button.append(element("strong", "", scene.name || scene.id));
    button.append(element("p", "", scene.description || "点击运行该场景。"));
    button.append(element("small", "", `参与者：${(scene.participants || []).join("、") || "无"}`));
    list.append(button);
  }
}

function renderReveals(facts) {
  const container = byId("reveal-options");
  const selected = new Set(
    [...container.querySelectorAll("input:checked")].map((input) => input.value),
  );
  container.replaceChildren();
  if (!facts.length) {
    container.append(element("span", "hint", "暂无可揭示事实。"));
    return;
  }
  for (const fact of facts) {
    const label = element("label", "check-item");
    const input = element("input");
    input.type = "checkbox";
    input.value = fact.id;
    input.checked = selected.has(fact.id);
    label.append(input, element("span", "", fact.id));
    container.append(label);
  }
}

function renderOutputs(outputs, total) {
  const list = byId("output-list");
  list.replaceChildren();
  byId("output-count").textContent = String(total ?? outputs.length);
  if (!outputs.length) {
    list.append(element("div", "empty", "提交输入后，角色台词与动作会显示在这里。"));
    return;
  }
  for (const output of outputs) {
    const card = element("article", "output-card");
    const meta = element("div", "output-meta");
    meta.append(element("span", "", output.role_id));
    meta.append(element("span", "", `${output.action_type} · #${output.sequence}`));
    card.append(meta);
    card.append(element("p", "output-text", output.text || output.action_type));
    if (output.action_type !== "Say" || Object.keys(output.data || {}).length > 1) {
      card.append(element("pre", "output-data", JSON.stringify(output.data, null, 2)));
    }
    list.append(card);
  }
}

function renderEvents(events, total) {
  const list = byId("event-list");
  list.replaceChildren();
  byId("event-count").textContent = String(total ?? events.length);
  if (!events.length) {
    list.append(element("div", "empty", "事件流为空。"));
    return;
  }
  for (const event of events.slice(-200).reverse()) {
    const row = element("div", "event-row");
    const meta = element("div", "event-meta");
    meta.append(element("span", "", `#${event.sequence}`));
    meta.append(element("span", "", event.type));
    row.append(meta);
    row.append(element("div", "event-name", event.name));
    const data = JSON.stringify(event.data);
    row.append(element("div", "event-data", data.length > 180 ? `${data.slice(0, 180)}…` : data));
    list.append(row);
  }
}

function renderSubmissions(submissions) {
  const list = byId("submission-list");
  list.replaceChildren();
  if (!submissions.length) {
    list.append(element("div", "empty", "暂无提交。"));
    return;
  }
  for (const submission of submissions.slice(-8).reverse()) {
    const item = element("div", "submission-item");
    const meta = element("div", "submission-meta");
    meta.append(element("span", "", submission.status));
    meta.append(element("span", "", submission.audience));
    item.append(meta);
    item.append(element("div", "submission-text", submission.text));
    item.append(
      element(
        "small",
        "hint",
        `${submission.result_count} 个结果 · ${submission.output_count} 个输出 · ${submission.event_count} 个事件`,
      ),
    );
    list.append(item);
  }
}

function fillRoleEditor() {
  const roleId = byId("role-select").value;
  const role = state.data?.project.roles.find((item) => item.id === roleId);
  if (!role) return;
  byId("role-name").value = role.name || "";
  byId("role-persona").value = role.persona || "";
  byId("role-goals").value = (role.goals || []).join("\n");
  state.roleDirty = false;
}

byId("submit-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const data = Object.fromEntries(new FormData(form));
  data.reveals = [...byId("reveal-options").querySelectorAll("input:checked")].map(
    (input) => input.value,
  );
  run(async () => {
    const result = await api("/api/submit", {
      method: "POST",
      body: JSON.stringify(data),
    });
    byId("text-input").value = "";
    notify(`提交完成：${result.submission.status}`);
    await loadState();
  });
});

byId("profile-select").addEventListener("change", (event) => {
  run(async () => {
    await api("/api/profile", {
      method: "POST",
      body: JSON.stringify({ profile: event.target.value }),
    });
    notify("策略模板已切换");
    await loadState();
  });
});

byId("run-script-button").addEventListener("click", () => {
  run(async () => {
    const results = await api("/api/script/run", { method: "POST", body: "{}" });
    notify(`脚本回放完成：${results.length} 步`);
    await loadState();
  });
});

byId("role-list").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-role-id]");
  if (!button) return;
  byId("role-select").value = button.dataset.roleId;
  fillRoleEditor();
  byId("role-name").focus();
});

byId("role-select").addEventListener("change", fillRoleEditor);
byId("role-form").addEventListener("input", () => {
  state.roleDirty = true;
});

byId("role-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const roleId = byId("role-select").value;
  const updates = {
    name: byId("role-name").value,
    persona: byId("role-persona").value,
    goals: splitList(byId("role-goals").value),
  };
  run(async () => {
    await api("/api/role", {
      method: "POST",
      body: JSON.stringify({ role_id: roleId, updates }),
    });
    state.roleDirty = false;
    notify("角色修改已应用");
    await loadState();
  });
});

byId("scene-list").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-scene-id]");
  if (!button) return;
  run(async () => {
    const result = await api("/api/scene/run", {
      method: "POST",
      body: JSON.stringify({ scene_id: button.dataset.sceneId }),
    });
    notify(`场景完成：${result.submission.status}`);
    await loadState();
  });
});

byId("scene-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const scene = {
    id: byId("scene-id").value.trim(),
    name: byId("scene-name").value.trim(),
    description: byId("scene-description").value.trim(),
    participants: splitList(byId("scene-participants").value),
    event: {
      kind: "scene",
      text: byId("scene-text").value.trim() || byId("scene-name").value.trim(),
    },
    reveals: splitList(byId("scene-reveals").value),
  };
  run(async () => {
    await api("/api/scene/save", {
      method: "POST",
      body: JSON.stringify({ scene }),
    });
    event.target.reset();
    notify("场景已保存");
    await loadState();
  });
});

byId("save-button").addEventListener("click", () => {
  run(async () => {
    await api("/api/project/save", { method: "POST", body: "{}" });
    notify("项目已保存");
    await loadState();
  });
});

byId("reset-button").addEventListener("click", () => {
  if (!window.confirm("确定重置运行吗？世界状态、历史、输出和事件追踪都会清空。")) return;
  run(async () => {
    await api("/api/reset", { method: "POST", body: "{}" });
    notify("运行已重置");
    await loadState();
  });
});

byId("export-button").addEventListener("click", () => {
  run(async () => {
    const payload = await api("/api/export");
    const blob = new Blob([JSON.stringify(payload, null, 2)], {
      type: "application/json",
    });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `${state.data.project.name || "studio"}-state.json`;
    link.click();
    URL.revokeObjectURL(url);
    notify("状态已导出");
  });
});

byId("refresh-button").addEventListener("click", () => run(loadState));

run(loadState);
