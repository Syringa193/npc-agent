/** Studio 工作台入口：状态、渲染调度、HTTP 动作与 SSE 刷新。 */

import { api, getState, post } from "./api.js";
import { clearToasts, el, toast, confirmDialog } from "./ui.js";
import { renderHome } from "./views/home.js";
import { renderRail } from "./views/rail.js";
import { renderDesign } from "./views/design.js";
import { renderRun } from "./views/run.js";
import { renderInspect } from "./views/inspect.js";
import { renderInspector } from "./views/inspector.js";
import { renderDock } from "./views/dock.js";
import {
  MODE_META,
  channelKey,
  defaultSelection,
  findChannel,
  findEvent,
  findFact,
  findRole,
  findScene,
  findStoryNode,
  roleName,
} from "./views/helpers.js";

const state = {
  data: null,
  mode: "design",
  view: "story",
  selection: null,
  dockTab: "output",
  dockCollapsed: true,
  runView: "director",
  showAllOutputs: false,
  traceIssues: false,
  lastRound: null,
  busy: false,
  roleTrace: null,
  live: null,
  liveSeq: 0,
  liveQueue: [],
  liveTimer: null,
  revision: "",
  sse: null,
  suppressSse: false,
};

const byId = (id) => document.getElementById(id);

function viewStateKey(data) {
  return data?.active_project ? `studio:view:${data.active_project}` : "";
}

function restoreViewState(data) {
  const key = viewStateKey(data);
  if (!key) return;
  let saved;
  try {
    saved = JSON.parse(sessionStorage.getItem(key) || "null");
  } catch {
    saved = null;
  }
  if (!saved) {
    state.mode = "design";
    state.view = "story";
    state.selection = null;
    return;
  }
  if (MODE_META[saved.mode]) {
    state.mode = saved.mode;
    if (MODE_META[saved.mode].some((item) => item.id === saved.view)) {
      state.view = saved.view;
    }
  }
  if (saved.runView === "player" || saved.runView === "director") {
    state.runView = saved.runView;
  }
  if (validSelection(data, saved.selection, state.mode, state.view)) {
    state.selection = saved.selection;
  }
}

function persistViewState() {
  const key = viewStateKey(state.data);
  if (!key) return;
  try {
    sessionStorage.setItem(
      key,
      JSON.stringify({
        mode: state.mode,
        view: state.view,
        selection: state.selection,
        runView: state.runView,
      }),
    );
  } catch {
    // sessionStorage 不可用时只丢失刷新恢复，不影响工作台。
  }
}

function projectViewVisible(visible) {
  byId("home-view").hidden = visible;
  byId("project-view").hidden = !visible;
}

function isModalOpen() {
  return Boolean(document.querySelector("#modal-root .modal-backdrop"));
}

function hasFocusedEditor() {
  const active = document.activeElement;
  if (!active) return false;
  if (!active.closest("#workspace, #inspector")) return false;
  return ["INPUT", "TEXTAREA", "SELECT"].includes(active.tagName);
}

function validSelection(data, selection, mode, view) {
  if (!selection) return false;
  const project = data.project;
  if (mode === "design") {
    if (view === "roles") return Boolean(findRole(project, selection.id));
    if (view === "channels") return Boolean(findChannel(project, selection.id));
    if (view === "facts") return Boolean(findFact(project, selection.id));
    if (view === "events") return Boolean(findEvent(project, selection.id));
    if (view === "scenes") return Boolean(findScene(project, selection.id));
    if (view === "story") {
      if (selection.type === "storyNode") {
        return Boolean(findStoryNode(project, selection.id));
      }
      if (selection.type === "role") return Boolean(findRole(project, selection.id));
      if (selection.type === "channel") {
        return Boolean(findChannel(project, selection.id));
      }
      if (selection.type === "event") return Boolean(findEvent(project, selection.id));
      if (selection.type === "fact") return Boolean(findFact(project, selection.id));
      if (selection.type === "scene") return Boolean(findScene(project, selection.id));
      return false;
    }
    return true;
  }
  if (mode === "run") {
    return (
      selection.type === "storyNode" &&
      Boolean(findStoryNode(project, selection.id))
    );
  }
  if (mode === "inspect") {
    if (view === "roles") {
      return (
        selection.type === "roleTrace" &&
        Boolean(findRole(project, selection.id))
      );
    }
    if (view === "trace") return selection.type === "trace";
    if (view === "contexts") {
      return (
        selection.type === "context" &&
        Boolean(findRole(project, selection.id))
      );
    }
    if (view === "requests") return selection.type === "request";
    if (view === "turns") return selection.type === "turn";
    if (view === "changes") return selection.type === "change";
    if (view === "submissions") return selection.type === "submission";
    if (view === "usage") return false;
    return false;
  }
  return false;
}

