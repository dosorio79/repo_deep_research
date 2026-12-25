const SESSION_STORAGE_KEY = "repo-deep-research-session-id";

export function getBrowserSessionId(): string | undefined {
  const storage = typeof window === "undefined" ? undefined : window.localStorage;
  const existing = storage?.getItem(SESSION_STORAGE_KEY);
  if (existing) return existing;

  const crypto = globalThis.crypto;
  if (!crypto) return undefined;

  const generated =
    crypto.randomUUID?.() ??
    Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) =>
      byte.toString(16).padStart(2, "0"),
    ).join("");
  storage?.setItem(SESSION_STORAGE_KEY, generated);
  return generated;
}
