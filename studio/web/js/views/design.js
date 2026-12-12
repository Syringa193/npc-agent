/** 设计模式：项目概览、世界、角色、通道、事实、事件、场景与故事树编辑。 */

import {
  ACTIVATION_OPTIONS,
  DEPTH_OPTIONS,
  MESSAGE_ROLE_OPTIONS,
  SPEECH_ACTIVATION_OPTIONS,
  VERB_DEFAULTS,
  channelKey,
  depthOptionValue,
  eventOptions,
  factOptions,
  findChannel,
  findEvent,
  findFact,
  findRole,
  findScene,
  findStoryNode,
  projectIssues,
  roleName,
  roleOptions,
  roundLabel,
  sceneBeatCount,
  sceneEndConditions,
  sceneOptions,
  sceneRounds,
  storyChildren,
  storyGroupOf,
  storyStatusLabel,
  storyTreeOf,
  verbLabel,
  verbOptionLabel,
} from "./helpers.js";
import {
  badge,
  button,
  checkbox,
  closeModal,
  confirmDialog,
  el,
  empty,
  field,
  formActions,
  formGrid,
  hint,
  idsFromText,
  input,
  jsonText,
  multiSelect,
  openModal,
  panel,
  progressBar,
  select,
  selectedValues,
  textarea,
  textFromIds,
} from "../ui.js";
import { propertyEditor } from "../property.js";
import { autoStagePositions, stageCanvas } from "./stage.js";

function listHeader(title, count, actionLabel, onAction) {
  const head = el("div", "section-heading");
  const left = el("div", "");
  left.append(el("h2", "", title));
  head.append(left);
  const right = el("div", "section-heading-actions");
  right.append(el("span", "counter", String(count)));
  if (actionLabel) right.append(button(actionLabel, "small ghost", onAction));
  head.append(right);
  return head;
}

function masterDetail(master, detail) {
  const wrap = el("div", "master-detail");
  const left = el("section", "master panel");
  const right = el("section", "detail panel");
  if (master) left.append(master);
  if (detail) right.append(detail);
  wrap.append(left, right);
  return wrap;
}

function selectRow(label, sub, active, onClick) {
  const row = button("", active ? "select-row active" : "select-row", onClick);
  row.dataset.search = `${label} ${sub || ""}`.toLowerCase();
  const text = el("div", "select-row-text");
  text.append(el("strong", "", label));
  if (sub) text.append(el("small", "", sub));
  row.append(text);
  return row;
}

function uniqueId(base, ids) {
  let candidate = `${base}-copy`;
  let index = 2;
  while (ids.includes(candidate)) {
    candidate = `${base}-copy-${index}`;
    index += 1;
  }
  return candidate;
}

function depthSelect(value) {
  return select(DEPTH_OPTIONS, depthOptionValue(value));
}

function assertSafePropagation(depth, speechActivation, activation, label, verb) {
  if (depth !== null || speechActivation === "never") return;
  if (verb !== "say" && activation === "never") return;
  throw new Error(
    `${label}同时使用“不限制传播”与听众反应，角色会互相触发并形成回声循环；` +
      "请把最大传播深度改为 0/1/2/3，或把听众反应改为 NEVER。",
  );
}

function openReferenceModal(title, references, actions) {
  if (!references.length) return false;
  const list = el("div", "reference-list");
  for (const reference of references) {
    const row = el("div", "reference-row");
    const text = el("div", "reference-text");
    text.append(
      el("strong", "", reference.label),
      el("small", "", reference.detail || ""),
    );
    row.append(
      text,
      button("定位", "ghost small", () => {
        closeModal();
        actions.goTo("design", reference.view, reference.selection);
      }),
    );
    list.append(row);
  }
  openModal({
    title,
    wide: true,
    body: [
      hint("对象仍被其他内容引用，需要先解除或修改这些引用。点击“定位”可直接前往对应编辑器。"),
      list,
    ],
    submitLabel: "知道了",
    onSubmit: () => {},
  });
  return true;
}

function roleReferences(project, roleId) {
  const references = [];
  for (const channel of project.channels || []) {
    if (channel.source === roleId || channel.target === roleId) {
      references.push({
        label: `通道 ${roleName(project.roles, channel.source)} → ${roleName(project.roles, channel.target)}`,
        detail: `${channel.source} → ${channel.target}`,
        view: "channels",
        selection: { type: "channel", id: channelKey(channel) },
      });
    }
  }
  for (const fact of project.facts || []) {
    if (fact.known_by.includes(roleId)) {
      references.push({
        label: `事实 ${fact.id}`,
        detail: "初始知情角色",
        view: "facts",
        selection: { type: "fact", id: fact.id },
      });
    }
    if (fact.reveal_to.includes(roleId)) {
      references.push({
        label: `事实 ${fact.id}`,
        detail: "之后揭示给",
        view: "facts",
        selection: { type: "fact", id: fact.id },
      });
    }
  }
  for (const event of project.events || []) {
    if (event.audience.includes(roleId)) {
      references.push({
        label: `事件 ${event.name || event.id}`,
        detail: "收件人",
        view: "events",
        selection: { type: "event", id: event.id },
      });
    }
    if (event.reply_audience.includes(roleId)) {
      references.push({
        label: `事件 ${event.name || event.id}`,
        detail: "回应受众",
        view: "events",
        selection: { type: "event", id: event.id },
      });
    }
    if (Object.prototype.hasOwnProperty.call(event.patch, roleId)) {
      references.push({
        label: `事件 ${event.name || event.id}`,
        detail: "角色补丁",
        view: "events",
        selection: { type: "event", id: event.id },
      });
    }
  }
  for (const scene of project.scenes || []) {
    if (scene.participants.includes(roleId)) {
      references.push({
        label: `场景 ${scene.name || scene.id}`,
        detail: "参与者",
        view: "scenes",
        selection: { type: "scene", id: scene.id },
      });
    }
    sceneRounds(scene).forEach((round, roundIndex) => {
      (round.beats || []).forEach((beat, beatIndex) => {
        if (beat.verb === "environment" || beat.verb === "end") return;
        const detail = [];
        if (beat.target === roleId) detail.push("目标");
        if (beat.speaker === roleId) detail.push("说话者");
        if ((beat.targets || []).includes(roleId)) detail.push("听众");
        if ((beat.audience || []).includes(roleId)) detail.push("回应受众");
        if (detail.length) {
          references.push({
            label: `场景 ${scene.name || scene.id} · ${roundLabel(round, roundIndex)}第 ${beatIndex + 1} 拍`,
            detail: detail.join(" / "),
            view: "scenes",
            selection: { type: "scene", id: scene.id },
          });
        }
      });
    });
    if (
      (scene.end_when || []).some(
        (condition) => condition.role_id === roleId,
      )
    ) {
      references.push({
        label: `场景 ${scene.name || scene.id}`,
        detail: "结束条件角色",
        view: "scenes",
        selection: { type: "scene", id: scene.id },
      });
    }
  }
  return references;
}

function factReferences(project, factId) {
  const references = [];
  for (const event of project.events || []) {
    if (event.reveals.includes(factId)) {
      references.push({
        label: `事件 ${event.name || event.id}`,
        detail: "揭示事实",
        view: "events",
        selection: { type: "event", id: event.id },
      });
    }
  }
  for (const scene of project.scenes || []) {
    if (scene.reveals.includes(factId)) {
      references.push({
        label: `场景 ${scene.name || scene.id}`,
        detail: "场景揭示事实",
        view: "scenes",
        selection: { type: "scene", id: scene.id },
      });
    }
    if (
      (scene.end_when || []).some(
        (condition) => condition.fact_id === factId,
      )
    ) {
      references.push({
        label: `场景 ${scene.name || scene.id}`,
        detail: "结束条件事实",
        view: "scenes",
        selection: { type: "scene", id: scene.id },
      });
    }
    sceneRounds(scene).forEach((round, roundIndex) => {
      (round.beats || []).forEach((beat, beatIndex) => {
        if ((beat.reveals || []).includes(factId)) {
          references.push({
            label: `场景 ${scene.name || scene.id} · ${roundLabel(round, roundIndex)}第 ${beatIndex + 1} 拍`,
            detail: "本次揭示事实",
            view: "scenes",
            selection: { type: "scene", id: scene.id },
          });
        }
      });
    });
  }
  return references;
}

function eventReferences(project, eventId) {
  const references = [];
  for (const scene of project.scenes || []) {
    sceneRounds(scene).forEach((round, roundIndex) => {
      (round.beats || []).forEach((beat, beatIndex) => {
        if (beat.verb === "environment" && beat.event_id === eventId) {
          references.push({
            label: `场景 ${scene.name || scene.id} · ${roundLabel(round, roundIndex)}第 ${beatIndex + 1} 拍`,
            detail: "环境事件节拍",
            view: "scenes",
            selection: { type: "scene", id: scene.id },
          });
        }
      });
    });
  }
  return references;
}

function sceneReferences(project, sceneId) {
  return storyTreeOf(project).nodes
    .filter((node) => node.scene_id === sceneId)
    .map((node) => ({
      label: `故事节点 ${node.id}`,
      detail: node.note || "引用此场景",
      view: "story",
      selection: { type: "storyNode", id: node.id },
    }));
}

function duplicateFields(title, defaultId, defaultName, idLabel, onSubmit, showName = true) {
  const id = input({ value: defaultId });
  const name = input({ value: defaultName });
  openModal({
    title,
    body: [
      showName
        ? formGrid(field(idLabel, id), field("名称", name))
        : field(idLabel, id),
      hint("复制会创建新条目；原有引用不会自动切换。"),
    ],
    submitLabel: "创建副本",
    onSubmit: () => onSubmit(id.value.trim(), name.value.trim()),
  });
}

function listSearch(list, placeholder) {
  const wrap = el("div", "list-filter");
  const search = input({ placeholder });
  const noMatch = el("div", "empty small", "没有匹配项。");
  noMatch.hidden = true;
  wrap.append(search, noMatch);
  search.addEventListener("input", () => {
    const query = search.value.trim().toLowerCase();
    let visible = 0;
    for (const row of list.children) {
      if (!row.dataset.search) continue;
      const show = !query || row.dataset.search.includes(query);
      row.hidden = !show;
      if (show) visible += 1;
    }
    noMatch.hidden = !query || visible > 0;
  });
  return wrap;
}

const PRICE_FIELDS = [
  ["input_per_million", "输入"],
  ["output_per_million", "输出"],
  ["cache_read_per_million", "缓存读"],
  ["cache_write_per_million", "缓存写"],
];

function pricingEditor(value) {
  const root = el("div", "pricing-editor");
  const list = el("div", "prop-list");
  const entries = [];
  const add = (model, prices) => {
    const row = el("div", "prop-row");
    const head = el("div", "prop-row-head");
    const name = input({
      value: model,
      placeholder: "模型名或 default",
    });
    name.className = "prop-key";
    const remove = button("×", "prop-remove", () => {
      const index = entries.findIndex((entry) => entry.row === row);
      if (index >= 0) entries.splice(index, 1);
      row.remove();
    });
    remove.title = "移除价格行";
    head.append(name, remove);
    const grid = el("div", "pricing-grid");
    const fields = {};
    for (const [key, label] of PRICE_FIELDS) {
      const control = input({
        type: "number",
        min: 0,
        step: "any",
        value: prices?.[key] ?? 0,
      });
      fields[key] = control;
      const cell = el("label", "pricing-cell");
      cell.append(el("span", "", label), control);
      grid.append(cell);
    }
    row.append(head, grid);
    list.append(row);
    entries.push({ row, name, fields });
  };
  for (const [model, prices] of Object.entries(value || {})) {
    add(model, prices);
  }
  const addButton = button("添加模型价格", "link-button", () => add("", {}));
  root.append(list, addButton);
  const getValue = () => {
    const result = {};
    for (const entry of entries) {
      const model = entry.name.value.trim();
      if (!model) throw new Error("价格表的模型名不能为空");
      if (model in result) throw new Error(`价格表模型名重复: ${model}`);
      const prices = {};
      for (const [key] of PRICE_FIELDS) {
        const number = Number(entry.fields[key].value);
        if (!Number.isFinite(number) || number < 0) {
          throw new Error(`价格 ${model}.${key} 必须是非负数`);
        }
        prices[key] = number;
      }
      result[model] = prices;
    }
    return result;
  };
  return { node: root, getValue };
}