function normalizeView(data) {
  const modes = MODE_META[state.mode] ? state.mode : "design";
  state.mode = modes;
  const views = MODE_META[state.mode];
  if (!views.some((item) => item.id === state.view)) {
    state.view = views[0].id;
  }
  if (!validSelection(data, state.selection, state.mode, state.view)) {
    state.selection = defaultSelection(data, state.mode, state.view);
  }
  if (state.mode === "inspect" && state.view === "roles") {
    ensureRoleTrace(data);
  }
}

function liveRoleLabel(roleId) {
  return roleName(state.data?.project?.roles || [], roleId) || roleId;
}

function setLiveStatus(text) {
  for (const feed of document.querySelectorAll(".stage-live")) {
    feed.hidden = false;
    const status = feed.querySelector(".stage-live-status");
    if (status) status.textContent = text;
  }
}

function appendLiveLine(roleId, text) {
  for (const feed of document.querySelectorAll(".stage-live")) {
    feed.hidden = false;
    const lines = feed.querySelector(".stage-live-lines");
    if (!lines) continue;
    const row = el("div", "stage-live-line");
    row.append(el("strong", "", liveRoleLabel(roleId)), el("span", "", text));
    lines.append(row);
    while (lines.children.length > 4) lines.firstChild.remove();
  }
}

function clearLiveNodes() {
  for (const node of document.querySelectorAll(
    ".stage-node.live-target, .stage-node.live-speaker",
  )) {
    node.classList.remove("live-target", "live-speaker");
  }
  for (const edge of document.querySelectorAll(".stage-edge.live")) {
    edge.classList.remove("live");
  }
}

function markLiveNodes(roles = [], speaker = "") {
  clearLiveNodes();
  const roleSet = new Set(roles);
  for (const node of document.querySelectorAll(".stage-node")) {
    if (roleSet.has(node.dataset.roleId)) node.classList.add("live-target");
    if (speaker && node.dataset.roleId === speaker) {
      node.classList.add("live-speaker");
    }
  }
  if (speaker) {
    for (const edge of document.querySelectorAll(".stage-edge")) {
      if (edge.dataset.source === speaker) edge.classList.add("live");
    }
  }
}

function finishLiveDisplay() {
  if (state.liveTimer) {
    clearTimeout(state.liveTimer);
    state.liveTimer = null;
  }
  state.liveQueue = [];
  clearLiveNodes();
  for (const feed of document.querySelectorAll(".stage-live")) {
    feed.hidden = true;
    const lines = feed.querySelector(".stage-live-lines");
    if (lines) lines.replaceChildren();
    const status = feed.querySelector(".stage-live-status");
    if (status) status.textContent = "";
  }
}

function pumpLive() {
  if (state.liveTimer) return;
  const event = state.liveQueue.shift();
  if (!event) return;
  playLiveEvent(event);
  const delay = state.liveQueue.length > 8 ? 120 : 300;
  state.liveTimer = window.setTimeout(() => {
    state.liveTimer = null;
    pumpLive();
  }, delay);
}

