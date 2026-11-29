import { useCallback, useEffect, useRef, useState } from "react";

export interface AsyncState<T> {
  data: T | null;
  error: unknown;
  /** True until the current request settles (also during a reload, while `data` keeps the previous value). */
  loading: boolean;
  reload: () => void;
  /** Replace the loaded value locally (for example after a successful POST). */
  setData: (value: T) => void;
}

/**
 * Load data for `key`, aborting the previous request when the key changes or the component
 * unmounts. State is only set from async callbacks; "loading" is derived from whether the
 * stored result belongs to the current key, so nothing is reset synchronously in an effect.
 * A reload of the same key keeps showing the previous data until the new result arrives, so
 * refreshing a page does not unmount its content.
 */
export function useAsync<T>(key: string, load: (signal: AbortSignal) => Promise<T>): AsyncState<T> {
  const [nonce, setNonce] = useState(0);
  const fullKey = `${key}#${nonce}`;
  const [state, setState] = useState<{ key: string; data?: T; error?: unknown }>({ key: "" });
  const loadRef = useRef(load);
  useEffect(() => {
    loadRef.current = load;
  });
  useEffect(() => {
    const controller = new AbortController();
    loadRef.current(controller.signal).then(
      (data) => setState({ key: fullKey, data }),
      (error: Error) => {
        if (error.name !== "AbortError") setState({ key: fullKey, error });
      },
    );
    return () => controller.abort();
  }, [fullKey]);
  const current = state.key === fullKey;
  const sameKey = current || state.key.startsWith(`${key}#`);
  const reload = useCallback(() => setNonce((n) => n + 1), []);
  const setData = useCallback((value: T) => setState({ key: fullKey, data: value }), [fullKey]);
  return { data: sameKey ? (state.data ?? null) : null, error: current ? (state.error ?? null) : null,
           loading: !current, reload, setData };
}