function providerPanel(data, actions) {
  const provider = data.project.provider || {};
  const env = data.provider_env || {};
  const kind = select(
    [
      { value: "mock", label: "mock · 离线演示" },
      { value: "scripted", label: "scripted · 固定脚本" },
      { value: "openai", label: "openai · 真实模型" },
    ],
    provider.kind || "mock",
  );
  const model = input({ value: provider.model || "" });
  const temperature = input({
    type: "number",
    min: 0,
    max: 2,
    step: 0.1,
    value: Math.round(Number(provider.temperature ?? 0.7) * 100) / 100,
  });
  const contextWindow = input({
    type: "number",
    min: 1,
    value: provider.context_window ?? "",
    placeholder: "留空=默认",
  });
  const modalities = input({
    value: (provider.modalities || []).join(", "),
    placeholder: "text, tool_use",
  });
  const responses = textarea({
    value: (provider.responses || []).join("\n"),
    rows: 4,
    placeholder: "每行一条；用“角色名 | 台词”指定说话者；需要动作或角色更新时再写完整 JSON 信封",
  });
  const pricing = pricingEditor(provider.pricing || {});
  const responsesField = field("脚本响应（每行一条）", responses);
  const responsesHint = hint(
    "不带“角色名 |”前缀的行按共享顺序使用；多角色项目建议逐行标注说话者，避免台词串角色。",
  );
  const envRow = el("div", "button-row");
  for (const [label, key] of [
    ["BASE_URL", "base_url"],
    ["API_KEY", "api_key"],
    ["MODEL", "model"],
  ]) {
    envRow.append(badge(`${label} ${env[key] ? "已设置" : "未设置"}`, env[key] ? "green" : "warn"));
  }
  const envHint = el("div", "provider-env");
  envHint.append(
    envRow,
    hint("真实模型密钥只从 NPC_LLM_BASE_URL / NPC_LLM_API_KEY / NPC_LLM_MODEL 读取，不写入项目文件。"),
  );
  const advanced = el("details", "advanced");
  advanced.append(el("summary", "", "高级：能力声明与价格表"));
  advanced.append(
    formGrid(field("能力 modalities", modalities), field("上下文窗口", contextWindow)),
    field("价格表（每百万 token）", pricing.node),
  );

  function sync() {
    const value = kind.value;
    responsesField.hidden = value !== "scripted";
    responsesHint.hidden = value !== "scripted";
    envHint.hidden = value !== "openai";
    if (value === "mock" && !model.value.trim()) model.value = "mock";
    if (value === "scripted" && !model.value.trim()) model.value = "scripted";
  }
  kind.addEventListener("change", sync);
  sync();

  const save = button("应用模型设置", "primary", () => {
    const responseList = responses.value
      .split("\n")
      .map((item) => item.trim())
      .filter(Boolean);
    if (kind.value === "scripted" && !responseList.length) {
      throw new Error("脚本 provider 至少需要一条响应");
    }
    actions.updateProject({
      provider: {
        kind: kind.value,
        model: model.value.trim() || (kind.value === "openai" ? "" : kind.value),
        temperature: Number(temperature.value || 0.7),
        context_window: contextWindow.value === "" ? null : Number(contextWindow.value),
        modalities: idsFromText(modalities.value),
        responses: responseList,
        pricing: pricing.getValue(),
      },
    });
  });

  const panel = el("section", "panel provider-panel");
  const head = el("div", "section-heading");
  head.append(el("h2", "", "模型与运行"));
  head.append(badge(provider.kind || "mock", "subtle"));
  panel.append(head);
  panel.append(
    formGrid(
      field("Provider", kind),
      field("模型", model),
      field("温度", temperature),
    ),
    responsesField,
    responsesHint,
    envHint,
    advanced,
    formActions(save),
  );
  return panel;
}

function overview(container, data, actions) {
  const project = data.project;
  const name = input({ value: project.name });
  const description = textarea({ value: project.description, rows: 3 });
  const mode = select(
    [
      { value: "game", label: "游戏" },
      { value: "narrative", label: "互动叙事" },
    ],
    project.mode,
  );
  const profile = select(
    (data.profile.catalog || []).map((item) => ({
      value: item.name,
      label: item.label,
    })),
    data.profile.name,
  );
  const lore = textarea({ value: project.lore, rows: 3 });
  const save = button("应用项目设置", "primary", () =>
    actions.updateProject({
      name: name.value.trim(),
      description: description.value,
      mode: mode.value,
      profile: profile.value,
      lore: lore.value,
    }),
  );
  const form = el("div", "detail-body");
  form.append(
    formGrid(
      field("项目名称", name),
      field("模式", mode),
      field("策略模板", profile),
    ),
    field("项目描述", description),
    field("世界观 / 全局设定", lore),
    formActions(save),
  );

  const counts = el("div", "stat-grid");
  const stats = [
    ["角色", project.roles.length, "roles"],
    ["通道", project.channels.length, "channels"],
    ["事实", project.facts.length, "facts"],
    ["事件", project.events.length, "events"],
    ["场景", project.scenes.length, "scenes"],
    ["故事节点", data.story_state.total, "story"],
  ];
  for (const [label, value, view] of stats) {
    const card = button("", "stat-card", () => actions.setView(view));
    card.append(el("span", "", label), el("strong", "", String(value)));
    counts.append(card);
  }

  const story = data.story_state;
  const storyPanel = el("div", "overview-story");
  storyPanel.append(
    el(
      "p",
      "hint",
      !story.total
        ? "故事树为空。先创建场景，再放置根节点。"
        : story.finished
          ? "故事树已经推进到叶子。"
          : story.awaiting_branch
            ? `等待分支：${story.current?.name || "—"}`
            : `当前：${story.current?.name || "—"}（路径 ${story.visited}/${story.total}）`,
    ),
  );
  storyPanel.append(progressBar(story.visited, story.total));
  const storyActions = el("div", "button-row");
  storyActions.append(
    button("打开故事树", "ghost small", () => actions.setView("story")),
    button("运行下一步", "primary small", () => actions.runNext(), {
      disabled: story.finished || story.awaiting_branch,
    }),
  );
  storyPanel.append(storyActions);

  const warnings = projectIssues(project, data.profile);
  if (warnings.length) {
    const box = el("div", "warning-list");
    box.append(el("strong", "", `待处理（${warnings.length}）`));
    for (const issue of warnings.slice(0, 3)) {
      box.append(
        el(
          "p",
          "",
          `${
            issue.severity === "error"
              ? "错误"
              : issue.severity === "warn"
                ? "警告"
                : "提示"
          } · ${issue.text}`,
        ),
      );
    }
    box.append(
      button("查看全部检查", "ghost small", () => actions.setView("check")),
    );
    form.append(box);
  }

  container.append(form, providerPanel(data, actions), counts, storyPanel);
}

function checkView(container, data, actions) {
  const issues = projectIssues(data.project, data.profile).sort((left, right) => {
    const order = { error: 0, warn: 1, info: 2 };
    return order[left.severity] - order[right.severity];
  });
  const head = el("div", "run-head");
  const title = el("div", "");
  title.append(el("div", "eyebrow", "CHECK"));
  title.append(el("h1", "", "项目检查"));
  title.append(
    el("p", "hint", "检查故事、场景、事件、角色通道与事实揭示之间是否还有明显断点。"),
  );
  head.append(title);
  const stats = el("div", "stat-grid check-stats");
  for (const [label, severity] of [
    ["错误", "error"],
    ["警告", "warn"],
    ["提示", "info"],
  ]) {
    const card = el("div", "stat-card static");
    card.append(
      el("span", "", label),
      el("strong", "", String(issues.filter((item) => item.severity === severity).length)),
    );
    stats.append(card);
  }
  container.append(head, stats);

  if (!issues.length) {
    container.append(empty("没有发现问题。项目可以直接运行。"));
    return;
  }
  const panelNode = el("section", "panel");
  const list = el("div", "list-stack");
  for (const issue of issues) {
    const row = el("div", "select-row static");
    const text = el("div", "select-row-text");
    text.append(
      badge(
        issue.severity === "error" ? "错误" : issue.severity === "warn" ? "警告" : "提示",
        issue.severity === "error" ? "danger" : issue.severity === "warn" ? "warn" : "blue",
      ),
      el("p", "check-text", issue.text),
    );
    row.append(text);
    if (issue.view) {
      row.append(
        button("定位", "ghost small", () =>
          actions.goTo("design", issue.view, issue.selection),
        ),
      );
    }
    list.append(row);
  }
  panelNode.append(list);
  container.append(panelNode);
}

function roleView(container, data, state, actions) {
  const project = data.project;
  const roles = project.roles;
  const selected = findRole(project, state.selection?.id) || roles[0];
  const masterHead = listHeader("角色", roles.length, "新建", () =>
    openRoleCreate(actions),
  );
  const master = el("div", "list-stack");
  for (const role of roles) {
    master.append(
      selectRow(
        role.name || role.id,
        role.persona || role.id,
        selected?.id === role.id,
        () => actions.select("role", role.id),
      ),
    );
  }
  if (!roles.length) master.append(empty("还没有角色。"));

  let detail = empty("选择一个角色查看详情。");
  if (selected) detail = roleDetail(selected, data, actions);
  const left = el("div", "");
  left.append(masterHead);
  if (roles.length) left.append(listSearch(master, "搜索角色…"));
  left.append(master);
  container.append(masterDetail(left, detail));
}

function roleDetail(role, data, actions) {
  const name = input({ value: role.name });
  const persona = textarea({ value: role.persona, rows: 4 });
  const goals = textarea({ value: (role.goals || []).join("\n"), rows: 3 });
  const dataEditor = propertyEditor(role.data);
  const contextEditor = propertyEditor(role.context);
  const toolsEditor = propertyEditor(role.tools);
  const pluginEditor = propertyEditor(role.plugin_config);
  const save = button("应用修改", "primary", () =>
    actions.saveRole(role.id, {
      name: name.value.trim(),
      persona: persona.value,
      goals: goals.value.split("\n").map((item) => item.trim()).filter(Boolean),
      data: dataEditor.getValue(),
      context: contextEditor.getValue(),
      tools: toolsEditor.getValue(),
      plugin_config: pluginEditor.getValue(),
    }),
  );
  const duplicate = button("复制", "ghost", () =>
    duplicateFields(
      `复制角色 · ${role.name || role.id}`,
      uniqueId(role.id, data.project.roles.map((item) => item.id)),
      `${role.name || role.id} 副本`,
      "角色 ID",
      (id, name) => actions.createRole({ ...role, id, name }),
    ),
  );
  const remove = button("删除", "danger", async () => {
    const references = roleReferences(data.project, role.id);
    if (
      openReferenceModal(
        `无法删除角色 ${role.name || role.id}`,
        references,
        actions,
      )
    ) {
      return;
    }
    if (data.project.roles.length <= 1) {
      openModal({
        title: "无法删除角色",
        body: [hint("项目至少需要保留一个角色。")],
        submitLabel: "知道了",
        onSubmit: () => {},
      });
      return;
    }
    if (!(await confirmDialog(`删除角色 ${role.id}？`))) return;
    await actions.deleteRole(role.id);
  });
  const body = el("div", "detail-body");
  const head = el("div", "detail-head");
  head.append(el("div", "", ""));
  head.firstChild.append(el("div", "eyebrow", "ROLE"));
  head.firstChild.append(el("h2", "", role.name || role.id));
  head.append(badge(role.id, "subtle"));
  body.append(head);
  body.append(
    formGrid(
      field("名称", name),
      field("角色 ID", input({ value: role.id, disabled: true })),
    ),
    field("人设", persona),
    field("目标（每行一个）", goals),
    el("details", "advanced"),
  );
  const advanced = body.querySelector("details.advanced");
  advanced.append(el("summary", "", "高级配置（上下文 / 工具 / 插件 / 开放数据）"));
  advanced.append(
    field("开放数据 data", dataEditor.node),
    field("上下文配置 context", contextEditor.node),
    field("工具配置 tools", toolsEditor.node),
    field("插件配置 plugin_config", pluginEditor.node),
    hint("只填写属性；完整数据可在调试模式或导出中查看。"),
  );
  body.append(formActions(save, duplicate, remove));
  body.append(hint("修改会立即应用并自动写入项目文件。"));
  return body;
}

