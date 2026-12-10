import type { Theme } from "@quarterdeck/contracts";

export const THEME_KEY = "quarterdeck.theme.v1";
export const THEME_COLORS = { dark: "#05090d", light: "#f7f4ed" } as const;

export type Look = keyof typeof THEME_COLORS;

export const parseTheme = (value: string | null | undefined): Theme | null =>
  value === "system" || value === "light" || value === "dark" ? value : null;

export const lookOf = (theme: Theme, prefersLight: boolean): Look => {
  if (theme === "system") return prefersLight ? "light" : "dark";
  return theme;
};

export const sha256Hex = async (bytes: ArrayBuffer): Promise<string> => {
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
  let hex = "";
  for (const byte of digest) hex += byte.toString(16).padStart(2, "0");
  return hex;
};