function playLiveEvent(event) {
  if (!document.querySelector(".stage-live")) return;
  if (event.kind === "started") {
    clearLiveNodes();
    for (const lines of document.querySelectorAll(".stage-live-lines")) {
      lines.replaceChildren();
    }
    setLiveStatus(`开始推进 · ${event.scene_name || ""}`);
    return;
  }
  if (event.kind === "beat_started") {
    markLiveNodes(event.roles || [], event.speaker || "");
    const roundText = `第 ${Number(event.round || 0) + 1}/${
      event.round_total
    } 回合`;
    const beatText = `第 ${Number(event.beat || 0) + 1}/${event.beat_total} 拍`;
    setLiveStatus(
      `${roundText} · ${beatText}${event.label ? ` · ${event.label}` : ""}`,
    );
    return;
  }
  if (event.kind === "output") {
    const node = document.querySelector(
      `.stage-node[data-role-id="${CSS.escape(event.role_id)}"]`,
    );
    if (node) {
      node.classList.add("live-speaker");
      for (const edge of document.querySelectorAll(".stage-edge")) {
        if (edge.dataset.source === event.role_id) {
          edge.classList.add("live");
        }
      }
    }
    setLiveStatus(`发言 · ${liveRoleLabel(event.role_id)}`);
    appendLiveLine(
      event.role_id,
      event.text || `动作：${event.action_type || "Action"}`,
    );
    return;
  }
  if (event.kind === "beat_finished") {
    setLiveStatus(
      `第 ${Number(event.beat || 0) + 1}/${event.beat_total} 拍完成 · ${
        event.label || ""
      }`,
    );
    return;
  }
  if (event.kind === "round_finished") {
    setLiveStatus(
      `本轮完成 · ${event.executed || 0} 拍${
        event.ended ? " · 场景结束" : ""
      }`,
    );
    return;
  }
  if (event.kind === "idle") {
    setLiveStatus("本轮结束");
    window.setTimeout(() => {
      if (!state.live?.active) finishLiveDisplay();
    }, 900);
  }
}

function applyLive(live) {
  if (!live || typeof live.seq !== "number" || live.seq <= state.liveSeq) {
    return;
  }
  const previous = state.liveSeq;
  const fresh = (live.events || []).filter((event) => event.seq > previous);
  state.live = live;
  state.liveSeq = live.seq;
  if (state.mode !== "run" || isModalOpen() || !fresh.length) return;
  state.liveQueue.push(...fresh);
  pumpLive();
}

function applyData(data) {
  const previousProject = state.data?.active_project;
  const entering =
    Boolean(data.active) &&
    (!state.data?.active || previousProject !== data.active_project);
  state.data = data;
  if (entering) restoreViewState(data);
  if (previousProject !== data.active_project) {
    clearToasts();
    state.roleTrace = null;
    state.showAllOutputs = false;
    state.traceIssues = false;
    state.lastRound = null;
    state.live = null;
    state.liveSeq = 0;
    finishLiveDisplay();
  }
  if (data.live && typeof data.live.seq === "number") {
    const previous = state.liveSeq;
    const replay =
      previous > 0 &&
      data.live.seq > previous &&
      state.mode === "run" &&
      !isModalOpen();
    if (replay) {
      const fresh = (data.live.events || []).filter(
        (event) => event.seq > previous,
      );
      if (fresh.length) state.liveQueue.push(...fresh);
    }
    state.live = data.live;
    state.liveSeq = data.live.seq;
    if (!data.live.active && !state.liveQueue.length) finishLiveDisplay();
  }
  if (!data.active) {
    state.selection = null;
    render();
    return;
  }
  normalizeView(data);
  render();
  if (state.liveQueue.length) window.setTimeout(pumpLive, 0);
}