function openRoleCreate(actions) {
  const id = input({ placeholder: "例如 mira" });
  const name = input({ placeholder: "米拉" });
  const persona = textarea({ rows: 3 });
  const goals = textarea({ rows: 2, placeholder: "每行一个目标" });
  openModal({
    title: "新建角色",
    body: [
      formGrid(field("角色 ID", id), field("名称", name)),
      field("人设", persona),
      field("目标", goals),
    ],
    submitLabel: "创建角色",
    onSubmit: () =>
      actions.createRole({
        id: id.value.trim(),
        name: name.value.trim() || id.value.trim(),
        persona: persona.value,
        goals: goals.value.split("\n").map((item) => item.trim()).filter(Boolean),
      }),
  });
}

function channelView(container, data, state, actions) {
  const project = data.project;
  const channels = project.channels || [];
  const selected = findChannel(project, state.selection?.id) || channels[0];
  const masterHead = listHeader("通道", channels.length, "新建", () =>
    openChannelCreate(project, actions),
  );
  const master = el("div", "list-stack");
  for (const channel of channels) {
    const sourceName = roleName(project.roles, channel.source);
    const targetName = roleName(project.roles, channel.target);
    master.append(
      selectRow(
        `${sourceName} → ${targetName}`,
        `${channel.source} → ${channel.target} · ${
          channel.can_activate === false ? "不允许激活" : "可激活"
        }`,
        selected === channel,
        () => actions.select("channel", channelKey(channel)),
      ),
    );
  }
  if (!channels.length) master.append(empty("还没有通道。"));
  let detail = empty("选择一条通道查看权限。");
  if (selected) detail = channelDetail(selected, data, actions);
  const left = el("div", "");
  left.append(masterHead);
  const matrixRow = el("div", "button-row");
  matrixRow.append(
    button("通道矩阵", "ghost small", () =>
      openChannelMatrix(data, actions),
    ),
  );
  left.append(matrixRow);
  if (channels.length) left.append(listSearch(master, "搜索通道…"));
  left.append(master);
  container.append(masterDetail(left, detail));
}

function channelDetail(channel, data, actions) {
  const source = input({ value: channel.source, disabled: true });
  const target = input({ value: channel.target, disabled: true });
  const canActivate = checkbox("允许激活目标", channel.can_activate !== false);
  const visible = checkbox("身份可见", channel.visible !== false);
  const writes = input({ value: textFromIds(channel.writes || []) });
  const maxEffects = input({ type: "number", min: 0, value: channel.max_effects ?? 2 });
  const save = button("应用修改", "primary", () => {
    const config = { ...channel };
    delete config.source;
    delete config.target;
    config.can_activate = canActivate.input.checked;
    config.visible = visible.input.checked;
    config.writes = idsFromText(writes.value);
    config.max_effects = Number(maxEffects.value || 0);
    actions.saveChannel({
      source: channel.source,
      target: channel.target,
      ...config,
    });
  });
  const remove = button("删除", "danger", async () => {
    if (!(await confirmDialog(`删除通道 ${channel.source} → ${channel.target}？`))) return;
    await actions.deleteChannel(channel.source, channel.target);
  });
  const body = el("div", "detail-body");
  const head = el("div", "detail-head");
  head.append(
    el("div", "eyebrow", "CHANNEL"),
    el(
      "h2",
      "",
      `${roleName(data.project.roles, channel.source)} → ${roleName(
        data.project.roles,
        channel.target,
      )}`,
    ),
  );
  body.append(head);
  body.append(
    formGrid(field("来源", source), field("目标", target)),
    formGrid(canActivate, visible),
    formGrid(
      field("允许写入的效果（逗号分隔）", writes),
      field("每回合效果上限", maxEffects),
    ),
    hint(
      "身份可见=匿名发言时是否暴露说话者；每回合上限=该通道每回合最多携带的模型效果数。修改会即时生效并自动写入项目文件。",
    ),
    formActions(save, remove),
  );
  return body;
}

function openChannelCreate(project, actions) {
  const options = roleOptions(project.roles);
  const source = select(options, options[0]?.value);
  const target = select(options, options[1]?.value || options[0]?.value);
  const both = checkbox("同时创建反向通道", true);
  openModal({
    title: "新建通道",
    body: [
      formGrid(field("来源", source), field("目标", target)),
      both,
      hint("双向通道适合普通对话；需要单项权限时再分别调整两条边。"),
    ],
    submitLabel: "创建通道",
    onSubmit: async () => {
      if (source.value === target.value) {
        throw new Error("来源与目标不能是同一个角色");
      }
      const config = { can_activate: true, visible: true, max_effects: 2 };
      await actions.saveChannel({
        source: source.value,
        target: target.value,
        ...config,
      });
      if (both.input.checked) {
        await actions.saveChannel({
          source: target.value,
          target: source.value,
          ...config,
        });
      }
    },
  });
}

function openChannelMatrix(data, actions) {
  const project = data.project;
  const roles = project.roles || [];
  if (roles.length < 2) {
    openModal({
      title: "通道矩阵",
      body: [hint("至少需要两个角色才能建立通道。")],
      submitLabel: "知道了",
      onSubmit: () => {},
    });
    return;
  }
  const existing = new Map(
    (project.channels || []).map((channel) => [channelKey(channel), channel]),
  );
  const checks = [];
  const table = el("table", "matrix-table");
  const headRow = el("tr");
  headRow.append(el("th", "", "来源 \\ 目标"));
  for (const role of roles) {
    headRow.append(el("th", "", role.name || role.id));
  }
  const thead = el("thead");
  thead.append(headRow);
  const tbody = el("tbody");
  for (const source of roles) {
    const row = el("tr");
    row.append(el("th", "", source.name || source.id));
    for (const target of roles) {
      const cell = el("td");
      if (source.id === target.id) {
        cell.append(el("span", "hint", "—"));
      } else {
        const key = `${source.id}->${target.id}`;
        const node = input({ type: "checkbox" });
        node.checked = existing.has(key);
        cell.append(node);
        checks.push({ node, source, target, key });
      }
      row.append(cell);
    }
    tbody.append(row);
  }
  table.append(thead, tbody);

  const setAll = (checked) => {
    for (const item of checks) item.node.checked = checked;
  };
  const controls = el("div", "button-row");
  controls.append(
    button("全选", "ghost small", () => setAll(true)),
    button("清空", "ghost small", () => setAll(false)),
  );
  openModal({
    title: "通道矩阵",
    wide: true,
    body: [
      hint(
        "行是来源、列是目标；勾选表示允许前者影响后者。已有通道会保留原权限配置，取消勾选会删除该方向。",
      ),
      controls,
      table,
    ],
    submitLabel: "应用矩阵",
    onSubmit: async () => {
      const entries = [];
      for (const item of checks) {
        if (!item.node.checked) continue;
        const current = existing.get(item.key);
        const config = current
          ? Object.fromEntries(
              Object.entries(current).filter(
                ([key]) => key !== "source" && key !== "target",
              ),
            )
          : { can_activate: true, visible: true, max_effects: 2 };
        entries.push({
          source: item.source.id,
          target: item.target.id,
          ...config,
        });
      }
      await actions.applyChannelMatrix(entries);
    },
  });
}

function factView(container, data, state, actions) {
  const project = data.project;
  const facts = project.facts || [];
  const selected = findFact(project, state.selection?.id) || facts[0];
  const masterHead = listHeader("事实台账", facts.length, "新建", () =>
    openFactCreate(actions, project.roles),
  );
  const master = el("div", "list-stack");
  for (const fact of facts) {
    const holders = (data.facts || []).find((item) => item.id === fact.id)?.holders || [];
    master.append(
      selectRow(
        fact.id,
        `${fact.text.slice(0, 32)}${fact.text.length > 32 ? "…" : ""}`,
        selected?.id === fact.id,
        () => actions.select("fact", fact.id),
      ),
    );
    if (holders.length) master.lastChild.dataset.holders = holders.join(",");
  }
  if (!facts.length) master.append(empty("还没有事实。"));
  let detail = empty("选择一条事实查看已知角色。");
  if (selected) detail = factDetail(selected, data, actions);
  const left = el("div", "");
  left.append(masterHead);
  if (facts.length) left.append(listSearch(master, "搜索事实…"));
  left.append(master);
  container.append(masterDetail(left, detail));
}

function factDetail(fact, data, actions) {
  const options = roleOptions(data.project.roles);
  const text = textarea({ value: fact.text, rows: 3 });
  const pub = input({ value: fact.public_version });
  const knownBy = multiSelect(options, fact.known_by || [], 4);
  const revealTo = multiSelect(options, fact.reveal_to || [], 4);
  const tags = input({ value: textFromIds(fact.tags || []) });
  const save = button("应用修改", "primary", () =>
    actions.saveFact({
      id: fact.id,
      text: text.value.trim(),
      public_version: pub.value,
      known_by: selectedValues(knownBy),
      reveal_to: selectedValues(revealTo),
      tags: idsFromText(tags.value),
    }),
  );
  const duplicate = button("复制", "ghost", () =>
    duplicateFields(
      `复制事实 · ${fact.id}`,
      uniqueId(fact.id, data.project.facts.map((item) => item.id)),
      `${fact.id} 副本`,
      "事实 ID",
      (id) => actions.saveFact({ ...fact, id }),
      false,
    ),
  );
  const remove = button("删除", "danger", async () => {
    if (
      openReferenceModal(
        `无法删除事实 ${fact.id}`,
        factReferences(data.project, fact.id),
        actions,
      )
    ) {
      return;
    }
    if (!(await confirmDialog(`删除事实 ${fact.id}？`))) return;
    await actions.deleteFact(fact.id);
  });
  const body = el("div", "detail-body");
  const head = el("div", "detail-head");
  head.append(el("div", "eyebrow", "FACT"), el("h2", "", fact.id));
  body.append(head);
  body.append(
    field("事实内容", text),
    formGrid(field("公开版本", pub), field("标签（逗号分隔）", tags)),
    formGrid(
      field("初始知情角色", knownBy),
      field("之后揭示给", revealTo),
    ),
    hint("修改会立即刷新运行中的知识台账，并自动写入项目文件。"),
    formActions(save, duplicate, remove),
  );
  return body;
}

function openFactCreate(actions, roles = []) {
  const id = input({ placeholder: "例如 broken_axle" });
  const text = textarea({ rows: 3 });
  const knownBy = multiSelect(roleOptions(roles), [], 4);
  const revealTo = multiSelect(roleOptions(roles), [], 4);
  const tags = input({ placeholder: "逗号分隔，可空" });
  openModal({
    title: "新建事实",
    body: [
      field("事实 ID", id),
      field("事实内容", text),
      formGrid(
        field("初始知情角色", knownBy),
        field("之后揭示给", revealTo),
      ),
      field("标签（逗号分隔）", tags),
    ],
    submitLabel: "创建事实",
    onSubmit: () =>
      actions.saveFact({
        id: id.value.trim(),
        text: text.value.trim(),
        known_by: selectedValues(knownBy),
        reveal_to: selectedValues(revealTo),
        tags: idsFromText(tags.value),
      }),
  });
}

function eventView(container, data, state, actions) {
  const project = data.project;
  const events = project.events || [];
  const selected = findEvent(project, state.selection?.id) || events[0];
  const masterHead = listHeader("环境事件", events.length, "新建", () =>
    openEventCreate(actions, project.roles),
  );
  const master = el("div", "list-stack");
  for (const event of events) {
    master.append(
      selectRow(
        event.name || event.id,
        `${event.kind} · ${event.activation}`,
        selected?.id === event.id,
        () => actions.select("event", event.id),
      ),
    );
  }
  if (!events.length) master.append(empty("还没有环境事件。"));
  let detail = empty("选择一个事件查看定义。");
  if (selected) detail = eventDetail(selected, data, actions);
  const left = el("div", "");
  left.append(masterHead);
  if (events.length) left.append(listSearch(master, "搜索事件…"));
  left.append(master);
  container.append(masterDetail(left, detail));
}

