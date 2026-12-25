import { afterEach, describe, expect, it, vi } from "vitest";
import { getBrowserSessionId } from "./session-id";

describe("getBrowserSessionId", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    window.localStorage.clear();
  });

  it("reuses the persisted browser session id", () => {
    window.localStorage.setItem("repo-deep-research-session-id", "browser-session");

    expect(getBrowserSessionId()).toBe("browser-session");
  });

  it("creates and persists a new browser session id", () => {
    const sessionId = getBrowserSessionId();

    expect(sessionId).toMatch(/^[0-9a-f-]{36}$/);
    expect(window.localStorage.getItem("repo-deep-research-session-id")).toBe(sessionId);
  });

  it("uses secure random bytes when randomUUID is unavailable", () => {
    const getRandomValues = vi.fn((bytes: Uint8Array) => bytes.fill(42));
    vi.stubGlobal("crypto", { getRandomValues });

    expect(getBrowserSessionId()).toBe("2a".repeat(16));
    expect(getRandomValues).toHaveBeenCalledOnce();
    expect(window.localStorage.getItem("repo-deep-research-session-id")).toBe("2a".repeat(16));
  });

  it("omits a new session id when Web Crypto is unavailable", () => {
    vi.stubGlobal("crypto", undefined);

    expect(getBrowserSessionId()).toBeUndefined();
    expect(window.localStorage.getItem("repo-deep-research-session-id")).toBeNull();
  });

  it("does not require window during server rendering", () => {
    vi.stubGlobal("window", undefined);

    expect(getBrowserSessionId()).toMatch(/^[0-9a-f-]{36}$/);
  });
});
