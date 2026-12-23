import { lazy, Suspense, useEffect } from 'react';
import { Navigate, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import { getCurrentUser, getRuntimeConfig, logout } from './api/chatApi';
import { AuthPage } from './components/AuthPage/AuthPage';
import { ChatPage } from './pages/ChatPage';
import { AppLayout } from './components/AppLayout/AppLayout';
import { reportError } from './utils/reportError';
import { configureAttachmentLimits } from './constants/attachmentLimits';
import { useAuthStore } from './stores/authStore';
import { SettingsPage } from './pages/SettingsPage';
import { useModelStore } from './stores/modelStore';
import { ProfilePage } from './pages/ProfilePage';
import { AdminPage } from './pages/AdminPage';
import { RequireAdmin } from './components/RoleGuard/RequireAdmin';
import { AdminUsersPage } from './pages/AdminUsersPage';
import { ProfileUsagePage } from './pages/ProfileUsagePage';
import { ProfileActivityPage } from './pages/ProfileActivityPage';
import { ProfileSecurityPage } from './pages/ProfileSecurityPage';
import { AdminUsagePage, AdminActivityPage } from './pages/AdminAnalyticsPages';

const AdminGenerationsPage = lazy(() => import('./pages/AdminObservabilityPages').then((module) => ({ default: module.AdminGenerationsPage })));
const AdminAgentActivityPage = lazy(() => import('./pages/AdminObservabilityPages').then((module) => ({ default: module.AdminAgentActivityPage })));
const AdminSecurityPage = lazy(() => import('./pages/AdminObservabilityPages').then((module) => ({ default: module.AdminSecurityPage })));
const AdminGenerationTimelinePage = lazy(() => import('./pages/AdminGenerationTimelinePage').then((module) => ({ default: module.AdminGenerationTimelinePage })));

const KnowledgePage = lazy(() => import('./pages/KnowledgePage'));
const ProjectPage = lazy(() => import('./pages/ProjectPage').then((module) => ({ default: module.ProjectPage })));
const KnowledgeEditorPage = lazy(() => import('./pages/KnowledgeEditorPage').then((module) => ({ default: module.KnowledgeEditorPage })));
const ApproachesPage = lazy(() => import('./pages/ApproachesPage').then((module) => ({ default: module.ApproachesPage })));
const ApproachEditorPage = lazy(() => import('./pages/ApproachEditorPage').then((module) => ({ default: module.ApproachEditorPage })));

function App() {
	const user = useAuthStore((state) => state.user);
	const loading = useAuthStore((state) => state.isSessionLoading);
	const setUser = useAuthStore((state) => state.setUser);
	const setLoading = useAuthStore((state) => state.setSessionLoading);
	const navigate = useNavigate();
	const location = useLocation();

	useEffect(() => {
		Promise.all([
			getCurrentUser(),
			getRuntimeConfig().catch((error: unknown) => {
				reportError('Не удалось загрузить лимиты вложений', error);
				return null;
			}),
		])
			.then(([currentUser, config]) => {
				if (config) {
					configureAttachmentLimits(config.attachmentLimits);
					if (config.aiModels?.length && config.defaultAiModelId) {
						useModelStore.getState().configure(config.aiModels, config.defaultAiModelId);
					}
				}
				setUser(currentUser);
			})
			.catch((error: unknown) => {
				reportError('Не удалось восстановить сессию', error);
				setUser(null);
			})
			.finally(() => setLoading(false));
	}, [setLoading, setUser]);

	if (loading) return <div className="app-loading">Загрузка Velorian…</div>;
	if (!user) return <AuthPage onAuthenticated={setUser} />;
	const handleLogout = async () => { await logout(); setUser(null); navigate('/'); };
	const legacyConversationId = new URLSearchParams(location.search).get('conversation');

	return <Suspense fallback={<div className="app-loading">Загрузка раздела…</div>}><Routes>
		<Route path="/" element={<Navigate to={legacyConversationId ? `/chat/${encodeURIComponent(legacyConversationId)}` : '/chat/new'} replace />} />
		<Route element={<AppLayout user={user} onLogout={handleLogout} />}>
			<Route path="/chat/new" element={<ChatPage />} />
			<Route path="/chat/:chatId" element={<ChatPage />} />
			<Route path="/projects/:projectId" element={<ProjectPage />} />
			<Route path="/chats/:conversationId" element={<Navigate to={`/chat/${location.pathname.split('/').pop() ?? 'new'}`} replace />} />
			<Route path="/knowledge" element={<KnowledgePage user={user} />} />
			<Route path="/knowledge/new" element={<KnowledgeEditorPage />} />
			<Route path="/knowledge/approaches" element={<ApproachesPage />} />
			<Route path="/knowledge/approaches/new" element={<ApproachEditorPage />} />
			<Route path="/knowledge/approaches/:approachId" element={<ApproachEditorPage />} />
			<Route path="/knowledge/:knowledgeId" element={<KnowledgeEditorPage />} />
		</Route>
		<Route path="/profile" element={<ProfilePage user={user} />} />
		<Route path="/profile/usage" element={<ProfileUsagePage />} />
		<Route path="/profile/activity" element={<ProfileActivityPage />} />
		<Route path="/profile/security" element={<ProfileSecurityPage />} />
		<Route path="/settings" element={<SettingsPage />} />
		<Route path="/settings/account" element={<Navigate to="/profile" replace state={location.state} />} />
		<Route path="/admin" element={<RequireAdmin user={user}><AdminPage /></RequireAdmin>} />
		<Route path="/admin/users" element={<RequireAdmin user={user}><AdminUsersPage currentUser={user} /></RequireAdmin>} />
		<Route path="/admin/usage" element={<RequireAdmin user={user}><AdminUsagePage /></RequireAdmin>} />
		<Route path="/admin/activity" element={<RequireAdmin user={user}><AdminActivityPage /></RequireAdmin>} />
		<Route path="/admin/agent-activity" element={<RequireAdmin user={user}><AdminAgentActivityPage /></RequireAdmin>} />
		<Route path="/admin/generations" element={<RequireAdmin user={user}><AdminGenerationsPage /></RequireAdmin>} />
		<Route path="/admin/generations/:runId" element={<RequireAdmin user={user}><AdminGenerationTimelinePage /></RequireAdmin>} />
		<Route path="/admin/security" element={<RequireAdmin user={user}><AdminSecurityPage /></RequireAdmin>} />
		<Route path="/admin/users/:userId/usage" element={<RequireAdmin user={user}><AdminUsagePage /></RequireAdmin>} />
		<Route path="/admin/users/:userId/activity" element={<RequireAdmin user={user}><AdminActivityPage /></RequireAdmin>} />
		<Route path="*" element={<Navigate to="/chat/new" replace />} />
	</Routes></Suspense>;
}

export default App;
