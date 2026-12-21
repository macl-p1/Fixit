"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, ApiError, ensureCsrf, unwrap, type Schemas } from "./api/client";
import { isFinal } from "./status";

export const LIST_POLL_MS = 10_000;
export const LIVE_POLL_MS = 3_000;

export const keys = {
  me: ["me"] as const,
  dashboard: ["dashboard"] as const,
  investigations: (params: Record<string, unknown>) => ["investigations", params] as const,
  investigation: (id: number) => ["investigation", id] as const,
  logs: (id: number) => ["investigation", id, "logs"] as const,
  repositories: ["repositories"] as const,
  repository: (id: number) => ["repository", id] as const,
  installations: ["installations"] as const,
  available: (id: number) => ["installations", id, "repositories"] as const,
  llmKeys: ["llm-keys"] as const,
};

/** No retries on auth/permission/not-found errors: those are answers, not glitches. */
function retry(count: number, error: Error): boolean {
  if (error instanceof ApiError && error.status >= 400 && error.status < 500) return false;
  return count < 2;
}

export function useMe() {
  return useQuery({
    queryKey: keys.me,
    queryFn: () => unwrap(api.GET("/api/auth/me/")),
    retry,
    staleTime: 60_000,
  });
}

export function useDashboard() {
  return useQuery({
    queryKey: keys.dashboard,
    queryFn: () => unwrap(api.GET("/api/dashboard/")),
    refetchInterval: (query) => (query.state.status === "error" ? false : LIST_POLL_MS),
    retry,
  });
}

export function useInvestigations(params: { repository?: number; page_size?: number }) {
  return useQuery({
    queryKey: keys.investigations(params),
    queryFn: () => unwrap(api.GET("/api/investigations/", { params: { query: params } })),
    refetchInterval: (query) => (query.state.status === "error" ? false : LIST_POLL_MS),
    retry,
  });
}

/** Polls every 3 s while the agent works; stops at a final status. */
export function useInvestigation(id: number) {
  return useQuery({
    queryKey: keys.investigation(id),
    queryFn: () =>
      unwrap(api.GET("/api/investigations/{id}/", { params: { path: { id } } })),
    // Stop at a final status, and never keep polling something that errored (404, 403).
    refetchInterval: (query) =>
      query.state.status === "error" || isFinal(query.state.data?.status) ? false : LIVE_POLL_MS,
    retry,
  });
}

/** Logs + agent steps. The log body can be large, so it refreshes at half the detail rate. */
export function useInvestigationLogs(id: number, opts: { enabled: boolean; live: boolean }) {
  return useQuery({
    queryKey: keys.logs(id),
    queryFn: () =>
      unwrap(api.GET("/api/investigations/{id}/logs/", { params: { path: { id } } })),
    enabled: opts.enabled,
    refetchInterval: opts.live ? LIVE_POLL_MS * 2 : false,
    retry,
  });
}

export function useRepositories() {
  return useQuery({
    queryKey: keys.repositories,
    queryFn: () => unwrap(api.GET("/api/repositories/", { params: { query: { page_size: 100 } } })),
    refetchInterval: (query) => (query.state.status === "error" ? false : LIST_POLL_MS),
    retry,
  });
}

export function useRepository(id: number) {
  return useQuery({
    queryKey: keys.repository(id),
    queryFn: () => unwrap(api.GET("/api/repositories/{id}/", { params: { path: { id } } })),
    refetchInterval: (query) => (query.state.status === "error" ? false : LIST_POLL_MS),
    retry,
  });
}

export function useInstallations() {
  return useQuery({
    queryKey: keys.installations,
    queryFn: () => unwrap(api.GET("/api/github/installations/")),
    retry,
  });
}

export function useAvailableRepositories(installationId: number, enabled: boolean) {
  return useQuery({
    queryKey: keys.available(installationId),
    queryFn: () =>
      unwrap(
        api.GET("/api/github/installations/{id}/repositories/", {
          params: { path: { id: installationId } },
        }),
      ),
    enabled,
    retry,
  });
}

