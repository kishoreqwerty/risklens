import { useEffect, useRef, useState } from "react";

export interface PollOptions {
  initialMs: number;
  maxMs: number;
  timeoutMs: number;
  factor?: number;
}

export type PollState<T> =
  | { phase: "idle" }
  | { phase: "polling"; value: T | null; attempts: number }
  | { phase: "done"; value: T }
  | { phase: "timeout"; value: T | null }
  | { phase: "error"; error: Error; value: T | null };

/**
 * Bounded polling with exponential backoff. Polls `load` until `isDone(value)` or the timeout,
 * aborting any request in flight and clearing timers on unmount or when `key` changes.
 * A failed request is retried with backoff; three consecutive failures stop polling.
 */
export function usePolling<T>(key: string | null, load: (signal: AbortSignal) => Promise<T>,
                              isDone: (value: T) => boolean, options: PollOptions): PollState<T> {
  const [state, setState] = useState<{ key: string | null; poll: PollState<T> }>({ key: null, poll: { phase: "idle" } });
  const loadRef = useRef(load);
  const doneRef = useRef(isDone);
  useEffect(() => {
    loadRef.current = load;
    doneRef.current = isDone;
  });

  useEffect(() => {
    if (!key) return;
    const controller = new AbortController();
    const started = Date.now();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let delay = options.initialMs;
    let attempts = 0;
    let failures = 0;
    let last: T | null = null;
    const set = (poll: PollState<T>) => setState({ key, poll });

    const tick = async () => {
      attempts += 1;
      try {
        const value = await loadRef.current(controller.signal);
        if (controller.signal.aborted) return;
        last = value;
        failures = 0;
        if (doneRef.current(value)) {
          set({ phase: "done", value });
          return;
        }
        set({ phase: "polling", value, attempts });
      } catch (error) {
        if (controller.signal.aborted) return;
        failures += 1;
        if (failures >= 3) {
          set({ phase: "error", error: error as Error, value: last });
          return;
        }
      }
      if (Date.now() - started + delay > options.timeoutMs) {
        set({ phase: "timeout", value: last });
        return;
      }
      timer = setTimeout(tick, delay);
      delay = Math.min(options.maxMs, Math.round(delay * (options.factor ?? 1.6)));
    };
    void tick();
    return () => {
      controller.abort();
      if (timer) clearTimeout(timer);
    };
  }, [key, options.initialMs, options.maxMs, options.timeoutMs, options.factor]);

  if (!key) return { phase: "idle" };
  return state.key === key ? state.poll : { phase: "polling", value: null, attempts: 0 };
}
