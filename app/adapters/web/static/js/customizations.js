/**
 * Customizations Token 预算监控与明细面板。
 */

import { request } from "./auth.js";
import { actions, elements } from "./state.js";
import { formatPercent, node } from "./utils.js";

const customizationCategoryColors = {
  memory: "#7c5ce6",
  rules: "#f59e0b",
  skills: "#3b82f6",
  builtin_tools: "#10b981",
  mcp_tools: "#22c55e",
};

const customizationStatusLabels = {
  included: "已注入",
  lazy: "按需懒加载",
  demoted_to_pointer: "路径指针",
  excluded: "已排除",
};

const expandedCustomizationCategories = new Set();

export function renderCustomizationsReport(report) {
  const used = Number(report.used_tokens || 0);
  const budget = Math.max(1, Number(report.budget_tokens || 20000));
  const pctText = formatPercent(report.usage_ratio ?? used / budget);
  elements["customizations-total"].textContent = `${used.toLocaleString()} / ${budget.toLocaleString()} tokens (${pctText})`;

  const bar = elements["customizations-bar"];
  bar.setAttribute("aria-valuenow", String(Math.min(100, Math.round((used / budget) * 100))));
  const segments = [];
  for (const cat of report.categories || []) {
    if (!cat.tokens) continue;
    const seg = node("span", "custom-progress-seg");
    seg.style.width = `${Math.min(100, Math.max(0.6, (cat.tokens / budget) * 100))}%`;
    seg.style.background = customizationCategoryColors[cat.category] || "#5d43b6";
    seg.title = `${cat.label}: ${cat.tokens.toLocaleString()} tokens (${formatPercent(cat.ratio)})`;
    segments.push(seg);
  }
  bar.replaceChildren(...segments);

  const alerts = elements["customizations-alerts"];
  const alertPills = [];
  if (report.lazy_count > 0) {
    alertPills.push(node("span", "custom-alert-pill lazy", `按需懒加载：${report.lazy_count} 项`));
  }
  if (report.demoted_count > 0) {
    alertPills.push(node("span", "custom-alert-pill demoted", `已降级为路径指针：${report.demoted_count} 项`));
  }
  if (report.excluded_count > 0) {
    alertPills.push(node("span", "custom-alert-pill excluded", `超预算自动排除：${report.excluded_count} 项`));
  }
  alerts.hidden = alertPills.length === 0;
  alerts.replaceChildren(...alertPills);

  const container = elements["customizations-categories"];
  const blocks = (report.categories || []).map((cat) => {
    const block = node("div", "custom-cat-block");
    const row = node("div", "custom-cat-row");
    const meta = node("div", "custom-cat-meta");
    const dot = node("span", "custom-cat-dot");
    dot.style.background = customizationCategoryColors[cat.category] || "#5d43b6";
    meta.append(
      dot,
      node("span", "custom-cat-name", cat.label),
      node("span", "custom-cat-stats", `(${Number(cat.tokens || 0).toLocaleString()} tokens) ${formatPercent(cat.ratio)}`),
    );

    const toggle = node("button", "custom-toggle-btn");
    toggle.type = "button";
    const isExpanded = expandedCustomizationCategories.has(cat.category);
    if (!cat.items || cat.items.length === 0) {
      toggle.textContent = "暂无项目";
      toggle.disabled = true;
    } else {
      const noun = cat.items.length === 1 ? "1 项" : `${cat.items.length} 项`;
      toggle.textContent = isExpanded ? `收起明细（${noun}）` : `展开明细（${noun}）`;
      toggle.setAttribute("aria-expanded", String(isExpanded));
      toggle.addEventListener("click", () => {
        if (expandedCustomizationCategories.has(cat.category)) {
          expandedCustomizationCategories.delete(cat.category);
        } else {
          expandedCustomizationCategories.add(cat.category);
        }
        renderCustomizationsReport(report);
      });
    }
    row.append(meta, toggle);
    block.append(row);

    if (isExpanded && cat.items && cat.items.length > 0) {
      const list = node("div", "custom-breakdown-list");
      for (const item of cat.items) {
        const itemEl = node("div", "custom-item-row");
        const top = node("div", "custom-item-top");
        const right = node("div", "custom-item-right");
        const badge = node(
          "span",
          `custom-status-badge ${item.status}`,
          customizationStatusLabels[item.status] || item.status,
        );
        const tokenLabel = item.status === "included"
          ? `${item.tokens.toLocaleString()} tokens (${formatPercent(item.ratio)})`
          : `原 ${item.original_tokens.toLocaleString()} → ${item.tokens.toLocaleString()} tokens`;
        right.append(badge, node("span", "", tokenLabel));
        top.append(node("span", "custom-item-name", item.name), right);
        itemEl.append(top);

        const subParts = [];
        if (item.source_path) subParts.push(item.source_path);
        if (item.reason) subParts.push(item.reason);
        else if (item.description) subParts.push(item.description);
        if (subParts.length) {
          itemEl.append(node("div", "custom-item-sub", subParts.join(" · ")));
        }
        list.append(itemEl);
      }
      block.append(list);
    }
    return block;
  });
  container.replaceChildren(...blocks);
}

export async function loadCustomizationsUsage() {
  elements["customizations-error"].hidden = true;
  elements["customizations-total"].textContent = "正在计算…";
  try {
    const report = await request("/api/customizations/usage");
    for (const cat of report.categories || []) {
      if (cat.demoted_count > 0 || cat.excluded_count > 0) {
        expandedCustomizationCategories.add(cat.category);
      }
    }
    renderCustomizationsReport(report);
  } catch (error) {
    elements["customizations-total"].textContent = "读取失败";
    elements["customizations-error"].textContent = error.message || "无法获取 Customizations 用量。";
    elements["customizations-error"].hidden = false;
  }
}

export function bindCustomizationsEvents() {
  elements["open-customizations"]?.addEventListener("click", () => {
    actions.setPickerPanel();
    actions.setContextPopover(false);
    elements["customizations-dialog"].showModal();
    void loadCustomizationsUsage();
  });
  elements["refresh-customizations"]?.addEventListener("click", () => void loadCustomizationsUsage());
  elements["close-customizations"]?.addEventListener("click", () => elements["customizations-dialog"].close());
}
