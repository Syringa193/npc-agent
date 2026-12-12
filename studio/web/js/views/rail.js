/** 左侧导航：设计/运行模式展示故事树，调试模式展示事件与回合入口。 */

import { badge, button, clear, el } from "../ui.js";
import {
  MODE_META,
  projectIssues,
  storyGroupOf,
  storyPathNodes,
  storyStatusLabel,
  storyTreeOf,
} from "./helpers.js";

function countFor(data, view) {
  const project = data.project || {};
  if (view === "roles") return project.roles?.length || 0;
  if (view === "channels") return project.channels?.length || 0;
  if (view === "facts") return project.facts?.length || 0;
  if (view === "events") return project.events?.length || 0;
  if (view === "scenes") return project.scenes?.length || 0;
  if (view === "story") return data.story_state?.total || 0;
  if (view === "check") return projectIssues(data.project, data.profile).length;
  if (view === "trace") return data.trace_total || 0;
  if (view === "requests") {
    return (data.trace || []).filter((item) => item.name === "model_request").length;
  }
  if (view === "turns") return data.steps_total || 0;
  if (view === "activity") return data.inspection?.roles?.length || 0;
  if (view === "topology") return data.inspection?.topology?.edges?.length || 0;
  if (view === "contexts") return Object.keys(data.contexts || {}).length;
  if (view === "changes") return data.changes_total || 0;
  if (view === "submissions") return data.submissions_total || 0;
  return null;
}

function railHead(container, data) {
  const head = el("div", "rail-head");
  head.append(el("div", "eyebrow", "PROJECT"));
  head.append(el("strong", "", data.project.name));
  if (data.project_dirty) {
    head.append(badge(data.autosave === false ? "未保存" : "保存失败", "warn"));
  }
  container.append(head);
}

function railFooter(container, data, actions) {
  const footer = el("div", "rail-footer");
  footer.append(el("div", "path-text", data.project_path || ""));
  footer.append(
    button("项目首页", "ghost small", () => actions.closeProject()),
  );
  container.append(footer);
}

function chapterLabel(node) {
  return storyGroupOf(node).label || "未分章";
}

