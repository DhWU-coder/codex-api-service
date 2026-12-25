import { useEffect, useEffectEvent, useRef, useState } from "react";

// 进入视图、恢复可见和手动操作均立即刷新。慢请求未完成时跳过定时触发。
export function useVisibleRefresh<T>(
  active: boolean,
  interval: number,
  load: (signal: AbortSignal) => Promise<T>,
  apply: (data: T) => void
) {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [updatedAt, setUpdatedAt] = useState("");
  const manual = useRef<() => void>(() => {});
  // 应用结果时使用最新筛选和滚动位置，更改这些状态无需重建轮询。
  const onResult = useEffectEvent(apply);

  useEffect(() => {
    if (!active) return;
    let current: AbortController | undefined;
    let timer: number | undefined;

    async function run(silent: boolean) {
      if (document.hidden || current) return;
      const controller = new AbortController();
      current = controller;
      if (!silent) setLoading(true);
      try {
        const data = await load(controller.signal);
        if (controller.signal.aborted) return;
        onResult(data);
        setUpdatedAt(new Date().toISOString());
        setError("");
      } catch (cause) {
        // 失败只显示提示，保留上一次成功的数据与时间。
        if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : "刷新失败");
      } finally {
        if (current === controller) {
          current = undefined;
          if (!silent) setLoading(false);
        }
      }
    }

    function stop() {
      window.clearInterval(timer);
      current?.abort();
      current = undefined;
    }

    function syncVisibility() {
      stop();
      setLoading(false);
      if (document.hidden) return;
      void run(false);
      timer = window.setInterval(() => void run(true), interval);
    }

    manual.current = () => {
      // 手动刷新优先于后台读取，旧请求即使迟到也不会覆盖结果。
      current?.abort();
      current = undefined;
      void run(false);
    };
    syncVisibility();
    document.addEventListener("visibilitychange", syncVisibility);
    return () => {
      document.removeEventListener("visibilitychange", syncVisibility);
      manual.current = () => {};
      stop();
    };
  }, [active, interval, load]);

  return { loading, error, updatedAt, refresh: () => manual.current() };
}
