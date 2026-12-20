import { describe, expect, it } from "vitest";

import { parseDiff } from "./diff";

const PATCH = `diff --git a/src/invoicing/totals.py b/src/invoicing/totals.py
--- a/src/invoicing/totals.py
+++ b/src/invoicing/totals.py
@@ -8,3 +8,3 @@ def x():
 def subtotal(items):
-    return sum(price + qty)
+    return sum(price * qty)

`;

describe("parseDiff", () => {
  it("parses files, counts and line numbers", () => {
    const [file] = parseDiff(PATCH);
    expect(file?.path).toBe("src/invoicing/totals.py");
    expect([file?.added, file?.removed]).toEqual([1, 1]);
    const del = file?.rows.find((r) => r.kind === "del");
    const add = file?.rows.find((r) => r.kind === "add");
    expect(del).toMatchObject({ old: "9", new: "", text: "    return sum(price + qty)" });
    expect(add).toMatchObject({ old: "", new: "9", text: "    return sum(price * qty)" });
  });

  it("handles a patch without a diff --git header", () => {
    const files = parseDiff("--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n");
    expect(files).toHaveLength(1);
    expect(files[0]?.path).toBe("x.py");
  });

  it("returns nothing for empty input", () => {
    expect(parseDiff("")).toEqual([]);
  });
});
