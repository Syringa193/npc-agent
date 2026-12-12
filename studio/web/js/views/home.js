/** 项目首页：工作区项目、内置模板与新建/打开入口。 */

import {
  badge,
  button,
  clear,
  el,
  empty,
  field,
  formatTime,
  input,
  openModal,
  select,
} from "../ui.js";

function projectCard(entry, actions, { example = false } = {}) {
  const card = el("article", "project-card");
  card.dataset.name = (entry.name || entry.id).toLowerCase();
  card.dataset.updated = String(entry.updated_at || 0);
  const head = el("div", "project-card-head");
  head.append(el("h3", "", entry.name || entry.id));
  head.append(badge(entry.mode || "未知", entry.mode === "narrative" ? "blue" : "green"));
  if (entry.migrated) head.append(badge("旧版已迁移", "warn"));
  card.append(head);
  if (entry.description) card.append(el("p", "project-card-desc", entry.description));
  const meta = el("div", "project-card-meta");
  meta.append(el("span", "", `策略 ${entry.profile || "—"}`));
  if (!example) meta.append(el("span", "", formatTime(entry.updated_at)));
  card.append(meta);
  if (!entry.error) {
    const scale = el("div", "project-card-meta");
    scale.append(
      el(
        "span",
        "",
        `${entry.role_count || 0} 角色 · ${entry.event_count || 0} 事件 · ${entry.scene_count || 0} 场景`,
      ),
      el("span", "", `${entry.story_count || 0} 故事节点`),
    );
    card.append(scale);
    if (entry.provider_kind) {
      const model =
        entry.provider_model && entry.provider_model !== entry.provider_kind
          ? ` · ${entry.provider_model}`
          : "";
      card.append(el("p", "hint", `Provider ${entry.provider_kind}${model}`));
    }
  }
  if (entry.error) card.append(el("p", "error-text", entry.error));
  const footer = el("div", "project-card-actions");
  if (example) {
    footer.append(
      button("使用模板", "primary small", () => openCopyExample(entry, actions)),
    );
  } else {
    footer.append(
      button("打开项目", "primary small", () => actions.openProject(entry.id), {
        disabled: Boolean(entry.error),
      }),
      button("复制", "ghost small", () => openDuplicateProject(entry, actions)),
      button("删除", "danger small", () => actions.deleteProject(entry.id)),
    );
  }
  card.append(footer);
  return card;
}

function projectIdPreview(actions, getName, getId, sourceProjectId = "") {
  const node = el("p", "field-preview");
  let setSubmittable = () => {};
  let timer = null;
  let sequence = 0;
  const update = async () => {
    const current = ++sequence;
    const name = getName().trim();
    if (!name) {
      node.replaceChildren(el("span", "error-text", "项目名称不能为空"));
      setSubmittable(false, "项目名称不能为空");
      return;
    }
    node.replaceChildren(el("span", "hint", "正在解析目录…"));
    setSubmittable(false, "正在解析目录");
    try {
      const result = await actions.previewProjectId({
        name,
        project_id: getId().trim(),
        source_project_id: sourceProjectId,
      });
      if (current !== sequence) return;
      if (!result.available) {
        node.replaceChildren(
          el("span", "error-text", result.message || "目录不可用"),
        );
        setSubmittable(false, result.message || "目录不可用");
        return;
      }
      node.replaceChildren(
        el("span", "hint", "将保存为目录："),
        el("code", "", result.project_id),
        el(
          "span",
          "hint",
          getId().trim() ? "（使用你填写的 ID）" : "（按名称自动生成）",
        ),
      );
      setSubmittable(true);
    } catch (error) {
      if (current !== sequence) return;
      node.replaceChildren(
        el("span", "error-text", error.message || String(error)),
      );
      setSubmittable(false, "目录 ID 解析失败");
    }
  };
  const schedule = () => {
    window.clearTimeout(timer);
    timer = window.setTimeout(update, 180);
  };
  return {
    node,
    schedule,
    bind(setter) {
      setSubmittable = setter;
      update();
    },
  };
}

function bindProjectPreview(name, projectId, preview) {
  name.addEventListener("input", preview.schedule);
  projectId.addEventListener("input", preview.schedule);
}

function openDuplicateProject(entry, actions) {
  const name = input({ value: `${entry.name || entry.id} 副本` });
  const projectId = input({ placeholder: "可空，默认按名称生成" });
  const preview = projectIdPreview(
    actions,
    () => name.value,
    () => projectId.value,
    entry.id,
  );
  bindProjectPreview(name, projectId, preview);
  openModal({
    title: `复制项目 · ${entry.name || entry.id}`,
    body: [
      field("新项目名称", name),
      field("目录 ID", projectId, "只复制项目定义，不复制运行记录与故事进度。"),
      preview.node,
    ],
    submitLabel: "创建副本",
    onSubmit: () =>
      actions.duplicateProject({
        project_id: entry.id,
        name: name.value.trim(),
        new_project_id: projectId.value.trim(),
      }),
    onReady: ({ setSubmittable }) => preview.bind(setSubmittable),
  });
}

