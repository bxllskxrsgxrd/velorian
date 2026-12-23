import type { ReactNode } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { SettingsShell } from '../ChatSidebar/SettingsShell';
import { BotIcon, ListIcon, LockIcon, StarIcon, UserIcon, WorkflowIcon } from '../icons/AppIcons';

type AdminSection = 'overview' | 'users' | 'usage' | 'activity' | 'agent' | 'generations' | 'security';

type AdminShellProps = {
	section: AdminSection;
	title: string;
	description: string;
	children?: ReactNode;
};

export function AdminShell({ section, title, description, children }: AdminShellProps) {
	const navigate = useNavigate();
	const location = useLocation();

	function openSection(path: string) {
		navigate(path, { state: location.state });
	}

	return (
		<SettingsShell
			sidebarTitle="Администрирование"
			title={title}
			description={description}
			titleId={`admin-${section}-title`}
			navigation={(
				<>
					<button
						className={section === 'overview' ? 'chat-sidebar__settings-nav-item--active' : undefined}
						type="button"
						aria-current={section === 'overview' ? 'page' : undefined}
						onClick={() => openSection('/admin')}
					>
						<LockIcon aria-hidden="true" />
						<span>Обзор</span>
					</button>
					<button
						className={section === 'users' ? 'chat-sidebar__settings-nav-item--active' : undefined}
						type="button"
						aria-current={section === 'users' ? 'page' : undefined}
						onClick={() => openSection('/admin/users')}
					>
						<UserIcon aria-hidden="true" />
						<span>Пользователи</span>
					</button>
					{([['usage', '/admin/usage', 'Использование AI', StarIcon], ['activity', '/admin/activity', 'Действия пользователей', ListIcon],
						['agent', '/admin/agent-activity', 'Действия агента', BotIcon], ['generations', '/admin/generations', 'Генерации', WorkflowIcon],
						['security', '/admin/security', 'Безопасность', LockIcon]] as const).map(([key, path, label, Icon]) => (
						<button key={key} type="button" className={section === key ? 'chat-sidebar__settings-nav-item--active' : undefined}
							aria-current={section === key ? 'page' : undefined} onClick={() => openSection(path)}><Icon aria-hidden="true" /><span>{label}</span></button>
					))}
				</>
			)}
		>
			{children}
		</SettingsShell>
	);
}