function eventDetail(event, data, actions) {
  const roles = data.project.roles;
  const name = input({ value: event.name });
  const kind = input({ value: event.kind });
  const text = textarea({ value: event.text, rows: 3 });
  const description = textarea({ value: event.description, rows: 2 });
  const dataEditor = propertyEditor(event.data);
  const patchEditor = propertyEditor(event.patch);
  const audience = multiSelect(roleOptions(roles), event.audience || [], 4);
  const replyAudience = multiSelect(
    roleOptions(roles),
    event.reply_audience || [],
    4,
  );
  const activation = select(ACTIVATION_OPTIONS, event.activation);
  const messageRole = select(MESSAGE_ROLE_OPTIONS, event.message_role);
  const source = input({ value: event.source_id });
  const whisper = checkbox("匿名回应", event.whisper);
  const maxDepth = depthSelect(event.max_depth);
  const speechActivation = select(
    SPEECH_ACTIVATION_OPTIONS,
    event.speech_activation,
  );
  const interrupt = checkbox("抢占当前回合（需 FORCE）", event.interrupt);
  const reveals = multiSelect(
    factOptions(data.project.facts),
    event.reveals || [],
    3,
  );
  const tags = input({ value: textFromIds(event.tags || []) });
  const formError = el("p", "error-text");
  formError.hidden = true;
  const save = button("应用修改", "primary", async () => {
    formError.hidden = true;
    try {
      const depth = maxDepth.value === "" ? null : Number(maxDepth.value);
      assertSafePropagation(
        depth,
        speechActivation.value,
        activation.value,
        "环境事件",
        "environment",
      );
      await actions.saveEvent({
        id: event.id,
        name: name.value.trim() || event.id,
        kind: kind.value.trim() || "environment",
        text: text.value,
        description: description.value,
        data: dataEditor.getValue("data"),
        patch: patchEditor.getValue("patch"),
        audience: selectedValues(audience),
        reply_audience: selectedValues(replyAudience),
        activation: activation.value,
        message_role: messageRole.value,
        source_id: source.value.trim() || "world",
        whisper: whisper.input.checked,
        max_depth: depth,
        speech_activation: speechActivation.value,
        interrupt: interrupt.input.checked,
        reveals: selectedValues(reveals),
        tags: idsFromText(tags.value),
      });
    } catch (error) {
      formError.textContent = error.message || String(error);
      formError.hidden = false;
      error._handled = true;
      throw error;
    }
  });
  const run = button("运行", "ghost", () => actions.runEvent(event.id));
  const duplicate = button("复制", "ghost", () =>
    duplicateFields(
      `复制事件 · ${event.name || event.id}`,
      uniqueId(event.id, data.project.events.map((item) => item.id)),
      `${event.name || event.id} 副本`,
      "事件 ID",
      (id, name) => actions.saveEvent({ ...event, id, name }),
    ),
  );
  const remove = button("删除", "danger", async () => {
    if (
      openReferenceModal(
        `无法删除事件 ${event.name || event.id}`,
        eventReferences(data.project, event.id),
        actions,
      )
    ) {
      return;
    }
    if (!(await confirmDialog(`删除事件 ${event.id}？`))) return;
    await actions.deleteEvent(event.id);
  });
  const body = el("div", "detail-body");
  const head = el("div", "detail-head");
  head.append(
    el("div", "eyebrow", `EVENT · ${event.id}`),
    el("h2", "", event.name || event.id),
  );
  body.append(head);
  body.append(
    formGrid(field("名称", name), field("事件 kind", kind)),
    field("感知文本", text),
    field("说明", description),
    formGrid(field("收件人", audience), field("回应受众", replyAudience)),
    formGrid(
      field("激活", activation),
      field("呈现方式", messageRole),
      field("来源", source),
    ),
    formGrid(
      field("最大传播深度", maxDepth),
      field("听众反应", speechActivation),
    ),
    hint("0 = 台词只交给游戏，不触发其他角色；这是在当前 Studio 里最安全的默认值。"),
    formGrid(whisper, interrupt),
    field("揭示事实", reveals),
    field("标签（逗号分隔）", tags),
    el("details", "advanced"),
    formError,
    formActions(save, duplicate, run, remove),
  );
  const advanced = body.querySelector("details.advanced");
  advanced.append(el("summary", "", "开放载荷 / 角色补丁"));
  advanced.append(
    field("开放数据 data", dataEditor.node),
    field("角色补丁 patch（键为角色 ID）", patchEditor.node),
    hint("补丁的每个角色值是一个字段对象；只填写属性，不写 JSON。"),
  );

  const usage = el("div", "scene-usage");
  usage.append(el("h3", "", "场景节拍使用位置"));
  const usages = [];
  for (const scene of data.project.scenes || []) {
    sceneRounds(scene).forEach((round, roundIndex) => {
      (round.beats || []).forEach((beat, beatIndex) => {
        if (beat.verb === "environment" && beat.event_id === event.id) {
          usages.push({ scene, round, roundIndex, beatIndex });
        }
      });
    });
  }
  if (!usages.length) {
    usage.append(hint("这个事件还没有被任何场景节拍引用。"));
  } else {
    for (const item of usages) {
      usage.append(
        button(
          `${item.scene.name || item.scene.id} · ${roundLabel(item.round, item.roundIndex)}第 ${item.beatIndex + 1} 拍`,
          "ghost small",
          () =>
            actions.goTo("design", "scenes", {
              type: "scene",
              id: item.scene.id,
            }),
        ),
      );
    }
  }
  body.append(usage);
  return body;
}

function openEventCreate(actions, roles = []) {
  const id = input({ placeholder: "例如 storm" });
  const name = input({ placeholder: "风暴抵达" });
  const kind = input({ value: "environment" });
  const text = textarea({ rows: 3 });
  const audience = multiSelect(roleOptions(roles), [], 4);
  const replyAudience = multiSelect(roleOptions(roles), [], 4);
  const activation = select(ACTIVATION_OPTIONS, "never");
  openModal({
    title: "新建环境事件",
    body: [
      formGrid(field("事件 ID", id), field("名称", name), field("kind", kind)),
      field("感知文本", text),
      formGrid(field("收件人（留空=全体）", audience), field("激活", activation)),
      field("回应受众（可多选，留空=不限定）", replyAudience),
      hint("默认只记录、不外传：收件人不会叫模型，台词也不会触发其他角色。"),
    ],
    submitLabel: "创建事件",
    onSubmit: () =>
      actions.saveEvent({
        id: id.value.trim(),
        name: name.value.trim() || id.value.trim(),
        kind: kind.value.trim() || "environment",
        text: text.value,
        activation: activation.value,
        audience: selectedValues(audience),
        reply_audience: selectedValues(replyAudience),
        max_depth: 0,
        speech_activation: "never",
        reveals: [],
        tags: [],
      }),
  });
}

function sceneView(container, data, state, actions) {
  const project = data.project;
  const scenes = project.scenes || [];
  const selected = findScene(project, state.selection?.id) || scenes[0];
  const masterHead = listHeader("场景", scenes.length, "新建", () =>
    openSceneCreate(data, actions),
  );
  const master = el("div", "list-stack");
  for (const scene of scenes) {
    master.append(
      selectRow(
        scene.name || scene.id,
        `${scene.participants.length} 位参与者 · ${sceneRounds(scene).length} 段 · ${sceneBeatCount(scene)} 个节拍`,
        selected?.id === scene.id,
        () => actions.select("scene", scene.id),
      ),
    );
  }
  if (!scenes.length) master.append(empty("还没有场景。"));
  let detail = empty("选择一个场景查看节拍。");
  if (selected) detail = sceneDetail(selected, data, actions);
  const left = el("div", "");
  left.append(masterHead);
  if (scenes.length) left.append(listSearch(master, "搜索场景…"));
  left.append(master);
  container.append(masterDetail(left, detail));
}

function sceneDetail(scene, data, actions) {
  const roles = data.project.roles;
  const name = input({ value: scene.name });
  const description = textarea({ value: scene.description, rows: 2 });
  const participants = multiSelect(
    roleOptions(roles),
    scene.participants || [],
    4,
  );
  const reveals = multiSelect(
    factOptions(data.project.facts),
    scene.reveals || [],
    3,
  );
  const saveMeta = button("应用修改", "primary", () =>
    actions.saveScene({
      ...scene,
      name: name.value.trim() || scene.id,
      description: description.value,
      participants: selectedValues(participants),
      reveals: selectedValues(reveals),
    }),
  );
  const run = button("运行", "ghost", () => actions.runScene(scene.id));
  const duplicate = button("复制", "ghost", () =>
    duplicateFields(
      `复制场景 · ${scene.name || scene.id}`,
      uniqueId(scene.id, data.project.scenes.map((item) => item.id)),
      `${scene.name || scene.id} 副本`,
      "场景 ID",
      (id, name) => actions.saveScene({ ...scene, id, name }),
    ),
  );
  const remove = button("删除", "danger", async () => {
    if (
      openReferenceModal(
        `无法删除场景 ${scene.name || scene.id}`,
        sceneReferences(data.project, scene.id),
        actions,
      )
    ) {
      return;
    }
    if (!(await confirmDialog(`删除场景 ${scene.id}？`))) return;
    await actions.deleteScene(scene.id);
  });
  const body = el("div", "detail-body");
  const head = el("div", "detail-head");
  head.append(
    el("div", "eyebrow", `SCENE · ${scene.id}`),
    el("h2", "", scene.name || scene.id),
  );
  body.append(head);
  body.append(
    formGrid(
      field("名称", name),
      field("参与者", participants),
    ),
    field("描述", description),
    hint("场景开始时向参与者揭示所选事实；修改会立即应用并自动写入项目文件。"),
    field("场景揭示事实", reveals),
    formActions(saveMeta, duplicate, run, remove),
  );

  body.append(sceneRoundsEditor(scene, data, actions));
  body.append(sceneEndEditor(scene, data, actions));

  const usage = el("div", "scene-usage");
  usage.append(el("h3", "", "故事树使用位置"));
  const usages = storyTreeOf(data.project).nodes.filter(
    (node) => node.scene_id === scene.id,
  );
  if (!usages.length) {
    usage.append(hint("这个场景还没有放入故事树，只能单独预览。"));
  } else {
    for (const node of usages) {
      const stateNode = (data.story_state?.nodes || []).find(
        (item) => item.id === node.id,
      );
      const label =
        stateNode?.name || findScene(data.project, node.scene_id)?.name || node.id;
      usage.append(
        button(
          `${label}${node.note ? ` · ${node.note}` : ""}`,
          "ghost small",
          () =>
            actions.goTo("design", "story", {
              type: "storyNode",
              id: node.id,
            }),
        ),
      );
      usage.lastChild.title = node.id;
    }
  }
  body.append(usage);
  return body;
}

function cloneRounds(scene) {
  return sceneRounds(scene).map((round) => ({
    label: round.label || "",
    beats: (round.beats || []).map((beat) => ({
      ...beat,
      targets: [...(beat.targets || [])],
      audience: [...(beat.audience || [])],
      reveals: [...(beat.reveals || [])],
    })),
  }));
}

function saveRounds(scene, rounds, actions) {
  return actions.saveScene({ ...scene, rounds });
}

function sceneRoundsEditor(scene, data, actions) {
  const section = el("section", "scene-rounds");
  const head = el("div", "section-heading beat-heading");
  head.append(el("h2", "", "段"));
  head.append(
    button("添加段", "small primary", () => {
      const rounds = cloneRounds(scene);
      rounds.push({ label: "", beats: [] });
      saveRounds(scene, rounds, actions);
    }),
  );
  section.append(head);
  section.append(
    hint(
      "段只用于幕内分组；每个节拍仍是最小运行与记录单位。",
    ),
  );
  const presetRow = el("div", "button-row scene-presets");
  presetRow.append(
    el("span", "hint", "传播预设："),
    button("单轮（推荐）", "ghost small", () =>
      applyPropagationPreset(scene, actions, 0, "never"),
    ),
    button("受控 1 层", "ghost small", () =>
      applyPropagationPreset(scene, actions, 1, "auto"),
    ),
    button("自由 3 层", "ghost small", () =>
      applyPropagationPreset(scene, actions, 3, "auto"),
    ),
  );
  section.append(
    presetRow,
    hint("预设只修改本场景对话节拍的传播深度与听众反应，不改变事件定义。"),
  );
  const rounds = sceneRounds(scene);
  if (!rounds.length) {
    section.append(empty("还没有段。添加一段开始编排。"));
  } else {
    rounds.forEach((round, index) => {
      section.append(roundCard(scene, round, index, data, actions));
    });
  }
  const hasEnd = rounds.some((round) =>
    (round.beats || []).some((beat) => beat.verb === "end"),
  );
  const endRow = el("div", "button-row scene-end-mark");
  if (hasEnd) {
    endRow.append(
      hint("已设置结束时刻：执行到最后一幕的结束时刻后结束场景。"),
    );
  } else {
    endRow.append(
      button("添加结束时刻", "ghost small", () =>
        addEndMoment(scene, actions),
      ),
    );
    endRow.append(
      hint("不设置结束时刻时，所有段执行完会自然结束。"),
    );
  }
  section.append(endRow);
  return section;
}

