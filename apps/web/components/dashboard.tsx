"use client";

import Link from "next/link";
import { useEffect, useState } from "react";

import { api } from "@/lib/api";
import type { Project, ProjectPurpose } from "@/lib/types";

const PURPOSE_LABEL: Record<ProjectPurpose, string> = {
  vlog_editing: "Vlog Editing",
  live_stream_highlights: "Live Stream Highlights",
  movie_trailer_cut: "Movie Trailer Cut",
};

export function Dashboard() {
  const [projects, setProjects] = useState<Project[]>([]);
  const [name, setName] = useState("");
  const [purpose, setPurpose] = useState<ProjectPurpose>("vlog_editing");
  const [loading, setLoading] = useState(false);
  const [deletingProjectId, setDeletingProjectId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function loadProjects() {
    try {
      const data = await api.listProjects();
      setProjects(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not load projects");
    }
  }

  useEffect(() => {
    void loadProjects();
  }, []);

  async function createProject() {
    if (!name.trim() || !purpose) return;

    setLoading(true);
    setError(null);

    try {
      const created = await api.createProject(name.trim(), purpose);
      setProjects((prev) => [created, ...prev]);
      setName("");
      setPurpose("vlog_editing");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Project creation failed");
    } finally {
      setLoading(false);
    }
  }

  async function deleteProject(projectId: string, projectName: string) {
    const confirmed = window.confirm(
      `Are you sure you want to delete "${projectName}"? This action cannot be undone.`,
    );
    if (!confirmed) return;

    setDeletingProjectId(projectId);
    setError(null);
    try {
      await api.deleteProject(projectId);
      setProjects((prev) => prev.filter((project) => project.id !== projectId));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Project delete failed");
    } finally {
      setDeletingProjectId(null);
    }
  }

  return (
    <main className="suite-shell">
      <section className="suite-topbar">
        <div>
          <p className="suite-kicker">ClipSense</p>
          <h1 className="suite-title">Project Dashboard</h1>
          <p className="suite-subtitle">Create workspace, upload footage, review AI picks, export timeline.</p>
        </div>

        <div className="suite-metrics">
          <div className="suite-metric">
            <span>Total projects</span>
            <strong>{projects.length}</strong>
          </div>
          <div className="suite-metric">
            <span>Primary output</span>
            <strong className="text-[11px]">JSON / EDL / FCPXML</strong>
          </div>
          <div className="suite-metric">
            <span>Workflow</span>
            <strong className="text-[11px]">Review Driven</strong>
          </div>
          <div className="suite-metric">
            <span>Theme</span>
            <strong className="text-[11px]">DaVinci</strong>
          </div>
        </div>
      </section>

      {error ? <p className="suite-error-banner">{error}</p> : null}

      <section className="grid gap-[1px] bg-[#3a3a42] xl:grid-cols-[360px_minmax(0,1fr)]">
        <article className="suite-panel">
          <div className="panel-header">
            <h2>Project Setup</h2>
            <span>New workspace</span>
          </div>

          <div className="space-y-3 p-3">
            <label className="grid gap-1.5 text-[11px] text-[#8a8a94]">
              Project name
              <input
                type="text"
                value={name}
                onChange={(event) => setName(event.target.value)}
                placeholder="Example: Vlog Day-12"
                className="h-8 rounded border border-[#3a3a42] bg-[#1a1a20] px-2 text-[12px] text-[#d4d4d8] outline-none focus:border-[#e8842c]/60"
              />
            </label>

            <label className="grid gap-1.5 text-[11px] text-[#8a8a94]">
              Project purpose
              <select
                value={purpose}
                onChange={(event) => setPurpose(event.target.value as ProjectPurpose)}
                className="h-8 rounded border border-[#3a3a42] bg-[#1a1a20] px-2 text-[12px] text-[#d4d4d8] outline-none focus:border-[#e8842c]/60"
              >
                <option value="vlog_editing">Vlog Editing</option>
                <option value="live_stream_highlights">Live Stream Highlights</option>
                <option value="movie_trailer_cut">Movie Trailer Cut</option>
              </select>
            </label>

            <button
              type="button"
              disabled={loading || !name.trim()}
              onClick={createProject}
              className="suite-button suite-button-accent"
            >
              {loading ? "Creating..." : "Create Project"}
            </button>

            <div className="border-t border-[#3a3a42] pt-2 text-[10px] text-[#6a6a74]">Workflow: Upload media / Start analysis / Review candidates / Export timeline</div>
          </div>
        </article>

        <article className="suite-panel">
          <div className="panel-header">
            <h2>Project Rack</h2>
            <span>{projects.length} total</span>
          </div>

          {projects.length === 0 ? (
            <div className="p-3 text-[12px] text-[#6a6a74]">No project yet. Create first project from the left panel.</div>
          ) : (
            <div className="suite-scroll max-h-[64vh] space-y-[1px] bg-[#3a3a42]">
              {projects.map((project) => (
                <div key={project.id} className="bg-[#28282e] px-3 py-2.5 transition hover:bg-[#32323a]">
                  <div className="flex items-start justify-between gap-2">
                    <Link href={`/projects/${project.id}`} className="min-w-0 flex-1">
                      <p className="line-clamp-1 text-[12px] font-semibold text-[#d4d4d8]">{project.name}</p>
                      <p className="mt-0.5 text-[10px] text-[#e8842c]">{PURPOSE_LABEL[project.purpose]}</p>
                      <div className="mt-1.5 flex items-center justify-between text-[10px] text-[#6a6a74]">
                        <span>{new Date(project.created_at).toLocaleString()}</span>
                        <span className="font-semibold text-[#e8842c]">Open Workspace</span>
                      </div>
                    </Link>
                    <button
                      type="button"
                      onClick={() => void deleteProject(project.id, project.name)}
                      disabled={deletingProjectId === project.id}
                      className="h-6 rounded border border-[#e05555]/45 bg-[#e05555]/12 px-2 text-[10px] font-semibold text-[#ffc8c8] hover:bg-[#e05555]/20 disabled:cursor-not-allowed disabled:opacity-50"
                    >
                      {deletingProjectId === project.id ? "..." : "Delete"}
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </article>
      </section>
    </main>
  );
}
