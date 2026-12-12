/** 右侧检查器：根据当前模式与选中项显示属性、引用与快捷操作。 */

import {
  findChannel,
  findEvent,
  findFact,
  findRole,
  findScene,
  sceneBeatCount,
  sceneBeats,
  sceneRounds,
  storyGroupOf,
  storyStatusLabel,
} from "./helpers.js";
import { renderDesignSelection } from "./design.js";
import {
  badge,
  button,
  clear,
  el,
  empty,
  hint,
  jsonText,
  kv,
  progressBar,
} from "../ui.js";

function section(title, extra = null) {
  const node = el("section", "inspector-section");
  const head = el("div", "section-heading");
  head.append(el("h2", "", title));
  if (extra) head.append(extra);
  node.append(head);
  return node;
}

function jsonDetails(label, value) {
  const details = el("details", "advanced");
  details.append(el("summary", "", label));
  details.append(el("pre", "json-block compact", jsonText(value)));
  return details;
}

function projectInspector(container, data, state, actions) {
  const project = data.project;
  const info = section("项目", badge(project.mode, "subtle"));
  info.append(
    kv("名称", project.name),
    kv("策略", data.profile.label),
    kv("模型", `${project.provider?.kind || "mock"} · ${project.provider?.model || "—"}`),
    kv("运行", data.running ? "运行中" : "已停止"),
    kv(
      "保存",
      data.autosave === false
        ? data.project_dirty
          ? "示例未自动保存"
          : "示例只读"
        : data.project_dirty
          ? "保存失败"
          : "自动保存",
    ),
  );
  if (data.project_path) info.append(el("p", "path-text", data.project_path));
  container.append(info);

  const counts = section("规模");
  counts.append(
    kv("角色", String(project.roles.length)),
    kv("通道", String(project.channels.length)),
    kv("事实", String(project.facts.length)),
    kv("事件", String(project.events.length)),
    kv("场景", String(project.scenes.length)),
    kv("故事节点", String(data.story_state.total || 0)),
  );
  container.append(counts);

  const actionsNode = section("快捷操作");
  const row = el("div", "button-row");
  row.append(
    button("保存项目", "primary small", () => actions.saveProject()),
    button("项目检查", "ghost small", () =>
      actions.goTo("design", "check", null),
    ),
    button("导出状态", "ghost small", () => actions.exportState()),
  );
  actionsNode.append(row);
  container.append(actionsNode);
}

function roleInspector(container, data, state) {
  const role = findRole(data.project, state.selection?.id) || data.project.roles[0];
  if (!role) {
    container.append(empty("没有角色。"));
    return;
  }
  const info = section("角色引用", badge(role.id, "subtle"));
  const channels = data.project.channels.filter(
    (channel) => channel.source === role.id || channel.target === role.id,
  );
  const facts = data.project.facts.filter(
    (fact) => fact.known_by.includes(role.id) || fact.reveal_to.includes(role.id),
  );
  const events = data.project.events.filter(
    (event) =>
      event.audience.includes(role.id) ||
      event.reply_audience.includes(role.id) ||
      Object.prototype.hasOwnProperty.call(event.patch, role.id),
  );
  const scenes = data.project.scenes.filter((scene) =>
    scene.participants.includes(role.id) ||
    sceneBeats(scene).some(
      (beat) =>
        beat.target === role.id ||
        beat.speaker === role.id ||
        beat.targets?.includes(role.id) ||
        beat.audience?.includes(role.id),
    ) ||
    (scene.end_when || []).some(
      (condition) => condition.role_id === role.id,
    ),
  );
  info.append(
    kv("通道", String(channels.length)),
    kv("事实", String(facts.length)),
    kv("事件", String(events.length)),
    kv("场景", String(scenes.length)),
  );
  container.append(info);
  const body = el("div", "inspector-list");
  body.append(el("p", "hint", role.persona || "没有人设说明。"));
  if (role.goals.length) {
    body.append(el("strong", "", "目标"));
    for (const goal of role.goals) body.append(el("p", "", `· ${goal}`));
  }
  if (facts.length) {
    body.append(el("strong", "", "涉及事实"));
    for (const fact of facts) body.append(el("p", "", `· ${fact.id}`));
  }
  container.append(body);
}

