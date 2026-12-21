import type { Project } from '../api/projectsApi';

export type ProjectContext = {
	projectUpdates?: Record<string, Project>;
	onProjectLoaded?: (project: Project) => void;
};