function roundCard(scene, round, roundIndex, data, actions) {
  const rounds = sceneRounds(scene);
  const card = el("section", "round-card");
  const head = el("div", "round-head");
  const title = el("div", "round-title");
  title.append(badge(`第 ${roundIndex + 1} 段`, "subtle"));
  const label = input({
    value: round.label || "",
    placeholder: "段名（可选）",
  });
  label.addEventListener("change", () => {
    const next = cloneRounds(scene);
    next[roundIndex].label = label.value.trim();
    saveRounds(scene, next, actions);
  });
  title.append(label);
  head.append(title);
  const endRoundIndex = rounds.findIndex((item) =>
    (item.beats || []).some((beat) => beat.verb === "end"),
  );
  const upDisabled =
    roundIndex === 0 ||
    (endRoundIndex >= 0 && roundIndex === endRoundIndex);
  const downDisabled =
    roundIndex === rounds.length - 1 ||
    (endRoundIndex >= 0 && roundIndex === endRoundIndex - 1);
  const hasEnd = (round.beats || []).some((beat) => beat.verb === "end");
  const previousHasEnd =
    roundIndex > 0 &&
    (rounds[roundIndex - 1].beats || []).some(
      (beat) => beat.verb === "end",
    );
  const roundActions = [
    button("添加节拍", "small ghost", () =>
      openBeatModal(scene, roundIndex, null, null, data, actions),
    ),
    button("↑", "small ghost", () =>
      moveRound(scene, roundIndex, -1, actions),
    { disabled: upDisabled, title: "上移段" }),
    button("↓", "small ghost", () =>
      moveRound(scene, roundIndex, 1, actions),
    { disabled: downDisabled, title: "下移段" }),
    button("复制", "small ghost", () =>
      duplicateRound(scene, roundIndex, actions),
    { disabled: hasEnd, title: "复制段" }),
  ];
  if (roundIndex > 0) {
    roundActions.push(
      button("合并到上一段", "small ghost", () =>
        mergeRoundUp(scene, roundIndex, actions),
      {
        disabled: hasEnd || previousHasEnd,
        title: "把本段节拍并入上一段",
      }),
    );
  }
  roundActions.push(
    button("删除", "small danger", async () => {
      if (!(await confirmDialog(`删除第 ${roundIndex + 1} 段？`))) return;
      removeRound(scene, roundIndex, actions);
    }),
  );
  const actionsRow = el("div", "button-row");
  actionsRow.append(...roundActions);
  head.append(actionsRow);
  card.append(head);
  const beats = round.beats || [];
  if (!beats.length) {
    card.append(empty("这一段还没有节拍。"));
  } else {
    const list = el("div", "beat-list");
    beats.forEach((beat, beatIndex) => {
      list.append(
        beatRow(
          scene,
          round,
          roundIndex,
          beat,
          beatIndex,
          data,
          actions,
        ),
      );
    });
    card.append(list);
  }
  return card;
}

function beatRow(scene, round, roundIndex, beat, beatIndex, data, actions) {
  const row = el("div", "beat-row");
  const main = el("div", "beat-main");
  main.append(
    el("span", "beat-index", String(beatIndex + 1)),
    badge(
      beat.verb === "end"
        ? "结束时刻"
        : beat.verb === "environment"
          ? "环境事件"
          : verbLabel(beat.verb),
      beat.verb === "end"
        ? "warn"
        : beat.verb === "environment"
          ? "blue"
          : "subtle",
    ),
  );
  main.append(el("span", "beat-text", beatLabel(data.project, beat)));
  row.append(main);
  const actionsRow = el("div", "beat-actions");
  if (beat.verb === "end") {
    actionsRow.append(
      button("删除", "small danger", () =>
        removeBeat(scene, roundIndex, beatIndex, actions),
      { title: "移除结束时刻" }),
    );
  } else {
    actionsRow.append(
      button("运行", "small ghost", () =>
        actions.runSceneBeat(scene.id, roundIndex, beatIndex),
      { title: "运行这个节拍" }),
      button("编辑", "small ghost", () =>
        openBeatModal(
          scene,
          roundIndex,
          beat,
          beatIndex,
          data,
          actions,
        ),
      { title: "编辑这个节拍" }),
      button("复制", "small ghost", () =>
        duplicateBeat(scene, roundIndex, beatIndex, actions),
      { title: "复制为新节拍" }),
      button("↑", "small ghost", () =>
        moveBeat(scene, roundIndex, beatIndex, -1, actions),
      { disabled: beatIndex === 0, title: "上移" }),
      button("↓", "small ghost", () =>
        moveBeat(scene, roundIndex, beatIndex, 1, actions),
      {
        disabled: beatIndex === (round.beats || []).length - 1,
        title: "下移",
      }),
      button("删除", "small danger", () =>
        removeBeat(scene, roundIndex, beatIndex, actions),
      { title: "删除这个节拍" }),
    );
  }
  row.append(actionsRow);
  return row;
}

function sceneEndEditor(scene, data, actions) {
  const section = el("section", "scene-end");
  const head = el("div", "section-heading beat-heading");
  head.append(el("h2", "", "自动结束条件"));
  section.append(head);
  section.append(
    hint(
      "每段结算后检查；所有条件都满足时提前结束场景。不设置时由段耗尽自然结束。",
    ),
  );
  const facts = data.project.facts || [];
  if (!facts.length) {
    section.append(empty("项目还没有事实，暂时无法设置事实条件。"));
    return section;
  }
  const rows = el("div", "condition-rows");
  const addRow = (condition) => {
    const row = el("div", "condition-row");
    const fact = select(
      factOptions(facts),
      condition.fact_id || facts[0].id,
    );
    const role = select(
      [{ value: "", label: "任意角色" }, ...roleOptions(data.project.roles)],
      condition.role_id || "",
    );
    row._fact = fact;
    row._role = role;
    row.append(
      fact,
      el("span", "hint", "被"),
      role,
      el("span", "hint", "知晓"),
      button("移除", "small ghost", () => row.remove()),
    );
    rows.append(row);
  };
  (scene.end_when || []).forEach(addRow);
  section.append(rows);
  const actionsRow = el("div", "button-row");
  actionsRow.append(
    button("添加条件", "small ghost", () =>
      addRow({ fact_id: facts[0].id, role_id: "" }),
    ),
    button("应用条件", "small primary", () => {
      const end_when = [...rows.children].map((row) => ({
        fact_id: row._fact.value,
        role_id: row._role.value,
      }));
      actions.saveScene({ ...scene, end_when });
    }),
  );
  section.append(actionsRow);
  const summary = sceneEndConditions(data.project, scene);
  if (summary.length) {
    section.append(hint(`当前条件：${summary.join("；")}`));
  }
  return section;
}

function addEndMoment(scene, actions) {
  const rounds = cloneRounds(scene);
  if (!rounds.length) rounds.push({ label: "", beats: [] });
  rounds[rounds.length - 1].beats.push({
    verb: "end",
    note: "",
  });
  saveRounds(scene, rounds, actions);
}

function moveRound(scene, index, offset, actions) {
  const rounds = cloneRounds(scene);
  const target = index + offset;
  if (target < 0 || target >= rounds.length) return;
  [rounds[index], rounds[target]] = [rounds[target], rounds[index]];
  saveRounds(scene, rounds, actions);
}

function duplicateRound(scene, index, actions) {
  const rounds = cloneRounds(scene);
  rounds.splice(index + 1, 0, cloneRounds({ rounds: [rounds[index]] })[0]);
  saveRounds(scene, rounds, actions);
}

function mergeRoundUp(scene, index, actions) {
  const rounds = cloneRounds(scene);
  if (index <= 0) return;
  rounds[index - 1].beats.push(...rounds[index].beats);
  rounds.splice(index, 1);
  saveRounds(scene, rounds, actions);
}

function removeRound(scene, index, actions) {
  const rounds = cloneRounds(scene);
  rounds.splice(index, 1);
  saveRounds(scene, rounds, actions);
}

function beatLabel(project, beat) {
  if (beat.verb === "end") {
    return "结束时刻：执行到这里并结算后结束场景";
  }
  if (beat.verb === "environment") {
    const event = findEvent(project, beat.event_id);
    return `环境事件：${event?.name || beat.event_id}`;
  }
  if (beat.verb === "say") {
    const speaker = roleName(project.roles, beat.speaker) || "旁白";
    const targets = (beat.targets || [])
      .map((roleId) => roleName(project.roles, roleId))
      .join("、") || "全场";
    return `${speaker} → ${targets}：${beat.text || ""}`;
  }
  const target =
    beat.target === "all" ? "全场" : roleName(project.roles, beat.target);
  return `${verbLabel(beat.verb)} · ${target}：${beat.text || beat.note || ""}`;
}

function applyPropagationPreset(scene, actions, depth, speechActivation) {
  const rounds = cloneRounds(scene).map((round) => ({
    ...round,
    beats: round.beats.map((beat) => {
      if (
        beat.verb === "environment" ||
        beat.verb === "tell" ||
        beat.verb === "end"
      ) {
        return beat;
      }
      return {
        ...beat,
        max_depth: depth,
        speech_activation: speechActivation,
      };
    }),
  }));
  saveRounds(scene, rounds, actions);
}

function moveBeat(scene, roundIndex, beatIndex, offset, actions) {
  const rounds = cloneRounds(scene);
  const beats = rounds[roundIndex].beats;
  const target = beatIndex + offset;
  if (target < 0 || target >= beats.length) return;
  [beats[beatIndex], beats[target]] = [beats[target], beats[beatIndex]];
  saveRounds(scene, rounds, actions);
}

async function removeBeat(scene, roundIndex, beatIndex, actions) {
  if (!(await confirmDialog(`删除第 ${beatIndex + 1} 个节拍？`))) return;
  const rounds = cloneRounds(scene);
  rounds[roundIndex].beats.splice(beatIndex, 1);
  saveRounds(scene, rounds, actions);
}

function duplicateBeat(scene, roundIndex, beatIndex, actions) {
  const rounds = cloneRounds(scene);
  const source = rounds[roundIndex].beats[beatIndex];
  rounds[roundIndex].beats.splice(beatIndex + 1, 0, source);
  saveRounds(scene, rounds, actions);
}

function openSceneCreate(data, actions) {
  const id = input({ placeholder: "例如 market" });
  const name = input({ placeholder: "黄昏集市" });
  const description = textarea({ rows: 2 });
  const participants = multiSelect(roleOptions(data.project.roles), [], 4);
  openModal({
    title: "新建场景",
    body: [
      formGrid(field("场景 ID", id), field("名称", name)),
      field("描述", description),
      field("参与者", participants),
    ],
    submitLabel: "创建场景",
    onSubmit: () =>
      actions.saveScene({
        id: id.value.trim(),
        name: name.value.trim() || id.value.trim(),
        description: description.value,
        participants: selectedValues(participants),
        rounds: [],
        end_when: [],
        reveals: [],
      }),
  });
}

function beatVerbDefaults(verb) {
  return VERB_DEFAULTS[verb] || VERB_DEFAULTS.receive;
}

