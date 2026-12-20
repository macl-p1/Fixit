import { afterEach, describe, expect, it } from "vitest";

import { csrfMiddleware, errorMessage } from "./client";

type OnRequest = NonNullable<typeof csrfMiddleware.onRequest>;

async function run(method: string): Promise<Request> {
  const request = new Request("http://localhost/api/x/", { method });
  const result = await (csrfMiddleware.onRequest as OnRequest)({
    request,
    schemaPath: "/api/x/",
    params: {},
    options: {} as never,
    id: "1",
  });
  return result as Request;
}

describe("csrfMiddleware", () => {
  afterEach(() => {
    document.cookie = "csrftoken=; expires=Thu, 01 Jan 1970 00:00:00 GMT";
  });

  it.each(["POST", "PATCH", "PUT", "DELETE"])("sends X-CSRFToken on %s", async (method) => {
    document.cookie = "csrftoken=tok123";
    expect((await run(method)).headers.get("X-CSRFToken")).toBe("tok123");
  });

  it("does not send it on GET", async () => {
    document.cookie = "csrftoken=tok123";
    expect((await run("GET")).headers.get("X-CSRFToken")).toBeNull();
  });
});

describe("errorMessage", () => {
  it("reads DRF detail and field errors", () => {
    expect(errorMessage({ detail: "Nope" })).toBe("Nope");
    expect(errorMessage({ email: ["Taken"] })).toBe("Taken");
    expect(errorMessage(null)).toBeNull();
  });
});
