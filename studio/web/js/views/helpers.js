/** 视图共享的查找、选项与默认值工具。 */

export const MODE_META = {
  design: [
    { id: "story", label: "编排" },
    { id: "roles", label: "角色" },
    { id: "channels", label: "通道" },
    { id: "scenes", label: "场景库" },
    { id: "events", label: "事件" },
    { id: "facts", label: "事实" },
    { id: "world", label: "世界" },
    { id: "check", label: "检查" },
    { id: "help", label: "帮助" },
    { id: "overview", label: "概览" },
  ],
  run: [{ id: "run", label: "运行台" }],
  inspect: [
    { id: "trace", label: "事件流" },
    { id: "requests", label: "请求上下文" },
    { id: "turns", label: "回合" },
    { id: "activity", label: "活动" },
    { id: "topology", label: "拓扑" },
    { id: "contexts", label: "上下文" },
    { id: "changes", label: "角色变化" },
    { id: "usage", label: "用量" },
    { id: "submissions", label: "提交" },
    { id: "roles", label: "角色历史" },
  ],
};

export const ACTIVATION_OPTIONS = [
  { value: "never", label: "NEVER · 只记录" },
  { value: "auto", label: "AUTO · 策略裁决" },
  { value: "force", label: "FORCE · 必须开工" },
];

export const SPEECH_ACTIVATION_OPTIONS = [
  { value: "never", label: "NEVER · 听众只听（推荐）" },
  { value: "auto", label: "AUTO · 听众策略裁决" },
  { value: "force", label: "FORCE · 听众必须回应" },
];

export const DEPTH_OPTIONS = [
  { value: "0", label: "0 · 不外传（推荐）" },
  { value: "1", label: "1 · 一层回应" },
  { value: "2", label: "2 · 两层回应" },
  { value: "3", label: "3 · 三层回应" },
  { value: "", label: "不限制（可能形成回声）" },
];

export function depthOptionValue(depth) {
  return depth === null || depth === undefined ? "" : String(depth);
}

export const MESSAGE_ROLE_OPTIONS = [
  { value: "user", label: "直接对话" },
  { value: "system", label: "环境信息" },
];

export const VERB_DEFAULTS = {
  receive: { activation: "auto", message_role: "user", source_id: "player", target: "all" },
  ask: { activation: "force", message_role: "user", source_id: "player", target: "single" },
  notify: { activation: "auto", message_role: "system", source_id: "game", target: "single" },
  tell: { activation: "never", message_role: "system", source_id: "game", target: "single" },
  speak: { activation: "force", message_role: "system", source_id: "game", target: "single" },
  say: { activation: "never", message_role: "system", source_id: "", target: "all" },
  announce: { activation: "never", message_role: "system", source_id: "world", target: "all" },
};

const VERB_LABELS = {
  receive: "发送",
  ask: "提问",
  notify: "通知",
  tell: "告知",
  speak: "说话",
  say: "剧本台词",
  announce: "宣告",
};

const VERB_HINTS = {
  receive: "普通输入，激活可配",
  ask: "必须回答",
  notify: "策略决定是否回应",
  tell: "只记录，不叫模型",
  speak: "主动开工",
  say: "直接播放，不写来源历史",
  announce: "广播给收件人",
};

export function verbLabel(verb) {
  return VERB_LABELS[verb] || verb;
}

export function verbOptionLabel(verb) {
  const hint = VERB_HINTS[verb];
  return hint
    ? `${verbLabel(verb)}（${hint}） · ${verb}`
    : `${verbLabel(verb)} · ${verb}`;
}

export function roleOptions(roles) {
  return (roles || []).map((role) => ({
    value: role.id,
    label: role.name || role.id,
  }));
}

export function roleName(roles, id) {
  const role = (roles || []).find((item) => item.id === id);
  return role ? role.name || role.id : id;
}

export function eventOptions(events) {
  return (events || []).map((event) => ({
    value: event.id,
    label: event.name || event.id,
  }));
}

export function sceneOptions(scenes) {
  return (scenes || []).map((scene) => ({
    value: scene.id,
    label: scene.name || scene.id,
  }));
}

export function factOptions(facts) {
  return (facts || []).map((fact) => ({
    value: fact.id,
    label: `${fact.id} · ${fact.text.slice(0, 28)}`,
  }));
}

export function findRole(project, id) {
  return (project?.roles || []).find((role) => role.id === id) || null;
}

export function findEvent(project, id) {
  return (project?.events || []).find((event) => event.id === id) || null;
}

export function findScene(project, id) {
  return (project?.scenes || []).find((scene) => scene.id === id) || null;
}

export function sceneRounds(scene) {
  return Array.isArray(scene?.rounds) ? scene.rounds : [];
}

export function sceneBeats(scene) {
  return sceneRounds(scene).flatMap((round) => round.beats || []);
}

export function sceneBeatCount(scene) {
  return sceneRounds(scene).reduce(
    (total, round) => total + (round.beats || []).length,
    0,
  );
}

export function roundLabel(round, index) {
  return round?.label || `第 ${index + 1} 段`;
}

