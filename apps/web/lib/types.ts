export type JobStatus = "queued" | "running" | "completed" | "failed" | "cancelled";
export type ReviewStatus = "pending" | "accepted" | "rejected";
export type ExportFormat = "json" | "edl" | "fcpxml";
export type ProjectPurpose = "vlog_editing" | "live_stream_highlights" | "movie_trailer_cut";
export type AnalysisProfile = "main_vlog" | "viral_vlog_shorts" | "viral_stream_shorts" | "trailer_cinematic" | "trailer_dialogue";

export type Project = {
  id: string;
  name: string;
  purpose: ProjectPurpose;
  created_at: string;
};

export type Asset = {
  id: string;
  project_id: string;
  filename: string;
  mime_type: string;
  duration_sec: number;
  fps: number;
  created_at: string;
};

export type AssetPlaybackStatus = {
  asset_id: string;
  status: "ready" | "processing" | "failed";
  mode: "passthrough" | "remux" | "transcode";
  source: "master" | "proxy";
  playback_url: string;
  error_message: string | null;
};

export type AnalysisJob = {
  id: string;
  project_id: string;
  profile: AnalysisProfile;
  status: JobStatus;
  progress: number;
  error_message: string | null;
  started_at: string | null;
  finished_at: string | null;
  created_at: string;
  updated_at: string;
};

export type Candidate = {
  id: string;
  job_id: string;
  project_id: string;
  asset_id: string;
  start_ms: number;
  end_ms: number;
  score: number;
  reasons: string[];
  quality_flags: {
    blur: number;
    shake: number;
    noise: number;
  };
  audio_metrics: {
    rms_db: number;
    peak_db: number;
    clipping_ratio: number;
    silence_ratio: number;
    voice_activity: number;
    clarity: number;
  };
  score_breakdown: {
    content: number;
    audio: number;
    visual: number;
    editability: number;
    style_boost: number;
    total: number;
  };
  tags: string[];
  hard_reject_reason: string | null;
  transcript_snippet: string;
  content_summary: string;
  review_status: ReviewStatus;
  rank_index: number;
  timeline_order: number | null;
  created_at: string;
  media_url: string;
  asset_media_url: string;
};

export type CandidateList = {
  data: Candidate[];
  cursor: { next: string | null };
  has_more: boolean;
};

export type ProjectDetail = {
  project: Project;
  stats: {
    assetCount: number;
    candidateCount: number;
    acceptedCount: number;
  };
};

export type ExportArtifact = {
  id: string;
  project_id: string;
  format: ExportFormat;
  path: string;
  created_at: string;
};

export type TimelineOrderUpdateResponse = {
  project_id: string;
  updated_count: number;
};
