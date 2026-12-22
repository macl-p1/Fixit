import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { Schemas } from "@/lib/api/client";

const save = { mutate: vi.fn(), isPending: false, isSuccess: false, isError: false, error: null as Error | null };
const remove = { mutate: vi.fn(), isPending: false };
const check = { mutate: vi.fn(), isPending: false, variables: undefined as number | undefined };
let listData: Schemas["LLMKeyList"] | undefined;

vi.mock("@/lib/queries", () => ({
  useLLMKeys: () => ({ data: listData, isPending: !listData, isError: false, error: null, refetch: vi.fn() }),
  useSaveLLMKey: () => save,
  useDeleteLLMKey: () => remove,
  useCheckLLMKey: () => check,
}));

const { OpenAIKeyCard } = await import("./OpenAIKeyCard");

const KEY = "sk-proj-" + "Zz9".repeat(15) + "wxyz";

function user(role: "owner" | "developer"): Schemas["User"] {
  return {
    id: 1,
    email: "ana@example.com",
    first_name: "",
    last_name: "",
    created_at: "2026-12-01T00:00:00Z",
    organizations: [{ id: 7, name: "Acme", role }],
  } as Schemas["User"];
}

function key(overrides: Partial<Schemas["LLMKey"]>): Schemas["LLMKey"] {
  return {
    id: 1,
    scope: "personal",
    organization: null,
    display: "sk-…wxyz",
    created_by: "ana@example.com",
    created_at: "2026-12-20T10:00:00Z",
    updated_at: "2026-12-20T10:00:00Z",
    last_checked_at: "2026-12-20T10:00:00Z",
    last_error: "",
    can_manage: true,
    provider: "openai",
    model: "",
    strong_model: "",
    ...overrides,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  save.isError = false;
  save.error = null;
  listData = { keys: [], platform_key_available: true };
});

