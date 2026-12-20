"use client";

import { useEffect, useState } from "react";

/** Re-renders every `ms` so "updated Xs ago" and live clocks keep moving. */
export function useNow(ms = 1000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now()), ms);
    return () => window.clearInterval(id);
  }, [ms]);
  return now;
}
