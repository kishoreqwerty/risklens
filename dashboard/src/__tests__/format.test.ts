import { describe, expect, it } from "vitest";
import { formatMoney, formatScore, label, reasonExplanation } from "../format";

describe("money", () => {
  it("uses the API's exact major-unit string with its currency", () => {
    expect(formatMoney({ amount_minor: 100000, amount_major: "1000.00", currency: "USD" })).toBe("USD 1,000.00");
    expect(formatMoney({ amount_minor: 2500, amount_major: "25.00", currency: "USD" })).toBe("USD 25.00");
    expect(formatMoney({ amount_minor: 25, amount_major: "25", currency: "JPY" })).toBe("JPY 25");
    expect(formatMoney({ amount_minor: 1234, amount_major: "1.234", currency: "KWD" })).toBe("KWD 1.234");
  });
  it("never guesses precision for unknown currencies", () => {
    expect(formatMoney({ amount_minor: 1234, amount_major: null, currency: "XYZ" }))
      .toBe("1234 minor units (XYZ; precision not configured)");
  });
});

describe("scores", () => {
  it("shows missing scores as Unavailable, never zero", () => {
    expect(formatScore(null)).toBe("Unavailable");
    expect(formatScore(undefined)).toBe("Unavailable");
    expect(formatScore(0)).toBe("0.0000");
  });
});

describe("labels", () => {
  it("keeps decision, action, status and fraud label distinct", () => {
    expect(label("block")).toBe("Block (simulated)");
    expect(label("simulated_block")).toBe("Simulated block");
    expect(label("closed")).toBe("Closed");
    expect(label("legitimate")).toBe("False positive");
    expect(reasonExplanation("PROVIDER_DISABLED")).toMatch(/No investigation provider/);
    expect(reasonExplanation("LIVE_TOKEN_BUDGET_EXHAUSTED")).toMatch(/budget/);
  });
});
