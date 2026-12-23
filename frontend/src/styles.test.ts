import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { describe, expect, it } from "vitest";

// 读取真实 CSS 文件，避免主题变量被无意改回绿色系后测试仍然通过。
const styles = readFileSync(resolve(__dirname, "styles.css"), "utf-8");

describe("console visual theme", () => {
  it("uses a cool tech accent palette instead of the old green-dominant palette", () => {
    // 主按钮和看板图标应使用电蓝，表达科技控制台的主视觉。
    expect(styles).toContain("--primary-bg: #4f8cff");

    // Token 输出和推理使用蓝紫色，和主强调色形成冷色科技感。
    expect(styles).toContain("--token-output: #7aa7ff");
    expect(styles).toContain("--token-reasoning: #b26cff");

    // 亮色模式侧栏也应跟随浅色主题，避免左右两栏主题割裂。
    expect(styles).toContain("--sidebar-bg: #f8fbff");

    // 深色模式仍保留深空黑，而不是墨绿色。
    expect(styles).toContain(':root[data-theme="dark"]');
    expect(styles).toContain("--sidebar-bg: #080d16");
  });

  it("defines a right-side request detail drawer", () => {
    // 请求详情必须脱离虚拟表格定位，并通过右侧进入动画表达层级。
    expect(styles).toContain(".request-log-drawer-backdrop");
    expect(styles).toContain(".request-log-drawer");
    expect(styles).toContain("@keyframes request-log-drawer-in");
    expect(styles).not.toContain(".virtual-log-item .log-detail");
  });

  it("让日志日期和时间保持在同一行", () => {
    // 时间列的完整日期不能因屏幕变窄而换行，表格自身可以水平滚动。
    expect(styles).toMatch(/\.log-timestamp\s*\{[^}]*white-space:\s*nowrap/);
    expect(styles).toMatch(/\.virtual-log-table\s*\{[^}]*overflow:\s*auto/);
  });

  it("让日志表格占满剩余高度，不随记录总量撑高面板", () => {
    // 使用明确的零基准，避免高度上限或百分比基准将滚动交给整个页面。
    const table = styles.match(/\.virtual-log-table\s*\{([^}]*)\}/)?.[1];
    expect(table).toMatch(/flex:\s*1 1 0;/);
    expect(table).not.toMatch(/(?:^|\s)(?:max-)?height:/);
  });
});