function updateTopbar() {
  const data = state.data;
  const active = Boolean(data?.active);
  const select = byId("project-select");
  const projects = active
    ? data.workspace?.projects || []
    : data?.projects || [];
  const activeId = active ? data.active_project : "";
  const options = projects.map((entry) => ({
    id: entry.id,
    label: entry.name || entry.id,
  }));
  if (!active) {
    options.unshift({ id: "", label: "项目工作区" });
  } else if (activeId && !options.some((item) => item.id === activeId)) {
    options.unshift({ id: activeId, label: data.project.name });
  }
  select.replaceChildren();
  if (!options.length) {
    const option = document.createElement("option");
    option.value = "";
    option.textContent = "项目工作区";
    select.append(option);
    select.disabled = true;
  } else {
    select.disabled = false;
    for (const item of options) {
      const option = document.createElement("option");
      option.value = item.id;
      option.textContent = item.label;
      if (item.id === activeId) option.selected = true;
      select.append(option);
    }
  }

  for (const button of byId("mode-tabs").querySelectorAll("button")) {
    button.hidden = !active;
    button.classList.toggle("active", active && button.dataset.mode === state.mode);
  }
  byId("dirty-dot").hidden = !(active && data.project_dirty);
  const saveState = byId("save-state");
  if (saveState) {
    saveState.textContent = active
      ? data.autosave === false
        ? "示例未自动保存"
        : data.project_dirty
          ? "保存失败"
          : "自动保存"
      : "—";
    saveState.classList.toggle("warn", Boolean(active && data.project_dirty));
  }
  const version =
    data?.workspace?.studio?.version || data?.studio?.version || "";
  const versionNode = byId("studio-version");
  if (versionNode) versionNode.textContent = version ? `v${version}` : "";
  const migration = data?.migration || {};
  const migrationNode = byId("migration-state");
  migrationNode.hidden = !(active && migration.migrated);
  migrationNode.title = migration.backup_path
    ? `已自动升级为当前项目格式，备份：${migration.backup_path}`
    : "已自动升级为当前项目格式";
  const runState = byId("run-state");
  const story = data?.story_state;
  const inProgress = Boolean(
    story &&
      !story.finished &&
      !story.awaiting_branch &&
      (story.visited > 1 ||
        (story.round_cursor || 0) > 0 ||
        (story.beats_done || 0) > 0),
  );
  runState.textContent = active
    ? !story?.total
      ? "空项目"
      : story.finished
        ? "已结束"
        : story.awaiting_branch
          ? "等待分支"
          : inProgress
            ? "未完成"
            : "就绪"
    : "未打开项目";
  runState.classList.toggle("offline", !active || !data.running);

  byId("topbar-more").hidden = !active;
  for (const id of [
    "close-project-button",
    "save-button",
    "next-button",
    "reset-button",
    "export-button",
    "import-button",
  ]) {
    byId(id).hidden = !active;
  }
  if (active && data.autosave === false) {
    byId("save-button").disabled = true;
    byId("save-button").title = "内置示例只读；请先复制到工作区再编辑";
  } else {
    byId("save-button").disabled = false;
    byId("save-button").title = "仅用于立即写入；编辑器修改也会自动保存";
  }
  const runMode = active && state.mode === "run";
  if (active) {
    byId("next-button").hidden = runMode;
    byId("reset-button").hidden = runMode;
  }
  byId("next-button").disabled =
    !active ||
    Boolean(data?.story_state?.finished) ||
    Boolean(data?.story_state?.awaiting_branch);
}

function updateSelectionForView() {
  if (!state.data?.active) return;
  if (!validSelection(state.data, state.selection, state.mode, state.view)) {
    state.selection = defaultSelection(state.data, state.mode, state.view);
  }
  if (state.mode === "inspect" && state.view === "roles") {
    ensureRoleTrace(state.data);
  }
}

function render() {
  const data = state.data;
  updateTopbar();
  if (!data || !data.active) {
    projectViewVisible(false);
    renderHome(byId("home-view"), data || { projects: [], examples: [] }, actions);
    return;
  }
  projectViewVisible(true);
  byId("project-view").classList.toggle("dock-collapsed", state.dockCollapsed);
  byId("project-view").classList.toggle(
    "request-focus",
    state.mode === "inspect" && state.view === "requests",
  );
  renderRail(byId("rail"), data, state, actions);
  const workspace = byId("workspace");
  workspace.replaceChildren();
  if (state.mode === "run") renderRun(workspace, data, state, actions);
  else if (state.mode === "inspect") renderInspect(workspace, data, state, actions);
  else renderDesign(workspace, data, state, actions);
  renderInspector(byId("inspector"), data, state, actions);
  renderDock(byId("dock"), data, state, actions);
  persistViewState();
}

async function refresh(force = false) {
  if (!force && (state.busy || isModalOpen() || hasFocusedEditor())) return;
  try {
    const data = await getState();
    applyData(data);
  } catch (error) {
    toast(error.message || String(error), true);
  }
}

async function perform(action, options = {}) {
  if (state.busy) return null;
  state.busy = true;
  document.body.classList.add("busy");
  try {
    const result = await action();
    if (
      result &&
      result.active !== undefined &&
      result.project &&
      result.story_state
    ) {
      applyData(result);
    } else if (options.refresh !== false) {
      await refresh(true);
    }
    return result;
  } catch (error) {
    error._handled = true;
    if (!isModalOpen()) toast(error.message || String(error), true);
    throw error;
  } finally {
    state.busy = false;
    document.body.classList.remove("busy");
  }
}

function requireDirtyConfirmation() {
  const dirty = Boolean(state.data?.active && state.data.project_dirty);
  return dirty
    ? confirmDialog("当前项目有未保存修改，继续会丢失这些修改。")
    : Promise.resolve(true);
}

