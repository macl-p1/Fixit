/** Unified diff → rows for the hand-written DiffView (no dependency, plain text only). */

export type DiffRow = {
  old: string;
  new: string;
  sign: " " | "+" | "-" | "";
  text: string;
  kind: "hunk" | "ctx" | "add" | "del";
};

export type DiffFile = { path: string; added: number; removed: number; rows: DiffRow[] };

const HUNK = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/;

function stripPrefix(path: string): string {
  return path.replace(/^[ab]\//, "");
}

export function parseDiff(patch: string | null | undefined): DiffFile[] {
  const files: DiffFile[] = [];
  let file: DiffFile | null = null;
  let oldLine = 0;
  let newLine = 0;
  let inHunk = false;

  for (const line of (patch ?? "").replace(/\r\n/g, "\n").split("\n")) {
    if (line.startsWith("diff --git ")) {
      const match = / b\/(.+)$/.exec(line);
      file = { path: match?.[1] ?? line.slice(11), added: 0, removed: 0, rows: [] };
      files.push(file);
      inHunk = false;
      continue;
    }
    if (!inHunk && line.startsWith("--- ")) {
      if (!file) {
        file = { path: "", added: 0, removed: 0, rows: [] };
        files.push(file);
      }
      continue;
    }
    if (!inHunk && line.startsWith("+++ ")) {
      const path = line.slice(4).trim();
      if (file && path !== "/dev/null") file.path = stripPrefix(path);
      continue;
    }
    const hunk = HUNK.exec(line);
    if (hunk) {
      if (!file) {
        file = { path: "", added: 0, removed: 0, rows: [] };
        files.push(file);
      }
      oldLine = Number(hunk[1]);
      newLine = Number(hunk[2]);
      inHunk = true;
      file.rows.push({ old: "", new: "", sign: "", text: line, kind: "hunk" });
      continue;
    }
    if (!file || !inHunk) continue;
    if (line.startsWith("+")) {
      file.rows.push({ old: "", new: String(newLine++), sign: "+", text: line.slice(1), kind: "add" });
      file.added++;
    } else if (line.startsWith("-")) {
      file.rows.push({ old: String(oldLine++), new: "", sign: "-", text: line.slice(1), kind: "del" });
      file.removed++;
    } else if (line.startsWith(" ")) {
      file.rows.push({ old: String(oldLine++), new: String(newLine++), sign: " ", text: line.slice(1), kind: "ctx" });
    } else if (line.startsWith("\\")) {
      file.rows.push({ old: "", new: "", sign: "", text: line, kind: "hunk" });
    }
  }
  return files.filter((f) => f.rows.length || f.path);
}