function storyRows(container, data, state, actions) {
  const project = data.project || {};
  const story = data.story_state || {};
  const tree = storyTreeOf(project);
  const rows = storyPathNodes(project);
  const head = el("div", "rail-section-head");
  head.append(el("div", "eyebrow", "STORY"));
  const title = button(
    "故事树",
    state.view === "story" ? "rail-section-title active" : "rail-section-title",
    () => actions.goTo("design", "story", state.selection),
  );
  head.append(title);
  head.append(el("span", "rail-count", `${tree.nodes.length}`));
  container.append(head);

  if (!rows.length) {
    const empty = el(
      "div",
      "rail-empty",
      project.scenes?.length
        ? "还没有故事节点。到中间创建根节点。"
        : "还没有场景。先到「场景库」创建场景。",
    );
    container.append(empty);
    container.append(
      button(
        "打开场景库",
        "ghost small",
        () => actions.setView("scenes"),
      ),
    );
    return;
  }

  const chapterCounts = new Map();
  for (const row of rows) {
    const label = chapterLabel(row.node);
    chapterCounts.set(label, (chapterCounts.get(label) || 0) + 1);
  }
  const list = el("div", "story-list story-tree compact-tree rail-story-tree");
  let lastChapter = null;
  for (const row of rows) {
    const node = row.node;
    const chapter = chapterLabel(node);
    if (chapter !== lastChapter) {
      list.append(
        el("div", "story-group rail-chapter", `${chapter} · ${chapterCounts.get(chapter)} 幕`),
      );
      lastChapter = chapter;
    }
    const stateNode = (story.nodes || []).find((item) => item.id === node.id);
    const onPath = (story.path || []).includes(node.id);
    const isCurrent = story.current_node === node.id;
    const main = el("div", "story-item-main");
    if (row.edge) {
      main.append(el("span", "story-branch", row.edge.label || "继续"));
    }
    main.append(el("strong", "", stateNode?.name || node.scene_id));
    if (stateNode?.beat_total) {
      main.append(
        el(
          "small",
          "",
          `${stateNode.beat_index ?? 0}/${stateNode.beat_total} 拍`,
        ),
      );
    } else if (stateNode?.round_total) {
      main.append(
        el(
          "small",
          "",
          `${stateNode.round_index ?? 0}/${stateNode.round_total} 段`,
        ),
      );
    }
    const classes = [
      "story-item",
      "story-tree-item",
      "rail-story-row",
      row.depth ? "has-parent" : "",
      state.selection?.type === "storyNode" &&
      state.selection.id === node.id
        ? "active"
        : "",
      onPath ? "on-path" : "",
      isCurrent ? "current-node" : "",
    ]
      .filter(Boolean)
      .join(" ");
    const content = el("div", classes);
    content.style.paddingLeft = `${8 + row.depth * 16}px`;
    content.style.setProperty("--depth", String(row.depth));
    content.title = `${node.id} · ${node.scene_id}${
      node.note ? ` · ${node.note}` : ""
    }`;
    content.append(main);
    content.append(
      badge(
        story.awaiting_branch && stateNode?.status === "pending"
          ? "待选"
          : storyStatusLabel(stateNode?.status || "unreached"),
        stateNode?.status === "active" || stateNode?.status === "awaiting"
          ? "warn"
          : stateNode?.status === "done"
            ? "subtle"
            : "",
      ),
    );
    if (state.mode === "design") {
      content.setAttribute("role", "button");
      content.tabIndex = 0;
      content.classList.add("clickable");
      content.addEventListener("click", () =>
        actions.goTo("design", "story", { type: "storyNode", id: node.id }),
      );
      content.addEventListener("keydown", (event) => {
        if (event.key !== "Enter" && event.key !== " ") return;
        event.preventDefault();
        actions.goTo("design", "story", { type: "storyNode", id: node.id });
      });
    }
    list.append(content);
  }
  container.append(list);
}

function resourceNav(container, data, state, actions) {
  const items = (MODE_META.design || []).filter((item) => item.id !== "story");
  const head = el("div", "rail-section-head");
  head.append(el("div", "eyebrow", "RESOURCES"));
  container.append(head);
  const nav = el("nav", "rail-nav rail-resource-nav");
  for (const item of items) {
    const active = state.view === item.id;
    const row = button("", active ? "rail-item active" : "rail-item", () =>
      actions.setView(item.id),
    );
    row.append(el("span", "", item.label));
    const count = countFor(data, item.id);
    if (count !== null) {
      row.append(
        el(
          "span",
          "rail-count",
          item.id === "check" ? `${count} 问题` : String(count),
        ),
      );
    }
    if (item.id === "check") row.title = `${count ?? 0} 个检查问题`;
    nav.append(row);
  }
  container.append(nav);
}

function debugNav(container, data, state, actions) {
  const items = MODE_META[state.mode] || [];
  const nav = el("nav", "rail-nav");
  for (const item of items) {
    const active = state.view === item.id;
    const row = button("", active ? "rail-item active" : "rail-item", () =>
      actions.setView(item.id),
    );
    row.append(el("span", "", item.label));
    const count = countFor(data, item.id);
    if (count !== null) {
      row.append(el("span", "rail-count", String(count)));
    }
    nav.append(row);
  }
  container.append(nav);
}

export function renderRail(container, data, state, actions) {
  clear(container);
  railHead(container, data);
  if (state.mode === "design" || state.mode === "run") {
    storyRows(container, data, state, actions);
    if (state.mode === "design") resourceNav(container, data, state, actions);
  } else {
    debugNav(container, data, state, actions);
  }
  railFooter(container, data, actions);
}
