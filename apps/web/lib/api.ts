import type {
  AnalysisJob,
  AnalysisProfile,
  Asset,
  AssetPlaybackStatus,
  Candidate,
  CandidateList,
  ExportArtifact,
  ExportFormat,
  Project,
  ProjectDetail,
  ProjectPurpose,
  ReviewStatus,
  TimelineOrderUpdateResponse,
} from "./types";

const API_BASE = process.env.NEXT_PUBLIC_API_BASE_URL ?? "http://127.0.0.1:8000";

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    cache: "no-store",
    ...init,
    headers: {
      ...(init?.headers ?? {}),
    },
  });

  if (!response.ok) {
    let message = `${response.status} ${response.statusText}`;
    try {
      const body = await response.json();
      if (body?.detail) {
        message = body.detail;
      }
    } catch {
      // Keep fallback message.
    }
    throw new Error(message);
  }

  return (await response.json()) as T;
}

export const api = {
  baseUrl: API_BASE,
  listProjects: () => request<Project[]>("/v1/projects"),
  createProject: (name: string, purpose: ProjectPurpose) =>
    request<Project>("/v1/projects", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, purpose }),
    }),
  deleteProject: async (projectId: string) => {
    const response = await fetch(`${API_BASE}/v1/projects/${projectId}`, {
      method: "DELETE",
    });
    if (!response.ok) {
      const err = await response.json().catch(() => ({}));
      throw new Error(err?.detail ?? "Delete project failed");
    }
  },
  getProjectDetail: (projectId: string) => request<ProjectDetail>(`/v1/projects/${projectId}`),
  listAssets: (projectId: string) => request<Asset[]>(`/v1/projects/${projectId}/assets`),
  getAssetPlaybackStatus: (assetId: string) =>
    request<AssetPlaybackStatus>(`/v1/assets/${assetId}/playback-status`),
  uploadAsset: async (projectId: string, file: File) => {
    const form = new FormData();
    form.append("file", file);

    const response = await fetch(`${API_BASE}/v1/projects/${projectId}/assets`, {
      method: "POST",
      body: form,
    });
    if (!response.ok) {
      const err = await response.json().catch(() => ({}));
      throw new Error(err?.detail ?? "Upload failed");
    }
    return (await response.json()) as Asset;
  },
  registerAssetPath: (projectId: string, path: string, filename?: string) =>
    request<Asset>(`/v1/projects/${projectId}/assets/path`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        path,
        filename: filename?.trim() ? filename.trim() : undefined,
      }),
    }),
  deleteAsset: async (assetId: string) => {
    const response = await fetch(`${API_BASE}/v1/assets/${assetId}`, {
      method: "DELETE",
    });
    if (!response.ok) {
      const err = await response.json().catch(() => ({}));
      throw new Error(err?.detail ?? "Delete asset failed");
    }
  },
  createAnalysisJob: (projectId: string, assetIds?: string[], profile: AnalysisProfile = "main_vlog") =>
    request<AnalysisJob>(`/v1/projects/${projectId}/analysis-jobs`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        asset_ids: assetIds && assetIds.length > 0 ? assetIds : undefined,
        profile,
      }),
    }),
  listAnalysisJobs: (projectId: string) => request<AnalysisJob[]>(`/v1/projects/${projectId}/analysis-jobs`),
  getAnalysisJob: (jobId: string) => request<AnalysisJob>(`/v1/analysis-jobs/${jobId}`),
  cancelAnalysisJob: (jobId: string) => request<AnalysisJob>(`/v1/analysis-jobs/${jobId}/cancel`, { method: "POST" }),
  deleteAnalysisJob: async (jobId: string) => {
    const response = await fetch(`${API_BASE}/v1/analysis-jobs/${jobId}`, {
      method: "DELETE",
    });
    if (!response.ok) {
      const err = await response.json().catch(() => ({}));
      throw new Error(err?.detail ?? "Delete analysis failed");
    }
  },
  listCandidates: (jobId: string, cursor?: string, limit = 100) => {
    const boundedLimit = Math.max(1, Math.min(200, limit));
    const query = cursor
      ? `?cursor=${encodeURIComponent(cursor)}&limit=${boundedLimit}`
      : `?limit=${boundedLimit}`;
    return request<CandidateList>(`/v1/analysis-jobs/${jobId}/candidates${query}`);
  },
  reviewCandidate: (candidateId: string, review_status: ReviewStatus) =>
    request<Candidate>(`/v1/candidates/${candidateId}/review`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ review_status }),
    }),
  updateTimelineOrder: (projectId: string, candidateIds: string[]) =>
    request<TimelineOrderUpdateResponse>(`/v1/projects/${projectId}/timeline-order`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ candidate_ids: candidateIds }),
    }),
  createExport: (projectId: string, format: ExportFormat, onlyAccepted = true) =>
    request<ExportArtifact>(`/v1/projects/${projectId}/exports`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ format, only_accepted: onlyAccepted }),
    }),
  getExportDownloadUrl: (exportId: string) => `${API_BASE}/v1/exports/${exportId}/download`,
};
