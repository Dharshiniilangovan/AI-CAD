import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { apiGet, apiGetBinary, apiPost, designMeshUrl } from "./client";
import { isTerminal } from "./status";
import type {
  DesignOut,
  OrchestratorRunIn,
  OrchestratorRunOut,
  OrchestratorRunSummary,
  PlanOut,
  RunStatus,
  TraceOut,
  ValidationRunOut,
  ValidationRunSummary,
  VersionOut,
} from "./types";

export const RUNS_POLL_MS = 5000;
export const RUN_POLL_MS = 2000;
export const RUNS_LIST_LIMIT = 50;
/** The API's largest page for designs and versions. */
export const MAX_PAGE = 200;

export const keys = {
  runs: (status: RunStatus | null) => ["runs", status] as const,
  run: (runId: string) => ["run", runId] as const,
  trace: (runId: string) => ["trace", runId] as const,
  plan: (planId: string) => ["plan", planId] as const,
  designs: ["designs"] as const,
  design: (designId: string) => ["design", designId] as const,
  versions: (designId: string) => ["versions", designId] as const,
  validations: (designId: string, version: number) => ["validations", designId, version] as const,
  validationRun: (id: string) => ["validation-run", id] as const,
  mesh: (designId: string, version: number) => ["mesh", designId, version] as const,
};

export function useRuns(status: RunStatus | null) {
  const query = status === null ? "" : `status=${status}&`;
  return useQuery({
    queryKey: keys.runs(status),
    queryFn: () =>
      apiGet<OrchestratorRunSummary[]>(`/api/v1/orchestrator/runs?${query}limit=${RUNS_LIST_LIMIT}`),
    refetchInterval: RUNS_POLL_MS,
  });
}

/** Polls every RUN_POLL_MS until the run reaches a terminal status, then stops. */
export function useRun(runId: string) {
  return useQuery({
    queryKey: keys.run(runId),
    queryFn: () => apiGet<OrchestratorRunOut>(`/api/v1/orchestrator/runs/${runId}`),
    refetchInterval: (query) => {
      const data = query.state.data;
      return data !== undefined && isTerminal(data.status) ? false : RUN_POLL_MS;
    },
  });
}

/** D9: loaded only when the trace panel is open; refreshed while the run is still going. */
export function useTrace(runId: string, open: boolean, runFinished: boolean) {
  return useQuery({
    queryKey: keys.trace(runId),
    queryFn: () => apiGet<TraceOut>(`/api/v1/runs/${runId}/trace`),
    enabled: open,
    refetchInterval: open && !runFinished ? RUN_POLL_MS : false,
  });
}

/** G2: the requirements are only in the stored plan. */
export function usePlan(planId: string | null) {
  return useQuery({
    queryKey: keys.plan(planId ?? ""),
    queryFn: () => apiGet<PlanOut>(`/api/v1/plans/${planId ?? ""}`),
    enabled: planId !== null,
    staleTime: Infinity,
  });
}

export function useDesigns() {
  return useQuery({
    queryKey: keys.designs,
    queryFn: () => apiGet<DesignOut[]>(`/api/v1/designs?limit=${MAX_PAGE}`),
  });
}

export function useDesign(designId: string) {
  return useQuery({
    queryKey: keys.design(designId),
    queryFn: () => apiGet<DesignOut>(`/api/v1/designs/${designId}`),
  });
}

/** G4: the API lists versions oldest first; ask for the newest page and sort newest first. */
export function versionsPath(designId: string, versionCount: number): string {
  const offset = Math.max(0, versionCount - MAX_PAGE);
  return `/api/v1/designs/${designId}/versions?limit=${MAX_PAGE}&offset=${offset}`;
}

export function useVersions(design: DesignOut | undefined) {
  return useQuery({
    queryKey: keys.versions(design?.id ?? ""),
    queryFn: async () => {
      if (design === undefined) return [];
      const rows = await apiGet<VersionOut[]>(versionsPath(design.id, design.version_count));
      return [...rows].sort((a, b) => b.version - a.version);
    },
    enabled: design !== undefined,
  });
}

export function useValidations(designId: string, version: number | null) {
  return useQuery({
    queryKey: keys.validations(designId, version ?? 0),
    queryFn: () =>
      apiGet<ValidationRunSummary[]>(
        `/api/v1/designs/${designId}/versions/${version ?? 0}/validations?limit=${MAX_PAGE}`,
      ),
    enabled: version !== null,
  });
}

/** G3: pass/fail/flag counts come from the validation run itself. */
export function useValidationRun(id: string | null) {
  return useQuery({
    queryKey: keys.validationRun(id ?? ""),
    queryFn: () => apiGet<ValidationRunOut>(`/api/v1/validation-runs/${id ?? ""}`),
    enabled: id !== null,
    staleTime: Infinity,
  });
}

export function useSubmitRun() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (body: OrchestratorRunIn) => apiPost<OrchestratorRunOut>("/api/v1/orchestrator/runs", body),
    onSuccess: (run) => {
      client.setQueryData(keys.run(run.run_id), run);
      void client.invalidateQueries({ queryKey: ["runs"] });
    },
  });
}

export function useResumeRun() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (runId: string) => apiPost<OrchestratorRunOut>(`/api/v1/orchestrator/runs/${runId}/resume`),
    onSuccess: (run) => {
      client.setQueryData(keys.run(run.run_id), run);
      if (run.resumed_from_run_id !== null) {
        void client.invalidateQueries({ queryKey: keys.run(run.resumed_from_run_id) });
      }
      void client.invalidateQueries({ queryKey: ["runs"] });
    },
  });
}

export function useValidate(designId: string, version: number) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: () =>
      apiPost<ValidationRunOut>(`/api/v1/designs/${designId}/versions/${version}/validate`),
    onSuccess: (run) => {
      client.setQueryData(keys.validationRun(run.id), run);
      void client.invalidateQueries({ queryKey: keys.validations(designId, version) });
    },
  });
}

/** The version's mesh for the 3D viewer. A version never changes, so it is never refetched. */
export function useMesh(designId: string, version: number, enabled: boolean) {
  return useQuery({
    queryKey: keys.mesh(designId, version),
    queryFn: () => apiGetBinary(designMeshUrl(designId, version)),
    enabled,
    staleTime: Infinity,
  });
}
