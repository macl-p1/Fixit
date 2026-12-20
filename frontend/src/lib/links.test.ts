import { describe, expect, it } from "vitest";

import { githubRepoUrl, safeGithubUrl, safeNext } from "./links";

describe("safeNext", () => {
  it.each([
    ["/investigations/6", "/investigations/6"],
    ["/settings?github=installed", "/settings?github=installed"],
  ])("keeps relative path %s", (input, out) => expect(safeNext(input)).toBe(out));

  it.each(["https://evil.example", "//evil.example", "/\\evil.example", "javascript:alert(1)", "", null, "/a\nb"])(
    "refuses %s",
    (input) => expect(safeNext(input)).toBe("/"),
  );
});

describe("safeGithubUrl", () => {
  it("allows github.com links", () => {
    expect(safeGithubUrl("https://github.com/acme/demo/pull/2")).toBe("https://github.com/acme/demo/pull/2");
  });
  it.each([
    "http://github.com/acme",
    "https://github.com.evil.example/x",
    "https://evil.example/https://github.com",
    "https://user:pw@github.com/acme",
    "javascript:alert(1)",
    "not a url",
  ])("refuses %s", (url) => expect(safeGithubUrl(url)).toBeNull());

  it("encodes repo names", () => {
    expect(githubRepoUrl("acme/demo repo")).toBe("https://github.com/acme/demo%20repo");
  });
});
