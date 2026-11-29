import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { usePolling } from "../hooks/usePolling";

const options = { initialMs: 100, maxMs: 400, timeoutMs: 2000, factor: 2 };

describe("usePolling", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("backs off and stops when the job is done", async () => {
    let calls = 0;
    const load = vi.fn(async () => ({ status: ++calls >= 3 ? "completed" : "running" }));
    const { result } = renderHook(() => usePolling("job-1", load, (v) => v.status === "completed", options));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(load).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });  // first delay
    expect(load).toHaveBeenCalledTimes(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(199); });  // backoff doubled to 200
    expect(load).toHaveBeenCalledTimes(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(load).toHaveBeenCalledTimes(3);
    expect(result.current.phase).toBe("done");
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(load).toHaveBeenCalledTimes(3);
  });

  it("aborts and stops polling on unmount", async () => {
    const signals: AbortSignal[] = [];
    const load = vi.fn(async (signal: AbortSignal) => { signals.push(signal); return { status: "running" }; });
    const { unmount } = renderHook(() => usePolling("job-2", load, (v) => v.status === "completed", options));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    unmount();
    expect(signals[0].aborted).toBe(true);
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(load).toHaveBeenCalledTimes(1);
  });

  it("gives up after the timeout", async () => {
    const load = vi.fn(async () => ({ status: "running" }));
    const { result } = renderHook(() => usePolling("job-3", load, (v) => v.status === "completed",
      { initialMs: 100, maxMs: 100, timeoutMs: 350 }));
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(result.current.phase).toBe("timeout");
  });
});