export function sceneEndConditions(project, scene) {
  return (scene?.end_when || []).map((condition) => {
    const fact = (project.facts || []).find(
      (item) => item.id === condition.fact_id,
    );
    const role = condition.role_id
      ? roleName(project.roles, condition.role_id)
      : "任意角色";
    return `${fact?.id || condition.fact_id} 被 ${role} 知晓`;
  });
}

export function findFact(project, id) {
  return (project?.facts || []).find((fact) => fact.id === id) || null;
}

export function storyTreeOf(project) {
  const tree = project?.story_tree || {};
  return {
    root_id: tree.root_id || "",
    nodes: tree.nodes || [],
    edges: tree.edges || [],
  };
}

export function findStoryNode(project, id) {
  return storyTreeOf(project).nodes.find((node) => node.id === id) || null;
}

export function storyGroupOf(node) {
  const act = String(node?.act || "").trim();
  const chapter = String(node?.chapter || "").trim();
  const group = chapter || act;
  return {
    act,
    chapter,
    label: group,
    key: group || "未分章",
  };
}

export function stepLabel(project, label) {
  const text = String(label || "").trim();
  if (!text) return "";
  const roleLabel = (id) => {
    if (!id) return "旁白";
    if (id === "all") return "全场";
    return roleName(project.roles, id);
  };
  const targetLabel = (value) =>
    String(value || "")
      .split("、")
      .filter(Boolean)
      .map(roleLabel)
      .join("、") || "全场";
  let match = text.match(/^say\s+(.*?)\s+→\s+(.*)$/);
  if (match) {
    return `${verbLabel("say")} · ${roleLabel(match[1])} → ${targetLabel(match[2])}`;
  }
  match = text.match(/^event\s+→\s+(.+)$/);
  if (match) {
    const event = findEvent(project, match[1]);
    return `环境事件：${event?.name || match[1]}`;
  }
  match = text.match(/^([a-z_]+)\s+→\s+(.+)$/);
  if (match) {
    return `${verbLabel(match[1])} → ${targetLabel(match[2])}`;
  }
  return text;
}

export function storyChildren(project, nodeId) {
  const tree = storyTreeOf(project);
  const nodes = new Map(tree.nodes.map((node) => [node.id, node]));
  return tree.edges
    .filter((edge) => edge.source === nodeId)
    .map((edge) => ({ edge, node: nodes.get(edge.target) }))
    .filter((item) => item.node);
}

export function turnSelectionKey(step) {
  return `${step.role_id}:${step.turn_id}:${step.step_index}`;
}

export function findStepForTurn(data, turnId) {
  if (!turnId) return null;
  return (data.steps || []).find((step) => step.turn_id === turnId) || null;
}

export function findRequestForTurn(data, turnId) {
  if (!turnId) return null;
  return [...(data.trace || [])]
    .reverse()
    .find(
      (item) =>
        item.name === "model_request" && item.data?.turn_id === turnId,
    ) || null;
}

export function storyPathNodes(project) {
  const tree = storyTreeOf(project);
  const nodes = new Map(tree.nodes.map((node) => [node.id, node]));
  const rows = [];
  const visit = (nodeId, depth, edge) => {
    const node = nodes.get(nodeId);
    if (!node || rows.some((row) => row.node.id === nodeId)) return;
    rows.push({ node, depth, edge });
    for (const child of storyChildren(project, nodeId)) {
      visit(child.node.id, depth + 1, child.edge);
    }
  };
  if (tree.root_id) visit(tree.root_id, 0, null);
  return rows;
}

export function channelKey(channel) {
  return `${channel.source}->${channel.target}`;
}

export function findChannel(project, key) {
  return (project?.channels || []).find(
    (channel) => channelKey(channel) === key,
  ) || null;
}

export function defaultSelection(data, mode, view) {
  const project = data.project || {};
  if (mode === "design") {
    if (view === "roles") {
      const id = project.roles?.[0]?.id || "";
      return id ? { type: "role", id } : null;
    }
    if (view === "channels") {
      const channel = project.channels?.[0];
      return channel ? { type: "channel", id: channelKey(channel) } : null;
    }
    if (view === "facts") {
      const id = project.facts?.[0]?.id || "";
      return id ? { type: "fact", id } : null;
    }
    if (view === "events") {
      const id = project.events?.[0]?.id || "";
      return id ? { type: "event", id } : null;
    }
    if (view === "scenes") {
      const id = project.scenes?.[0]?.id || "";
      return id ? { type: "scene", id } : null;
    }
    if (view === "story") {
      const tree = storyTreeOf(project);
      const nodeId =
        data.story_state?.current_node ||
        tree.root_id ||
        tree.nodes[0]?.id ||
        "";
      if (nodeId) return { type: "storyNode", id: nodeId };
      const roleId = project.roles?.[0]?.id || "";
      return roleId ? { type: "role", id: roleId } : null;
    }
    return null;
  }
  if (mode === "run") {
    const tree = storyTreeOf(project);
    const nodeId =
      data.story_state?.current_node ||
      tree.root_id ||
      tree.nodes[0]?.id ||
      "";
    return nodeId ? { type: "storyNode", id: nodeId } : null;
  }
  if (mode === "inspect") {
    if (view === "trace") {
      const latest = data.trace?.[data.trace.length - 1];
      return latest ? { type: "trace", id: latest.sequence } : null;
    }
    if (view === "requests") {
      const latest = (data.trace || []).filter(
        (item) => item.name === "model_request",
      ).slice(-1)[0];
      return latest ? { type: "request", id: latest.sequence } : null;
    }
    if (view === "turns") {
      const latest = data.steps?.[data.steps.length - 1];
      return latest ? { type: "turn", id: `${latest.role_id}:${latest.turn_id}:${latest.step_index}` } : null;
    }
    if (view === "changes") {
      const latest = data.changes?.[data.changes.length - 1];
      return latest ? { type: "change", id: `${latest.role_id}:${latest.field}:${latest.created_at}` } : null;
    }
    if (view === "submissions") {
      const latest = data.submissions?.[data.submissions.length - 1];
      return latest ? { type: "submission", id: latest.id } : null;
    }
    if (view === "roles") {
      const id = project.roles?.[0]?.id || "";
      return id ? { type: "roleTrace", id } : null;
    }
    if (view === "contexts") {
      const id = project.roles?.[0]?.id || "";
      return id ? { type: "context", id } : null;
    }
    return null;
  }
  return null;
}

