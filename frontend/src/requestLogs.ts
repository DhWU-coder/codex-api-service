import type { RequestLogItem } from "./types";

// 账号改名后仍按同一个键筛选，只有别名的旧记录单独分组，避免误归到同名账号。
export function logAccountId(item: RequestLogItem): string {
  const key = item.account_key?.trim();
  if (key) return `key:${key}`;
  const alias = item.account_alias?.trim();
  return alias ? `alias:${alias}` : "missing";
}

// 日志按新到旧返回。使用最近的非空别名，重名时用标识尾号区分。
export function logAccountOptions(logs: RequestLogItem[]) {
  const accounts = new Map<string, RequestLogItem>();
  for (const item of logs) {
    const id = logAccountId(item);
    if (!accounts.get(id)?.account_alias?.trim()) accounts.set(id, item);
  }
  const counts = new Map<string, number>();
  for (const item of accounts.values()) {
    const alias = item.account_alias?.trim();
    if (alias) counts.set(alias, (counts.get(alias) || 0) + 1);
  }
  return Array.from(accounts, ([id, item]) => {
    const alias = item.account_alias?.trim();
    const suffix = item.account_key?.trim().slice(-6);
    if (!alias) return { id, label: suffix ? `账号 ${suffix}` : "未记录账号" };
    return { id, label: counts.get(alias) === 1 ? alias : `${alias}（${suffix || "仅别名"}）` };
  });
}

// 日期和时间都取浏览器本地值，避免跨午夜时混用 UTC 日期和本地时间。
export function formatLogTimestamp(timestamp: string): string {
  const date = new Date(timestamp);
  if (Number.isNaN(date.getTime())) return "-";
  const pad = (value: number) => String(value).padStart(2, "0");
  const day = `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
  return `${day} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}
