import { ProjectWorkspace } from "@/components/project-workspace";

type PageProps = {
  params: Promise<{ projectId: string }>;
};

export default async function ProjectPage({ params }: PageProps) {
  const { projectId } = await params;
  return <ProjectWorkspace projectId={projectId} />;
}