function openBeatModal(
  scene,
  roundIndex,
  beat,
  beatIndex,
  data,
  actions,
) {
  const roles = data.project.roles;
  const round =
    sceneRounds(scene)[roundIndex] || { label: "", beats: [] };
  const isEnvironment = beat?.verb === "environment";
  const type = select(
    [
      { value: "dialogue", label: "对话节拍" },
      { value: "environment", label: "环境事件" },
    ],
    isEnvironment ? "environment" : "dialogue",
  );
  const verb = select(
    (data.script_verbs || []).map((item) => ({
      value: item,
      label: verbOptionLabel(item),
    })),
    isEnvironment ? "receive" : beat?.verb || "receive",
  );
  const target = select(
    [{ value: "all", label: "全部角色" }, ...roleOptions(roles)],
    beat?.target || "all",
  );
  const speaker = select(
    [{ value: "", label: "旁白 / 无来源" }, ...roleOptions(roles)],
    beat?.speaker || "",
  );
  const targets = multiSelect(roleOptions(roles), beat?.targets || [], 3);
  const text = textarea({ value: beat?.text || "", rows: 3 });
  const note = input({ value: beat?.note || "", placeholder: "speak 的触发说明" });
  const activation = select(ACTIVATION_OPTIONS, beat?.activation || "auto");
  const messageRole = select(
    MESSAGE_ROLE_OPTIONS,
    beat?.message_role || "system",
  );
  const source = input({ value: beat?.source_id || "game" });
  const audience = multiSelect(roleOptions(roles), beat?.audience || [], 3);
  const whisper = checkbox("匿名", beat?.whisper || false);
  const maxDepth = depthSelect(beat ? beat.max_depth : 0);
  const speechActivation = select(
    SPEECH_ACTIVATION_OPTIONS,
    beat?.speech_activation || "never",
  );
  const interrupt = checkbox("抢占当前回合", beat?.interrupt || false);
  const reveals = multiSelect(
    factOptions(data.project.facts),
    beat?.reveals || [],
    3,
  );
  const event = select(
    eventOptions(data.project.events),
    isEnvironment ? beat.event_id : data.project.events[0]?.id,
  );
  const eventNote = input({ value: isEnvironment ? beat.note || "" : "" });

  const dialogueSection = el("div", "beat-section");
  const environmentSection = el("div", "beat-section");
  const targetField = field("目标", target);
  const speakerField = field("说话者", speaker);
  const targetsField = field("听众", targets);
  const textField = field("文本", text);
  const noteField = field("触发说明", note);
  const audienceField = field("回应受众（可多选）", audience);
  const maxDepthField = field("最大传播深度", maxDepth);
  const speechActivationField = field("听众反应", speechActivation);
  const activationHint = hint("");

  function syncVerb(resetDefaults = false) {
    const value = verb.value;
    const defaults = beatVerbDefaults(value);
    if (resetDefaults) {
      activation.value = defaults.activation;
      messageRole.value = defaults.message_role;
      source.value = defaults.source_id;
      if (defaults.target === "single" && target.value === "all") {
        target.value = roles[0]?.id || "all";
      }
      if (defaults.target === "all") target.value = "all";
      if (beat === null && value !== "tell") {
        maxDepth.value = "0";
        speechActivation.value = "never";
      }
    }
    const isSay = value === "say";
    const isTell = value === "tell";
    targetField.hidden = isSay;
    speakerField.hidden = !isSay;
    targetsField.hidden = !isSay;
    noteField.hidden = value !== "speak";
    textField.hidden = value === "speak";
    audienceField.hidden = isSay || isTell;
    maxDepthField.hidden = isTell;
    speechActivationField.hidden = isTell;
    activation.disabled = ["ask", "notify", "tell", "speak"].includes(value);
    if (activation.disabled) activation.value = defaults.activation;
    const fixed = {
      ask: "FORCE（必须开工）",
      notify: "AUTO（策略裁决）",
      tell: "NEVER（只记录）",
      speak: "FORCE（必须开工）",
    }[value];
    activationHint.textContent = fixed
      ? `${value} 的激活固定为 ${fixed}；需要其他激活时请改用 receive，或复制这个节拍。`
      : "AUTO 交给策略；NEVER 只记录；FORCE 必须开工。";
    const canInterrupt =
      ["receive", "ask", "speak", "announce", "say"].includes(value) &&
      activation.value === "force";
    interrupt.input.disabled = !canInterrupt;
    if (!canInterrupt) interrupt.input.checked = false;
    whisper.input.disabled = isTell;
    if (isTell) whisper.input.checked = false;
  }
  verb.addEventListener("change", () => syncVerb(true));
  activation.addEventListener("change", () => syncVerb(false));
  syncVerb(beat === null);

  dialogueSection.append(
    formGrid(field("动词", verb), targetField, speakerField, targetsField),
    textField,
    noteField,
    formGrid(
      field("激活", activation),
      field("呈现方式", messageRole),
      field("来源", source),
    ),
    activationHint,
    audienceField,
    formGrid(maxDepthField, speechActivationField),
    hint("0 = 台词只交给游戏，不触发其他角色；需要多人接话时再显式提高深度。"),
    formGrid(whisper, interrupt),
    field("本次揭示事实", reveals),
  );
  environmentSection.append(
    formGrid(field("事件", event), field("备注", eventNote)),
    hint("环境事件自身的收件人、补丁与传播控制由事件定义决定。"),
  );

  function syncType() {
    const environment = type.value === "environment";
    dialogueSection.hidden = environment;
    environmentSection.hidden = !environment;
  }
  type.addEventListener("change", syncType);
  syncType();

  const placeBeat = async (next) => {
    const rounds = cloneRounds(scene);
    if (!rounds[roundIndex]) rounds[roundIndex] = { label: "", beats: [] };
    if (beatIndex === null) rounds[roundIndex].beats.push(next);
    else rounds[roundIndex].beats[beatIndex] = next;
    await saveRounds(scene, rounds, actions);
  };

  openModal({
    title: beatIndex === null
      ? `添加节拍 · ${roundLabel(round, roundIndex)}`
      : `编辑节拍 ${beatIndex + 1} · ${roundLabel(round, roundIndex)}`,
    wide: true,
    body: [field("节拍类型", type), dialogueSection, environmentSection],
    submitLabel: beatIndex === null ? "添加节拍" : "应用节拍",
    onSubmit: async () => {
      if (type.value === "environment") {
        if (!event.value) throw new Error("请选择环境事件");
        await placeBeat({
          verb: "environment",
          event_id: event.value,
          note: eventNote.value,
        });
        return;
      }
      const value = verb.value;
      const isTell = value === "tell";
      const depth = isTell || maxDepth.value === "" ? null : Number(maxDepth.value);
      if (!isTell) {
        assertSafePropagation(
          depth,
          speechActivation.value,
          activation.value,
          "这个节拍",
          value,
        );
      }
      await placeBeat({
        verb: value,
        target: value === "say" ? "all" : target.value,
        text: value === "speak" ? "" : text.value,
        speaker: value === "say" ? speaker.value : "",
        targets: value === "say" ? selectedValues(targets) : [],
        audience:
          value === "say" || isTell ? [] : selectedValues(audience),
        note: value === "speak" ? note.value : "",
        message_role: messageRole.value,
        source_id: source.value.trim(),
        activation: activation.value,
        interrupt: isTell ? false : interrupt.input.checked,
        whisper: isTell ? false : whisper.input.checked,
        max_depth: depth,
        speech_activation: isTell ? "auto" : speechActivation.value,
        reveals: selectedValues(reveals),
      });
    },
  });
}

function storyNodeDetail(node, data, actions) {
  const project = data.project;
  const tree = storyTreeOf(project);
  const stateNode = (data.story_state.nodes || []).find(
    (item) => item.id === node.id,
  );
  const scene = findScene(project, node.scene_id);
  const sceneSelect = select(sceneOptions(project.scenes), node.scene_id);
  const note = input({ value: node.note || "" });
  const act = input({
    value: node.act || "",
    placeholder: "例如：第一幕",
  });
  const chapter = input({
    value: node.chapter || "",
    placeholder: "例如：第一章",
  });
  const children = storyChildren(project, node.id);
  const onPath = (data.story_state.path || []).includes(node.id);
  const body = el("div", "detail-body");
  const head = el("div", "detail-head");
  head.append(
    el("div", "eyebrow", "STORY NODE"),
    el("h2", "", stateNode?.name || node.id),
  );
  body.append(head);
  body.append(
    formGrid(
      field("状态", input({
        value: storyStatusLabel(stateNode?.status || "unreached"),
        disabled: true,
      })),
      field("场景", sceneSelect),
    ),
    formGrid(field("章（分组）", chapter), field("幕标签（可选）", act)),
    field("备注", note),
    hint("章在外、幕（场景）在内；只用于故事树与结算分组，不影响运行顺序。"),
  );
  const saveNode = button("应用节点", "primary", () => {
    const next = cloneStoryTree(tree);
    const target = next.nodes.find((item) => item.id === node.id);
    target.scene_id = sceneSelect.value;
    target.act = act.value.trim();
    target.chapter = chapter.value.trim();
    target.note = note.value;
    actions.saveStoryTree(next);
  });
  const seek = button("定位到这里", "ghost", () =>
    actions.seekStory(node.id),
  );
  const editScene = button("在场景库编辑", "ghost", () => {
    actions.goTo("design", "scenes", { type: "scene", id: node.scene_id });
  });
  const remove = button("删除节点", "danger", async () => {
    if (children.length) return;
    const warning = onPath
      ? `节点 ${node.id} 在当前故事路径上，删除会截断路径。`
      : `删除叶子节点 ${node.id}？`;
    if (!(await confirmDialog(warning))) return;
    const next = cloneStoryTree(tree);
    next.nodes = next.nodes.filter((item) => item.id !== node.id);
    next.edges = next.edges.filter((edge) => edge.target !== node.id);
    if (next.root_id === node.id) next.root_id = "";
    actions.saveStoryTree(next);
  }, { disabled: children.length > 0 });
  body.append(formActions(saveNode, seek, editScene, remove));
  if (children.length) {
    body.append(hint("节点仍有子节点，需先删除子节点才能删除自身。"));
  }

  body.append(el("h3", "", "出边与分支"));
  if (!children.length) {
    body.append(hint("还没有出边。添加子节点即可形成单链或分支。"));
  } else {
    const list = el("div", "branch-list");
    for (const child of children) {
      const row = el("div", "branch-row");
      const info = el("div", "branch-main");
      info.append(
        badge(child.edge.label || "继续", "subtle"),
        el("strong", "", child.node.scene_id),
        el("small", "", `→ ${child.node.id}`),
      );
      row.append(info);
      const ops = el("div", "button-row");
      if (
        data.story_state.awaiting_branch &&
        data.story_state.current_node === node.id
      ) {
        ops.append(
          button("选择此分支", "primary small", () =>
            actions.chooseBranch(child.edge.id),
          ),
        );
      }
      ops.append(
        button("改分支名", "ghost small", () =>
          openStoryEdgeLabel(child.edge, data, actions),
        ),
      );
      ops.append(
        button("删除分支", "danger small", async () => {
          if (storyChildren(project, child.node.id).length) return;
          if (
            !(await confirmDialog(
              `删除分支“${child.edge.label || "继续"}”会同时删除叶子节点 ${child.node.id}。`,
            ))
          ) {
            return;
          }
          const next = cloneStoryTree(tree);
          next.edges = next.edges.filter(
            (edge) => edge.id !== child.edge.id,
          );
          next.nodes = next.nodes.filter(
            (item) => item.id !== child.node.id,
          );
          actions.saveStoryTree(next);
        }, { disabled: storyChildren(project, child.node.id).length > 0 }),
      );
      row.append(ops);
      list.append(row);
    }
    body.append(list);
  }
  body.append(
    formActions(
      button("添加子节点", "primary small", () =>
        openStoryBranch(node, data, actions),
      ),
    ),
  );
  if (scene) {
    body.append(
      hint(
        `场景 ${scene.id}：${scene.participants.length} 位参与者 · ` +
          `${sceneRounds(scene).length} 段 · ${sceneBeatCount(scene)} 个节拍`,
      ),
    );
    body.append(
      formActions(
        button("运行整个场景（预览）", "ghost small", () =>
          actions.runScene(scene.id),
        ),
      ),
    );
  }
  return body;
}