function openCopyExample(entry, actions) {
  const name = input({ value: entry.name || entry.id });
  const projectId = input({ placeholder: "可空，默认按名称生成" });
  const preview = projectIdPreview(actions, () => name.value, () => projectId.value);
  bindProjectPreview(name, projectId, preview);
  openModal({
    title: `使用示例 · ${entry.name || entry.id}`,
    body: [
      field("项目名称", name),
      field("目录 ID", projectId, "只允许字母、数字和连字符；留空自动生成。"),
      preview.node,
    ],
    submitLabel: "复制并打开",
    onSubmit: () =>
      actions.copyExample({
        example_id: entry.id,
        name: name.value.trim(),
        project_id: projectId.value.trim(),
      }),
    onReady: ({ setSubmittable }) => preview.bind(setSubmittable),
  });
}

function openCreateProject(actions) {
  const name = input({ value: "未命名项目" });
  const projectId = input({ placeholder: "可空，默认按名称生成" });
  const template = select(
    [
      { value: "blank", label: "空白项目 · 从空开始" },
      { value: "game", label: "游戏模板 · 多角色与场景" },
      { value: "narrative", label: "叙事模板 · 纯对话与事实" },
    ],
    "blank",
  );
  const preview = projectIdPreview(actions, () => name.value, () => projectId.value);
  bindProjectPreview(name, projectId, preview);
  openModal({
    title: "新建项目",
    body: [
      field("项目名称", name),
      field("目录 ID", projectId, "项目会保存在工作区目录下。"),
      field("模板", template),
      preview.node,
    ],
    submitLabel: "创建并打开",
    onSubmit: () =>
      actions.createProject({
        name: name.value.trim(),
        project_id: projectId.value.trim(),
        template: template.value,
      }),
    onReady: ({ setSubmittable }) => preview.bind(setSubmittable),
  });
}

export function renderHome(container, data, actions) {
  clear(container);
  const head = el("div", "home-head");
  const title = el("div", "");
  title.append(el("div", "eyebrow", "WORKSPACE"));
  title.append(el("h1", "", "项目工作区"));
  const studio = data.studio || {};
  title.append(
    el(
      "p",
      "hint",
      [
        studio.version ? `Studio v${studio.version}` : "",
        studio.started_at ? `启动 ${formatTime(studio.started_at)}` : "",
        data.workspace_root || "",
      ]
        .filter(Boolean)
        .join(" · "),
    ),
  );
  head.append(title);
  head.append(button("新建项目", "primary", () => openCreateProject(actions)));
  container.append(head);

  const projects = data.projects || [];
  const section = el("section", "home-section");
  const sectionHead = el("div", "section-heading");
  sectionHead.append(el("h2", "", "我的项目"));
  sectionHead.append(el("span", "counter", String(projects.length)));
  section.append(sectionHead);
  if (!projects.length) {
    section.append(
      empty("工作区里还没有项目。新建一个项目，或从下面的示例模板开始。"),
    );
  } else {
    const toolbar = el("div", "list-toolbar");
    const search = input({ placeholder: "搜索项目名称…" });
    const sort = select(
      [
        { value: "recent", label: "最近更新" },
        { value: "name", label: "名称" },
      ],
      "recent",
    );
    toolbar.append(search, sort);
    section.append(toolbar);
    const grid = el("div", "project-grid");
    for (const entry of projects) {
      grid.append(projectCard(entry, actions));
    }
    section.append(grid);
    const noMatch = el("div", "empty", "没有匹配的项目。");
    noMatch.hidden = true;
    section.append(noMatch);
    const applyFilter = () => {
      const query = search.value.trim().toLowerCase();
      let visible = 0;
      for (const card of grid.children) {
        const show = !query || card.dataset.name.includes(query);
        card.hidden = !show;
        if (show) visible += 1;
      }
      noMatch.hidden = visible > 0;
    };
    search.addEventListener("input", applyFilter);
    sort.addEventListener("change", () => {
      const cards = [...grid.children];
      cards.sort((left, right) => {
        if (sort.value === "name") {
          return left.dataset.name.localeCompare(right.dataset.name, "zh-CN");
        }
        return Number(right.dataset.updated) - Number(left.dataset.updated);
      });
      grid.replaceChildren(...cards);
      applyFilter();
    });
  }
  container.append(section);

  const examples = data.examples || [];
  if (examples.length) {
    const exampleSection = el("section", "home-section");
    const exampleHead = el("div", "section-heading");
    exampleHead.append(el("h2", "", "示例模板"));
    exampleHead.append(el("span", "counter", String(examples.length)));
    exampleSection.append(exampleHead);
    exampleSection.append(
      el(
        "p",
        "hint",
        "示例是只读模板；复制到工作区后即可自由编辑并保留自己的运行记录。",
      ),
    );
    const grid = el("div", "project-grid");
    for (const entry of examples) {
      grid.append(projectCard(entry, actions, { example: true }));
    }
    exampleSection.append(grid);
    container.append(exampleSection);
  }
}
