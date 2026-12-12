/** 运行模式：故事推进、当前节拍、快捷输入与最近输出。 */

import {
  ACTIVATION_OPTIONS,
  DEPTH_OPTIONS,
  MESSAGE_ROLE_OPTIONS,
  SPEECH_ACTIVATION_OPTIONS,
  VERB_DEFAULTS,
  depthOptionValue,
  findRequestForTurn,
  findScene,
  findStepForTurn,
  findStoryNode,
  roleName,
  roleOptions,
  roundLabel,
  sceneRounds,
  stepLabel,
  storyGroupOf,
  storyPathNodes,
  storyStatusLabel,
  turnSelectionKey,
  verbLabel,
  verbOptionLabel,
} from "./helpers.js";
import {
  badge,
  button,
  checkbox,
  confirmDialog,
  el,
  empty,
  field,
  formGrid,
  hint,
  input,
  kv,
  multiSelect,
  openModal,
  progressBar,
  select,
  selectedValues,
  textarea,
} from "../ui.js";
import { post } from "../api.js";
import { stageCanvas } from "./stage.js";

function storyboard(data, state, actions) {
  const panel = el("section", "panel run-storyboard");
  const head = el("div", "section-heading");
  head.append(el("h2", "", "故事树"));
  head.append(el("span", "counter", String(data.story_state.total || 0)));
  panel.append(head);
  const story = data.story_state;
  const list = el("div", "story-list story-tree compact-tree");
  const rows = storyPathNodes(data.project);
  const hasGroups = rows.some((row) => storyGroupOf(row.node).label);
  let lastGroupKey = null;
  for (const row of rows) {
    const node = row.node;
    const group = storyGroupOf(node);
    if (hasGroups && group.key !== lastGroupKey) {
      list.append(el("div", "story-group", group.label || "未分幕 / 未分章"));
      lastGroupKey = group.key;
    }
    const stateNode = (story.nodes || []).find((item) => item.id === node.id);
    const onPath = (story.path || []).includes(node.id);
    const isCurrent = story.current_node === node.id;
    const main = el("div", "story-item-main");
    if (row.edge) {
      main.append(el("span", "story-branch", row.edge.label || "继续"));
    }
    main.append(el("strong", "", stateNode?.name || node.scene_id));
    if (stateNode?.round_total) {
      main.append(
        el(
          "small",
          "",
          `${stateNode.round_index ?? 0}/${stateNode.round_total} 段`,
        ),
      );
    } else if (stateNode?.beat_total) {
      main.append(
        el(
          "small",
          "",
          `${stateNode.beat_index ?? 0}/${stateNode.beat_total} 拍`,
        ),
      );
    }
    const item = el(
      "div",
      [
        "story-item",
        "story-tree-item",
        row.depth ? "has-parent" : "",
        onPath ? "on-path" : "",
        isCurrent ? "current-node" : "",
      ]
        .filter(Boolean)
        .join(" "),
    );
    item.style.paddingLeft = `${8 + row.depth * 20}px`;
    item.style.setProperty("--depth", String(row.depth));
    item.title = `${node.id} · ${node.scene_id}`;
    item.append(main);
    item.append(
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
    list.append(item);
  }
  if (!list.children.length) list.append(empty("故事树为空。"));
  panel.append(list);
  return panel;
}

function storyTreeDetails(data, state, actions) {
  const details = el("details", "advanced run-tree");
  details.append(
    el("summary", "", `完整故事树 · ${data.story_state.total || 0} 节点`),
  );
  details.append(storyboard(data, state, actions));
  return details;
}

function pathStrip(data) {
  const strip = el("div", "run-path");
  const path = data.story_state.path || [];
  if (!path.length) {
    strip.append(el("span", "hint", "故事尚未开始"));
    return strip;
  }
  path.forEach((nodeId, index) => {
    if (index) strip.append(el("span", "run-path-sep", "→"));
    const stateNode = (data.story_state.nodes || []).find(
      (item) => item.id === nodeId,
    );
    const node = findStoryNode(data.project, nodeId);
    strip.append(
      el("span", "run-path-node", stateNode?.name || node?.scene_id || nodeId),
    );
  });
  return strip;
}

function branchChoices(story, actions) {
  const box = el("div", "branch-choices");
  box.append(el("h3", "", "选择分支"));
  for (const edge of story.branches || []) {
    box.append(
      button(`${edge.label || "继续"} → ${edge.target_name}`, "primary", () =>
        actions.chooseBranch(edge.id),
      ),
    );
  }
  return box;
}

function currentPanel(data, state, actions) {
  const panel = el("section", "panel run-current");
  const head = el("div", "section-heading");
  head.append(el("h2", "", "当前步骤"));
  const story = data.story_state;
  head.append(
    badge(
      !story.total
        ? "空项目"
        : story.finished
          ? "已完成"
          : story.awaiting_branch
            ? "等待分支"
            : story.current
              ? "场景中"
              : "待推进",
      story.finished || !story.total ? "subtle" : "warn",
    ),
  );
  panel.append(head);

  if (!story.total) {
    panel.append(empty("故事树为空。可以在下方快捷输入，或去设计模式创建场景与根节点。"));
    return panel;
  }
  if (story.finished) {
    panel.append(
      empty(
        "故事树已经推进到叶子。可以回到开头（保留记录）或清空试玩重新开始。",
      ),
    );
    return panel;
  }

  if (story.awaiting_branch) {
    panel.append(empty("故事停在分支点；请选择要走的路径。"));
    panel.append(branchChoices(story, actions));
    return panel;
  }

  const current = story.current;
  if (!current) {
    panel.append(empty("没有可运行的当前节点。"));
    return panel;
  }
  const title = el("div", "current-title");
  title.append(badge("场景", "green"), el("h3", "", current.name));
  panel.append(title);
  panel.append(pathStrip(data));
  const scene = findScene(data.project, current.scene_id);
  if (!scene) {
    panel.append(empty("当前节点引用的场景不存在。"));
    return panel;
  }
  const rounds = sceneRounds(scene);
  const roundTotal = rounds.length;
  const roundIndex = story.round_cursor || 0;
  const currentRound = rounds[roundIndex] || null;
  const roundBeats = currentRound?.beats || [];
  const executed = story.round_beat_index || 0;
  panel.append(
    hint(
      roundTotal
        ? `第 ${Math.min(roundIndex + 1, roundTotal)}/${roundTotal} 段${
            currentRound?.label ? ` · ${currentRound.label}` : ""
          } · 本段 ${executed}/${roundBeats.length} 拍`
        : "这个场景没有段，运行时会直接完成并推进。",
    ),
  );
  if (current.note) panel.append(hint(current.note));
  if (!story.awaiting_branch) {
    const primary = el("div", "button-row current-primary");
    primary.append(
      button("推进本轮", "primary", () => actions.advanceRound(), {
        disabled: story.finished,
      }),
      button("逐拍执行", "ghost", () => actions.runNext(), {
        disabled: story.finished,
      }),
    );
    panel.append(primary);
  }
  const list = el("div", "story-beats run-beats");
  roundBeats.forEach((beat, index) => {
    const row = el("div", "story-beat");
    if (!story.awaiting_branch && index === executed) {
      row.classList.add("next");
    } else if (index < executed) {
      row.classList.add("done");
    }
    row.append(el("span", "beat-index", String(index + 1)));
    const event =
      beat.verb === "environment"
        ? (data.project.events || []).find(
            (item) => item.id === beat.event_id,
          )
        : null;
    const label =
      beat.verb === "end"
        ? "结束时刻 · 本段结算后结束场景"
        : beat.verb === "environment"
          ? `环境事件 · ${event?.name || beat.event_id}`
          : beat.verb === "say"
            ? `${roleName(data.project.roles, beat.speaker) || "旁白"} → ${
                (beat.targets || [])
                  .map((roleId) => roleName(data.project.roles, roleId))
                  .join("、") || "全场"
              } · ${beat.text || ""}`
            : `${verbLabel(beat.verb)} · ${
                beat.target === "all"
                  ? "全场"
                  : roleName(data.project.roles, beat.target)
              } · ${beat.text || beat.note || ""}`;
    row.append(el("span", "", label));
    list.append(row);
  });
  if (!roundBeats.length) {
    panel.append(empty("当前段没有节拍，推进会直接跳过它。"));
  } else {
    panel.append(list);
  }

  const sceneActions = el("details", "advanced current-advanced");
  sceneActions.append(el("summary", "", "场景操作"));
  const actionsRow = el("div", "button-row");
  actionsRow.append(
    button("运行整个场景", "ghost small", () => actions.runScene(scene.id)),
  );
  let previous = null;
  if (executed > 0) {
    previous = { roundIndex, beatIndex: executed - 1 };
  } else if (roundIndex > 0) {
    const before = rounds[roundIndex - 1];
    if (before?.beats?.length) {
      previous = {
        roundIndex: roundIndex - 1,
        beatIndex: before.beats.length - 1,
      };
    }
  }
  if (previous && story.beats_done > 0) {
    actionsRow.append(
      button("重跑上一拍", "ghost small", async () => {
        if (
          !(await confirmDialog(
            "重跑会在记录流中追加一次新的运行回合，不会回滚上一拍。",
          ))
        ) {
          return;
        }
        actions.runSceneBeat(
          scene.id,
          previous.roundIndex,
          previous.beatIndex,
        );
      }),
    );
  }
  sceneActions.append(actionsRow);
  panel.append(sceneActions);
  return panel;
}

function roundSummaryPanel(data, summary, actions) {
  const box = el("section", "round-summary");
  const head = el("div", "section-heading");
  head.append(el("h3", "", "轮次结算"));
  head.append(
    button("收起", "ghost small", () => actions.dismissRoundSummary()),
  );
  box.append(head);
  const round = summary.round;
  const reason =
    {
      end_marker: "到达结束时刻",
      conditions: "满足自动结束条件",
      exhausted: "段耗尽",
    }[summary.end_reason] || "";
  box.append(
    hint(
      `${summary.scene?.name ? `${summary.scene.name} · ` : ""}` +
        `${round ? roundLabel(round, round.index) : "本轮"}：` +
        `执行 ${round?.beats ?? 0}/${round?.total_beats ?? 0} 拍 · ` +
        `${(summary.submissions || []).length} 次提交 · ` +
        `${(summary.outputs || []).length} 条输出` +
        (summary.ended ? ` · 场景结束（${reason}）` : ""),
    ),
  );
  const facts = summary.facts || [];
  if (facts.length) {
    box.append(
      hint(
        "揭示：" +
          facts
            .map((fact) => {
              const names = (fact.added || [])
                .map((roleId) => roleName(data.project.roles, roleId))
                .join("、");
              return `${fact.id} → ${names}`;
            })
            .join("；"),
      ),
    );
  }
  const changes = (summary.changes || []).filter(
    (change) => change.accepted,
  );
  if (changes.length) {
    box.append(
      hint(
        "角色变化：" +
          changes
            .map(
              (change) =>
                `${roleName(data.project.roles, change.role_id)}.${change.field}`,
            )
            .join("、"),
      ),
    );
  }
  return box;
}

function latestSpeaker(data) {
  const steps = data.steps || [];
  for (let index = steps.length - 1; index >= 0; index -= 1) {
    if (steps[index].spoke) return steps[index].role_id;
  }
  return "";
}

function liveFeed() {
  const feed = el("div", "stage-live");
  feed.hidden = true;
  feed.append(
    el("div", "stage-live-status"),
    el("div", "stage-live-lines"),
  );
  return feed;
}

function renderMonitorHistory(lines, history) {
  lines.replaceChildren();
  const recent = history.slice(-8).reverse();
  for (const entry of recent) {
    const text = entry.payload?.text || entry.payload?.say || "";
    const row = el("div", "monitor-line");
    row.append(badge(entry.lane || entry.kind || "entry", "subtle"));
    row.append(el("span", "", text || `（${entry.kind || "记录"}）`));
    lines.append(row);
  }
  if (!recent.length) lines.append(empty("还没有历史。"));
}

function openRoleMonitor(data, roleId, actions) {
  const role = (data.project.roles || []).find((item) => item.id === roleId);
  const runtimeRole =
    (data.inspection?.roles || []).find(
      (item) => item.role_id === roleId,
    ) || {};
  const context = data.contexts?.[roleId];
  const body = el("div", "role-monitor");
  const stats = el("div", "monitor-grid");
  stats.append(
    kv("槽位", runtimeRole.slot_state || "—"),
    kv("相位", runtimeRole.phase || "—"),
    kv("本进程水位", String(runtimeRole.knowledge_upto ?? 0)),
  );
  body.append(stats);

  const contextBox = el("div", "monitor-section");
  contextBox.append(el("h3", "", "最近上下文"));
  if (context) {
    contextBox.append(
      kv("消息", String(context.message_count ?? 0)),
      kv("字符", String(context.char_count ?? 0)),
      kv("来源块", String((context.blocks || []).length)),
    );
  } else {
    contextBox.append(
      hint("本进程还没有捕获上下文构建；重启后需等下一次运行回合。"),
    );
  }
  body.append(contextBox);

  const historyBox = el("div", "monitor-section");
  historyBox.append(el("h3", "", "最近历史"));
  const lines = el("div", "monitor-list");
  lines.append(empty("读取最近历史…"));
  historyBox.append(lines);
  body.append(historyBox);

  const outputs = (data.outputs || [])
    .filter((item) => item.role_id === roleId)
    .slice(-4)
    .reverse();
  if (outputs.length) {
    const outputBox = el("div", "monitor-section");
    outputBox.append(el("h3", "", "最近输出"));
    const outputLines = el("div", "monitor-list");
    for (const item of outputs) {
      outputLines.append(
        el(
          "div",
          "monitor-line",
          item.text || `动作：${item.action_type || "Action"}`,
        ),
      );
    }
    outputBox.append(outputLines);
    body.append(outputBox);
  }

  openModal({
    title: `角色监控 · ${role?.name || roleId}`,
    body,
    wide: true,
    submitLabel: "打开完整历史",
    cancelLabel: "关闭",
    onSubmit: () =>
      actions.goTo("inspect", "roles", {
        type: "roleTrace",
        id: roleId,
      }),
  });
  post("/api/role/history", { role_id: roleId, limit: 30 })
    .then((result) => renderMonitorHistory(lines, result.history || []))
    .catch((error) =>
      lines.replaceChildren(
        empty(`历史读取失败：${error.message || String(error)}`),
      ),
    );
}

function stagePanel(data, actions) {
  const project = data.project;
  const story = data.story_state || {};
  const scene = story.current
    ? findScene(project, story.current.scene_id)
    : null;
  const focus = new Set(scene?.participants || []);
  const speaker = latestSpeaker(data);
  const group = storyGroupOf(story.current);
  const panel = el("section", "panel run-stage");
  const head = el("div", "section-heading");
  head.append(el("h2", "", "舞台"));
  const right = el("div", "section-heading-actions");
  if (scene) {
    if (group.label) right.append(badge(group.label, "subtle"));
    right.append(badge(scene.name, "green"));
  } else {
    right.append(badge("全部角色", "subtle"));
  }
  if (speaker) {
    right.append(
      badge(`最近发言 · ${roleName(project.roles, speaker)}`, "warn"),
    );
  }
  head.append(right);
  panel.append(head);
  panel.append(
    stageCanvas(project, {
      compact: true,
      focusRoles: focus,
      speaker,
      onRoleClick: (roleId) => openRoleMonitor(data, roleId, actions),
    }),
  );
  panel.append(liveFeed());
  panel.append(
    hint(
      focus.size
        ? "亮起的节点是当前场景参与者；点击角色可查看它的历史与上下文。"
        : "点击角色可查看它的历史与上下文。",
    ),
  );
  return panel;
}

function playerStage(data, state, actions) {
  const panel = el("section", "panel run-player");
  const story = data.story_state;
  const head = el("div", "section-heading");
  head.append(el("h2", "", "当前场景"));
  head.append(
    badge(
      story.finished ? "结束" : story.awaiting_branch ? "抉择" : "进行中",
      story.finished ? "subtle" : "warn",
    ),
  );
  panel.append(head);
  if (!story.total) {
    panel.append(empty("故事还没有开始。"));
    return panel;
  }
  if (story.finished) {
    panel.append(empty("故事已经结束。"));
    return panel;
  }
  const current = story.current;
  if (!current) {
    panel.append(empty("故事还没有开始。"));
    return panel;
  }
  const scene = findScene(data.project, current.scene_id);
  panel.append(el("div", "player-title", current.name));
  if (scene?.description) panel.append(el("p", "player-text", scene.description));
  const participantIds = new Set(scene?.participants || []);
  const stageRoles = participantIds.size
    ? data.project.roles.filter((role) => participantIds.has(role.id))
    : data.project.roles;
  if (stageRoles.length) {
    panel.append(
      stageCanvas(data.project, { roles: stageRoles, compact: true }),
    );
    panel.append(liveFeed());
  }
  if (story.awaiting_branch) {
    const branchBox = el("div", "branch-choices");
    branchBox.append(el("h3", "", "你要怎么做？"));
    for (const edge of story.branches || []) {
      branchBox.append(
        button(edge.label || "继续", "primary", () =>
          actions.chooseBranch(edge.id),
        ),
      );
    }
    panel.append(branchBox);
  } else {
    panel.append(
      formActionsRow(
        button("继续", "primary", () => actions.advanceRound()),
      ),
    );
  }
  return panel;
}

function settlementPanel(data, actions) {
  const story = data.story_state;
  const panel = el("section", "panel run-settlement");
  const head = el("div", "section-heading");
  head.append(el("h2", "", "故事完成"));
  head.append(badge("已结束", "green"));
  panel.append(head);

  const hero = el("div", "settlement-hero");
  hero.append(el("div", "eyebrow", "SETTLEMENT"));
  hero.append(el("h2", "", data.project.name));
  hero.append(
    el(
      "p",
      "hint",
      `本路径已推进 ${story.visited}/${story.total} 个节点；可以回到开头保留记录再走其他分支。`,
    ),
  );
  panel.append(hero);

  const knownFacts = (data.project.facts || []).filter(
    (fact) => (fact.holders || []).length,
  ).length;
  const runOutputs = Math.max(
    0,
    (data.outputs_total || 0) - (data.outputs_marker || 0),
  );
  const stats = el("div", "settlement-stats");
  const entries = [
    ["本路径节点", `${story.visited}/${story.total}`],
    ["本次输出", String(runOutputs)],
    ["累计提交", String(data.submissions_total || 0)],
    ["已确认事实", `${knownFacts}/${(data.project.facts || []).length}`],
    ["累计变化", String(data.changes_total || 0)],
    ["累计步骤", String(data.steps_total || 0)],
  ];
  for (const [label, value] of entries) {
    const item = el("div", "settlement-stat");
    item.append(el("small", "", label));
    item.append(el("strong", "", value));
    stats.append(item);
  }
  panel.append(stats);

  const path = el("div", "settlement-path");
  path.append(el("div", "eyebrow", "PATH"));
  const pathRows = (story.path || []).map((nodeId) => ({
    nodeId,
    node: (story.nodes || []).find((item) => item.id === nodeId),
  }));
  const hasGroups = pathRows.some((row) => storyGroupOf(row.node).label);
  let lastGroupKey = null;
  for (const { nodeId, node } of pathRows) {
    const group = storyGroupOf(node);
    if (hasGroups && group.key !== lastGroupKey) {
      path.append(el("div", "story-group", group.label || "未分幕 / 未分章"));
      lastGroupKey = group.key;
    }
    const row = el("div", "settlement-node");
    row.append(el("span", "settlement-dot"));
    row.append(el("strong", "", node?.name || nodeId));
    if (node?.round_total) {
      row.append(
        el("small", "", `${node.round_total} 段 · ${node.beat_total} 拍`),
      );
    }
    path.append(row);
  }
  if (!path.children.length) path.append(empty("没有已推进的节点。"));
  panel.append(path);

  const buttons = el("div", "button-row");
  buttons.append(
    button("回到开头（保留记录）", "primary", () => actions.resetStory()),
  );
  const lastBeat = story.last_beat;
  if (lastBeat) {
    buttons.append(
      button(
        "重跑上一拍",
        "ghost",
        async () => {
          if (
            !(await confirmDialog(
              "重跑会在记录流中追加一次新的运行回合，不会回滚上一拍。",
            ))
          ) {
            return;
          }
          actions.runSceneBeat(
            lastBeat.scene_id,
            lastBeat.round_index,
            lastBeat.beat_index,
          );
        },
        { title: "重跑最后执行的一拍；追加新运行回合，不改动故事结局" },
      ),
    );
  }
  buttons.append(
    button("打开调试", "ghost", () => actions.goTo("inspect", "turns", null)),
    button("导出状态", "ghost", () => actions.exportState()),
  );
  panel.append(buttons);
  return panel;
}

function formActionsRow(...children) {
  const row = el("div", "button-row");
  for (const child of children) row.append(child);
  return row;
}

function latestSubmission(data) {
  return (data.submissions || []).slice(-1)[0] || null;
}

function submissionLine(project, submission) {
  if (!submission) return "";
  const status =
    {
      completed: "已完成",
      recorded: "已记录",
      submitted: "已提交",
      rejected: "已拒绝",
      dropped: "已丢弃",
    }[submission.status] || submission.status;
  const output = submission.output_count
    ? `${submission.output_count} 条输出`
    : submission.status === "recorded" || submission.status === "submitted"
      ? "只记录，未叫模型"
      : "没有输出";
  return `最近一步：${stepLabel(project, submission.audience)} · ${status} · ${output}`;
}

function turnLabel(data, turnId) {
  if (!turnId) return "未关联回合";
  const step = (data.steps || []).find((item) => item.turn_id === turnId);
  if (step) {
    return `运行回合 #${step.turn_seq || "?"} · ${roleName(
      data.project.roles,
      step.role_id,
    )}`;
  }
  return "未关联回合";
}

function outputList(data, outputs, actions) {
  const list = el("div", "output-list");
  for (const output of outputs) {
    const row = el("div", "output-row");
    const meta = el("div", "output-meta");
    meta.append(el("strong", "", roleName(data.project.roles, output.role_id)));
    if (output.step) {
      meta.append(el("span", "", `第 ${output.step} 步`));
    }
    row.append(meta);
    if (output.text) row.append(el("p", "output-text", output.text));
    if (output.action_type && output.action_type !== "Say") {
      row.append(el("p", "hint", `动作：${output.action_type}`));
    }
    const step = findStepForTurn(data, output.turn_id);
    const request = findRequestForTurn(data, output.turn_id);
    if (step || request) {
      const links = el("div", "output-links");
      if (step) {
        links.append(
          button("回合", "ghost small", () =>
            actions.goTo("inspect", "turns", {
              type: "turn",
              id: turnSelectionKey(step),
            }),
          ),
        );
      }
      if (request) {
        links.append(
          button("请求", "ghost small", () =>
            actions.goTo("inspect", "requests", {
              type: "request",
              id: request.sequence,
            }),
          ),
        );
      }
      row.append(links);
    }
    list.append(row);
  }
  return list;
}

function groupedOutputs(data, outputs, actions) {
  const groups = new Map();
  for (const output of outputs) {
    const key = output.turn_id || "";
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(output);
  }
  const list = el("div", "output-groups");
  for (const [turnId, items] of [...groups.entries()].reverse()) {
    const group = el("details", "output-group advanced");
    group.open = true;
    const summary = el("summary", "");
    summary.append(
      el("strong", "", turnLabel(data, turnId)),
      badge(`${items.length} 条`, "subtle"),
    );
    group.append(summary, outputList(data, items, actions));
    list.append(group);
  }
  return list;
}

function outputsPanel(data, state, actions) {
  const panel = el("section", "panel run-outputs");
  const head = el("div", "section-heading");
  head.append(el("h2", "", "输出"));
  const marker = data.outputs_marker || 0;
  const all = data.outputs || [];
  const current = all.filter((output) => output.sequence > marker);
  const history = all.filter((output) => output.sequence <= marker);
  head.append(
    el("span", "counter", `本次 ${current.length} · 历史 ${history.length}`),
  );
  if (all.length) {
    head.append(
      button(
        state.showAllOutputs ? "只看最近 30" : "显示全部",
        "ghost small",
        () => actions.toggleOutputs(),
      ),
    );
  }
  panel.append(head);
  const latest = latestSubmission(data);
  if (latest && current.length) {
    panel.append(hint(submissionLine(data.project, latest)));
  }
  if (!all.length) {
    panel.append(empty("还没有输出。运行一个故事步骤或提交一条输入。"));
    return panel;
  }
  if ((data.outputs_total || 0) > all.length) {
    panel.append(
      hint(`快照只保留最近 ${all.length} 条输出，共 ${data.outputs_total} 条。`),
    );
  }
  if (!current.length) {
    panel.append(hint("回到开头后还没有新输出；下面是历史记录。"));
  } else {
    panel.append(
      groupedOutputs(
        data,
        state.showAllOutputs ? current : current.slice(-30),
        actions,
      ),
    );
  }
  if (history.length) {
    const details = el("details", "advanced output-history");
    details.append(
      el("summary", "", `更早的试玩记录（${history.length} 条）`),
    );
    details.append(
      groupedOutputs(
        data,
        state.showAllOutputs ? history : history.slice(-30),
        actions,
      ),
    );
    panel.append(details);
  }
  return panel;
}

function playerTranscript(data) {
  const panel = el("section", "panel run-player-output");
  const head = el("div", "section-heading");
  head.append(el("h2", "", "播放"));
  panel.append(head);
  const marker = data.outputs_marker || 0;
  const lines = (data.outputs || []).filter(
    (output) =>
      output.sequence > marker &&
      output.action_type === "Say" &&
      output.text,
  );
  if (!lines.length) {
    panel.append(empty("这一幕还没有对白。点击“继续”推进当前场景。"));
    return panel;
  }
  const shown = lines.slice(-20);
  panel.append(
    hint(
      lines.length > shown.length
        ? `共 ${lines.length} 句，显示最近 ${shown.length} 句。`
        : `共 ${lines.length} 句。`,
    ),
  );
  const list = el("div", "player-lines");
  for (const output of shown) {
    const line = el("div", "player-line");
    line.append(
      el("strong", "", roleName(data.project.roles, output.role_id)),
      el("p", "player-text", output.text),
    );
    list.append(line);
  }
  panel.append(list);
  return panel;
}

function assertSafePropagation(depth, speechActivation) {
  if (depth === null && speechActivation !== "never") {
    throw new Error(
      "不限制传播且听众会反应，可能形成回声循环；请把深度改为 0/1/2/3，或让听众只听。",
    );
  }
}

function composer(data, actions) {
  const panel = el("section", "panel run-composer");
  const head = el("div", "section-heading");
  head.append(el("h2", "", "手动输入"));
  head.append(badge("调试用", "subtle"));
  panel.append(head);

  const verb = select(
    (data.script_verbs || []).map((item) => ({
      value: item,
      label: verbOptionLabel(item),
    })),
    "receive",
  );
  const target = select(
    [{ value: "all", label: "全部角色" }, ...roleOptions(data.project.roles)],
    "all",
  );
  const speaker = select(
    [{ value: "", label: "旁白 / 无来源" }, ...roleOptions(data.project.roles)],
    data.project.roles[0]?.id || "",
  );
  const targets = multiSelect(roleOptions(data.project.roles), [], 3);
  const text = textarea({ rows: 3, placeholder: "输入台词、通知或环境文本……" });
  const note = input({ placeholder: "speak 的触发说明" });
  const activation = select(ACTIVATION_OPTIONS, "auto");
  const messageRole = select(MESSAGE_ROLE_OPTIONS, "user");
  const source = input({ value: "player" });
  const audience = multiSelect(roleOptions(data.project.roles), [], 3);
  const whisper = checkbox("匿名", false);
  const maxDepth = select(DEPTH_OPTIONS, depthOptionValue(0));
  const speechActivation = select(SPEECH_ACTIVATION_OPTIONS, "never");
  const interrupt = checkbox("抢占当前回合（需 FORCE）", false);
  const reveals = multiSelect(
    (data.project.facts || []).map((fact) => ({
      value: fact.id,
      label: fact.id,
    })),
    [],
    3,
  );

  const targetField = field("目标", target);
  const speakerField = field("说话者", speaker);
  const targetsField = field("听众", targets);
  const textField = field("输入内容", text);
  const noteField = field("触发说明", note);
  const audienceField = field("回应受众（可多选）", audience);
  const maxDepthField = field("最大传播深度", maxDepth);
  const speechActivationField = field("听众反应", speechActivation);

  function syncVerb(reset = false) {
    const value = verb.value;
    const defaults = VERB_DEFAULTS[value] || VERB_DEFAULTS.receive;
    if (reset) {
      activation.value = defaults.activation;
      messageRole.value = defaults.message_role;
      source.value = defaults.source_id;
      target.value = defaults.target === "single"
        ? data.project.roles[0]?.id || "all"
        : "all";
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
  syncVerb(true);

  const submit = button("提交并等待", "primary", () => {
    const value = verb.value;
    const depth = maxDepth.value === "" ? null : Number(maxDepth.value);
    if (value !== "tell") {
      assertSafePropagation(depth, speechActivation.value);
    }
    actions.submit({
      verb: value,
      audience: value === "say" ? "all" : target.value,
      text: value === "speak" ? "" : text.value,
      speaker: value === "say" ? speaker.value : "",
      targets: value === "say" ? selectedValues(targets) : [],
      note: value === "speak" ? note.value : "",
      message_role: messageRole.value,
      source_id: source.value.trim(),
      activation: activation.value,
      interrupt: interrupt.input.checked,
      whisper: whisper.input.checked,
      audience_roles: ["say", "tell"].includes(value)
        ? []
        : selectedValues(audience),
      max_depth: depth,
      speech_activation: speechActivation.value,
      reveals: selectedValues(reveals),
    });
  });

  const details = el("details", "advanced composer-advanced");
  details.append(el("summary", "", "高级：手动提交输入"));
  details.append(
    formGrid(field("动词", verb), targetField, speakerField, targetsField),
    textField,
    noteField,
    formGrid(
      field("激活", activation),
      field("呈现方式", messageRole),
      field("来源", source),
    ),
    audienceField,
    formGrid(maxDepthField, speechActivationField),
    hint("0 = 台词只交给游戏，不触发其他角色。"),
    formGrid(whisper, interrupt),
    field("本次揭示事实", reveals),
    formActionsRow(submit),
  );
  panel.append(details);
  return panel;
}

function storyProgress(story) {
  const row = el("div", "progress-row");
  const label = story.finished
    ? "故事已完成"
    : `故事 ${story.visited}/${story.total} 个节点`;
  const current = story.current?.round_total
    ? ` · ${story.current.name} 第 ${Math.min(
        (story.round_cursor || 0) + 1,
        story.current.round_total,
      )}/${story.current.round_total} 段`
    : story.current?.beat_total
      ? ` · ${story.current.name} ${story.beats_done || 0}/${story.current.beat_total} 拍`
      : "";
  row.append(el("span", "hint", label + current));
  row.append(progressBar(story.visited, story.total));
  return row;
}

export function renderRun(container, data, state, actions) {
  const head = el("div", "run-head");
  const left = el("div", "run-title-block");
  left.append(el("div", "eyebrow", "RUN"));
  const titleRow = el("div", "run-title-row");
  titleRow.append(el("h1", "", "故事运行台"));
  const provider = data.project.provider || {};
  if (provider.kind && provider.kind !== "openai") {
    const providerBadge = badge(
      provider.kind === "mock"
        ? "mock 演示 · 每角色固定回复"
        : "scripted 演示 · 固定脚本",
      "warn",
    );
    if (provider.kind === "mock") {
      providerBadge.title = "只验证链路，不验证内容；不同角色会得到可区分的固定回复。";
    }
    titleRow.append(providerBadge);
  }
  left.append(titleRow);
  const story = data.story_state;
  left.append(
    el(
      "p",
      "hint",
      !story.total
        ? "故事树为空。"
        : story.finished
          ? "故事树已完成。"
          : story.awaiting_branch
            ? `等待分支 · ${story.current?.name || ""}`
            : `当前 ${story.current?.name || "—"} · 路径 ${story.visited}/${story.total}`,
    ),
  );
  head.append(left);
  const controls = el("div", "button-row run-controls");
  controls.append(
    button("导演视图", state.runView === "director" ? "primary" : "ghost", () =>
      actions.setRunView("director"),
    ),
    button("玩家预览", state.runView === "player" ? "primary" : "ghost", () =>
      actions.setRunView("player"),
    ),
    button("打开调试", "ghost", () => actions.goTo("inspect", "turns", null)),
  );
  const more = el("details", "run-more");
  more.append(el("summary", "", "更多操作"));
  const moreBody = el("div", "run-more-body");
  moreBody.append(
    button("回到开头（保留记录）", "ghost small", () => actions.resetStory()),
    button("清空试玩…", "danger small", () => actions.resetRun()),
  );
  more.append(moreBody);
  controls.append(more);
  head.append(controls);
  container.append(head);
  container.append(storyProgress(story));

  if (state.runView === "player") {
    container.append(playerStage(data, state, actions));
    container.append(playerTranscript(data));
    return;
  }

  if (state.lastRound) {
    container.append(roundSummaryPanel(data, state.lastRound, actions));
  }
  container.append(stagePanel(data, actions));
  const grid = el("div", "run-main");
  grid.append(
    story.finished && story.total
      ? settlementPanel(data, actions)
      : currentPanel(data, state, actions),
  );
  grid.append(outputsPanel(data, state, actions));
  container.append(grid);
  container.append(storyTreeDetails(data, state, actions));
  container.append(composer(data, actions));
}
