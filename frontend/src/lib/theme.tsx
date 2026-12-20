"use client";

import { createContext, useCallback, useContext, useEffect, useSyncExternalStore, type ReactNode } from "react";

export type Theme = "dark" | "light";
const KEY = "bf-theme";
const EVENT = "bf-theme-change";

function read(): Theme {
  return window.localStorage.getItem(KEY) === "light" ? "light" : "dark";
}

function subscribe(onChange: () => void): () => void {
  window.addEventListener("storage", onChange);
  window.addEventListener(EVENT, onChange);
  return () => {
    window.removeEventListener("storage", onChange);
    window.removeEventListener(EVENT, onChange);
  };
}

const ThemeContext = createContext<{ theme: Theme; toggle: () => void }>({
  theme: "dark",
  toggle: () => {},
});

/** Dark by default (the design's default); the choice is remembered in this browser. */
export function ThemeProvider({ children }: { children: ReactNode }) {
  const theme = useSyncExternalStore(subscribe, read, () => "dark" as Theme);
  useEffect(() => {
    document.documentElement.style.colorScheme = theme;
  }, [theme]);
  const toggle = useCallback(() => {
    window.localStorage.setItem(KEY, read() === "dark" ? "light" : "dark");
    window.dispatchEvent(new Event(EVENT));
  }, []);
  return (
    <ThemeContext.Provider value={{ theme, toggle }}>
      <div className="bf-root" data-theme={theme} style={{ minHeight: "100vh" }}>
        {children}
      </div>
    </ThemeContext.Provider>
  );
}

export function useTheme() {
  return useContext(ThemeContext);
}