function channelInspector(container, data, state) {
  const channel = findChannel(data.project, state.selection?.id);
  if (!channel) {
    container.append(empty("没有选中通道。"));
    return;
  }
  const info = section("通道", badge(`${channel.source} → ${channel.target}`, "subtle"));
  info.append(
    kv("允许激活", channel.can_activate === false ? "否" : "是"),
    kv("身份可见", channel.visible === false ? "否" : "是"),
    kv("写入", (channel.writes || []).join("、") || "默认"),
    kv("效果上限", String(channel.max_effects ?? "默认")),
  );
  container.append(info);
}

function factInspector(container, data, state) {
  const fact = findFact(data.project, state.selection?.id) || data.project.facts[0];
  if (!fact) {
    container.append(empty("没有选中事实。"));
    return;
  }
  const live = (data.facts || []).find((item) => item.id === fact.id) || {};
  const info = section("事实", badge(fact.id, "subtle"));
  info.append(
    kv("初始知情", fact.known_by.join("、") || "无"),
    kv("之后揭示", fact.reveal_to.join("、") || "无"),
    kv("当前持有", (live.holders || []).join("、") || "无"),
  );
  container.append(info);
}

function eventInspector(container, data, state, actions) {
  const event = findEvent(data.project, state.selection?.id) || data.project.events[0];
  if (!event) {
    container.append(empty("没有选中事件。"));
    return;
  }
  const info = section("事件", badge(event.id, "subtle"));
  info.append(
    kv("kind", event.kind),
    kv("激活", event.activation),
    kv("收件人", event.audience.join("、") || "全部角色"),
    kv("回应受众", event.reply_audience.join("、") || "不限"),
    kv("补丁角色", Object.keys(event.patch).join("、") || "无"),
    kv("揭示事实", event.reveals.join("、") || "无"),
  );
  const run = button("运行事件", "primary small", () => actions.runEvent(event.id));
  info.append(run);
  container.append(info);
  container.append(jsonDetails("data", event.data));
  container.append(jsonDetails("patch", event.patch));
}

function sceneInspector(container, data, state, actions) {
  const scene = findScene(data.project, state.selection?.id) || data.project.scenes[0];
  if (!scene) {
    container.append(empty("没有选中场景。"));
    return;
  }
  const info = section("场景", badge(scene.id, "subtle"));
  info.append(
    kv("参与者", scene.participants.join("、") || "未指定"),
    kv("段", String(sceneRounds(scene).length)),
    kv("节拍", String(sceneBeatCount(scene))),
    kv("揭示事实", scene.reveals.join("、") || "无"),
  );
  info.append(
    button("运行整个场景", "primary small", () => actions.runScene(scene.id)),
  );
  container.append(info);
}

function storyInspector(container, data, state, actions) {
  const story = data.story_state;
  const info = section(
    "故事树",
    badge(`${story.visited || 0}/${story.total || 0}`, "subtle"),
  );
  info.append(progressBar(story.visited, story.total));
  if (story.current) {
    info.append(
      kv("当前", story.current.name),
      kv("节点", story.current.id),
      kv("场景", story.current.scene_id),
      kv("状态", storyStatusLabel(story.current.status)),
    );
    const group = storyGroupOf(story.current);
    if (group.label) info.append(kv("章", group.label));
  } else {
    info.append(
      hint(
        !story.total
          ? "故事树为空。"
          : story.finished
            ? "故事树已完成。"
            : "还没有当前节点。",
      ),
    );
  }
  if (story.current?.round_total) {
    info.append(
      kv(
        "段进度",
        `${story.round_cursor || 0}/${story.current.round_total}`,
      ),
    );
  }
  if (story.current?.beat_total) {
    info.append(
      kv(
        "节拍进度",
        `${story.beats_done || 0}/${story.current.beat_total}`,
      ),
    );
  }
  if (story.awaiting_branch) {
    info.append(
      kv(
        "等待分支",
        (story.branches || [])
          .map((edge) => edge.label || "继续")
          .join("、"),
      ),
    );
  }
  const row = el("div", "button-row");
  row.append(
    button("推进本轮", "primary small", () => actions.advanceRound(), {
      disabled: story.finished || story.awaiting_branch,
    }),
    button("逐拍执行", "ghost small", () => actions.runNext(), {
      disabled: story.finished || story.awaiting_branch,
    }),
    button("重置", "ghost small", () => actions.resetStory()),
  );
  info.append(row);
  container.append(info);
}