function openStoryRoot(data, actions) {
  if (!data.project.scenes.length) {
    openModal({
      title: "创建根节点",
      body: [hint("场景库为空，请先创建至少一个场景。")],
      submitLabel: "知道了",
      onSubmit: () => {},
    });
    return;
  }
  const sceneSelect = select(
    sceneOptions(data.project.scenes),
    data.project.scenes[0].id,
  );
  const note = input({ placeholder: "可选备注" });
  const act = input({ placeholder: "例如：第一幕" });
  const chapter = input({ placeholder: "例如：第一章" });
  openModal({
    title: "创建根节点",
    body: [
      field("场景", sceneSelect),
      formGrid(field("章（分组）", chapter), field("幕标签（可选）", act)),
      field("备注", note),
      hint("空树从根节点开始；之后可以为节点添加子节点与分支。"),
    ],
    submitLabel: "创建",
    onSubmit: async () => {
      const tree = cloneStoryTree(storyTreeOf(data.project));
      const node = {
        id: uniqueStoryNodeId(tree),
        scene_id: sceneSelect.value,
        act: act.value.trim(),
        chapter: chapter.value.trim(),
        note: note.value,
      };
      tree.nodes.push(node);
      tree.root_id = node.id;
      await actions.saveStoryTree(tree);
    },
  });
}

function openStoryBranch(source, data, actions) {
  if (!data.project.scenes.length) {
    openModal({
      title: "添加子节点",
      body: [hint("场景库为空，请先创建至少一个场景。")],
      submitLabel: "知道了",
      onSubmit: () => {},
    });
    return;
  }
  const sceneSelect = select(
    sceneOptions(data.project.scenes),
    data.project.scenes[0].id,
  );
  const label = input({ value: "继续" });
  const note = input({ placeholder: "可选备注" });
  const act = input({ value: source.act || "", placeholder: "例如：第一幕" });
  const chapter = input({
    value: source.chapter || "",
    placeholder: "例如：第一章",
  });
  openModal({
    title: `添加子节点 · ${source.id}`,
    body: [
      field("场景", sceneSelect),
      field("分支名", label),
      formGrid(field("章（分组）", chapter), field("幕标签（可选）", act)),
      field("备注", note),
      hint("同一节点出现多条出边时，每条出边的分支名必须唯一。"),
    ],
    submitLabel: "添加",
    onSubmit: async () => {
      const tree = cloneStoryTree(storyTreeOf(data.project));
      const node = {
        id: uniqueStoryNodeId(tree),
        scene_id: sceneSelect.value,
        act: act.value.trim(),
        chapter: chapter.value.trim(),
        note: note.value,
      };
      tree.nodes.push(node);
      tree.edges.push({
        id: uniqueStoryEdgeId(tree),
        source: source.id,
        target: node.id,
        label: label.value.trim() || "继续",
        data: {},
      });
      await actions.saveStoryTree(tree);
    },
  });
}

function openStoryEdgeLabel(edge, data, actions) {
  const label = input({ value: edge.label || "继续" });
  openModal({
    title: `编辑分支 · ${edge.id}`,
    body: [
      field("分支名", label),
      hint("目标节点保持不变；需要换目标时请删除分支后重新添加。"),
    ],
    submitLabel: "应用",
    onSubmit: async () => {
      const tree = cloneStoryTree(storyTreeOf(data.project));
      const target = tree.edges.find((item) => item.id === edge.id);
      target.label = label.value.trim() || "继续";
      await actions.saveStoryTree(tree);
    },  });
}

function cloneStoryTree(tree) {
  return JSON.parse(JSON.stringify(tree));
}

function uniqueStoryNodeId(tree) {
  let index = 1;
  while (tree.nodes.some((node) => node.id === `node-${index}`)) index += 1;
  return `node-${index}`;
}

function uniqueStoryEdgeId(tree) {
  let index = 1;
  while (tree.edges.some((edge) => edge.id === `edge-${index}`)) index += 1;
  return `edge-${index}`;
}

function worldView(container, data, actions) {
  const stateEditor = propertyEditor(data.project.state || {});
  const statePanel = panel("初始世界状态");
  statePanel.append(
    hint(
      "只填写属性；应用后写入运行中的适配器，并自动保存到项目文件。完整数据可在调试或导出中查看。",
    ),
    stateEditor.node,
  );
  container.append(statePanel);

  const roles = data.project.roles || [];
  const existing = data.project.role_views || {};
  const editors = new Map();
  const viewsPanel = panel("角色已知视图");
  viewsPanel.append(
    hint(
      "每个角色开局知道的世界信息会进入 Prompt；标题显示名称，ID 次之。",
    ),
  );
  const fillEmpty = button("补齐缺失角色", "ghost small", () => {
    for (const role of roles) {
      if (!(role.id in existing)) editors.get(role.id)?.setValue({});
    }
  });
  const clearAll = button("全部置空…", "danger small", async () => {
    if (
      !(await confirmDialog(
        "将所有角色的已知视图置为空对象？模板留下的旧地点不会再进入 Prompt。",
      ))
    ) {
      return;
    }
    for (const editor of editors.values()) editor.setValue({});
  });
  viewsPanel.append(formActions(fillEmpty, clearAll));
  const grid = el("div", "role-view-grid");
  for (const role of roles) {
    const editor = propertyEditor(existing[role.id] || {});
    const head = el("div", "role-view-head");
    head.append(
      el("strong", "", role.name || role.id),
      el("small", "", `ID ${role.id}`),
    );
    const card = el("div", "role-view-card");
    card.append(head, editor.node);
    editors.set(role.id, editor);
    grid.append(card);
  }
  if (!roles.length) {
    viewsPanel.append(empty("还没有角色。先创建角色，再维护已知视图。"));
  } else {
    viewsPanel.append(grid);
  }
  const saveError = el("p", "error-text");
  saveError.hidden = true;
  const save = button("应用世界定义", "primary", async () => {
    saveError.hidden = true;
    try {
      const state = stateEditor.getValue("世界状态");
      const roleViews = {};
      for (const role of roles) {
        roleViews[role.id] = editors
          .get(role.id)
          .getValue(`${role.name || role.id} 的已知视图`);
      }
      await actions.updateProject({ state, role_views: roleViews });
    } catch (error) {
      saveError.textContent = error.message || String(error);
      saveError.hidden = false;
      error._handled = true;
      throw error;
    }
  });
  viewsPanel.append(saveError, formActions(save));
  container.append(viewsPanel);

  const live = data.world || {};
  const livePanel = el("section", "panel");
  const liveHead = el("div", "section-heading");
  liveHead.append(el("h2", "", "运行中的世界视图"));
  liveHead.append(badge(data.running ? "实时" : "未启动", data.running ? "green" : "subtle"));
  livePanel.append(liveHead);
  if (Object.keys(live).length) {
    const details = el("details", "advanced");
    details.append(el("summary", "", "查看当前适配器状态"));
    details.append(el("pre", "json-block", jsonText(live)));
    livePanel.append(details);
  } else {
    livePanel.append(empty("会话未启动。"));
  }
  container.append(livePanel);
}

function helpView(container) {
  const sections = [
    {
      title: "建立顺序",
      rows: [
        ["推荐顺序", "角色 → 通道 → 事实 → 事件 → 场景 → 故事树 → 试玩。每一层都可以先建空壳，检查页会提示还缺什么。"],
        ["故事树", "一个项目只有一棵严格树；根到叶的一条路径就是故事线。节点只引用场景，多个节点可以复用同一个场景。"],
        ["场景与节拍", "场景是最小可试玩单位；节拍是场景内的最小时间刻。对话节拍和事件节拍都在场景里按顺序执行。"],
        ["场景段 / 运行回合", "场景段只是幕内分组（第 N 段），最小运行单位仍是节拍；运行回合是角色的一次完整执行，调试与输出中显示为“运行回合 #N”，可能包含多个步骤。"],
      ],
    },
    {
      title: "动词对照",
      rows: [
        ["发送 receive", "普通输入；激活可配，按目标与呈现方式投递。"],
        ["提问 ask", "必须回答；激活固定 FORCE，适合需要角色立即回应的对话。"],
        ["通知 notify", "策略决定是否回应；激活固定 AUTO，忙时可能被合并。"],
        ["告知 tell", "只记录，不叫模型；激活固定 NEVER，适合背景信息。"],
        ["说话 speak", "角色主动开工；激活固定 FORCE，不需要外部输入文本。"],
        ["剧本台词 say", "直接播放给指定听众，不写入说话者历史；用于游戏已知台词。"],
        ["宣告 announce", "向一组角色广播；激活默认 NEVER，适合环境广播。"],
      ],
    },
    {
      title: "激活与传播",
      rows: [
        ["NEVER", "只记录观察，不开回合、不叫模型；最省 token。"],
        ["AUTO", "交给角色策略裁决；忙时进入软 pending，当前回合已看到该观察时可能被合并。"],
        ["FORCE", "必须开工；忙时进入硬 pending。只有 FORCE + 抢占才会尝试中止当前回合。"],
        ["最大传播深度", "0 = 台词只交给游戏，不触发其他角色；1/2/3 = 最多向下一层听众传播几轮；不限制只适合确定不会回声的图。"],
        ["听众反应", "NEVER = 听众只听；AUTO = 听众策略决定是否回应；FORCE = 听众必须回应。深度不限制且听众会反应时，Studio 会阻断保存。"],
        ["回应受众 / 匿名", "回应受众限定下一层谁能听到；匿名只隐藏说话者身份，不改变实际收件人。"],
      ],
    },
    {
      title: "事实与知识",
      rows: [
        ["初始知情角色", "项目开始时就知道这条事实的角色。"],
        ["之后揭示给", "事实定义里的默认揭示目标；场景和节拍也可以各自揭示。"],
        ["场景揭示", "场景开始时向所有参与者揭示；事件揭示在事件投递时生效；节拍揭示只在该拍执行时生效。"],
        ["知情边界", "角色只看到自己已知的事实；要制造秘密或误导，靠不同角色的 known_by / reveal_to 与场景参与者控制。"],
      ],
    },
    {
      title: "世界与角色视图",
      rows: [
        ["初始世界状态", "用属性行编辑游戏世界的开局信息；应用后会写入运行中的适配器，并进入角色看到的游戏视图。"],
        ["角色已知视图", "每个角色开局知道的世界信息，会进入 Prompt。模板自带的旧地点如果不适用于你的故事，请在“世界”页全部置空。"],
        ["角色 ID", "角色 ID 用于引用；在角色页改名不会改变 ID，世界视图仍按 ID 存储，但标题会显示当前名称。"],
        ["维护方式", "世界页按角色分块编辑属性；可添加/移除属性、嵌套对象与数组，也可补齐缺失视图或全部置空。完整数据在调试或导出中查看。"],
      ],
    },
    {
      title: "保存与重置",
      rows: [
        ["自动保存", "所有编辑器应用修改后立即写入项目文件。顶栏“保存项目”只是兜底；内置示例只读，不自动写回。"],
        ["回到开头", "只把故事树游标移回根节点，已有输出进入“历史记录”，不清空角色历史。"],
        ["清空试玩", "删除记录、角色历史、输出与故事进度，但保留项目定义。适合重新开始一次试玩。"],
        ["停止条件", "故事树到叶子后显示“已结束”；下一步和快捷输入不应替代游戏侧的分支决策。"],
      ],
    },
    {
      title: "调试视图",
      rows: [
        ["事件流", "按 trace 与 turn 折叠；勾选“只看异常”查看丢弃、拒绝、中止、模型错误等。选中事件可跳到所属回合或请求。"],
        ["请求上下文", "查看模型实际收到的最终消息、token 估算、工具声明与原始 JSON；可复制 Prompt 或跳到所属回合。"],
        ["回合 / 活动 / 上下文", "回合看每步提交的台词与指标；活动看谁在忙、谁在等；上下文看每个角色最近一次构建的块与预算。"],
        ["拓扑", "查看当前通道边；权限细节仍在设计模式的通道编辑器里。"],
      ],
    },
  ];
  const head = el("div", "run-head");
  const title = el("div", "");
  title.append(el("div", "eyebrow", "HELP"));
  title.append(el("h1", "", "术语与帮助"));
  title.append(
    el(
      "p",
      "hint",
      "面向第一次使用 Studio 的作者。核心概念先看这里，具体字段说明在对应编辑器内。",
    ),
  );
  head.append(title);
  container.append(head);
  for (const section of sections) {
    const panelNode = panel(section.title);
    const list = el("div", "help-list");
    for (const [term, text] of section.rows) {
      const row = el("div", "help-row");
      row.append(el("strong", "", term), el("p", "", text));
      list.append(row);
    }
    panelNode.append(list);
    container.append(panelNode);
  }
}

