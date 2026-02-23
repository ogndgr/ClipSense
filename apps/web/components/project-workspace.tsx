"use client";

import {
  DndContext,
  KeyboardSensor,
  MouseSensor,
  TouchSensor,
  closestCenter,
  type DragEndEvent,
  useSensor,
  useSensors,
} from "@dnd-kit/core";
import { restrictToHorizontalAxis, restrictToParentElement } from "@dnd-kit/modifiers";
import {
  SortableContext,
  arrayMove,
  horizontalListSortingStrategy,
  sortableKeyboardCoordinates,
  useSortable,
} from "@dnd-kit/sortable";
import Link from "next/link";
import { useCallback, useEffect, useMemo, useRef, useState, type ChangeEvent } from "react";

import { api } from "@/lib/api";
import type {
  AnalysisProfile,
  AnalysisJob,
  Asset,
  AssetPlaybackStatus,
  Candidate,
  CandidateList,
  ExportArtifact,
  ExportFormat,
  ProjectDetail,
  ProjectPurpose,
  ReviewStatus,
} from "@/lib/types";

type Props = {
  projectId: string;
};

type ViewerPlaybackMode = "marker" | "full_source";
const MARKER_EPSILON_SEC = 0.04;

const PROFILE_LABEL: Record<AnalysisProfile, string> = {
  main_vlog: "Main Vlog Analysis",
  viral_vlog_shorts: "Vlog Shorts Viral",
  viral_stream_shorts: "Live Stream Viral",
  trailer_cinematic: "Cinematic Trailer",
  trailer_dialogue: "Dialogue Trailer",
};

const PURPOSE_LABEL: Record<ProjectPurpose, string> = {
  vlog_editing: "Vlog Editing",
  live_stream_highlights: "Live Stream Highlights",
  movie_trailer_cut: "Movie Trailer Cut",
};

function formatSeconds(value: number): string {
  if (!Number.isFinite(value)) return "0s";
  const minutes = Math.floor(value / 60);
  const seconds = Math.floor(value % 60);
  return `${minutes}m ${seconds.toString().padStart(2, "0")}s`;
}

function formatFps(value: number): string {
  if (!Number.isFinite(value) || value <= 0) return "unknown fps";
  const normalized = Math.round(value * 100) / 100;
  return `${normalized} fps`;
}

function scoreClass(score: number): string {
  if (score >= 0.75) return "text-[#6fdc6f]";
  if (score >= 0.55) return "text-[#c9a84c]";
  return "text-[#8a8a94]";
}

function statusClass(status: AnalysisJob["status"]): string {
  if (status === "completed") return "border-[#4caf50]/45 bg-[#4caf50]/10 text-[#a5d6a7]";
  if (status === "failed") return "border-[#e05555]/45 bg-[#e05555]/10 text-[#ffc8c8]";
  if (status === "cancelled") return "border-[#c9a84c]/45 bg-[#c9a84c]/10 text-[#f0e4c0]";
  return "border-[#e8842c]/45 bg-[#e8842c]/10 text-[#f5d0a9]";
}

function reviewClass(status: ReviewStatus): string {
  if (status === "accepted") return "border-[#4caf50]/40 bg-[#4caf50]/10 text-[#a5d6a7]";
  if (status === "rejected") return "border-[#e05555]/40 bg-[#e05555]/10 text-[#ffc8c8]";
  return "border-[#3a3a42] bg-[#1a1a20] text-[#8a8a94]";
}

function timelineSortValue(candidate: Candidate): number {
  if (candidate.timeline_order !== null && Number.isFinite(candidate.timeline_order)) {
    return candidate.timeline_order;
  }
  return candidate.rank_index;
}

function arraysEqual(a: string[], b: string[]): boolean {
  if (a.length !== b.length) return false;
  return a.every((value, index) => value === b[index]);
}

type TimelineClipProps = {
  candidate: Candidate;
  index: number;
  selected: boolean;
  onSelect: () => void;
};

type CandidateAssetGroup = {
  asset_id: string;
  asset_name: string;
  accepted_count: number;
  rows: Candidate[];
};

function TimelineClip({ candidate, index, selected, onSelect }: TimelineClipProps) {
  const { attributes, listeners, setNodeRef, transform, transition, isDragging } = useSortable({
    id: candidate.id,
  });

  const style = {
    transform: transform ? `translate3d(${Math.round(transform.x)}px, ${Math.round(transform.y)}px, 0)` : undefined,
    transition,
  };

  const clipDuration = Math.max(0, (candidate.end_ms - candidate.start_ms) / 1000);
  const clipWidth = Math.min(360, Math.max(120, 100 + clipDuration * 8));

  return (
    <button
      type="button"
      ref={setNodeRef}
      style={{ ...style, width: clipWidth }}
      onClick={onSelect}
      className={`timeline-clip ${selected ? "timeline-clip-active" : ""} ${isDragging ? "opacity-60" : ""}`}
      {...attributes}
      {...listeners}
    >
      <div className="flex items-center justify-between gap-2">
        <span className="timeline-clip-index">{index + 1}</span>
        <span className={`text-[10px] font-semibold ${scoreClass(candidate.score)}`}>{candidate.score.toFixed(2)}</span>
      </div>
      <p className="mt-1 line-clamp-1 text-[10px] text-[#d4d4d8]">{candidate.content_summary || candidate.reasons.join(" / ")}</p>
      <p className="mt-0.5 text-[9px] text-[#6a6a74]">{formatSeconds(clipDuration)}</p>
    </button>
  );
}