function ensureRoleTrace(data) {
  if (!data?.project?.roles?.length) return;
  const roleId = state.selection?.type === "roleTrace"
    ? state.selection.id
    : data.project.roles[0].id;
  const kind = state.roleTrace?.kind || "history";
  if (state.roleTrace?.roleId === roleId && state.roleTrace?.kind === kind) return;
  loadRoleTrace(roleId, kind, { quiet: true });
}

async function loadRoleTrace(roleId, kind = "history", options = {}) {
  if (state.busy) return;
  state.busy = true;
  document.body.classList.add("busy");
  try {
    const path = kind === "records" ? "/api/role/records" : "/api/role/history";
    const result = await post(path, { role_id: roleId, limit: 200 });
    state.roleTrace = {
      roleId,
      kind,
      entries: kind === "records" ? result.records : result.history,
    };
    state.selection = { type: "roleTrace", id: roleId };
    render();
  } catch (error) {
    if (!options.quiet) toast(error.message || String(error), true);
  } finally {
    state.busy = false;
    document.body.classList.remove("busy");
  }
}

const actions = {
  setMode(mode) {
    if (!MODE_META[mode]) return;
    clearToasts();
    state.mode = mode;
    state.view = MODE_META[mode][0].id;
    state.selection = defaultSelection(state.data, mode, state.view);
    if (mode === "inspect" && state.view === "roles") {
      ensureRoleTrace(state.data);
    }
    render();
  },

  setView(view) {
    if (!MODE_META[state.mode]?.some((item) => item.id === view)) return;
    clearToasts();
    state.view = view;
    updateSelectionForView();
    render();
  },

  goTo(mode, view, selection = null) {
    if (!MODE_META[mode]?.some((item) => item.id === view)) return;
    clearToasts();
    state.mode = mode;
    state.view = view;
    state.selection = selection;
    if (!validSelection(state.data, selection, mode, view)) {
      state.selection = defaultSelection(state.data, mode, view);
    }
    if (mode === "inspect" && view === "roles") {
      ensureRoleTrace(state.data);
    }
    render();
  },

  select(type, id, index) {
    state.selection = { type, id, index };
    if (type === "roleTrace") {
      loadRoleTrace(id, state.roleTrace?.kind || "history");
      return;
    }
    render();
  },

  setDockTab(tab) {
    state.dockTab = tab;
    render();
  },

  toggleDock() {
    state.dockCollapsed = !state.dockCollapsed;
    render();
  },

  async openProject(projectId) {
    if (!(await requireDirtyConfirmation())) return;
    await perform(() => post("/api/projects/open", { project_id: projectId }));
  },

  previewProjectId(payload) {
    return post("/api/projects/preview-id", payload);
  },

  async createProject(payload) {
    if (!(await requireDirtyConfirmation())) return;
    await perform(() => post("/api/projects/create", payload));
  },

  async copyExample(payload) {
    if (!(await requireDirtyConfirmation())) return;
    await perform(() => post("/api/projects/copy-example", payload));
  },

  async duplicateProject(payload) {
    const result = await perform(() => post("/api/projects/duplicate", payload));
    if (result?.created_project) {
      toast(`已创建副本：${result.created_project.name}`);
    }
  },

  async deleteProject(projectId) {
    if (!(await confirmDialog("删除项目会同时删除它的运行记录与故事进度，且不可恢复。"))) {
      return;
    }
    await perform(() => post("/api/projects/delete", { project_id: projectId }));
    toast("项目已删除");
  },

  async closeProject() {
    if (!(await requireDirtyConfirmation())) return;
    await perform(() => post("/api/projects/close", {}));
  },

  async saveProject() {
    await perform(() => post("/api/project/save", {}));
    toast("项目已保存");
  },
  async updateProject(updates) {
    await perform(() => post("/api/project/update", { updates }));
  },

  async saveRole(roleId, updates) {
    if (!(await perform(() => post("/api/role", { role_id: roleId, updates })))) return;
    state.selection = { type: "role", id: roleId };
    render();
  },

  async createRole(role) {
    if (!(await perform(() => post("/api/role/create", { role })))) return;
    state.selection = { type: "role", id: role.id };
    render();
  },

  async deleteRole(roleId) {
    await perform(() => post("/api/role/delete", { role_id: roleId }));
  },

  async saveChannel(channel) {
    if (!(await perform(() => post("/api/channel/save", { channel })))) return;
    state.selection = { type: "channel", id: channelKey(channel) };
    render();
  },

  async applyChannelMatrix(channels) {
    await perform(() => post("/api/channels/apply", { channels }));
  },

  async saveStage(stage) {
    await perform(() => post("/api/stage/save", { stage }));
  },

  async deleteChannel(source, target) {
    await perform(() => post("/api/channel/delete", { source, target }));
  },

  async saveFact(fact) {
    if (!(await perform(() => post("/api/fact/save", { fact })))) return;
    state.selection = { type: "fact", id: fact.id };
    render();
  },

  async deleteFact(factId) {
    await perform(() => post("/api/fact/delete", { fact_id: factId }));
  },

  async saveEvent(event) {
    if (!(await perform(() => post("/api/event/save", { event })))) return;
    state.selection = { type: "event", id: event.id };
    render();
  },

  async deleteEvent(eventId) {
    await perform(() => post("/api/event/delete", { event_id: eventId }));
  },

  async runEvent(eventId) {
    await perform(() => post("/api/event/run", { event_id: eventId }));
    state.dockTab = "output";
    state.dockCollapsed = false;
    render();
  },

  async saveScene(scene) {
    if (!(await perform(() => post("/api/scene/save", { scene })))) return;
    state.selection = { type: "scene", id: scene.id };
    render();
  },

  async deleteScene(sceneId) {
    await perform(() => post("/api/scene/delete", { scene_id: sceneId }));
  },

  async runScene(sceneId) {
    await perform(() => post("/api/scene/run", { scene_id: sceneId }));
    state.dockTab = "output";
    state.dockCollapsed = false;
    render();
  },

  async runSceneBeat(sceneId, roundIndex, beatIndex) {
    await perform(() =>
      post("/api/scene/run-beat", {
        scene_id: sceneId,
        round_index: roundIndex,
        beat_index: beatIndex,
      }),
    );
    state.dockTab = "output";
    state.dockCollapsed = false;
    render();
  },

  async saveStoryTree(tree) {
    await perform(() => post("/api/story/save", { tree }));
  },

  async seekStory(nodeId, roundCursor = 0, beatCursor = 0) {
    await perform(() =>
      post("/api/story/seek", {
        node_id: nodeId,
        round_cursor: roundCursor,
        beat_cursor: beatCursor,
      }),
    );
    state.selection = { type: "storyNode", id: nodeId };
    render();
  },

  async chooseBranch(edgeId) {
    await perform(() => post("/api/story/branch", { edge_id: edgeId }));
    state.selection = defaultSelection(state.data, state.mode, state.view);
    state.dockTab = "output";
    state.dockCollapsed = false;
    render();
  },

  async resetStory() {
    await perform(() => post("/api/story/reset", {}));
    state.lastRound = null;
    state.selection = defaultSelection(state.data, state.mode, state.view);
    render();
    toast("已回到根节点；旧输出保留为历史记录");
  },

  setRunView(view) {
    state.runView = view === "player" ? "player" : "director";
    render();
  },

  toggleOutputs() {
    state.showAllOutputs = !state.showAllOutputs;
    render();
  },

  async runNext() {
    state.lastRound = null;
    const result = await perform(() => post("/api/story/run", {}));
    const submission = result?.submission;
    if (submission) {
      toast(
        submission.output_count
          ? `本拍已推进：${submission.output_count} 条输出`
          : `本拍已记录，没有输出（${submission.audience}）`,
      );
    } else if (result?.ended) {
      toast("本拍触发了场景结束");
    } else if (result?.story_state) {
      toast("本拍没有可执行内容，故事游标已推进");
    }
    if (state.mode === "run") {
      state.selection = defaultSelection(state.data, "run", "run");
    }
    state.dockTab = "output";
    state.dockCollapsed = false;
    render();
  },

  async advanceRound() {
    state.lastRound = null;
    const current = state.data?.story_state?.current || null;
    const result = await perform(() => post("/api/story/advance", {}));
    if (result?.round || result?.story_state) {
      state.lastRound = {
        ...result,
        scene: current
          ? { id: current.scene_id, name: current.name }
          : null,
      };
    }
    const outputs = result?.outputs?.length || 0;
    if (result?.ended) {
      toast(`本轮结束：${outputs} 条输出；场景已结束`);
    } else if (result?.round) {
      toast(
        outputs
          ? `本轮完成：${outputs} 条输出`
          : "本轮完成，没有新输出",
      );
    }
    if (state.mode === "run") {
      state.selection = defaultSelection(state.data, "run", "run");
    }
    state.dockTab = "output";
    state.dockCollapsed = false;
    render();
  },

  dismissRoundSummary() {
    state.lastRound = null;
    render();
  },

  async submit(payload) {
    await perform(() => post("/api/submit", payload));
    state.dockTab = "output";
    state.dockCollapsed = false;
    render();
  },

  async resetRun() {
    if (
      !(await confirmDialog(
        "清空试玩会删除记录、角色历史、输出与故事进度，但保留项目定义。继续？",
      ))
    ) {
      return;
    }
    await perform(() => post("/api/reset", {}));
    state.lastRound = null;
    render();
    toast("已清空试玩记录");
  },

  async exportState() {
    try {
      const data = await api("/api/export");
      const blob = new Blob([JSON.stringify(data, null, 2)], {
        type: "application/json",
      });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = `${state.data?.project?.name || "studio"}-state.json`;
      link.click();
      URL.revokeObjectURL(url);
      toast(`状态已导出：${link.download}`);
    } catch (error) {
      toast(error.message || String(error), true);
    }
  },

  async importState(file) {
    try {
      const text = await file.text();
      const payload = JSON.parse(text);
      if (!(await confirmDialog("导入会替换当前项目、记录与知识台账。"))) return;
      await perform(() => post("/api/import", payload));
      state.lastRound = null;
      render();
      toast("状态已导入");
    } catch (error) {
      if (!error._handled) toast(error.message || String(error), true);
    }
  },

  loadRoleTrace(roleId, kind) {
    loadRoleTrace(roleId, kind);
  },
};

