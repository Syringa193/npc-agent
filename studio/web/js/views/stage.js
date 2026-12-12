/** 舞台画布：角色节点、通道连线、拖拽布局与发言高亮。 */

import { channelKey } from "./helpers.js";
import { el } from "../ui.js";

const SVG_NS = "http://www.w3.org/2000/svg";
let markerSeq = 0;

function round1(value) {
  return Math.round(value * 10) / 10;
}

function clamp(value, min, max) {
  return Math.min(max, Math.max(min, value));
}

function svgNode(tag, attrs = {}) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [key, value] of Object.entries(attrs)) {
    node.setAttribute(key, String(value));
  }
  return node;
}

export function autoStagePositions(roles = []) {
  const positions = {};
  if (!roles.length) return positions;
  if (roles.length === 1) {
    positions[roles[0].id] = { x: 50, y: 48 };
    return positions;
  }
  const radiusX = 35;
  const radiusY = 30;
  roles.forEach((role, index) => {
    const angle = -Math.PI / 2 + (2 * Math.PI * index) / roles.length;
    positions[role.id] = {
      x: round1(50 + radiusX * Math.cos(angle)),
      y: round1(48 + radiusY * Math.sin(angle)),
    };
  });
  return positions;
}

function resolvePositions(project) {
  const roles = project.roles || [];
  const circle = autoStagePositions(roles);
  const stored = new Map(
    (project.stage?.nodes || []).map((item) => [item.role_id, item]),
  );
  const positions = {};
  for (const role of roles) {
    const item = stored.get(role.id);
    positions[role.id] =
      item && Number.isFinite(item.x) && Number.isFinite(item.y)
        ? { x: clamp(item.x, 4, 96), y: clamp(item.y, 6, 94) }
        : circle[role.id];
  }
  return positions;
}