export function useLLMKeys() {
  return useQuery({
    queryKey: keys.llmKeys,
    queryFn: () => unwrap(api.GET("/api/llm-keys/")),
    retry,
  });
}

// -- mutations ------------------------------------------------------------------------------

export function useLogin() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (body: { email: string; password: string }) => {
      await ensureCsrf();
      return unwrap(api.POST("/api/auth/login/", { body }));
    },
    onSuccess: (user) => qc.setQueryData(keys.me, user),
  });
}

export function useRegister() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (body: Schemas["Register"]) => {
      await ensureCsrf();
      return unwrap(api.POST("/api/auth/register/", { body }));
    },
    onSuccess: (user) => qc.setQueryData(keys.me, user),
  });
}

export function useLogout() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async () => {
      await ensureCsrf();
      const { response } = await api.POST("/api/auth/logout/");
      if (!response.ok && response.status !== 403) throw new ApiError(response.status, null);
    },
    onSettled: () => qc.clear(),
  });
}

export function useUpdateMe() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (body: { first_name: string; last_name: string }) => {
      await ensureCsrf();
      return unwrap(api.PATCH("/api/auth/me/", { body }));
    },
    onSuccess: (user) => qc.setQueryData(keys.me, user),
  });
}

export function useRetry(id: number) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async () => {
      await ensureCsrf();
      return unwrap(api.POST("/api/investigations/{id}/retry/", { params: { path: { id } } }));
    },
    onSuccess: (inv) => {
      qc.setQueryData(keys.investigation(id), inv);
      void qc.invalidateQueries({ queryKey: keys.logs(id) });
      void qc.invalidateQueries({ queryKey: ["investigations"] });
      void qc.invalidateQueries({ queryKey: keys.dashboard });
    },
  });
}

export function useConnect(installationId: number) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (githubRepositoryId: number) => {
      await ensureCsrf();
      return unwrap(
        api.POST("/api/repositories/connect/", {
          body: { installation: installationId, github_repository_id: githubRepositoryId },
        }),
      );
    },
    onSettled: () => {
      void qc.invalidateQueries({ queryKey: keys.available(installationId) });
      void qc.invalidateQueries({ queryKey: keys.repositories });
      void qc.invalidateQueries({ queryKey: keys.dashboard });
    },
  });
}

export function useDisconnect() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (repositoryId: number) => {
      await ensureCsrf();
      const { response, error } = await api.DELETE("/api/repositories/{id}/", {
        params: { path: { id: repositoryId } },
      });
      if (!response.ok) throw new ApiError(response.status, error ?? null);
    },
    onSettled: () => {
      void qc.invalidateQueries({ queryKey: ["installations"] });
      void qc.invalidateQueries({ queryKey: keys.repositories });
      void qc.invalidateQueries({ queryKey: keys.dashboard });
    },
  });
}

export function usePullRequest(id: number | undefined) {
  return useQuery({
    queryKey: ["pull-request", id],
    queryFn: () => unwrap(api.GET("/api/pull-requests/{id}/", { params: { path: { id: id ?? 0 } } })),
    enabled: id !== undefined,
    retry,
  });
}

// -- bring-your-own OpenAI keys (write-only: the API never returns a key) ----------------------

export function useSaveLLMKey() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (body: Schemas["SaveKey"]) => {
      await ensureCsrf();
      return unwrap(api.POST("/api/llm-keys/", { body }));
    },
    onSettled: () => void qc.invalidateQueries({ queryKey: keys.llmKeys }),
  });
}

export function useDeleteLLMKey() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (id: number) => {
      await ensureCsrf();
      const { response } = await api.DELETE("/api/llm-keys/{id}/", { params: { path: { id } } });
      if (!response.ok) throw new ApiError(response.status, null);
    },
    onSettled: () => void qc.invalidateQueries({ queryKey: keys.llmKeys }),
  });
}

export function useCheckLLMKey() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (id: number) => {
      await ensureCsrf();
      return unwrap(api.POST("/api/llm-keys/{id}/check/", { params: { path: { id } } }));
    },
    onSettled: () => void qc.invalidateQueries({ queryKey: keys.llmKeys }),
  });
}
