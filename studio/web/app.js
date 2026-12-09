const state = {
  data: null,
  busy: false,
  roleDirty: false,
  editingScriptIndex: null,
  editingFactId: null,
  editingChannel: null,
  newRole: false,
  autoRefreshing: false,
  sseConnected: false,
};
const busyDisabled = new WeakMap();

const VERB_SPECS = {
  receive: {
    target: "all",
    activation: "free",
    source: "player",
    messageRole: "user",
    label: "输入内容",
    placeholder: "输入玩家台词或世界事件……",
    hint: "通用输入：记录观察后按激活档位决定是否开工。",
    needsText: true,
    audience: true,
    whisper: true,
    depth: true,
    interrupt: "force",
  },
  ask: {
    target: "single",
    activation: "force",
    source: "player",
    messageRole: "user",
    label: "玩家台词",
    placeholder: "直接对角色说话，强制回应……",
    hint: "直接对话：FORCE 开工；可抢占当前回合并约束回应受众。",
    needsText: true,
    audience: true,
    whisper: true,
    depth: true,
    interrupt: "always",
  },
  notify: {
    target: "single",
    activation: "auto",
    source: "game",
    messageRole: "system",
    label: "通知内容",
    placeholder: "让角色听到一条消息，由策略决定是否开工……",
    hint: "消息通知：AUTO 由激活策略裁决，不保证开口。",
    needsText: true,
    audience: true,
    whisper: true,
    depth: true,
    interrupt: "never",
  },
  tell: {
    target: "single",
    activation: "never",
    source: "game",
    messageRole: "system",
    label: "已知事实",
    placeholder: "只写入角色历史，不请求开工……",
    hint: "只记录：零模型调用，只更新角色已知历史。",
    needsText: true,
    audience: false,
    whisper: false,
    depth: false,
    interrupt: "never",
  },
  speak: {
    target: "single",
    activation: "force",
    source: "game",
    messageRole: "system",
    label: "触发说明（可空）",
    placeholder: "例如：把刚才的发现告诉布兰。",
    hint: "主动发言：没有外部消息也可开工；可指定受众与传播深度。",
    needsText: false,
    audience: true,
    whisper: true,
    depth: true,
    interrupt: "always",
  },
  say: {
    target: "say",
    activation: "free",
    source: "",
    messageRole: "system",
    label: "剧本台词",
    placeholder: "外部权威台词，不写来源角色历史……",
    hint: "剧本台词：直接投递给听众；匿名时听众只听到“有人说”。",
    needsText: true,
    audience: false,
    whisper: true,
    depth: true,
    interrupt: "force",
  },
  announce: {
    target: "all",
    activation: "free",
    source: "world",
    messageRole: "system",
    label: "环境文本",
    placeholder: "向所有或指定角色广播环境信息……",
    hint: "环境广播：默认可只记录；提高激活档位可让听众反应。",
    needsText: true,
    audience: true,
    whisper: true,
    depth: true,
    interrupt: "force",
  },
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
    if (busy) {
      if (!button.disabled) {
        busyDisabled.set(button, true);
        button.disabled = true;
      }
    } else if (busyDisabled.has(button)) {
      button.disabled = false;
      busyDisabled.delete(button);
    }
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

function roleItems() {
  return (state.data?.project.roles || []).map((role) => ({
    value: role.id,
    label: role.name || role.id,
  }));
}

function replaceMulti(select, items) {
  const selected = new Set([...select.selectedOptions].map((item) => item.value));
  select.replaceChildren();
  for (const item of items) {
    const option = element("option", "", item.label);
    option.value = item.value;
    option.selected = selected.has(item.value);
    select.append(option);
  }
}

function selectedValues(select) {
  return [...select.selectedOptions].map((option) => option.value);
}

function verbSpec() {
  return VERB_SPECS[byId("verb-select").value] || VERB_SPECS.receive;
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
  const roleList = roles.map((role) => ({ value: role.id, label: role.name || role.id }));
  replaceOptions(byId("role-select"), roleList, byId("role-select").value);
  replaceMulti(byId("speaker-select"), [
    { value: "", label: "旁白 / 无来源" },
    ...roleList,
  ]);
  replaceMulti(byId("targets-select"), roleList);
  replaceMulti(byId("reply-audience-select"), roleList);
  replaceOptions(byId("channel-source"), roleList, byId("channel-source").value);
  replaceOptions(byId("channel-target"), roleList, byId("channel-target").value);
  applyVerbState();
  renderRoles(roles);
  renderChannels(data.project.channels || []);
  renderFacts(data.facts || []);
  renderScenes(data.project.scenes || []);
  renderScript(data.project.script || []);
  renderReveals(data.project.facts || []);
  renderOutputs(data.outputs || [], data.outputs_total);
  renderSteps(data.steps || [], data.steps_total);
  renderEvents(data.events || [], data.events_total);
  renderUsage(data.session?.usage || {});
  renderChanges(data.changes || [], data.changes_total);
  renderSubmissions(data.submissions || []);

  if (!state.roleDirty && !state.newRole) fillRoleEditor();
}

function applyVerbState(applyDefaults = false) {
  const verb = byId("verb-select").value;
  const spec = verbSpec();
  const isSay = verb === "say";
  byId("audience-field").hidden = isSay;
  byId("speaker-field").hidden = !isSay;
  byId("targets-field").hidden = !isSay;
  if (!isSay) {
    const items =
      spec.target === "all"
        ? [{ value: "all", label: "全部角色" }, ...roleItems()]
        : roleItems();
    replaceOptions(byId("audience-select"), items, byId("audience-select").value);
  }
  byId("reply-audience-field").hidden = !spec.audience;
  byId("max-depth-field").hidden = !spec.depth;
  byId("speech-activation-field").hidden = !spec.depth;

  const activation = byId("activation-select");
  if (spec.activation === "free") {
    activation.disabled = false;
    if (applyDefaults) {
      activation.value =
        { receive: "auto", say: "never", announce: "never" }[verb] || "auto";
    }
  } else {
    activation.value = spec.activation;
    activation.disabled = true;
  }

  const interrupt = byId("interrupt-input");
  const canInterrupt =
    spec.interrupt === "always" ||
    (spec.interrupt === "force" && activation.value === "force");
  interrupt.disabled = !canInterrupt;
  if (!canInterrupt) interrupt.checked = false;

  const whisper = byId("whisper-input");
  whisper.disabled = !spec.whisper;
  if (!spec.whisper) whisper.checked = false;

  const text = byId("text-input");
  text.required = spec.needsText;
  text.placeholder = spec.placeholder;
  byId("text-label").textContent = spec.label;
  byId("verb-hint").textContent = spec.hint;

  if (applyDefaults) {
    byId("source-input").value = spec.source;
    byId("message-role-select").value = spec.messageRole;
  }
}

function renderScript(script) {
  const list = byId("script-list");
  list.replaceChildren();
  if (!script.length) {
    list.append(element("div", "empty", "项目还没有故事脚本。可把当前输入保存为步骤。"));
    return;
  }
  script.forEach((step, index) => {
    const card = element("article", "list-item");
    const target =
      step.verb === "say"
        ? `${step.speaker || "旁白"} → ${(step.targets || []).join("、") || "全场"}`
        : step.target;
    card.append(element("strong", "", `${index + 1}. ${step.verb} · ${target}`));
    card.append(
      element(
        "p",
        "",
        step.verb === "speak"
          ? step.note || "（无触发说明）"
          : step.text || "（无文本）",
      ),
    );
    const notes = [];
    if (step.whisper) notes.push("匿名");
    if (step.interrupt) notes.push("抢占");
    if (step.max_depth !== null && step.max_depth !== undefined) {
      notes.push(`depth=${step.max_depth}`);
    }
    if ((step.audience || []).length) {
      notes.push(`回应受众=${step.audience.join("、")}`);
    }
    if (notes.length) card.append(element("small", "hint", notes.join(" · ")));
    const actions = element("div", "item-actions");
    const run = element("button", "button small ghost", "运行");
    run.type = "button";
    run.dataset.scriptAction = "run";
    run.dataset.scriptIndex = String(index);
    const edit = element("button", "button small ghost", "编辑");
    edit.type = "button";
    edit.dataset.scriptAction = "edit";
    edit.dataset.scriptIndex = String(index);
    const up = element("button", "button small ghost", "上移");
    up.type = "button";
    up.dataset.scriptAction = "up";
    up.dataset.scriptIndex = String(index);
    up.disabled = index === 0;
    const down = element("button", "button small ghost", "下移");
    down.type = "button";
    down.dataset.scriptAction = "down";
    down.dataset.scriptIndex = String(index);
    down.disabled = index === script.length - 1;
    const remove = element("button", "button small danger", "删除");
    remove.type = "button";
    remove.dataset.scriptAction = "delete";
    remove.dataset.scriptIndex = String(index);
    actions.append(run, edit, up, down, remove);
    card.append(actions);
    list.append(card);
  });
}

function renderChanges(changes, total) {
  const list = byId("change-list");
  list.replaceChildren();
  byId("change-count").textContent = String(total ?? changes.length);
  if (!changes.length) {
    list.append(element("div", "empty", "模型或插件提交的角色字段变化会显示在这里。"));
    return;
  }
  for (const change of [...changes].reverse()) {
    const card = element("article", "list-item");
    const meta = element("div", "output-meta");
    meta.append(element("span", "", change.role_id));
    meta.append(element("span", "", change.field));
    meta.append(
      element(
        "span",
        "",
        change.accepted ? "已提交" : `被拒绝 · ${change.reason || "write_policy"}`,
      ),
    );
    card.append(meta);
    const value =
      change.value === null || change.value === undefined
        ? ""
        : JSON.stringify(change.value);
    if (value) card.append(element("pre", "output-data", value));
    list.append(card);
  }
}

function setSelectedValues(select, values) {
  const selected = new Set(values || []);
  for (const option of select.options) {
    option.selected = selected.has(option.value);
  }
}

function fillFactEditor(fact) {
  state.editingFactId = fact.id;
  const factId = byId("fact-id");
  factId.value = fact.id;
  factId.disabled = true;
  byId("fact-text").value = fact.text || "";
  byId("fact-known-by").value = (fact.known_by || []).join(", ");
  byId("fact-reveal-to").value = (fact.reveal_to || []).join(", ");
  byId("fact-tags").value = (fact.tags || []).join(", ");
  byId("fact-public-version").value = fact.public_version || "";
  notify(`正在编辑事实：${fact.id}`);
}

function resetFactEditor() {
  state.editingFactId = null;
  byId("fact-form").reset();
  byId("fact-id").disabled = false;
}

function fillChannelEditor(channel) {
  state.editingChannel = { source: channel.source, target: channel.target };
  const source = byId("channel-source");
  const target = byId("channel-target");
  source.value = channel.source;
  target.value = channel.target;
  source.disabled = true;
  target.disabled = true;
  byId("channel-can-activate").checked = channel.can_activate !== false;
  byId("channel-visible").checked = channel.visible !== false;
  const writes = channel.writes;
  byId("channel-writes").value = Array.isArray(writes) ? writes.join(", ") : writes || "";
  byId("channel-max-effects").value =
    channel.max_effects === undefined ? 2 : channel.max_effects;
  notify(`正在编辑通道：${channel.source} → ${channel.target}`);
}

function resetChannelEditor() {
  state.editingChannel = null;
  byId("channel-form").reset();
  byId("channel-source").disabled = false;
  byId("channel-target").disabled = false;
  byId("channel-can-activate").checked = true;
  byId("channel-visible").checked = true;
  byId("channel-max-effects").value = 2;
}

function fillSceneEditor(scene) {
  const sceneId = byId("scene-id");
  sceneId.value = scene.id;
  sceneId.disabled = true;
  byId("scene-name").value = scene.name || "";
  byId("scene-description").value = scene.description || "";
  byId("scene-participants").value = (scene.participants || []).join(", ");
  byId("scene-reveals").value = (scene.reveals || []).join(", ");
  const event = scene.event || {};
  byId("scene-text").value = event.text || "";
  byId("scene-source").value = event.source_id || "world";
  byId("scene-activation").value = event.activation || "auto";
  byId("scene-message-role").value = event.message_role || "system";
  byId("scene-depth").value =
    event.max_depth === null || event.max_depth === undefined ? "" : event.max_depth;
  byId("scene-speech-activation").value = event.speech_activation || "auto";
  notify(`正在编辑场景：${scene.id}`);
}

function resetSceneEditor() {
  byId("scene-form").reset();
  byId("scene-id").disabled = false;
}

function loadScriptStep(index) {
  const step = state.data?.project.script?.[index];
  if (!step) return;
  state.editingScriptIndex = index;
  byId("verb-select").value = step.verb;
  applyVerbState(true);
  if (step.verb === "say") {
    setSelectedValues(byId("speaker-select"), [step.speaker || ""]);
    setSelectedValues(byId("targets-select"), step.targets || []);
  } else {
    byId("audience-select").value = step.target;
  }
  setSelectedValues(byId("reply-audience-select"), step.audience || []);
  byId("source-input").value = step.source_id || "";
  byId("message-role-select").value = step.message_role || "system";
  byId("activation-select").value = step.activation || "auto";
  byId("interrupt-input").checked = Boolean(step.interrupt);
  byId("whisper-input").checked = Boolean(step.whisper);
  byId("max-depth-input").value =
    step.max_depth === null || step.max_depth === undefined ? "" : step.max_depth;
  byId("speech-activation-select").value = step.speech_activation || "auto";
  byId("text-input").value = step.verb === "speak" ? step.note || "" : step.text || "";
  const reveals = new Set(step.reveals || []);
  for (const input of byId("reveal-options").querySelectorAll("input")) {
    input.checked = reveals.has(input.value);
  }
  byId("save-script-step-button").textContent = `更新第 ${index + 1} 步`;
  byId("text-input").scrollIntoView({ behavior: "smooth", block: "center" });
  notify(`已载入第 ${index + 1} 步，修改后可更新`);
}

function resetScriptEditor() {
  state.editingScriptIndex = null;
  byId("save-script-step-button").textContent = "保存为脚本步骤";
}

function markScriptEditing(index) {
  state.editingScriptIndex = index;
  byId("save-script-step-button").textContent = `更新第 ${index + 1} 步`;
}

function composerState() {
  const verb = byId("verb-select").value;
  const spec = verbSpec();
  const rawText = byId("text-input").value.trim();
  const rawDepth = byId("max-depth-input").value;
  return {
    verb,
    target: verb === "say" ? "all" : byId("audience-select").value,
    text: verb === "speak" ? "" : rawText,
    note: verb === "speak" ? rawText : "",
    speaker: verb === "say" ? byId("speaker-select").value : "",
    targets: verb === "say" ? selectedValues(byId("targets-select")) : [],
    replyAudience: spec.audience
      ? selectedValues(byId("reply-audience-select"))
      : [],
    messageRole: byId("message-role-select").value,
    source: byId("source-input").value,
    activation:
      spec.activation === "free"
        ? byId("activation-select").value
        : spec.activation,
    interrupt: byId("interrupt-input").checked,
    whisper: byId("whisper-input").checked,
    maxDepth: spec.depth && rawDepth !== "" ? Number(rawDepth) : null,
    speechActivation: spec.depth
      ? byId("speech-activation-select").value
      : "auto",
    reveals: [...byId("reveal-options").querySelectorAll("input:checked")].map(
      (input) => input.value,
    ),
  };
}

function submitPayload(input) {
  const payload = {
    verb: input.verb,
    audience: input.target,
    text: input.text,
    note: input.note,
    message_role: input.messageRole,
    source_id: input.source,
    activation: input.activation,
    interrupt: input.interrupt,
    whisper: input.whisper,
    audience_roles: input.replyAudience,
    max_depth: input.maxDepth,
    speech_activation: input.speechActivation,
    reveals: input.reveals,
  };
  if (input.verb === "say") {
    payload.speaker = input.speaker;
    payload.targets = input.targets;
  }
  return payload;
}

function scriptPayload(input) {
  return {
    verb: input.verb,
    target: input.target,
    text: input.text,
    note: input.note,
    speaker: input.speaker,
    targets: input.targets,
    audience: input.replyAudience,
    message_role: input.messageRole,
    source_id: input.source,
    activation: input.activation,
    interrupt: input.interrupt,
    whisper: input.whisper,
    max_depth: input.maxDepth,
    speech_activation: input.speechActivation,
    reveals: input.reveals,
  };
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

function renderChannels(channels) {
  const list = byId("channel-list");
  list.replaceChildren();
  byId("channel-count").textContent = String(channels.length);
  if (!channels.length) {
    list.append(element("div", "empty", "还没有通道，可在下方创建。"));
    return;
  }
  for (const channel of channels) {
    const card = element("article", "list-item");
    card.append(element("strong", "", `${channel.source} → ${channel.target}`));
    const notes = [];
    if (channel.can_activate === false) notes.push("不可激活");
    if (channel.visible === false) notes.push("不可见");
    if (channel.writes?.length) notes.push(`writes=${[].concat(channel.writes).join("、")}`);
    if (channel.max_effects !== undefined) notes.push(`max_effects=${channel.max_effects}`);
    card.append(element("small", "hint", notes.join(" · ") || "默认权限"));
    const actions = element("div", "item-actions");
    const edit = element("button", "button small ghost", "编辑");
    edit.type = "button";
    edit.dataset.channelAction = "edit";
    edit.dataset.source = channel.source;
    edit.dataset.target = channel.target;
    const remove = element("button", "button small danger", "删除");
    remove.type = "button";
    remove.dataset.channelAction = "delete";
    remove.dataset.source = channel.source;
    remove.dataset.target = channel.target;
    actions.append(edit, remove);
    card.append(actions);
    list.append(card);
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
    const actions = element("div", "item-actions");
    const edit = element("button", "button small ghost", "编辑");
    edit.type = "button";
    edit.dataset.factAction = "edit";
    edit.dataset.factId = fact.id;
    const remove = element("button", "button small danger", "删除");
    remove.type = "button";
    remove.dataset.factAction = "delete";
    remove.dataset.factId = fact.id;
    actions.append(edit, remove);
    card.append(actions);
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
    const card = element("article", "list-item");
    const run = element("button", "button small ghost", "运行");
    run.type = "button";
    run.dataset.sceneId = scene.id;
    const edit = element("button", "button small ghost", "编辑");
    edit.type = "button";
    edit.dataset.sceneEdit = scene.id;
    const remove = element("button", "button small danger", "删除");
    remove.type = "button";
    remove.dataset.deleteScene = scene.id;
    const actions = element("div", "item-actions");
    actions.append(run, edit, remove);
    card.append(element("strong", "", scene.name || scene.id));
    card.append(element("p", "", scene.description || "点击运行该场景。"));
    card.append(element("small", "", `参与者：${(scene.participants || []).join("、") || "无"}`));
    card.append(actions);
    list.append(card);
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

function renderSteps(steps, total) {
  const list = byId("step-list");
  list.replaceChildren();
  byId("step-count").textContent = String(total ?? steps.length);
  if (!steps.length) {
    list.append(element("div", "empty", "每次模型响应会显示为一个 step。"));
    return;
  }
  for (const step of [...steps].reverse()) {
    const card = element("article", "output-card");
    const meta = element("div", "output-meta");
    meta.append(element("span", "", step.role_id));
    meta.append(
      element(
        "span",
        "",
        `${step.turn_id} · step ${step.step_index}${step.aborted ? " · 中止" : ""}`,
      ),
    );
    card.append(meta);
    card.append(
      element(
        "p",
        "output-text",
        step.say || (step.partial ? `（部分：${step.partial}）` : "（无台词）"),
      ),
    );
    const details = [];
    if (step.action_count) details.push(`${step.action_count} 个动作`);
    if (step.effect_count) details.push(`${step.effect_count} 个效果`);
    const tokens = step.usage?.total_tokens;
    if (tokens) details.push(`${tokens} tokens`);
    const cost = Number(step.usage?.cost || 0);
    if (cost > 0) details.push(formatCost(cost));
    if (step.model) details.push(step.model);
    if (step.trace_id) details.push(step.trace_id);
    if (details.length) card.append(element("small", "hint", details.join(" · ")));
    list.append(card);
  }
}

function formatTokens(value) {
  const number = Number(value || 0);
  if (number >= 1_000_000) return `${(number / 1_000_000).toFixed(2)}M`;
  if (number >= 1_000) return `${(number / 1_000).toFixed(1)}k`;
  return String(number);
}

function formatCost(value) {
  const number = Number(value || 0);
  return number > 0 ? `$${number.toFixed(4)}` : "$0";
}

function renderUsage(usage) {
  const summary = byId("usage-summary");
  const list = byId("usage-list");
  summary.replaceChildren();
  list.replaceChildren();
  const session = usage.session || {};
  const cached = Number(session.cache_read_tokens || 0);
  const ratio = Number(session.cache_hit_ratio || 0);
  byId("usage-cost").textContent = formatCost(session.cost);
  const facts = [
    ["Tokens", formatTokens(session.total_tokens)],
    ["输入 / 输出", `${formatTokens(session.prompt_tokens)} / ${formatTokens(session.completion_tokens)}`],
    ["缓存读取", `${formatTokens(cached)} · ${(ratio * 100).toFixed(1)}%`],
    ["回合 / 步骤", `${session.turns || 0} / ${session.steps || 0}`],
  ];
  for (const [label, value] of facts) {
    const row = element("div", "usage-fact");
    row.append(element("span", "hint", label), element("strong", "", value));
    summary.append(row);
  }
  const roles = Object.entries(usage.roles || {}).sort(
    ([, a], [, b]) => Number(b.total_tokens || 0) - Number(a.total_tokens || 0),
  );
  for (const [roleId, role] of roles) {
    const card = element("div", "usage-role");
    const meta = element("div", "output-meta");
    meta.append(element("span", "", roleId));
    meta.append(element("span", "", formatCost(role.cost)));
    card.append(meta);
    card.append(
      element(
        "small",
        "hint",
        `${formatTokens(role.prompt_tokens)} 输入 · ${formatTokens(role.completion_tokens)} 输出 · 缓存 ${(Number(role.cache_hit_ratio || 0) * 100).toFixed(1)}%`,
      ),
    );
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
  state.newRole = false;
  byId("role-select-field").hidden = false;
  byId("role-id-field").hidden = true;
  byId("role-delete-button").disabled = false;
  const roleId = byId("role-select").value;
  const role = state.data?.project.roles.find((item) => item.id === roleId);
  if (!role) return;
  byId("role-name").value = role.name || "";
  byId("role-persona").value = role.persona || "";
  byId("role-goals").value = (role.goals || []).join("\n");
  state.roleDirty = false;
}

function startNewRole() {
  state.newRole = true;
  state.roleDirty = false;
  byId("role-select-field").hidden = true;
  byId("role-id-field").hidden = false;
  byId("role-id-input").value = "";
  byId("role-name").value = "";
  byId("role-persona").value = "";
  byId("role-goals").value = "";
  byId("role-delete-button").disabled = true;
  byId("role-id-input").focus();
}

byId("verb-select").addEventListener("change", () => applyVerbState(true));
byId("activation-select").addEventListener("change", () => applyVerbState());

byId("submit-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const payload = submitPayload(composerState());
  run(async () => {
    const result = await api("/api/submit", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    byId("text-input").value = "";
    const changes = (result.results || []).reduce(
      (count, item) => count + (item?.changes?.length || 0),
      0,
    );
    notify(
      `提交完成：${result.submission.status}` +
        (changes ? ` · ${changes} 个字段变化` : ""),
    );
    await loadState();
  });
});

byId("script-new-button").addEventListener("click", () => {
  resetScriptEditor();
  notify("当前输入将作为新步骤追加");
});

byId("save-script-step-button").addEventListener("click", () => {
  const step = scriptPayload(composerState());
  const index = state.editingScriptIndex;
  run(async () => {
    await api("/api/script/save", {
      method: "POST",
      body: JSON.stringify({ step, index }),
    });
    if (index === null) {
      resetScriptEditor();
    }
    notify(index === null ? "脚本步骤已追加" : `第 ${index + 1} 步已更新`);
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

byId("script-list").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-script-action]");
  if (!button) return;
  const index = Number(button.dataset.scriptIndex);
  const action = button.dataset.scriptAction;
  if (action === "edit") {
    loadScriptStep(index);
    return;
  }
  if (action === "delete") {
    if (!window.confirm(`确定删除第 ${index + 1} 步吗？`)) return;
    const editing = state.editingScriptIndex;
    run(async () => {
      await api("/api/script/delete", {
        method: "POST",
        body: JSON.stringify({ index }),
      });
      if (editing === index) {
        resetScriptEditor();
      } else if (editing !== null && editing > index) {
        markScriptEditing(editing - 1);
      }
      notify(`第 ${index + 1} 步已删除`);
      await loadState();
    });
    return;
  }
  if (action === "up" || action === "down") {
    const editing = state.editingScriptIndex;
    const target = index + (action === "up" ? -1 : 1);
    run(async () => {
      await api("/api/script/move", {
        method: "POST",
        body: JSON.stringify({ index, offset: action === "up" ? -1 : 1 }),
      });
      if (editing === index) {
        markScriptEditing(target);
      } else if (editing === target) {
        markScriptEditing(index);
      }
      notify(`第 ${index + 1} 步已${action === "up" ? "上移" : "下移"}`);
      await loadState();
    });
    return;
  }
  run(async () => {
    const results = await api("/api/script/run", {
      method: "POST",
      body: JSON.stringify({ index }),
    });
    notify(`第 ${index + 1} 步完成：${results[0]?.submission?.status || "submitted"}`);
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

byId("role-new-button").addEventListener("click", startNewRole);

byId("role-delete-button").addEventListener("click", () => {
  const roleId = byId("role-select").value;
  if (!roleId) return;
  if (!window.confirm(`确定删除角色 ${roleId} 吗？相关历史会保留在记录流中。`)) {
    return;
  }
  run(async () => {
    await api("/api/role/delete", {
      method: "POST",
      body: JSON.stringify({ role_id: roleId }),
    });
    state.newRole = false;
    state.roleDirty = false;
    notify(`角色已删除：${roleId}`);
    await loadState();
  });
});

byId("role-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const updates = {
    name: byId("role-name").value,
    persona: byId("role-persona").value,
    goals: splitList(byId("role-goals").value),
  };
  if (state.newRole) {
    const roleId = byId("role-id-input").value.trim();
    const role = {
      id: roleId,
      name: updates.name,
      persona: updates.persona,
      goals: updates.goals,
    };
    run(async () => {
      await api("/api/role/create", {
        method: "POST",
        body: JSON.stringify({ role }),
      });
      state.newRole = false;
      state.roleDirty = false;
      await loadState();
      byId("role-select").value = roleId;
      fillRoleEditor();
      notify(`角色已创建：${roleId}`);
    });
    return;
  }
  const roleId = byId("role-select").value;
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
  const edit = event.target.closest("button[data-scene-edit]");
  if (edit) {
    const scene = (state.data?.project.scenes || []).find(
      (item) => item.id === edit.dataset.sceneEdit,
    );
    if (scene) fillSceneEditor(scene);
    return;
  }
  const remove = event.target.closest("button[data-delete-scene]");
  if (remove) {
    const sceneId = remove.dataset.deleteScene;
    if (!window.confirm(`确定删除场景 ${sceneId} 吗？`)) return;
    run(async () => {
      await api("/api/scene/delete", {
        method: "POST",
        body: JSON.stringify({ scene_id: sceneId }),
      });
      if (byId("scene-id").value === sceneId) resetSceneEditor();
      notify(`场景已删除：${sceneId}`);
      await loadState();
    });
    return;
  }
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

byId("fact-list").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-fact-action]");
  if (!button) return;
  const factId = button.dataset.factId;
  if (button.dataset.factAction === "edit") {
    const fact = (state.data?.facts || []).find((item) => item.id === factId);
    if (fact) fillFactEditor(fact);
    return;
  }
  if (!window.confirm(`确定删除事实 ${factId} 吗？`)) return;
  run(async () => {
    await api("/api/fact/delete", {
      method: "POST",
      body: JSON.stringify({ fact_id: factId }),
    });
    if (state.editingFactId === factId) resetFactEditor();
    notify(`事实已删除：${factId}`);
    await loadState();
  });
});

byId("fact-new-button").addEventListener("click", resetFactEditor);

byId("fact-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const fact = {
    id: byId("fact-id").value.trim(),
    text: byId("fact-text").value.trim(),
    public_version: byId("fact-public-version").value.trim(),
    known_by: splitList(byId("fact-known-by").value),
    reveal_to: splitList(byId("fact-reveal-to").value),
    tags: splitList(byId("fact-tags").value),
  };
  run(async () => {
    await api("/api/fact/save", {
      method: "POST",
      body: JSON.stringify({ fact }),
    });
    notify(`事实已保存：${fact.id}`);
    await loadState();
  });
});

byId("channel-list").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-channel-action]");
  if (!button) return;
  const source = button.dataset.source;
  const target = button.dataset.target;
  if (button.dataset.channelAction === "edit") {
    const channel = (state.data?.project.channels || []).find(
      (item) => item.source === source && item.target === target,
    );
    if (channel) fillChannelEditor(channel);
    return;
  }
  if (!window.confirm(`确定删除通道 ${source} → ${target} 吗？`)) return;
  run(async () => {
    await api("/api/channel/delete", {
      method: "POST",
      body: JSON.stringify({ source, target }),
    });
    if (
      state.editingChannel?.source === source &&
      state.editingChannel?.target === target
    ) {
      resetChannelEditor();
    }
    notify(`通道已删除：${source} → ${target}`);
    await loadState();
  });
});

byId("channel-new-button").addEventListener("click", resetChannelEditor);

byId("channel-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const maxEffects = byId("channel-max-effects").value;
  const channel = {
    source: byId("channel-source").value,
    target: byId("channel-target").value,
    can_activate: byId("channel-can-activate").checked,
    visible: byId("channel-visible").checked,
    writes: splitList(byId("channel-writes").value),
  };
  if (maxEffects !== "") channel.max_effects = Number(maxEffects);
  run(async () => {
    await api("/api/channel/save", {
      method: "POST",
      body: JSON.stringify({ channel }),
    });
    notify(`通道已保存：${channel.source} → ${channel.target}`);
    await loadState();
  });
});

byId("scene-new-button").addEventListener("click", resetSceneEditor);

byId("scene-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const sceneId = byId("scene-id").value.trim();
  const sceneName = byId("scene-name").value.trim();
  const existing = (state.data?.project.scenes || []).find(
    (item) => item.id === sceneId,
  );
  const sceneEvent = { ...(existing?.event || {}) };
  sceneEvent.kind = sceneEvent.kind || "scene";
  const eventText = byId("scene-text").value.trim();
  if (eventText) sceneEvent.text = eventText;
  else delete sceneEvent.text;
  const source = byId("scene-source").value.trim();
  if (source) sceneEvent.source_id = source;
  else delete sceneEvent.source_id;
  const activation = byId("scene-activation").value;
  if (activation !== "auto") sceneEvent.activation = activation;
  else delete sceneEvent.activation;
  if (activation !== "force") delete sceneEvent.interrupt;
  const messageRole = byId("scene-message-role").value;
  if (messageRole !== "system") sceneEvent.message_role = messageRole;
  else delete sceneEvent.message_role;
  const depth = byId("scene-depth").value;
  if (depth === "") delete sceneEvent.max_depth;
  else sceneEvent.max_depth = Number(depth);
  const speechActivation = byId("scene-speech-activation").value;
  if (speechActivation !== "auto") {
    sceneEvent.speech_activation = speechActivation;
  } else {
    delete sceneEvent.speech_activation;
  }
  const scene = {
    id: sceneId,
    name: sceneName,
    description: byId("scene-description").value.trim(),
    participants: splitList(byId("scene-participants").value),
    event: sceneEvent,
    reveals: splitList(byId("scene-reveals").value),
  };
  run(async () => {
    await api("/api/scene/save", {
      method: "POST",
      body: JSON.stringify({ scene }),
    });
    resetSceneEditor();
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
    state.newRole = false;
    state.roleDirty = false;
    resetScriptEditor();
    resetFactEditor();
    resetChannelEditor();
    resetSceneEditor();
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

byId("import-button").addEventListener("click", () => {
  byId("import-file").click();
});

byId("import-file").addEventListener("change", (event) => {
  const file = event.target.files?.[0];
  if (!file) return;
  if (
    !window.confirm(
      "导入会替换当前项目、世界状态、历史记录与知识台账，确定继续吗？",
    )
  ) {
    event.target.value = "";
    return;
  }
  run(async () => {
    const payload = JSON.parse(await file.text());
    await api("/api/import", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    state.newRole = false;
    state.roleDirty = false;
    resetScriptEditor();
    resetFactEditor();
    resetChannelEditor();
    resetSceneEditor();
    notify("状态已导入");
    await loadState();
  });
  event.target.value = "";
});

byId("refresh-button").addEventListener("click", () => run(loadState));

function refreshFromEvent() {
  if (state.busy || state.autoRefreshing || document.hidden) return;
  state.autoRefreshing = true;
  loadState()
    .catch(() => {})
    .finally(() => {
      state.autoRefreshing = false;
    });
}

function connectEvents() {
  if (typeof EventSource !== "function") return;
  const source = new EventSource("/api/events");
  source.onopen = () => {
    state.sseConnected = true;
  };
  source.onmessage = () => {
    refreshFromEvent();
  };
  source.onerror = () => {
    state.sseConnected = false;
    source.close();
    window.setTimeout(connectEvents, 5000);
  };
}

window.setInterval(() => {
  if (state.sseConnected) return;
  refreshFromEvent();
}, 3000);

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && !state.busy) refreshFromEvent();
});

run(loadState);
connectEvents();
