import type { CHAT_MESSAGE_STATUSES } from '../constants/chatMessageStatuses';
import type { CHAT_ROLES } from '../constants/chatRoles';

// нужно, чтобы взять все значения из объекта CHAT_ROLES и сделать из них union-тип
export type ChatRole = (typeof CHAT_ROLES)[keyof typeof CHAT_ROLES];

export type ChatAttachment = {
	id: string;
	name: string;
	size: number;
	type: string;
	url: string;
	downloadUrl?: string;
	isImage: boolean;
	extractionStatus?: 'ready' | 'empty' | 'ocr_unavailable' | 'unsupported' | 'generated' | 'generated_markdown';
	generated?: boolean;
	knowledgeSaved?: boolean;
	content?: string;
	file?: File | Blob;
};

export type ChatMessageStatus = (typeof CHAT_MESSAGE_STATUSES)[keyof typeof CHAT_MESSAGE_STATUSES];
export type SearchMode = 'none' | 'web' | 'knowledge';

export type AiModelOption = {
	id: string;
	name: string;
	description: string;
	provider: 'groq' | 'gemini';
	badge?: string | null;
	available: boolean;
};

export type MessageRating = {
	id: string;
	score: number;
	comment?: string | null;
	createdAt: string;
	updatedAt: string;
};

export type ChatMessageError = {
	code: string;
	title: string;
	description: string;
	requestId?: string;
	retryable: boolean;
};

export type KnowledgeSource = {
	id: string;
	title: string;
	sourceType: string;
	rating: number | null;
	approach?: Pick<KnowledgeApproach, 'id' | 'name' | 'slug'> | null;
};

export type KnowledgeApproach = {
	id: string;
	name: string;
	slug?: string;
	description: string;
	purpose: string;
	characteristics: string[];
	structure: string[];
	writingGuidelines: string[];
	avoid: string[];
	exampleKnowledgeItemIds: string[];
	rating: number | null;
	isActive: boolean;
	linkedKnowledgeItemsCount?: number;
	createdAt: string;
	updatedAt: string;
};

export type Approach = KnowledgeApproach;
export type ApproachInput = Omit<Approach, 'id' | 'createdAt' | 'updatedAt' | 'linkedKnowledgeItemsCount' | 'slug' | 'rating'> & {
	rating?: number | null;
};

export type KnowledgeFilters = {
	geo: string | null;
	celebrity: string | null;
	offer: string | null;
	news_source: string | null;
};

export type ChatMessage = {
	id: string;
	role: ChatRole;
	content: string;
	status?: ChatMessageStatus;
	attachments?: ChatAttachment[];
	createdAt?: string;
	branchGroupId?: string | null;
	replyToId?: string | null;
	isActive?: boolean;
	rating?: MessageRating | null;
	error?: ChatMessageError | null;
	/** @deprecated Kept while older API responses are normalized. */
	errorCode?: string;
	requestId?: string;
	searchMode?: SearchMode;
	modelId?: string | null;
	knowledgeSources?: KnowledgeSource[];
	knowledgeItem?: Pick<KnowledgeItem, 'id' | 'deletedAt'> &
		Partial<Pick<KnowledgeItem, 'rating' | 'updatedAt'>> | null;
};

export type PreviewFile = {
	name: string;
	size: number;
	type: string;
	url: string;
	revokeOnClose?: boolean;
};

export type ConversationSummary = {
	id: string;
	title: string;
	projectId?: string | null;
	createdAt: string;
	updatedAt: string;
	deletedAt?: string | null;
};

export type Conversation = ConversationSummary & {
	messages: ChatMessage[];
};

export type UserRole = 'user' | 'admin' | 'owner';

export type AuthUser = {
	id: string;
	email: string;
	login: string;
	role: UserRole;
};

export type AdminUser = AuthUser & {
	createdAt: string;
};

export type AdminUsersResult = {
	users: AdminUser[];
	page: number;
	pageSize: number;
	total: number;
	totalPages: number;
};

export type KnowledgeItem = {
	id: string;
	sourceType: 'assistant_message' | 'assistant_file' | 'uploaded_file' | 'manual' | 'rated_content';
	sourceMessageId?: string | null;
	sourceFileId?: string | null;
	title: string;
	content: string;
	mimeType: string;
	fileName: string;
	originalFilename?: string | null;
	rating: number | null;
	approach: KnowledgeApproach | null;
	isActive: boolean;
	metadata: Record<string, unknown>;
	filters: KnowledgeFilters;
	createdAt: string;
	updatedAt?: string | null;
	deletedAt?: string | null;
	downloadUrl?: string | null;
	originalDownloadUrl?: string | null;
};

export type KnowledgeCreateSource = {
	type: 'assistant_message' | 'assistant_file';
	messageId: string;
	fileId?: string;
	title: string;
	content: string;
	rating: number | null;
	fileName?: string;
	mimeType?: string;
	file?: File;
	returnTo?: string;
};

export type KnowledgePageResult = {
	items: KnowledgeItem[];
	pageInfo: { nextCursor: string | null; hasMore: boolean };
};
