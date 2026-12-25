import { Check, ChevronDown } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import type { LogAccount } from "./types";
import "./accountSelect.css";

// “全部”只用于请求列表。统计页始终展示一个具体账号的周期。
const all: LogAccount = { key: "all", alias: "全部账号", plan: null };

function AccountLabel({ account }: { account: LogAccount }) {
  const plan = account.plan?.toLowerCase();
  return <>
    <span className="account-select-name" title={account.alias || undefined}>{account.alias || "账号"}</span>
    {plan && plan !== "unknown" && <span className="account-select-plan" data-plan={plan}>{plan[0].toUpperCase() + plan.slice(1)}</span>}
    {account.key !== "all" && <span className="account-select-suffix">…{account.key.slice(-6)}</span>}
  </>;
}

export function AccountSelect({ label, accounts, value, onChange, includeAll = false }: {
  label: string; accounts: LogAccount[]; value: string; onChange: (key: string) => void; includeAll?: boolean;
}) {
  const options = includeAll ? [all, ...accounts] : accounts;
  const current = options.find((item) => item.key === value) ?? options[0];
  const [focused, setFocused] = useState<string | null>(null);
  const control = useRef<HTMLButtonElement>(null);
  const listId = useId();
  const open = focused !== null;
  // 轮询可能改变排序，键盘高亮和选中值均跟随完整账号键。
  const active = options.find((item) => item.key === focused) ?? current;
  const activeId = active && `${listId}-${active.key}`;

  useEffect(() => {
    if (open && activeId) document.getElementById(activeId)?.scrollIntoView?.({ block: "nearest" });
  }, [open, activeId]);

  useEffect(() => {
    if (!open) return;
    const outside = (event: PointerEvent) => {
      if (!control.current?.parentElement?.contains(event.target as Node)) setFocused(null);
    };
    document.addEventListener("pointerdown", outside);
    return () => document.removeEventListener("pointerdown", outside);
  }, [open]);

  if (!current) return null;
  function choose(key: string) {
    onChange(key);
    setFocused(null);
    control.current?.focus();
  }

  return <div className="account-select">
    <button type="button" ref={control} role="combobox" aria-label={label} aria-expanded={open}
      aria-controls={open ? listId : undefined} aria-activedescendant={open ? activeId : undefined}
      className="account-select-trigger" value={current.key} onBlur={() => setFocused(null)}
      onClick={() => setFocused(open ? null : current.key)}
      onKeyDown={(event) => {
        const index = options.indexOf(active);
        switch (event.key) {
          case "Escape": setFocused(null); break;
          case "Home": setFocused(options[0].key); break;
          case "End": setFocused(options[options.length - 1].key); break;
          case "ArrowDown": setFocused(options[open ? Math.min(index + 1, options.length - 1) : index].key); break;
          case "ArrowUp": setFocused(options[open ? Math.max(index - 1, 0) : index].key); break;
          case "Enter":
          case " ":
            if (open) choose(active.key);
            else setFocused(current.key);
            break;
          default: return;
        }
        event.preventDefault();
      }}>
      <AccountLabel account={current} />
      <ChevronDown size={16} aria-hidden />
    </button>
    {open && <div role="listbox" id={listId} aria-label={label} className="account-select-list"
      onMouseDown={(event) => event.preventDefault()}>
      {options.map((item) => (
        <div key={item.key} id={`${listId}-${item.key}`} role="option" aria-selected={item.key === current.key}
          className="account-select-option" data-active={item.key === active.key}
          onMouseEnter={() => setFocused(item.key)} onClick={() => choose(item.key)}>
          <AccountLabel account={item} />
          <Check size={16} aria-hidden />
        </div>
      ))}
    </div>}
  </div>;
}