describe("OpenAIKeyCard", () => {
  it("lists saved keys by their last four characters only, and never pre-fills the input", () => {
    listData = {
      keys: [
        key({}),
        key({ id: 2, scope: "organization", organization: { id: 7, name: "Acme" }, display: "sk-…abcd", can_manage: false }),
      ],
      platform_key_available: true,
    };
    render(<OpenAIKeyCard user={user("developer")} />);
    const list = screen.getByLabelText("Saved keys");
    expect(within(list).getByText("sk-…wxyz")).toBeInTheDocument();
    expect(within(list).getByText("Organization · Acme")).toBeInTheDocument();
    expect(within(list).getByText(/Managed by the organization/)).toBeInTheDocument();
    const input = screen.getByPlaceholderText("sk-…") as HTMLInputElement;
    expect(input.type).toBe("password");
    expect(input.value).toBe("");
    expect(input.autocomplete).toBe("off");
  });

  it("only lets owners and admins choose the organization scope", () => {
    render(<OpenAIKeyCard user={user("developer")} />);
    expect(screen.getByRole("radio", { name: /For an organization/ })).toBeDisabled();
    expect(screen.getByText(/Only an organization's owners and admins/)).toBeInTheDocument();
  });

  it("keeps Save disabled until the input looks like an OpenAI key", () => {
    render(<OpenAIKeyCard user={user("owner")} />);
    const button = screen.getByRole("button", { name: "Save key" });
    const input = screen.getByPlaceholderText("sk-…");
    fireEvent.change(input, { target: { value: "not a key" } });
    expect(button).toBeDisabled();
    expect(screen.getByText(/doesn't look like an OpenAI API key/)).toBeInTheDocument();
    fireEvent.change(input, { target: { value: `  ${KEY}  ` } });
    expect(button).toBeEnabled();
  });

  it("saves an individual key, trimmed", () => {
    render(<OpenAIKeyCard user={user("owner")} />);
    fireEvent.change(screen.getByPlaceholderText("sk-…"), { target: { value: ` ${KEY} ` } });
    fireEvent.click(screen.getByRole("button", { name: "Save key" }));
    expect(save.mutate).toHaveBeenCalledWith({ scope: "personal", api_key: KEY, provider: "openai" }, expect.anything());
  });

  it("saves an organization key for the chosen organization", () => {
    render(<OpenAIKeyCard user={user("owner")} />);
    fireEvent.click(screen.getByRole("radio", { name: /For an organization/ }));
    fireEvent.change(screen.getByPlaceholderText("sk-…"), { target: { value: KEY } });
    fireEvent.click(screen.getByRole("button", { name: "Save key" }));
    expect(save.mutate).toHaveBeenCalledWith(
      { scope: "organization", api_key: KEY, organization: 7, provider: "openai" },
      expect.anything(),
    );
  });

  it("offers Replace when a key of that scope exists, and shows a key's last failure", () => {
    listData = { keys: [key({ last_error: "OpenAI rejected this key (401)." })], platform_key_available: true };
    render(<OpenAIKeyCard user={user("owner")} />);
    expect(screen.getByRole("button", { name: "Replace key" })).toBeInTheDocument();
    expect(screen.getByText("OpenAI rejected this key (401).")).toBeInTheDocument();
  });

  it("shows the API's message when OpenAI rejects a key", () => {
    save.isError = true;
    save.error = new Error("OpenAI rejected this key (401).");
    render(<OpenAIKeyCard user={user("owner")} />);
    expect(screen.getByRole("alert")).toHaveTextContent("OpenAI rejected this key (401).");
  });

  it("warns when the server has no key of its own and none is saved", () => {
    listData = { keys: [], platform_key_available: false };
    render(<OpenAIKeyCard user={user("owner")} />);
    expect(screen.getByText(/no OpenAI key of its own/)).toBeInTheDocument();
  });

  it("asks before removing a key", () => {
    listData = { keys: [key({})], platform_key_available: true };
    render(<OpenAIKeyCard user={user("owner")} />);
    fireEvent.click(screen.getByRole("button", { name: "Remove" }));
    expect(remove.mutate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Remove key" }));
    expect(remove.mutate).toHaveBeenCalledWith(1, expect.anything());
  });

  it("says plainly that free models may keep and train on your code (audit_2 I2)", () => {
    render(<OpenAIKeyCard user={user("owner")} />);
    fireEvent.click(screen.getByRole("radio", { name: "OpenRouter" }));
    expect(screen.getByText(/Free models \(:free\) may log your prompts/)).toBeInTheDocument();
    const model = screen.getByLabelText("OpenRouter model") as HTMLInputElement;
    fireEvent.change(model, { target: { value: "z-ai/glm-5.3" } });
    expect(screen.queryByText(/Free models \(:free\) may log your prompts/)).not.toBeInTheDocument();
  });

  it("lets you choose OpenRouter with a model, and sends both", () => {
    render(<OpenAIKeyCard user={user("owner")} />);
    fireEvent.click(screen.getByRole("radio", { name: "OpenRouter" }));
    const model = screen.getByLabelText("OpenRouter model") as HTMLInputElement;
    expect(model.value).toBe("z-ai/glm-5.3:free");
    const input = screen.getByPlaceholderText("sk-or-…");
    fireEvent.change(input, { target: { value: KEY } });
    expect(screen.getByText(/doesn't look like an OpenRouter API key/)).toBeInTheDocument();
    const orKey = "sk-or-v1-" + "ab12".repeat(16);
    fireEvent.change(input, { target: { value: orKey } });
    fireEvent.click(screen.getByRole("button", { name: "Save key" }));
    expect(save.mutate).toHaveBeenCalledWith(
      { scope: "personal", api_key: orKey, provider: "openrouter", model: "z-ai/glm-5.3:free" },
      expect.anything(),
    );
  });

  it("shows which provider and model a saved key uses", () => {
    listData = {
      keys: [key({ provider: "openrouter", model: "z-ai/glm-5.3:free", display: "sk-or-…ab12" })],
      platform_key_available: true,
    };
    render(<OpenAIKeyCard user={user("owner")} />);
    const list = screen.getByLabelText("Saved keys");
    expect(within(list).getByText("OpenRouter · z-ai/glm-5.3:free")).toBeInTheDocument();
  });

  it("offers NVIDIA with Nemotron 3 Ultra by default", () => {
    render(<OpenAIKeyCard user={user("owner")} />);
    fireEvent.click(screen.getByRole("radio", { name: "NVIDIA" }));
    const model = screen.getByLabelText("NVIDIA model") as HTMLInputElement;
    expect(model.value).toBe("nvidia/nemotron-3-ultra-550b-a55b");
    const input = screen.getByPlaceholderText("nvapi-…");
    const nvKey = "nvapi-" + "Ab3_".repeat(16);
    fireEvent.change(input, { target: { value: nvKey } });
    fireEvent.click(screen.getByRole("button", { name: "Save key" }));
    expect(save.mutate).toHaveBeenCalledWith(
      { scope: "personal", api_key: nvKey, provider: "nvidia", model: "nvidia/nemotron-3-ultra-550b-a55b" },
      expect.anything(),
    );
  });

  it("sends an optional stronger model for diagnosis and patches", () => {
    render(<OpenAIKeyCard user={user("owner")} />);
    fireEvent.change(screen.getByLabelText("Model for diagnosis and patches"), { target: { value: "gpt-5.5" } });
    fireEvent.change(screen.getByPlaceholderText("sk-…"), { target: { value: KEY } });
    fireEvent.click(screen.getByRole("button", { name: "Save key" }));
    expect(save.mutate).toHaveBeenCalledWith(
      { scope: "personal", api_key: KEY, provider: "openai", strong_model: "gpt-5.5" },
      expect.anything(),
    );
  });
});