function connectEvents() {
  if (state.sse) state.sse.close();
  const source = new EventSource("/api/events");
  state.sse = source;
  source.onmessage = (event) => {
    try {
      const payload = JSON.parse(event.data);
      if (payload.live) applyLive(payload.live);
      if (!payload.revision || payload.revision === state.revision) return;
      state.revision = payload.revision;
      if (state.busy || isModalOpen() || hasFocusedEditor()) return;
      refresh(true);
    } catch {
      // 忽略非 JSON 心跳。
    }
  };
  source.onerror = () => {
    source.close();
    state.sse = null;
    window.setTimeout(connectEvents, 3000);
  };
}

function bindShell() {
  byId("brand-button").addEventListener("click", () => {
    if (state.data?.active) actions.closeProject();
  });
  byId("close-project-button").addEventListener("click", () =>
    actions.closeProject(),
  );
  byId("project-select").addEventListener("change", (event) => {
    if (!event.target.value || event.target.value === state.data?.active_project) return;
    actions.openProject(event.target.value);
  });
  for (const button of byId("mode-tabs").querySelectorAll("button")) {
    button.addEventListener("click", () => actions.setMode(button.dataset.mode));
  }
  byId("save-button").addEventListener("click", () => actions.saveProject());
  byId("next-button").addEventListener("click", () => actions.runNext());
  byId("reset-button").addEventListener("click", () => actions.resetRun());
  byId("export-button").addEventListener("click", () => actions.exportState());
  byId("import-button").addEventListener("click", () => byId("import-file").click());
  byId("import-file").addEventListener("change", async (event) => {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (file) await actions.importState(file);
  });
  document.addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {
      event.preventDefault();
      if (state.data?.active) {
        if (state.data.autosave === false) {
          toast("内置示例只读；请先复制到工作区再编辑", true);
        } else {
          actions.saveProject();
        }
      }
    }
    if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
      event.preventDefault();
      if (state.data?.active) actions.runNext();
    }
  });
  window.addEventListener("beforeunload", (event) => {
    if (state.data?.active && state.data.project_dirty) {
      event.preventDefault();
      event.returnValue = "";
    }
  });
}

async function boot() {
  bindShell();
  try {
    const data = await getState();
    applyData(data);
    connectEvents();
  } catch (error) {
    toast(error.message || String(error), true);
  }
}

boot();