function workspaceStoryNode(data, state) {
  const project = data.project || {};
  const story = data.story_state || {};
  const current = story.current_node
    ? findStoryNode(project, story.current_node)
    : null;
  if (current) return current;
  if (state.selection?.type === "storyNode") {
    return findStoryNode(project, state.selection.id);
  }
  if (story.finished && story.path?.length) {
    return findStoryNode(project, story.path[story.path.length - 1]);
  }
  return null;
}

function workspaceScene(data, state) {
  const node = workspaceStoryNode(data, state);
  return node ? findScene(data.project, node.scene_id) : null;
}

function storyToolbar(data, state, actions) {
  const project = data.project;
  const story = data.story_state || {};
  const node = workspaceStoryNode(data, state);
  const scene = node ? findScene(project, node.scene_id) : null;
  const bar = el("section", "story-toolbar panel");
  const info = el("div", "story-toolbar-info");
  info.append(el("div", "eyebrow", "CURRENT"));
  const chapter = node ? storyGroupOf(node).label : "未分章";
  const finished = Boolean(story.total) && story.finished;
  const title = node
    ? scene?.name || node.scene_id
    : finished
      ? "故事已完成"
      : story.total
        ? "还没有故事节点"
        : "空白项目";
  info.append(el("strong", "", node ? `${chapter} · ${title}` : title));
  info.append(
    el(
      "small",
      "",
      !story.total
        ? "先添加角色、创建场景，再建立故事树。"
        : finished
          ? "故事已结束；可以回到开头或重跑上一拍。"
          : `本幕 ${story.beats_done || 0}/${story.beat_total || 0} 拍${
              (story.round_total || 0) > 1
                ? ` · 第 ${Math.min(
                    (story.round_cursor || 0) + 1,
                    story.round_total,
                  )}/${story.round_total} 段`
                : ""
            }`,
    ),
  );
  const status = el("div", "story-toolbar-status");
  status.append(
    badge(
      !story.total
        ? "空项目"
        : finished
          ? "已结束"
          : story.awaiting_branch
            ? "等待分支"
            : "可推进",
      finished ? "subtle" : story.awaiting_branch ? "warn" : "",
    ),
  );
  const roles = data.inspection?.roles || [];
  if (roles.length) {
    const running = roles.filter((item) => item.slot_state === "running").length;
    const pending = roles.filter((item) => item.slot_state === "pending").length;
    status.append(el("span", "hint", `运行 ${running} · 待定 ${pending}`));
  }
  const buttons = el("div", "button-row");
  const blocked = !story.total || finished || story.awaiting_branch;
  buttons.append(
    button("逐拍执行", "primary", () => actions.runNext(), {
      disabled: blocked,
      title: "只执行当前段的下一个节拍",
    }),
    button("推进本轮", "ghost", () => actions.advanceRound(), {
      disabled: blocked,
      title: "执行当前段剩余节拍并结算",
    }),
  );
  if (story.awaiting_branch) {
    buttons.append(
      button("去运行台选分支", "ghost", () => actions.goTo("run", "run")),
    );
  }
  bar.append(info, status, buttons);
  return bar;
}

function storyOnboarding(data, actions) {
  const project = data.project;
  const panel = el("section", "panel story-onboarding");
  panel.append(el("div", "eyebrow", "START"));
  panel.append(el("h2", "", "从一个空项目开始"));
  panel.append(
    el(
      "p",
      "hint",
      "先添加角色，再创建场景与故事树。章分组幕（场景），幕由节拍组成；幕的结束方式由你在场景编辑器里决定。",
    ),
  );
  const steps = el("div", "onboarding-steps");
  const entries = [
    ["角色", `${project.roles.length}`, "添加角色", () => openRoleCreate(actions)],
    ["场景", `${project.scenes.length}`, "创建场景", () => openSceneCreate(data, actions)],
    [
      "故事树",
      `${project.story_tree.nodes.length}`,
      "创建根节点",
      () => openStoryRoot(data, actions),
    ],
    ["通道", `${project.channels.length}`, "配置通道", () => actions.setView("channels")],
  ];
  for (const [label, count, actionLabel, onClick] of entries) {
    const row = el("div", "onboarding-step");
    row.append(el("strong", "", label), el("span", "counter", count));
    row.append(button(actionLabel, "ghost small", onClick));
    steps.append(row);
  }
  panel.append(steps);
  return panel;
}

function storyCanvasPanel(data, state, actions) {
  const project = data.project;
  const scene = workspaceScene(data, state);
  const panel = el("section", "panel story-canvas-panel");
  const head = el("div", "section-heading");
  head.append(el("h2", "", "场景舞台"));
  const headActions = el("div", "section-heading-actions");
  headActions.append(
    el(
      "span",
      "counter",
      `${project.roles.length} 角色 · ${project.channels.length} 通道`,
    ),
    button("新建角色", "ghost small", () => openRoleCreate(actions)),
    button("新建场景", "ghost small", () => openSceneCreate(data, actions)),
  );
  head.append(headActions);
  panel.append(head);
  panel.append(
    hint("当前幕的参与者与通道；点击角色或连线在右侧修改，拖动调整站位。"),
  );
  const stageTools = el("div", "stage-toolbar");
  const colorField = el("label", "stage-color");
  colorField.append(el("span", "", "背景"));
  const color = input({
    type: "color",
    value: project.stage?.background || "#0c1424",
  });
  colorField.append(color);
  color.addEventListener("change", () =>
    actions.saveStage({ background: color.value }),
  );
  stageTools.append(
    colorField,
    button("默认背景", "ghost small", () =>
      actions.saveStage({ background: "" }),
    ),
    button("自动布局", "ghost small", () =>
      actions.saveStage({ nodes: autoStagePositions(project.roles) }),
    ),
  );
  panel.append(stageTools);
  if (!project.roles.length) {
    const blank = el("div", "canvas-empty");
    blank.append(el("p", "hint", "还没有角色。先添加角色，中央舞台才会出现节点。"));
    blank.append(button("添加第一个角色", "primary", () => openRoleCreate(actions)));
    panel.append(blank);
    return panel;
  }
  const last = (data.outputs || []).slice(-1)[0];
  const focus = new Set(scene?.participants || []);
  panel.append(
    stageCanvas(project, {
      draggable: true,
      focusRoles: focus,
      speaker: last?.role_id || "",
      onMove: (nodes) => actions.saveStage({ nodes }),
      onRoleClick: (roleId) => actions.select("role", roleId),
      onChannelClick: (key) => actions.select("channel", key),
    }),
  );
  if (!project.channels.length) {
    panel.append(hint("还没有通道。点击「通道」资源或在角色编辑器里建立连接。"));
  }
  return panel;
}

function storyScenePanel(data, state, actions) {
  const project = data.project;
  const node = workspaceStoryNode(data, state);
  const scene = node ? findScene(project, node.scene_id) : null;
  const panel = el("section", "panel story-current-scene");
  const head = el("div", "section-heading");
  head.append(el("h2", "", "当前幕与节拍"));
  if (!scene) {
    panel.append(
      empty(
        project.scenes.length
          ? "还没有选中场景。先在左侧选择一幕，或创建故事根节点。"
          : "还没有场景。创建场景后，在这里查看与编辑它的节拍。",
      ),
    );
    const row = el("div", "button-row");
    row.append(
      button("新建场景", "primary", () => openSceneCreate(data, actions)),
      button(
        "创建故事根节点",
        "ghost",
        () => openStoryRoot(data, actions),
        { disabled: !project.scenes.length },
      ),
    );
    panel.append(row);
    return panel;
  }
  const actionsRow = el("div", "section-heading-actions");
  actionsRow.append(
    el("span", "counter", `${sceneBeatCount(scene)} 拍`),
    button("编辑场景", "ghost small", () =>
      actions.goTo("design", "story", { type: "storyNode", id: node.id }),
    ),
    button("运行整个场景", "ghost small", () => actions.runScene(scene.id)),
  );
  head.append(actionsRow);
  panel.append(head);
  const participants = (scene.participants || [])
    .map((roleId) => roleName(project.roles, roleId))
    .join("、") || "未指定参与者";
  const conditions = sceneEndConditions(project, scene);
  panel.append(
    hint(
      `${participants} · ${sceneRounds(scene).length} 段 · ${sceneBeatCount(scene)} 拍 · ` +
        `结束条件 ${conditions.length ? conditions.join("；") : "无（可在右侧添加）"}`,
    ),
  );
  const list = el("div", "scene-beat-list");
  sceneRounds(scene).forEach((roundItem, roundIndex) => {
    const roundHead = el(
      "div",
      "scene-round-head",
      roundLabel(roundItem, roundIndex),
    );
    list.append(roundHead);
    (roundItem.beats || []).forEach((beat, beatIndex) => {
      const row = el("div", "scene-beat-row");
      row.append(el("span", "beat-index", String(beatIndex + 1)));
      row.append(
        badge(
          beat.verb === "end"
            ? "结束"
            : beat.verb === "environment"
              ? "环境"
              : verbLabel(beat.verb),
          beat.verb === "end" ? "warn" : "subtle",
        ),
      );
      row.append(el("span", "scene-beat-text", beatLabel(project, beat)));
      row.append(
        button("编辑", "ghost small", () =>
          openBeatModal(scene, roundIndex, beat, beatIndex, data, actions),
        ),
      );
      list.append(row);
    });
  });
  if (!sceneBeatCount(scene)) {
    list.append(empty("这一幕还没有节拍。"));
  }
  panel.append(list);
  return panel;
}

function storyWorkspace(container, data, state, actions) {
  const project = data.project;
  const wrap = el("div", "story-workspace");
  wrap.append(storyToolbar(data, state, actions));
  if (!project.roles.length && !project.scenes.length && !project.story_tree.nodes.length) {
    wrap.append(storyOnboarding(data, actions));
  }
  wrap.append(storyCanvasPanel(data, state, actions));
  wrap.append(storyScenePanel(data, state, actions));
  container.append(wrap);
}

export function renderDesignSelection(container, data, state, actions) {
  const project = data.project || {};
  const selection = state.selection;
  const current = workspaceStoryNode(data, state);
  if (selection && selection.type !== "storyNode" && current) {
    const scene = findScene(project, current.scene_id);
    container.append(
      button(
        `返回当前幕${scene?.name ? ` · ${scene.name}` : ""}`,
        "ghost small",
        () => actions.select("storyNode", current.id),
      ),
    );
  }
  if (!selection) {
    container.append(
      empty(
        project.roles.length || project.scenes.length
          ? "从左侧选择一幕，或在中央点击角色与连线。"
          : "空白项目：先添加角色、创建场景，再建立故事树。",
      ),
    );
    return;
  }
  if (selection.type === "storyNode") {
    const node = findStoryNode(project, selection.id);
    if (!node) {
      container.append(empty("故事节点不存在。"));
      return;
    }
    container.append(storyNodeDetail(node, data, actions));
    const scene = findScene(project, node.scene_id);
    if (scene) container.append(sceneDetail(scene, data, actions));
    return;
  }
  if (selection.type === "role") {
    const role = findRole(project, selection.id);
    if (role) container.append(roleDetail(role, data, actions));
    return;
  }
  if (selection.type === "channel") {
    const channel = findChannel(project, selection.id);
    if (channel) container.append(channelDetail(channel, data, actions));
    return;
  }
  if (selection.type === "event") {
    const event = findEvent(project, selection.id);
    if (event) container.append(eventDetail(event, data, actions));
    return;
  }
  if (selection.type === "fact") {
    const fact = findFact(project, selection.id);
    if (fact) container.append(factDetail(fact, data, actions));
    return;
  }
  if (selection.type === "scene") {
    const scene = findScene(project, selection.id);
    if (scene) container.append(sceneDetail(scene, data, actions));
    return;
  }
  container.append(empty("选择左侧的幕，或中央的角色与连线。"));
}

export function renderDesign(container, data, state, actions) {
  if (state.view === "world") return worldView(container, data, actions);
  if (state.view === "check") return checkView(container, data, actions);
  if (state.view === "roles") return roleView(container, data, state, actions);
  if (state.view === "channels") return channelView(container, data, state, actions);
  if (state.view === "facts") return factView(container, data, state, actions);
  if (state.view === "events") return eventView(container, data, state, actions);
  if (state.view === "scenes") return sceneView(container, data, state, actions);
  if (state.view === "story") return storyWorkspace(container, data, state, actions);
  if (state.view === "help") return helpView(container);
  return overview(container, data, actions);
}