export function ProjectWorkspace({ projectId }: Props) {
  const [projectDetail, setProjectDetail] = useState<ProjectDetail | null>(null);
  const [assets, setAssets] = useState<Asset[]>([]);
  const [jobs, setJobs] = useState<AnalysisJob[]>([]);
  const [activeJobId, setActiveJobId] = useState<string | null>(null);
  const [selectedAssetIds, setSelectedAssetIds] = useState<string[]>([]);
  const [analysisProfile, setAnalysisProfile] = useState<AnalysisProfile>("main_vlog");

  const [candidates, setCandidates] = useState<Candidate[]>([]);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [hasMore, setHasMore] = useState(false);

  const [sourcePathInput, setSourcePathInput] = useState("");
  const [loading, setLoading] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [deletingJobId, setDeletingJobId] = useState<string | null>(null);
  const [deletingAssetId, setDeletingAssetId] = useState<string | null>(null);
  const [exporting, setExporting] = useState<ExportFormat | null>(null);
  const [latestExport, setLatestExport] = useState<ExportArtifact | null>(null);
  const [selectedCandidateId, setSelectedCandidateId] = useState<string | null>(null);
  const [timelineOrderIds, setTimelineOrderIds] = useState<string[]>([]);
  const [collapsedCandidateAssetIds, setCollapsedCandidateAssetIds] = useState<string[]>([]);
  const [timelineSaving, setTimelineSaving] = useState(false);
  const [viewerError, setViewerError] = useState<string | null>(null);
  const [assetPlaybackStatus, setAssetPlaybackStatus] = useState<AssetPlaybackStatus | null>(null);
  const [playbackStatusLoading, setPlaybackStatusLoading] = useState(false);
  const [viewerPlaybackMode, setViewerPlaybackMode] = useState<ViewerPlaybackMode>("marker");
  const [markerLoopEnabled, setMarkerLoopEnabled] = useState(true);
  const [viewerReloadNonce, setViewerReloadNonce] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const viewerRef = useRef<HTMLVideoElement | null>(null);
  const assetFileInputRef = useRef<HTMLInputElement | null>(null);
  const pendingSeekSecRef = useRef<number | null>(null);
  const pendingAutoplayRef = useRef(false);

  const sensors = useSensors(
    useSensor(MouseSensor, { activationConstraint: { distance: 6 } }),
    useSensor(TouchSensor, { activationConstraint: { delay: 120, tolerance: 8 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  );

  const activeJob = useMemo(
    () => jobs.find((job) => job.id === activeJobId) ?? jobs[0] ?? null,
    [jobs, activeJobId],
  );

  const acceptedCandidates = useMemo(
    () =>
      [...candidates]
        .filter((candidate) => candidate.review_status === "accepted")
        .sort((a, b) => timelineSortValue(a) - timelineSortValue(b)),
    [candidates],
  );

  const timelineCandidates = useMemo(() => {
    if (acceptedCandidates.length === 0) return [] as Candidate[];

    const byId = new Map(acceptedCandidates.map((candidate) => [candidate.id, candidate]));
    const ordered: Candidate[] = [];
    const seen = new Set<string>();

    for (const id of timelineOrderIds) {
      const candidate = byId.get(id);
      if (!candidate) continue;
      ordered.push(candidate);
      seen.add(id);
    }

    for (const candidate of acceptedCandidates) {
      if (seen.has(candidate.id)) continue;
      ordered.push(candidate);
    }

    return ordered;
  }, [acceptedCandidates, timelineOrderIds]);

  const selectedCandidate = useMemo(
    () => candidates.find((candidate) => candidate.id === selectedCandidateId) ?? candidates[0] ?? null,
    [candidates, selectedCandidateId],
  );
  const selectedAssetId = selectedCandidate?.asset_id ?? null;
  const selectedCandidateStartMs = selectedCandidate?.start_ms ?? null;
  const selectedCandidateAssetName = useMemo(() => {
    if (!selectedCandidate) return null;
    const asset = assets.find((row) => row.id === selectedCandidate.asset_id);
    if (asset) return asset.filename;
    return `Unknown Asset (${selectedCandidate.asset_id.slice(0, 8)})`;
  }, [assets, selectedCandidate]);

  const acceptedCount = useMemo(
    () => candidates.filter((candidate) => candidate.review_status === "accepted").length,
    [candidates],
  );

  const candidateAssetGroups = useMemo<CandidateAssetGroup[]>(() => {
    if (candidates.length === 0) return [];

    const groups = new Map<string, CandidateAssetGroup>();
    const assetNameById = new Map(assets.map((asset) => [asset.id, asset.filename]));

    for (const candidate of candidates) {
      const current = groups.get(candidate.asset_id);
      if (current) {
        current.rows.push(candidate);
        if (candidate.review_status === "accepted") {
          current.accepted_count += 1;
        }
        continue;
      }

      groups.set(candidate.asset_id, {
        asset_id: candidate.asset_id,
        asset_name: assetNameById.get(candidate.asset_id) ?? `Unknown Asset (${candidate.asset_id.slice(0, 8)})`,
        accepted_count: candidate.review_status === "accepted" ? 1 : 0,
        rows: [candidate],
      });
    }

    const orderedAssetIds = assets.map((asset) => asset.id);
    const grouped: CandidateAssetGroup[] = [];

    for (const assetId of orderedAssetIds) {
      const group = groups.get(assetId);
      if (!group) continue;
      grouped.push(group);
      groups.delete(assetId);
    }

    for (const group of groups.values()) {
      grouped.push(group);
    }

    return grouped;
  }, [assets, candidates]);

  const allCandidateGroupsCollapsed = useMemo(
    () =>
      candidateAssetGroups.length > 0 &&
      candidateAssetGroups.every((group) => collapsedCandidateAssetIds.includes(group.asset_id)),
    [candidateAssetGroups, collapsedCandidateAssetIds],
  );

  const selectedPlaybackStatus = useMemo(() => {
    if (!selectedAssetId || !assetPlaybackStatus) return null;
    if (assetPlaybackStatus.asset_id !== selectedAssetId) return null;
    return assetPlaybackStatus;
  }, [assetPlaybackStatus, selectedAssetId]);

  const activeViewerBaseUrl = useMemo(() => {
    if (!selectedPlaybackStatus) return null;
    if (selectedPlaybackStatus.status !== "ready") return null;
    return selectedPlaybackStatus.playback_url;
  }, [selectedPlaybackStatus]);

  const activeViewerSrc = useMemo(() => {
    if (!activeViewerBaseUrl) return null;
    const joiner = activeViewerBaseUrl.includes("?") ? "&" : "?";
    const modeParam = viewerPlaybackMode === "marker" ? "marker" : "full";
    const sourceParam = "asset";
    return `${activeViewerBaseUrl}${joiner}mode=${modeParam}&source=${sourceParam}&r=${viewerReloadNonce}`;
  }, [activeViewerBaseUrl, viewerPlaybackMode, viewerReloadNonce]);

  const viewerSourceLabel = useMemo(() => {
    if (!selectedAssetId) return "playback source";
    if (!selectedPlaybackStatus) {
      return playbackStatusLoading ? "playback status loading" : "playback source";
    }
    if (selectedPlaybackStatus.status !== "ready") return "playback proxy preparing";
    if (selectedPlaybackStatus.source === "master") return "asset master source";
    return `web playback proxy (${selectedPlaybackStatus.mode})`;
  }, [playbackStatusLoading, selectedAssetId, selectedPlaybackStatus]);

  const isPlaybackPreparing = Boolean(
    selectedCandidate &&
      (playbackStatusLoading ||
        selectedPlaybackStatus?.status === "processing" ||
        (!selectedPlaybackStatus && !viewerError)),
  );

  const seekToCandidateStart = useCallback(
    (autoplay = true) => {
      if (!selectedCandidate) return;

      const startSec = Math.max(0, selectedCandidate.start_ms / 1000);
      const player = viewerRef.current;
      if (!player) {
        pendingSeekSecRef.current = startSec;
        pendingAutoplayRef.current = autoplay;
        return;
      }

      const applySeek = () => {
        try {
          player.currentTime = startSec;
        } catch {
          // no-op
        }
        if (autoplay) {
          void player.play().catch(() => {});
        }
      };

      if (player.readyState >= 1) {
        pendingSeekSecRef.current = null;
        pendingAutoplayRef.current = false;
        applySeek();
        return;
      }

      pendingSeekSecRef.current = startSec;
      pendingAutoplayRef.current = autoplay;
    },
    [selectedCandidate],
  );

  const selectCandidate = useCallback(
    (candidateId: string) => {
      if (selectedCandidateId === candidateId) {
        seekToCandidateStart(true);
        return;
      }
      setSelectedCandidateId(candidateId);
    },
    [seekToCandidateStart, selectedCandidateId],
  );

  const refreshProjectContext = useCallback(async () => {
    const [detail, assetRows, jobRows] = await Promise.all([
      api.getProjectDetail(projectId),
      api.listAssets(projectId),
      api.listAnalysisJobs(projectId),
    ]);

    setProjectDetail(detail);
    
    // Set default analysis profile based on project purpose
    setAnalysisProfile((current) => {
      const purpose = detail.project.purpose;
      if (purpose === "vlog_editing") {
        return ["main_vlog", "viral_vlog_shorts"].includes(current) ? current : "main_vlog";
      }
      if (purpose === "live_stream_highlights") {
        return ["main_vlog", "viral_stream_shorts"].includes(current) ? current : "main_vlog";
      }
      if (purpose === "movie_trailer_cut") {
        return ["trailer_cinematic", "trailer_dialogue"].includes(current) ? current : "trailer_cinematic";
      }
      return current;
    });

    setAssets(assetRows);
    setJobs(jobRows);

    if (jobRows.length === 0) {
      setActiveJobId(null);
      return;
    }

    setActiveJobId((current) => {
      if (!current) return jobRows[0].id;
      return jobRows.some((job) => job.id === current) ? current : jobRows[0].id;
    });
  }, [projectId]);

  const loadCandidates = useCallback(async (jobId: string, cursor?: string) => {
    if (cursor) {
      const payload: CandidateList = await api.listCandidates(jobId, cursor, 100);
      setCandidates((prev) => [...prev, ...payload.data]);
      setNextCursor(payload.cursor.next);
      setHasMore(payload.has_more);
      return;
    }

    let nextCursorValue: string | undefined = undefined;
    let accumulated: Candidate[] = [];

    while (true) {
      const payload: CandidateList = await api.listCandidates(jobId, nextCursorValue, 100);
      accumulated = [...accumulated, ...payload.data];
      if (!payload.has_more || !payload.cursor.next) {
        setCandidates(accumulated);
        setNextCursor(payload.cursor.next);
        setHasMore(payload.has_more);
        return;
      }
      nextCursorValue = payload.cursor.next;
    }
  }, []);

  useEffect(() => {
    setError(null);
    void refreshProjectContext().catch((err: unknown) => {
      setError(err instanceof Error ? err.message : "Project context could not be loaded");
    });
  }, [projectId, refreshProjectContext]);

  useEffect(() => {
    if (!activeJobId) return;
    void loadCandidates(activeJobId).catch((err: unknown) => {
      setError(err instanceof Error ? err.message : "Candidates could not be loaded");
    });
  }, [activeJobId, loadCandidates]);

  useEffect(() => {
    if (candidates.length === 0) {
      setSelectedCandidateId(null);
      return;
    }

    setSelectedCandidateId((current) => {
      if (!current) return candidates[0].id;
      return candidates.some((candidate) => candidate.id === current) ? current : candidates[0].id;
    });
  }, [candidates]);

  useEffect(() => {
    if (assets.length === 0) {
      setSelectedAssetIds([]);
      return;
    }

    setSelectedAssetIds((current) => current.filter((assetId) => assets.some((asset) => asset.id === assetId)));
  }, [assets]);

  useEffect(() => {
    const validAssetIds = new Set(candidateAssetGroups.map((group) => group.asset_id));
    setCollapsedCandidateAssetIds((current) => {
      const next = current.filter((assetId) => validAssetIds.has(assetId));
      return arraysEqual(current, next) ? current : next;
    });
  }, [candidateAssetGroups]);

  useEffect(() => {
    const assetId = selectedCandidate?.asset_id;
    if (!assetId) return;
    setCollapsedCandidateAssetIds((current) => {
      if (!current.includes(assetId)) return current;
      return current.filter((id) => id !== assetId);
    });
  }, [selectedCandidate?.asset_id]);

  useEffect(() => {
    const acceptedIds = acceptedCandidates.map((candidate) => candidate.id);
    setTimelineOrderIds((current) => {
      if (acceptedIds.length === 0) return [];

      const existingSet = new Set(acceptedIds);
      const filtered = current.filter((id) => existingSet.has(id));
      const missing = acceptedIds.filter((id) => !filtered.includes(id));
      const next = [...filtered, ...missing];

      if (arraysEqual(current, next)) return current;
      return next;
    });
  }, [acceptedCandidates]);

  useEffect(() => {
    setViewerError(null);
    setViewerReloadNonce(0);
    pendingSeekSecRef.current = null;
    pendingAutoplayRef.current = false;
  }, [selectedCandidate?.id, viewerPlaybackMode]);

  useEffect(() => {
    const assetId = selectedAssetId;
    if (!assetId) {
      setAssetPlaybackStatus(null);
      setPlaybackStatusLoading(false);
      return;
    }

    setAssetPlaybackStatus(null);
    setPlaybackStatusLoading(true);
    let cancelled = false;
    let timer: number | null = null;

    const poll = async () => {
      try {
        const status = await api.getAssetPlaybackStatus(assetId);
        if (cancelled) return;

        setAssetPlaybackStatus(status);

        if (status.status === "processing") {
          setPlaybackStatusLoading(true);
          setViewerError("Playback proxy hazırlanıyor. Hazır olduğunda otomatik oynatılacak.");
          timer = window.setTimeout(() => {
            void poll();
          }, 2500);
          return;
        }

        setPlaybackStatusLoading(false);

        if (status.status === "failed") {
          setViewerError(status.error_message || "Playback proxy oluşturulamadı.");
          return;
        }

        setViewerError(null);
      } catch (err: unknown) {
        if (cancelled) return;
        const message = err instanceof Error ? err.message : "Playback status could not be loaded";
        setPlaybackStatusLoading(false);
        setAssetPlaybackStatus({
          asset_id: assetId,
          status: "failed",
          mode: "transcode",
          source: "proxy",
          playback_url: `${api.baseUrl}/v1/assets/${assetId}/media`,
          error_message: message,
        });
        setViewerError(message);
      }
    };

    void poll();

    return () => {
      cancelled = true;
      if (timer !== null) {
        window.clearTimeout(timer);
      }
    };
  }, [selectedAssetId, viewerReloadNonce]);

  useEffect(() => {
    if (selectedCandidateStartMs === null || !activeViewerSrc) return;
    seekToCandidateStart(true);
  }, [selectedCandidateId, selectedCandidateStartMs, activeViewerSrc, seekToCandidateStart]);

  useEffect(() => {
    if (!activeJob || (activeJob.status !== "running" && activeJob.status !== "queued")) return;

    const interval = setInterval(() => {
      void (async () => {
        try {
          const nextJob = await api.getAnalysisJob(activeJob.id);
          setJobs((prev) => prev.map((job) => (job.id === nextJob.id ? nextJob : job)));

          if (nextJob.status === "completed") {
            await loadCandidates(nextJob.id);
            await refreshProjectContext();
          }
        } catch (err: unknown) {
          setError(err instanceof Error ? err.message : "Job polling failed");
        }
      })();
    }, 2500);

    return () => clearInterval(interval);
  }, [activeJob, loadCandidates, refreshProjectContext]);

  function applyTimelineOrder(ids: string[]) {
    const orderMap = new Map(ids.map((id, index) => [id, index + 1]));
    setCandidates((prev) =>
      prev.map((candidate) => {
        if (candidate.review_status !== "accepted") return candidate;
        const order = orderMap.get(candidate.id);
        if (order === undefined) return candidate;
        return { ...candidate, timeline_order: order };
      }),
    );
  }

  async function persistTimelineOrder(nextIds: string[], previousIds: string[]) {
    if (nextIds.length === 0) return;
    setTimelineSaving(true);
    setError(null);

    try {
      await api.updateTimelineOrder(projectId, nextIds);
    } catch (err: unknown) {
      setTimelineOrderIds(previousIds);
      applyTimelineOrder(previousIds);
      setError(err instanceof Error ? err.message : "Timeline order could not be saved");
    } finally {
      setTimelineSaving(false);
    }
  }

  function onTimelineDragEnd(event: DragEndEvent) {
    const { active, over } = event;
    if (!over) return;

    const activeId = String(active.id);
    const overId = String(over.id);
    if (activeId === overId) return;

    const from = timelineOrderIds.indexOf(activeId);
    const to = timelineOrderIds.indexOf(overId);
    if (from < 0 || to < 0) return;

    const nextIds = arrayMove(timelineOrderIds, from, to);
    const previousIds = [...timelineOrderIds];

    setTimelineOrderIds(nextIds);
    applyTimelineOrder(nextIds);
    void persistTimelineOrder(nextIds, previousIds);
  }

  async function addAssetFromSourcePath() {
    const normalizedPath = sourcePathInput.trim();
    if (!normalizedPath) return;

    setLoading(true);
    setError(null);

    try {
      await api.registerAssetPath(projectId, normalizedPath);
      setSourcePathInput("");
      await refreshProjectContext();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Source path could not be added");
    } finally {
      setLoading(false);
    }
  }

  async function addAssetsFromFilePicker(event: ChangeEvent<HTMLInputElement>) {
    const files = Array.from(event.target.files ?? []);
    event.target.value = "";
    if (files.length === 0) return;

    setLoading(true);
    setError(null);

    try {
      for (const file of files) {
        await api.uploadAsset(projectId, file);
      }
      await refreshProjectContext();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Video upload failed");
    } finally {
      setLoading(false);
    }
  }

  async function startAnalysis() {
    if (activeJob && (activeJob.status === "running" || activeJob.status === "queued")) {
      setError("An analysis job is already running. Cancel it before starting a new one.");
      return;
    }

    setLoading(true);
    setError(null);

    try {
      const scopedAssetIds = selectedAssetIds.filter((assetId) => assets.some((asset) => asset.id === assetId));
      const job = await api.createAnalysisJob(
        projectId,
        scopedAssetIds.length > 0 ? scopedAssetIds : undefined,
        analysisProfile,
      );
      setJobs((prev) => [job, ...prev]);
      setActiveJobId(job.id);
      setCandidates([]);
      setNextCursor(null);
      setHasMore(false);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Analysis could not start");
    } finally {
      setLoading(false);
    }
  }

  async function reviewCandidate(candidateId: string, reviewStatus: ReviewStatus) {
    try {
      const updated = await api.reviewCandidate(candidateId, reviewStatus);
      setCandidates((prev) => prev.map((row) => (row.id === candidateId ? updated : row)));
      await refreshProjectContext();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Review update failed");
    }
  }

  async function exportTimeline(format: ExportFormat) {
    setExporting(format);
    setError(null);

    try {
      const artifact = await api.createExport(projectId, format, true);
      setLatestExport(artifact);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Export failed");
    } finally {
      setExporting(null);
    }
  }

  async function cancelActiveAnalysis() {
    if (!activeJob || (activeJob.status !== "running" && activeJob.status !== "queued")) return;

    setCancelling(true);
    setError(null);

    try {
      const updated = await api.cancelAnalysisJob(activeJob.id);
      setJobs((prev) => prev.map((job) => (job.id === updated.id ? updated : job)));
      await refreshProjectContext();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Cancel failed");
    } finally {
      setCancelling(false);
    }
  }

  async function deleteAnalysisJob(jobId: string) {
    const confirmed = window.confirm("Bu analiz kaydını silmek istediğine emin misin? Bu işlem geri alınamaz.");
    if (!confirmed) return;

    setDeletingJobId(jobId);
    setError(null);

    try {
      await api.deleteAnalysisJob(jobId);
      setJobs((prev) => prev.filter((job) => job.id !== jobId));

      if (activeJobId === jobId) {
        setActiveJobId(null);
        setCandidates([]);
        setNextCursor(null);
        setHasMore(false);
      }

      await refreshProjectContext();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Delete analysis failed");
    } finally {
      setDeletingJobId(null);
    }
  }

  async function deleteAsset(assetId: string, filename: string) {
    const confirmed = window.confirm(`"${filename}" videosunu silmek istediğine emin misin? Bu işlem geri alınamaz.`);
    if (!confirmed) return;

    setDeletingAssetId(assetId);
    setError(null);
    try {
      await api.deleteAsset(assetId);
      setSelectedAssetIds((prev) => prev.filter((id) => id !== assetId));

      if (selectedCandidate && selectedCandidate.asset_id === assetId) {
        setSelectedCandidateId(null);
      }

      await refreshProjectContext();
      if (activeJobId) {
        await loadCandidates(activeJobId);
      }
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Asset delete failed");
    } finally {
      setDeletingAssetId(null);
    }
  }

  function toggleAssetSelection(assetId: string) {
    setSelectedAssetIds((prev) => (prev.includes(assetId) ? prev.filter((id) => id !== assetId) : [...prev, assetId]));
  }

  function toggleCandidateAssetGroup(assetId: string) {
    setCollapsedCandidateAssetIds((current) =>
      current.includes(assetId) ? current.filter((id) => id !== assetId) : [...current, assetId],
    );
  }

  function collapseAllCandidateGroups() {
    setCollapsedCandidateAssetIds(candidateAssetGroups.map((group) => group.asset_id));
  }

  function expandAllCandidateGroups() {
    setCollapsedCandidateAssetIds([]);
  }

  return (
    <main className="suite-shell">
      <section className="suite-topbar">
        <div>
          <p className="suite-kicker">ClipSense Edit Console</p>
          <h1 className="suite-title">{projectDetail?.project.name ?? "Loading project..."}</h1>
          {projectDetail?.project.purpose ? (
            <p className="suite-subtitle">Purpose: {PURPOSE_LABEL[projectDetail.project.purpose]}</p>
          ) : (
            <p className="suite-subtitle">Purpose loading...</p>
          )}
          <Link href="/" className="suite-button mt-2 inline-flex items-center justify-center text-[11px]">
            Anasayfa
          </Link>
        </div>

        <div className="suite-metrics">
          <div className="suite-metric">
            <span>Assets</span>
            <strong>{projectDetail?.stats.assetCount ?? 0}</strong>
          </div>
          <div className="suite-metric">
            <span>Candidates</span>
            <strong>{projectDetail?.stats.candidateCount ?? 0}</strong>
          </div>
          <div className="suite-metric">
            <span>Accepted</span>
            <strong>{projectDetail?.stats.acceptedCount ?? 0}</strong>
          </div>
          <div className="suite-metric">
            <span>Job</span>
            <strong className="capitalize">{activeJob?.status ?? "idle"}</strong>
          </div>
        </div>
      </section>

      {error ? <p className="suite-error-banner">{error}</p> : null}

      <section className="suite-grid">
        <aside className="suite-panel suite-panel-left">
          <div className="panel-header">
            <h2>Media Pool</h2>
            <span>{assets.length}</span>
          </div>

          <div className="suite-block">
            <p className="block-label">Video Picker</p>
            <input
              ref={assetFileInputRef}
              type="file"
              accept="video/*"
              multiple
              className="hidden"
              onChange={(event) => {
                void addAssetsFromFilePicker(event);
              }}
            />
            <button
              type="button"
              onClick={() => assetFileInputRef.current?.click()}
              disabled={loading}
              className="suite-button suite-button-accent"
            >
              {loading ? "Uploading..." : "Select Video"}
            </button>
            <p className="mt-1 text-[10px] text-[#6a6a74]">
              quick mode (managed upload)
            </p>
          </div>

          <div className="suite-block">
            <p className="block-label">Source Path</p>
            <input
              type="text"
              value={sourcePathInput}
              onChange={(event) => setSourcePathInput(event.target.value)}
              placeholder="/Users/username/Movies/my-video.mp4"
              className="suite-input-file"
            />
            <div className="mt-2 flex items-center justify-between text-[10px] text-[#6a6a74]">
              <span>no copy mode</span>
              <span>{assets.length} sources</span>
            </div>
            <button
              type="button"
              onClick={addAssetFromSourcePath}
              disabled={loading || sourcePathInput.trim().length === 0}
              className="suite-button suite-button-accent mt-2"
            >
              {loading ? "Adding..." : "Add Source"}
            </button>
          </div>

          <div className="suite-block">
            <div className="flex items-center justify-between">
              <p className="block-label">Asset List</p>
              <button
                type="button"
                onClick={() => {
                  if (selectedAssetIds.length === assets.length) {
                    setSelectedAssetIds([]);
                  } else {
                    setSelectedAssetIds(assets.map((asset) => asset.id));
                  }
                }}
                className="suite-link-button"
              >
                {selectedAssetIds.length === assets.length && assets.length > 0 ? "Clear" : "Select all"}
              </button>
            </div>

            <p className="text-[10px] text-[#6a6a74]">{selectedAssetIds.length} selected for analysis</p>
            <div className="suite-scroll max-h-64 space-y-1">
              {assets.length === 0 ? <p className="text-[11px] text-[#6a6a74]">No source path added yet.</p> : null}
              {assets.map((asset) => (
                <div
                  key={asset.id}
                  className={`rounded border ${selectedAssetIds.includes(asset.id) ? "border-[#e8842c]/45 bg-[#e8842c]/8" : "border-[#3a3a42] bg-[#1a1a20]"}`}
                >
                  <button type="button" onClick={() => toggleAssetSelection(asset.id)} className="suite-row-button border-none bg-transparent">
                    <div className="flex items-start justify-between gap-2">
                      <p className="line-clamp-1 text-[11px] font-medium text-[#d4d4d8]">{asset.filename}</p>
                      <span
                        className={`mt-0.5 h-3 w-3 rounded-sm border ${
                          selectedAssetIds.includes(asset.id) ? "border-[#e8842c] bg-[#e8842c]/60" : "border-[#3a3a42] bg-transparent"
                        }`}
                      />
                    </div>
                    <p className="mt-0.5 text-[10px] text-[#6a6a74]">
                      {formatSeconds(asset.duration_sec)} / {formatFps(asset.fps)}
                    </p>
                  </button>
                  <div className="px-2 pb-1.5">
                    <button
                      type="button"
                      disabled={deletingAssetId === asset.id}
                      className="inline-flex items-center rounded border border-[#e05555]/45 bg-[#e05555]/12 px-1.5 py-0.5 text-[10px] font-semibold text-[#ffc8c8] hover:bg-[#e05555]/20 disabled:cursor-not-allowed disabled:opacity-50"
                      onClick={() => void deleteAsset(asset.id, asset.filename)}
                    >
                      {deletingAssetId === asset.id ? "..." : "Delete"}
                    </button>
                  </div>
                </div>
              ))}
            </div>
          </div>

          <div className="suite-block">
            <p className="block-label">Analysis Queue</p>
            <div className="suite-scroll max-h-56 space-y-1">
              {jobs.length === 0 ? <p className="text-[11px] text-[#6a6a74]">No analysis job yet.</p> : null}
              {jobs.map((job) => (
                <div
                  key={job.id}
                  className={`rounded border px-2 py-1.5 ${
                    activeJob?.id === job.id ? "border-[#e8842c]/45 bg-[#e8842c]/8" : "border-[#3a3a42] bg-[#1a1a20]"
                  }`}
                >
                  <div className="flex items-center gap-2">
                    <button type="button" onClick={() => setActiveJobId(job.id)} className="min-w-0 flex-1 text-left">
                      <div className="flex items-center justify-between text-[10px]">
                        <span className={`rounded border px-1.5 py-0.5 ${statusClass(job.status)}`}>{job.status}</span>
                        <span className="suite-mono">{Math.round(job.progress * 100)}%</span>
                      </div>
                      <p className="mt-1 text-[10px] text-[#e8842c]/85">{PROFILE_LABEL[job.profile]}</p>
                      <div className="mt-1.5 h-1 overflow-hidden rounded-sm bg-[#1a1a20]">
                        <div
                          className="h-full rounded-sm bg-[#e8842c] transition-all"
                          style={{ width: `${Math.max(3, Math.round(job.progress * 100))}%` }}
                        />
                      </div>
                    </button>
                    <button
                      type="button"
                      onClick={() => void deleteAnalysisJob(job.id)}
                      disabled={deletingJobId === job.id}
                      className="h-6 rounded border border-[#e05555]/45 bg-[#e05555]/12 px-1.5 text-[10px] font-semibold text-[#ffc8c8] hover:bg-[#e05555]/20 disabled:cursor-not-allowed disabled:opacity-50"
                    >
                      {deletingJobId === job.id ? "..." : "Del"}
                    </button>
                  </div>
                </div>
              ))}
            </div>
          </div>
        </aside>

        <section className="suite-panel suite-panel-center">
          <article className="suite-viewer">
            <div className="panel-header">
              <h2>Source Viewer</h2>
              <span className={`rounded border px-1.5 py-0.5 text-[10px] ${selectedCandidate ? reviewClass(selectedCandidate.review_status) : "border-[#3a3a42] text-[#6a6a74]"}`}>
                {selectedCandidate ? selectedCandidate.review_status : "no selection"}
              </span>
            </div>

            <div className="suite-monitor">
              {selectedCandidate ? (
                isPlaybackPreparing ? (
                  <div className="flex aspect-video flex-col items-center justify-center gap-2 px-4 text-center">
                    <p className="text-[12px] text-[#f0e4c0]">Playback proxy hazırlanıyor...</p>
                    <p className="text-[10px] text-[#8a8a94]">Source: {viewerSourceLabel}</p>
                  </div>
                ) : viewerError ? (
                  <div className="flex aspect-video flex-col items-center justify-center gap-2 px-4 text-center">
                    <p className="text-[12px] text-[#ffc8c8]">{viewerError}</p>
                    <p className="text-[10px] text-[#8a8a94]">
                      Source: {viewerSourceLabel}
                    </p>
                    <div className="flex gap-2">
                      <button
                        type="button"
                        onClick={() => {
                          setViewerError(null);
                          setAssetPlaybackStatus(null);
                          setViewerReloadNonce((current) => current + 1);
                        }}
                        className="suite-button suite-button-accent text-[10px]"
                      >
                        Reload
                      </button>
                    </div>
                  </div>
                ) : !activeViewerSrc ? (
                  <div className="flex aspect-video flex-col items-center justify-center gap-2 px-4 text-center">
                    <p className="text-[12px] text-[#8a8a94]">Playback kaynağı hazırlanıyor...</p>
                    <p className="text-[10px] text-[#6a6a74]">Source: {viewerSourceLabel}</p>
                  </div>
                ) : (
                  <video
                    key={`${selectedCandidate.id}-asset-${viewerReloadNonce}`}
                    ref={viewerRef}
                    controls
                    preload="metadata"
                    src={activeViewerSrc ?? undefined}
                    className="aspect-video w-full bg-black"
                    onLoadedMetadata={(event) => {
                      const player = event.currentTarget;
                      const pendingSeekSec = pendingSeekSecRef.current;
                      const shouldAutoplay = pendingAutoplayRef.current;

                      if (pendingSeekSec !== null) {
                        try {
                          player.currentTime = pendingSeekSec;
                        } catch {
                          // no-op
                        }
                      }

                      pendingSeekSecRef.current = null;
                      pendingAutoplayRef.current = false;
                      setViewerError(null);

                      if (shouldAutoplay) {
                        void player.play().catch(() => {});
                      }
                    }}
                    onTimeUpdate={(event) => {
                      if (!selectedCandidate || viewerPlaybackMode !== "marker") return;

                      const player = event.currentTarget;
                      const startSec = Math.max(0, selectedCandidate.start_ms / 1000);
                      const endSec = Math.max(startSec + MARKER_EPSILON_SEC, selectedCandidate.end_ms / 1000);

                      if (player.currentTime < startSec - MARKER_EPSILON_SEC) {
                        player.currentTime = startSec;
                        return;
                      }

                      if (player.currentTime < endSec - MARKER_EPSILON_SEC) return;

                      if (markerLoopEnabled) {
                        player.currentTime = startSec;
                        void player.play().catch(() => {});
                        return;
                      }

                      player.pause();
                      player.currentTime = endSec;
                    }}
                    onError={(event) => {
                      const mediaErrorCode = event.currentTarget.error?.code;
                      const sourceHint = viewerSourceLabel;
                      if (mediaErrorCode === 4) {
                        setViewerError(`Video format is not supported (${sourceHint}).`);
                        return;
                      }
                      if (mediaErrorCode === 2) {
                        setViewerError(`Network error while loading video (${sourceHint}).`);
                        return;
                      }
                      setViewerError(`Video could not be played (${sourceHint}).`);
                    }}
                  />
                )
              ) : (
                <div className="flex aspect-video items-center justify-center text-[12px] text-[#6a6a74]">Candidate marker preview will appear here.</div>
              )}
            </div>

            {selectedCandidate ? (
              <div className="mt-2 mb-2 space-y-2">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <p className={`text-[12px] font-semibold ${scoreClass(selectedCandidate.score)}`}>Score {selectedCandidate.score.toFixed(2)}</p>
                    <p className="text-[10px] text-[#6a6a74]">
                      {formatSeconds(selectedCandidate.start_ms / 1000)} - {formatSeconds(selectedCandidate.end_ms / 1000)}
                    </p>
                  </div>
                  <div className="flex flex-wrap gap-1">
                    {selectedCandidate.tags.map((tag) => (
                      <span key={`${selectedCandidate.id}-${tag}`} className="rounded border border-[#e8842c]/30 bg-[#e8842c]/10 px-1.5 py-0.5 text-[9px] text-[#f5d0a9]">
                        {tag}
                      </span>
                    ))}
                  </div>
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  <button
                    type="button"
                    onClick={() => {
                      setViewerPlaybackMode("marker");
                      setViewerError(null);
                    }}
                    className={`h-7 rounded border px-2 text-[10px] font-semibold transition ${
                      viewerPlaybackMode === "marker"
                        ? "border-[#e8842c]/50 bg-[#e8842c]/16 text-[#f5d0a9]"
                        : "border-[#3a3a42] text-[#8a8a94] hover:border-[#8a8a94]/50"
                    }`}
                  >
                    Marker
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      setViewerPlaybackMode("full_source");
                      setViewerError(null);
                    }}
                    className={`h-7 rounded border px-2 text-[10px] font-semibold transition ${
                      viewerPlaybackMode === "full_source"
                        ? "border-[#e8842c]/50 bg-[#e8842c]/16 text-[#f5d0a9]"
                        : "border-[#3a3a42] text-[#8a8a94] hover:border-[#8a8a94]/50"
                    }`}
                  >
                    Full Source
                  </button>
                  <button
                    type="button"
                    onClick={() => setMarkerLoopEnabled((current) => !current)}
                    disabled={viewerPlaybackMode !== "marker"}
                    className={`h-7 rounded border px-2 text-[10px] font-semibold transition ${
                      viewerPlaybackMode === "marker"
                        ? "border-[#3a3a42] text-[#8a8a94] hover:border-[#8a8a94]/50"
                        : "border-[#2f2f36] text-[#5f5f69] disabled:cursor-not-allowed"
                    }`}
                  >
                    Loop {markerLoopEnabled ? "ON" : "OFF"}
                  </button>
                  <button type="button" onClick={() => seekToCandidateStart(true)} className="suite-button px-2 text-[10px]">
                    Jump to In
                  </button>
                  <span className="text-[10px] text-[#6a6a74]">{viewerSourceLabel}</span>
                </div>
              </div>
            ) : null}
          </article>

          <article className="suite-timeline">
            <div className="panel-header">
              <h3>Timeline Dock</h3>
              <span>{timelineSaving ? "Saving order..." : "Drag to reorder"}</span>
            </div>
            <p className="mt-1 text-[10px] text-[#6a6a74]">Export trims accepted clips by markers from original source media.</p>

            {timelineCandidates.length === 0 ? (
              <p className="mt-2 text-[12px] text-[#6a6a74]">Accept clips from Candidate Rack to build export timeline.</p>
            ) : (
              <DndContext
                sensors={sensors}
                collisionDetection={closestCenter}
                modifiers={[restrictToHorizontalAxis, restrictToParentElement]}
                onDragEnd={onTimelineDragEnd}
              >
                <SortableContext items={timelineCandidates.map((candidate) => candidate.id)} strategy={horizontalListSortingStrategy}>
                  <div className="timeline-viewport">
                    <div className="timeline-track">
                      {timelineCandidates.map((candidate, index) => (
                        <TimelineClip
                          key={candidate.id}
                          candidate={candidate}
                          index={index}
                          selected={selectedCandidate?.id === candidate.id}
                          onSelect={() => selectCandidate(candidate.id)}
                        />
                      ))}
                    </div>
                  </div>
                </SortableContext>
              </DndContext>
            )}
          </article>

          <article className="suite-inspector">
            <div className="panel-header">
              <h2>Inspector</h2>
              <span>clip detail</span>
            </div>

            {selectedCandidate ? (
              <div className="space-y-0">
                <div className="sticky top-0 z-[2] border-b border-[#3a3a42] bg-[#202026] px-2 py-2">
                  <div className="flex items-center justify-between gap-2">
                    <span className={`rounded border px-1.5 py-0.5 text-[9px] font-semibold ${reviewClass(selectedCandidate.review_status)}`}>
                      {selectedCandidate.review_status}
                    </span>
                    <span className="text-[10px] text-[#6a6a74]">Quick Review</span>
                  </div>
                  <div className="mt-2 grid grid-cols-2 gap-1">
                    <button
                      type="button"
                      onClick={() => reviewCandidate(selectedCandidate.id, "accepted")}
                      className={`h-8 rounded border text-[11px] font-semibold transition ${
                        selectedCandidate.review_status === "accepted"
                          ? "border-[#4caf50]/55 bg-[#4caf50]/24 text-[#c8e6c9]"
                          : "border-[#4caf50]/35 bg-[#4caf50]/10 text-[#a5d6a7] hover:bg-[#4caf50]/18"
                      }`}
                    >
                      Accept
                    </button>
                    <button
                      type="button"
                      onClick={() => reviewCandidate(selectedCandidate.id, "rejected")}
                      className={`h-8 rounded border text-[11px] font-semibold transition ${
                        selectedCandidate.review_status === "rejected"
                          ? "border-[#e05555]/55 bg-[#e05555]/24 text-[#ffc8c8]"
                          : "border-[#e05555]/35 bg-[#e05555]/10 text-[#ffc8c8] hover:bg-[#e05555]/18"
                      }`}
                    >
                      Reject
                    </button>
                  </div>
                </div>

                <div className="suite-block">
                  <p className="block-label">Clip Summary</p>
                  <div className="mt-1.5 grid grid-cols-2 gap-1.5">
                    <div className="rounded border border-[#3a3a42] bg-[#1a1a20] px-2 py-1.5">
                      <p className="text-[9px] uppercase tracking-[0.08em] text-[#6a6a74]">Score</p>
                      <p className={`mt-0.5 text-[12px] font-semibold ${scoreClass(selectedCandidate.score)}`}>{selectedCandidate.score.toFixed(2)}</p>
                    </div>
                    <div className="rounded border border-[#3a3a42] bg-[#1a1a20] px-2 py-1.5">
                      <p className="text-[9px] uppercase tracking-[0.08em] text-[#6a6a74]">Duration</p>
                      <p className="mt-0.5 text-[12px] font-semibold text-[#d4d4d8]">
                        {formatSeconds(Math.max(0, (selectedCandidate.end_ms - selectedCandidate.start_ms) / 1000))}
                      </p>
                    </div>
                    <div className="col-span-2 rounded border border-[#3a3a42] bg-[#1a1a20] px-2 py-1.5">
                      <p className="text-[9px] uppercase tracking-[0.08em] text-[#6a6a74]">Asset</p>
                      <p className="mt-0.5 line-clamp-1 text-[11px] text-[#d4d4d8]">{selectedCandidateAssetName}</p>
                    </div>
                    <div className="col-span-2 rounded border border-[#3a3a42] bg-[#1a1a20] px-2 py-1.5">
                      <p className="text-[9px] uppercase tracking-[0.08em] text-[#6a6a74]">Range</p>
                      <p className="mt-0.5 text-[11px] text-[#d4d4d8]">
                        {formatSeconds(selectedCandidate.start_ms / 1000)} - {formatSeconds(selectedCandidate.end_ms / 1000)}
                      </p>
                    </div>
                  </div>
                  {selectedCandidate.tags.length > 0 ? (
                    <div className="mt-2 flex flex-wrap gap-1">
                      {selectedCandidate.tags.map((tag) => (
                        <span key={`${selectedCandidate.id}-${tag}`} className="rounded border border-[#e8842c]/30 bg-[#e8842c]/10 px-1.5 py-0.5 text-[9px] text-[#f5d0a9]">
                          {tag}
                        </span>
                      ))}
                    </div>
                  ) : null}
                  <p className="mt-2 text-[10px] text-[#8a8a94]">{selectedCandidate.reasons.join(" | ")}</p>
                </div>

                <div className="suite-block">
                  <p className="block-label">Score Breakdown</p>
                  <div className="mt-1.5 grid grid-cols-2 gap-1.5">
                    {[
                      { label: "Content", value: selectedCandidate.score_breakdown.content },
                      { label: "Audio", value: selectedCandidate.score_breakdown.audio },
                      { label: "Visual", value: selectedCandidate.score_breakdown.visual },
                      { label: "Edit", value: selectedCandidate.score_breakdown.editability },
                      { label: "Style", value: selectedCandidate.score_breakdown.style_boost },
                      { label: "Total", value: selectedCandidate.score_breakdown.total },
                    ].map((entry) => (
                      <div key={entry.label} className="rounded border border-[#3a3a42] bg-[#1a1a20] px-2 py-1.5">
                        <p className="text-[9px] uppercase tracking-[0.08em] text-[#6a6a74]">{entry.label}</p>
                        <p className="mt-0.5 text-[11px] font-semibold text-[#d4d4d8]">{entry.value.toFixed(2)}</p>
                      </div>
                    ))}
                  </div>
                </div>

                <div className="suite-block">
                  <p className="block-label">Quality Signals</p>
                  <div className="mt-1.5 grid grid-cols-2 gap-1.5">
                    <div className="rounded border border-[#3a3a42] bg-[#1a1a20] px-2 py-1.5">
                      <p className="text-[9px] uppercase tracking-[0.08em] text-[#6a6a74]">Blur</p>
                      <p className="mt-0.5 text-[11px] font-semibold text-[#d4d4d8]">{selectedCandidate.quality_flags.blur.toFixed(2)}</p>
                    </div>
                    <div className="rounded border border-[#3a3a42] bg-[#1a1a20] px-2 py-1.5">
                      <p className="text-[9px] uppercase tracking-[0.08em] text-[#6a6a74]">Shake</p>
                      <p className="mt-0.5 text-[11px] font-semibold text-[#d4d4d8]">{selectedCandidate.quality_flags.shake.toFixed(2)}</p>
                    </div>
                    <div className="rounded border border-[#3a3a42] bg-[#1a1a20] px-2 py-1.5">
                      <p className="text-[9px] uppercase tracking-[0.08em] text-[#6a6a74]">Noise</p>
                      <p className="mt-0.5 text-[11px] font-semibold text-[#d4d4d8]">{selectedCandidate.quality_flags.noise.toFixed(2)}</p>
                    </div>
                    <div className="rounded border border-[#3a3a42] bg-[#1a1a20] px-2 py-1.5">
                      <p className="text-[9px] uppercase tracking-[0.08em] text-[#6a6a74]">Clarity</p>
                      <p className="mt-0.5 text-[11px] font-semibold text-[#d4d4d8]">{selectedCandidate.audio_metrics.clarity.toFixed(2)}</p>
                    </div>
                    <div className="rounded border border-[#3a3a42] bg-[#1a1a20] px-2 py-1.5">
                      <p className="text-[9px] uppercase tracking-[0.08em] text-[#6a6a74]">Clip</p>
                      <p className="mt-0.5 text-[11px] font-semibold text-[#d4d4d8]">{selectedCandidate.audio_metrics.clipping_ratio.toFixed(3)}</p>
                    </div>
                    <div className="rounded border border-[#3a3a42] bg-[#1a1a20] px-2 py-1.5">
                      <p className="text-[9px] uppercase tracking-[0.08em] text-[#6a6a74]">Silence</p>
                      <p className="mt-0.5 text-[11px] font-semibold text-[#d4d4d8]">{selectedCandidate.audio_metrics.silence_ratio.toFixed(2)}</p>
                    </div>
                  </div>
                </div>

                <div className="suite-block">
                  <p className="block-label">AI Notes</p>
                  {selectedCandidate.content_summary ? (
                    <p className="mt-1.5 text-[11px] leading-5 text-[#d4d4d8]">{selectedCandidate.content_summary}</p>
                  ) : (
                    <p className="mt-1.5 text-[10px] text-[#6a6a74]">Summary is not available for this clip.</p>
                  )}
                  {selectedCandidate.transcript_snippet ? (
                    <p className="mt-1.5 rounded border border-[#3a3a42] bg-[#1a1a20] px-2 py-1.5 text-[10px] leading-5 text-[#8a8a94]">
                      &quot;{selectedCandidate.transcript_snippet}&quot;
                    </p>
                  ) : null}
                </div>
              </div>
            ) : (
              <p className="mt-2 px-2 text-[12px] text-[#6a6a74]">Select a candidate from Candidate Rack or Timeline Dock.</p>
            )}
          </article>
        </section>

        <aside className="suite-panel suite-panel-right">
          <article className="suite-candidate-sidebar">
            <div className="panel-header">
              <h3>Candidate Rack</h3>
              <span>
                {candidates.length} clips / {acceptedCount} accepted
              </span>
            </div>

            {candidates.length === 0 ? (
              <p className="mt-2 px-2 text-[12px] text-[#6a6a74]">Candidates are waiting for analysis output.</p>
            ) : null}

            {candidateAssetGroups.length > 0 ? (
              <div className="flex items-center justify-end gap-1 px-2 pb-1">
                <button
                  type="button"
                  onClick={expandAllCandidateGroups}
                  disabled={collapsedCandidateAssetIds.length === 0}
                  className="suite-link-button disabled:cursor-not-allowed disabled:opacity-50"
                >
                  Expand all
                </button>
                <button
                  type="button"
                  onClick={collapseAllCandidateGroups}
                  disabled={allCandidateGroupsCollapsed}
                  className="suite-link-button disabled:cursor-not-allowed disabled:opacity-50"
                >
                  Collapse all
                </button>
              </div>
            ) : null}

            <div className="suite-candidate-scroll">
              <div className="space-y-2">
                {candidateAssetGroups.map((group) => {
                  const isCollapsed = collapsedCandidateAssetIds.includes(group.asset_id);
                  return (
                    <section key={group.asset_id} className="rounded border border-[#3a3a42] bg-[#141419]">
                    <header className="flex items-center justify-between gap-2 border-b border-[#3a3a42] px-2 py-1.5">
                      <p className="line-clamp-1 text-[10px] font-semibold text-[#d4d4d8]">{group.asset_name}</p>
                      <div className="flex shrink-0 items-center gap-2">
                        <span className="text-[9px] text-[#6a6a74]">
                          {group.rows.length} clips / {group.accepted_count} accepted
                        </span>
                        <button
                          type="button"
                          onClick={() => toggleCandidateAssetGroup(group.asset_id)}
                          className="h-5 rounded border border-[#3a3a42] px-1.5 text-[9px] font-semibold text-[#8a8a94] hover:border-[#8a8a94]/60 hover:text-[#d4d4d8]"
                        >
                          {isCollapsed ? "Show" : "Hide"}
                        </button>
                      </div>
                    </header>
                    {!isCollapsed ? <div className="space-y-1 p-1.5">
                      {group.rows.map((candidate) => (
                        <button
                          key={candidate.id}
                          type="button"
                          onClick={() => selectCandidate(candidate.id)}
                          className={`w-full rounded border px-2 py-2 text-left transition ${
                            selectedCandidate?.id === candidate.id
                              ? "border-[#e8842c]/50 bg-[#e8842c]/10"
                              : "border-[#3a3a42] bg-[#1a1a20] hover:border-[#8a8a94]/50"
                          }`}
                        >
                          <div className="flex items-center justify-between">
                            <p className={`text-[12px] font-semibold ${scoreClass(candidate.score)}`}>{candidate.score.toFixed(2)}</p>
                            <span className={`rounded border px-1.5 py-0.5 text-[9px] ${reviewClass(candidate.review_status)}`}>{candidate.review_status}</span>
                          </div>
                          <p className="mt-0.5 text-[10px] text-[#6a6a74]">
                            {formatSeconds(candidate.start_ms / 1000)} - {formatSeconds(candidate.end_ms / 1000)}
                          </p>
                          <p className="mt-1 line-clamp-2 text-[10px] text-[#8a8a94]">{candidate.reasons.join(" | ")}</p>
                        </button>
                      ))}
                    </div> : null}
                  </section>
                  );
                })}
              </div>
            </div>

            {hasMore && nextCursor ? (
              <div className="px-2 pb-2">
                <button
                  type="button"
                  onClick={() => {
                    if (!activeJob) return;
                    void loadCandidates(activeJob.id, nextCursor).catch((err: unknown) => {
                      setError(err instanceof Error ? err.message : "Could not load more candidates");
                    });
                  }}
                  className="suite-button w-full"
                >
                  Load More Candidates
                </button>
              </div>
            ) : null}
          </article>
        </aside>
      </section>

      <section className="suite-actions">
        <label className="suite-control">
          <span>Profile</span>
          <select
            value={analysisProfile}
            onChange={(event) => setAnalysisProfile(event.target.value as AnalysisProfile)}
            className="suite-select"
          >
            {projectDetail?.project.purpose === "vlog_editing" && (
              <>
                <option value="main_vlog">{PROFILE_LABEL["main_vlog"]}</option>
                <option value="viral_vlog_shorts">{PROFILE_LABEL["viral_vlog_shorts"]}</option>
              </>
            )}
            {projectDetail?.project.purpose === "live_stream_highlights" && (
              <>
                <option value="main_vlog">{PROFILE_LABEL["main_vlog"]}</option>
                <option value="viral_stream_shorts">{PROFILE_LABEL["viral_stream_shorts"]}</option>
              </>
            )}
            {projectDetail?.project.purpose === "movie_trailer_cut" && (
              <>
                <option value="trailer_cinematic">{PROFILE_LABEL["trailer_cinematic"]}</option>
                <option value="trailer_dialogue">{PROFILE_LABEL["trailer_dialogue"]}</option>
              </>
            )}
          </select>
        </label>

        <button
          type="button"
          onClick={startAnalysis}
          disabled={loading || cancelling || assets.length === 0 || (activeJob?.status === "running" || activeJob?.status === "queued")}
          className="suite-button suite-button-success"
        >
          {loading
            ? "Starting..."
            : selectedAssetIds.length > 0
              ? `Start ${PROFILE_LABEL[analysisProfile]} (${selectedAssetIds.length} Selected)`
              : `Start ${PROFILE_LABEL[analysisProfile]} (All Assets)`}
        </button>

        <button
          type="button"
          onClick={cancelActiveAnalysis}
          disabled={!activeJob || cancelling || (activeJob.status !== "running" && activeJob.status !== "queued")}
          className="suite-button suite-button-danger"
        >
          {cancelling ? "Cancelling..." : "Cancel Analysis"}
        </button>

        {(["json", "edl", "fcpxml"] as ExportFormat[]).map((format) => (
          <button
            key={format}
            type="button"
            onClick={() => void exportTimeline(format)}
            disabled={exporting !== null}
            className="suite-button suite-button-warning"
          >
            {exporting === format ? `${format}...` : `Export ${format.toUpperCase()}`}
          </button>
        ))}

        <div className="ml-auto text-[11px] text-[#8a8a94]">
          {latestExport ? (
            <span>
              Last export {latestExport.format.toUpperCase()} /{" "}
              <a href={api.getExportDownloadUrl(latestExport.id)} className="font-semibold text-[#e8842c] underline" target="_blank" rel="noreferrer">
                download
              </a>
            </span>
          ) : (
            <span>No export generated yet.</span>
          )}
        </div>
      </section>
    </main>
  );
}
