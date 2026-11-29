import { act, renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { useAsync } from "../hooks/useAsync";

describe("useAsync", () => {
  it("keeps the previous data during a reload of the same key", async () => {
    let n = 0;
    let release: () => void = () => {};
    const { result } = renderHook(() => useAsync("k", () => {
      n += 1;
      const value = n;
      return value === 1 ? Promise.resolve(value) : new Promise<number>((resolve) => { release = () => resolve(value); });
    }));
    await waitFor(() => expect(result.current.data).toBe(1));
    act(() => result.current.reload());
    expect(result.current.loading).toBe(true);
    expect(result.current.data).toBe(1);  // still shown, so the page stays mounted
    await act(async () => release());
    await waitFor(() => expect(result.current.data).toBe(2));
    expect(result.current.loading).toBe(false);
  });

  it("does not show another key's data", async () => {
    const { result, rerender } = renderHook(({ k }) => useAsync(k, () => new Promise<string>(() => {})), {
      initialProps: { k: "a" } });
    rerender({ k: "b" });
    expect(result.current.data).toBeNull();
    expect(result.current.loading).toBe(true);
  });
});