export function selectionMatches(selection, type, id, index = undefined) {
  if (!selection || selection.type !== type) return false;
  if (id !== undefined && selection.id !== id) return false;
  if (index !== undefined && selection.index !== index) return false;
  return true;
}

export function storyStatusLabel(status) {
  return {
    done: "已完成",
    active: "进行中",
    current: "当前",
    awaiting: "等待选择",
    pending: "待推进",
    unreached: "未到达",
  }[status] || status;
}

export function projectIssues(project, profile = null) {
  const issues = [];
  const roles = project.roles || [];
  const events = project.events || [];
  const scenes = project.scenes || [];
  const facts = project.facts || [];
  const tree = storyTreeOf(project);
  const add = (severity, text, view, selection = null) =>
    issues.push({ severity, text, view, selection });

  if (!tree.nodes.length) {
    add("error", "故事树为空，运行台不会产生任何步骤。", "story");
  } else if (!tree.root_id) {
    add("error", "故事树缺少根节点。", "story");
  }
  if (roles.length > 1 && !profile?.speech_only) {
    const connected = new Set();
    for (const channel of project.channels || []) {
      connected.add(channel.source);
      connected.add(channel.target);
    }
    for (const role of roles) {
      if (!connected.has(role.id)) {
        add(
          "warn",
          `角色 ${role.name || role.id} 没有任何通道，收不到其他角色的发言。`,
          "roles",
          { type: "role", id: role.id },
        );
      }
    }
  }
  const usedScenes = new Set(tree.nodes.map((node) => node.scene_id));
  const beatEventIds = new Set();
  for (const scene of scenes) {
    for (const beat of sceneBeats(scene)) {
      if (beat.verb === "environment" && beat.event_id) {
        beatEventIds.add(beat.event_id);
      }
    }
  }
  for (const scene of scenes) {
    if (!sceneBeatCount(scene)) {
      add(
        "warn",
        `场景 ${scene.name || scene.id} 没有节拍，运行时会直接跳过。`,
        "scenes",
        { type: "scene", id: scene.id },
      );
    }
    if (!scene.participants?.length) {
      add(
        "info",
        `场景 ${scene.name || scene.id} 没有声明参与者。`,
        "scenes",
        { type: "scene", id: scene.id },
      );
    }
    if (!usedScenes.has(scene.id)) {
      add(
        "info",
        `场景 ${scene.name || scene.id} 未放入故事树，只能单独运行。`,
        "scenes",
        { type: "scene", id: scene.id },
      );
    }
  }
  for (const event of events) {
    if (!event.text?.trim()) {
      add(
        "warn",
        `事件 ${event.name || event.id} 没有感知文本，角色只会收到空观察。`,
        "events",
        { type: "event", id: event.id },
      );
    }
    if (!event.audience?.length) {
      add(
        "info",
        `事件 ${event.name || event.id} 没有收件人，将广播给全部角色。`,
        "events",
        { type: "event", id: event.id },
      );
    }
    if (!beatEventIds.has(event.id)) {
      add(
        "info",
        `事件 ${event.name || event.id} 未在任何场景节拍中使用。`,
        "events",
        { type: "event", id: event.id },
      );
    }
  }
  const revealSources = new Set();
  for (const event of events) {
    for (const factId of event.reveals || []) revealSources.add(factId);
  }
  for (const scene of scenes) {
    for (const factId of scene.reveals || []) revealSources.add(factId);
  }
  for (const fact of facts) {
    const known = fact.known_by?.length || fact.reveal_to?.length;
    if (!known && !revealSources.has(fact.id)) {
      add(
        "info",
        `事实 ${fact.id} 没有初始知情角色，也没有任何揭示入口。`,
        "facts",
        { type: "fact", id: fact.id },
      );
    }
  }
  return issues;
}