function runInspector(container, data, state, actions) {
  storyInspector(container, data, state, actions);
  const info = section("运行状态");
  info.append(
    kv("会话", data.running ? "运行中" : "已停止"),
    kv("输出", String(data.outputs_total || 0)),
    kv("提交", String(data.submissions_total || 0)),
    kv("事件", String(data.trace_total || 0)),
  );
  const pending = data.session?.scheduler || data.session?.roles || null;
  if (pending) container.append(jsonDetails("session", pending));
  container.append(info);
}

function inspectInspector(container, data, state) {
  const selection = state.selection;
  if (!selection) {
    container.append(empty("选择一条数据查看详情。"));
    return;
  }
  let title = "详情";
  let payload = null;
  if (selection.type === "trace") {
    title = "事件";
    payload = (data.trace || []).find((item) => item.sequence === selection.id);
  } else if (selection.type === "request") {
    title = "请求上下文";
    payload = (data.trace || []).find(
      (item) => item.name === "model_request" && item.sequence === selection.id,
    )?.data;
  } else if (selection.type === "turn") {
    title = "回合步骤";
    payload = (data.steps || []).find(
      (step) => `${step.role_id}:${step.turn_id}:${step.step_index}` === selection.id,
    );
  } else if (selection.type === "change") {
    title = "角色变化";
    payload = (data.changes || []).find(
      (change) => `${change.role_id}:${change.field}:${change.created_at}` === selection.id,
    );
  } else if (selection.type === "submission") {
    title = "提交";
    payload = (data.submissions || []).find((item) => item.id === selection.id);
  } else if (selection.type === "roleTrace") {
    title = "角色";
    const role = findRole(data.project, selection.id);
    if (role) {
      const info = section(role.name || role.id, badge(role.id, "subtle"));
      info.append(el("p", "hint", role.persona || ""));
      container.append(info);
      return;
    }
  } else if (selection.type === "context") {
    title = "上下文";
    const entry = data.contexts?.[selection.id];
    if (entry) {
      const info = section(
        `上下文 · ${selection.id}`,
        badge(`${entry.message_count ?? 0} 条消息`, "subtle"),
      );
      info.append(
        kv("字符", String(entry.char_count ?? 0)),
        kv("来源块", String((entry.blocks || []).length)),
      );
      info.append(jsonDetails("原始数据", entry));
      container.append(info);
      return;
    }
    const request = [...(data.trace || [])]
      .reverse()
      .find(
        (item) =>
          item.name === "model_request" &&
          item.data?.role_id === selection.id,
      );
    if (request) {
      const info = section(`最近请求 · ${selection.id}`);
      info.append(jsonDetails("原始数据", request.data));
      container.append(info);
      return;
    }
  }
  if (!payload) {
    container.append(empty("数据不存在。"));
    return;
  }
  const info = section(title);
  info.append(jsonDetails("原始数据", payload));
  container.append(info);
}

export function renderInspector(container, data, state, actions) {
  clear(container);
  if (state.mode === "design") {
    if (state.view === "story") {
      return renderDesignSelection(container, data, state, actions);
    }
    if (state.view === "roles") return roleInspector(container, data, state);
    if (state.view === "channels") return channelInspector(container, data, state);
    if (state.view === "facts") return factInspector(container, data, state);
    if (state.view === "events") return eventInspector(container, data, state, actions);
    if (state.view === "scenes") return sceneInspector(container, data, state, actions);
    return projectInspector(container, data, state, actions);
  }
  if (state.mode === "run") {
    return runInspector(container, data, state, actions);
  }
  if (state.view === "activity") {
    const roles = data.inspection?.roles || [];
    const info = section("活动", badge(`${roles.length} 角色`, "subtle"));
    info.append(
      kv("运行中", String(roles.filter((item) => item.slot_state === "running").length)),
      kv("排队", String(roles.filter((item) => item.slot_state === "queued").length)),
      kv("软/硬待定", String(roles.filter((item) => item.slot_state === "pending").length)),
    );
    container.append(info);
    return;
  }
  if (state.view === "topology") {
    const topology = data.inspection?.topology || { members: [], edges: [] };
    const info = section("拓扑", badge(`${topology.members.length} 成员`, "subtle"));
    info.append(kv("通道边", String((topology.edges || []).length)));
    container.append(info);
    return;
  }
  return inspectInspector(container, data, state);
}