export function stageCanvas(project, options = {}) {
  const roles = options.roles || project.roles || [];
  const roleIds = new Set(roles.map((role) => role.id));
  const channels = (project.channels || []).filter(
    (channel) => roleIds.has(channel.source) && roleIds.has(channel.target),
  );
  const positions = resolvePositions(project);
  const wrap = el("div", "stage-canvas");
  if (options.compact) wrap.classList.add("compact");
  if (options.draggable) wrap.classList.add("editable");
  wrap.setAttribute("role", "group");
  wrap.setAttribute("aria-label", "角色舞台");
  const background = project.stage?.background;
  if (background) {
    wrap.style.background =
      "linear-gradient(rgba(8, 13, 24, 0.30), rgba(8, 13, 24, 0.62)), " +
      background;
  }

  const markerId = `stage-arrow-${++markerSeq}`;
  const svg = svgNode("svg", {
    class: "stage-edges",
    "aria-hidden": "true",
  });
  const defs = svgNode("defs");
  const marker = svgNode("marker", {
    id: markerId,
    viewBox: "0 0 10 10",
    refX: 9,
    refY: 5,
    markerWidth: 7,
    markerHeight: 7,
    orient: "auto-start-reverse",
  });
  marker.append(
    svgNode("path", { d: "M 0 0 L 10 5 L 0 10 z", class: "stage-arrow" }),
  );
  defs.append(marker);
  svg.append(defs);
  wrap.append(svg);

  const nodeEls = new Map();
  const edgeEls = [];
  const pairs = new Set(
    channels.map((channel) => `${channel.source}\u0000${channel.target}`),
  );
  const focus = options.focusRoles;
  const hasFocus = Boolean(focus && focus.size);

  for (const role of roles) {
    const position = positions[role.id] || { x: 50, y: 50 };
    const interactive = Boolean(options.onRoleClick || options.draggable);
    const node = el(interactive ? "button" : "div", "stage-node");
    if (interactive) node.type = "button";
    node.dataset.roleId = role.id;
    node.style.left = `${position.x}%`;
    node.style.top = `${position.y}%`;
    node.title = `${role.name || role.id}\n${role.id}`;
    node.append(el("strong", "", role.name || role.id));
    node.append(el("small", "", role.id));
    if (hasFocus) {
      node.classList.add(focus.has(role.id) ? "focus" : "dimmed");
    }
    if (options.speaker === role.id) node.classList.add("speaking");
    nodeEls.set(role.id, node);
    wrap.append(node);

    let drag = null;
    let dragEndedAt = 0;
    node.addEventListener("click", (event) => {
      if (Date.now() - dragEndedAt < 250) {
        event.preventDefault();
        event.stopPropagation();
        return;
      }
      options.onRoleClick?.(role.id);
    });
    if (!options.draggable) continue;
    node.addEventListener("pointerdown", (event) => {
      if (event.button !== 0) return;
      drag = {
        pointerId: event.pointerId,
        startX: event.clientX,
        startY: event.clientY,
        moved: false,
      };
      node.setPointerCapture(event.pointerId);
      node.classList.add("dragging");
    });
    node.addEventListener("pointermove", (event) => {
      if (!drag || event.pointerId !== drag.pointerId) return;
      const rect = wrap.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      if (
        !drag.moved &&
        Math.hypot(event.clientX - drag.startX, event.clientY - drag.startY) < 4
      ) {
        return;
      }
      drag.moved = true;
      const x = clamp(
        ((event.clientX - rect.left) / rect.width) * 100,
        4,
        96,
      );
      const y = clamp(
        ((event.clientY - rect.top) / rect.height) * 100,
        6,
        94,
      );
      positions[role.id] = { x: round1(x), y: round1(y) };
      node.style.left = `${positions[role.id].x}%`;
      node.style.top = `${positions[role.id].y}%`;
      draw();
    });
    const finish = (event) => {
      if (!drag || event.pointerId !== drag.pointerId) return;
      const moved = drag.moved;
      drag = null;
      node.classList.remove("dragging");
      if (node.hasPointerCapture(event.pointerId)) {
        node.releasePointerCapture(event.pointerId);
      }
      if (!moved) return;
      dragEndedAt = Date.now();
      options.onMove?.(Object.fromEntries(
        Object.entries(positions).map(([id, item]) => [
          id,
          { x: item.x, y: item.y },
        ]),
      ));
    };
    node.addEventListener("pointerup", finish);
    node.addEventListener("pointercancel", finish);
  }

  for (const channel of channels) {
    const path = svgNode("path", {
      class: "stage-edge",
      "marker-end": `url(#${markerId})`,
    });
    path.dataset.source = channel.source;
    path.dataset.target = channel.target;
    const sourceName = nodeEls.get(channel.source)?.querySelector("strong")
      ?.textContent;
    const targetName = nodeEls.get(channel.target)?.querySelector("strong")
      ?.textContent;
    const title = svgNode("title");
    title.textContent = `${sourceName || channel.source} → ${
      targetName || channel.target
    }`;
    path.append(title);
    if (options.onChannelClick) {
      path.classList.add("interactive");
      path.addEventListener("click", () =>
        options.onChannelClick(channelKey(channel)),
      );
    }
    if (options.speaker && channel.source === options.speaker) {
      path.classList.add("active");
    }
    svg.append(path);
    edgeEls.push({ channel, path });
  }

  function draw() {
    const rect = wrap.getBoundingClientRect();
    const width = rect.width;
    const height = rect.height;
    if (!width || !height) return;
    svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
    for (const { channel, path } of edgeEls) {
      const from = positions[channel.source];
      const to = positions[channel.target];
      if (!from || !to) continue;
      const x1 = (from.x / 100) * width;
      const y1 = (from.y / 100) * height;
      const x2 = (to.x / 100) * width;
      const y2 = (to.y / 100) * height;
      const dx = x2 - x1;
      const dy = y2 - y1;
      const length = Math.hypot(dx, dy);
      if (length < 1) continue;
      const ux = dx / length;
      const uy = dy / length;
      const trimStart = Math.min(32, length * 0.28);
      const trimEnd = Math.min(40, length * 0.32);
      const sx = x1 + ux * trimStart;
      const sy = y1 + uy * trimStart;
      const ex = x2 - ux * trimEnd;
      const ey = y2 - uy * trimEnd;
      let cx = (sx + ex) / 2;
      let cy = (sy + ey) / 2;
      if (pairs.has(`${channel.target}\u0000${channel.source}`)) {
        const bend = 26;
        cx += -uy * bend;
        cy += ux * bend;
      }
      path.setAttribute(
        "d",
        `M ${sx.toFixed(1)} ${sy.toFixed(1)} Q ${cx.toFixed(1)} ${cy.toFixed(
          1,
        )} ${ex.toFixed(1)} ${ey.toFixed(1)}`,
      );
    }
  }

  const observer = new ResizeObserver(draw);
  observer.observe(wrap);
  requestAnimationFrame(draw);
  return wrap;
}
