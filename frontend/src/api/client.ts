import apiPolicy from "../../../nyx/settings/api.json";
import frontendPolicy from "../../../nyx/settings/frontend.json";
import runtimePolicy from "../../../nyx/settings/runtime.json";
import { scopedRequest } from "./characterScope";
import { isTauriRuntime } from "../lib/desktopWindow";
import { useConnectionStore } from "../stores/connectionStore";
import type {
  Activity,
  ActivitySnapshot,
  Annotation,
  AssignedTask,
  BackendEvent,
  Book,
  BookListItem,
  Bookmark,
  ChatRequest,
  CreationAnnotation,
  ReplyAnnotation,
  CurrentState,
  DesireState,
  EvalRecord,
  EvalStats,
  ExpressionHistory,
  FactScope,
  LlmPromptMessage,
  Memory,
  MemoryFact,
  ConversationMemory,
  MemoryKind,
  KnowledgeSourceRequest,
  KnowledgeSourceResult,
  Paragraph,
  PresenceObservation,
  Progress,
  ProgressInput,
  UserNote,
  UserNoteWithAnnotations,
  PendingQuestion,
  ChatPendingSnapshot,
} from "../types/api";
import { parseChatPending } from "../types/api";

// Development uses Vite proxy; packaged REST and SSE share the loopback endpoint.
export const BASE_URL = import.meta.env.DEV || !isTauriRuntime() ? "" : `http://${runtimePolicy.main._LOCAL_HOST}:${runtimePolicy.main._LOCAL_PORT}`;

// 统一错误处理：成功返回数据、失败 throw，不包裹 {ok, data}。
// fetch 网络错误（TypeError）自然上抛不吞；非 2xx 读 body.detail ?? body.error ?? JSON.stringify(body)，
// 兜底保证 Error.message 非空。
export class ApiRequestError extends Error {
  constructor(public readonly status: number, message: string) {
    super(message);
  }
}

async function assertOk(res: Response): Promise<void> {
  if (res.ok) return;
  let detail: unknown;
  try {
    const body = (await res.json()) as Record<string, unknown>;
    detail = body.detail ?? body.error ?? JSON.stringify(body);
  } catch {
    detail = `HTTP ${res.status}`;
  }
  const message = typeof detail === "string" ? detail : JSON.stringify(detail);
  throw new ApiRequestError(res.status, message || `HTTP ${res.status}`);
}

async function checkedFetch(url: string, init?: RequestInit): Promise<Response> {
  const scoped = scopedRequest(url, init);
  const token = useConnectionStore.getState().token;
  if (token) {
    const headers = new Headers(scoped.init.headers);
    headers.set("Authorization", `Bearer ${token}`);
    scoped.init = { ...scoped.init, headers };
  }
  try {
    const res = await fetch(scoped.url, scoped.init);
    if (res.status === 401 && useConnectionStore.getState().token === token) {
      useConnectionStore.setState({ required: true });
    }
    await assertOk(res);
    return res;
  } finally { scoped.release(); }
}

export async function getCharacterAsset(path: string, signal: AbortSignal): Promise<Blob> {
  const res = await checkedFetch(`${BASE_URL}${path}`, { signal });
  return res.blob();
}

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await checkedFetch(url, init);
  return (await res.json()) as T;
}

export function getInitiativeSettings(signal: AbortSignal): Promise<{ cooldown_minutes: number }> {
  return request(`${BASE_URL}/api/initiative/settings`, { signal });
}

export type AcceptanceReport = {
  started_at: string;
  finished_at: string;
  drivers: {
    name: string;
    status: "passed" | "failed" | "timed_out" | "interrupted" | "not_run";
    duration_ms: number | null;
  }[];
};

export function getAcceptanceReport(signal: AbortSignal): Promise<AcceptanceReport | null> {
  return request(BASE_URL + "/api/e2e-report", { signal, cache: "no-store" });
}

export async function getEvalHistory(signal: AbortSignal): Promise<EvalRecord[]> {
  const limit = apiPolicy.routes.parameters.api_eval_recent_query_le;
  const maxOffset = apiPolicy.routes._MAX_EVAL_OFFSET;
  const records = new Map<string, EvalRecord>();
  for (let offset = 0; offset <= maxOffset; offset += limit) {
    const page = await request<EvalRecord[]>(
      `${BASE_URL}/api/eval/recent?limit=${limit}&offset=${offset}`,
      { signal, cache: "no-store" },
    );
    for (const record of page) records.set(record.id, record);
    if (page.length < limit) break;
  }
  return Array.from(records.values());
}

export function getEvalTotalTokens(signal: AbortSignal): Promise<EvalStats> {
  return request(BASE_URL + "/api/eval/total_tokens", { signal, cache: "no-store" });
}

export function getEvalPrompt(id: string): Promise<LlmPromptMessage[] | null> {
  return request(`${BASE_URL}/api/eval/${encodeURIComponent(id)}/prompt`, { cache: "no-store" });
}

export type SandboxSnapshot = {
  session: string;
  started_at: number;
  now: number;
  messages: {
    id: string;
    timestamp: number;
    correlation_id: string;
    type: "user_message" | "think" | "speak" | "ask" | "initiate_chat" | "mutter";
    content: { message?: string; content?: string };
  }[];
  activities: Activity[];
  memories: Memory[];
  reflections: { id: string; created_at: number; summary: string }[];
  behavior_reflections: { id: string; created_at: number; summary?: string }[];
  desires: DesireState;
  eval: EvalRecord[];
  tokens: EvalStats;
};

export function setSandboxVisibility(visible: boolean): Promise<{ visible: boolean }> {
  return request(BASE_URL + "/api/sandbox/visibility", {
    method: "PUT",
    headers: { "Content-Type": "application/json", "X-Nyx-Client": "desktop" },
    body: JSON.stringify({ visible }),
  });
}

export function startSandbox(): Promise<SandboxSnapshot> {
  return request(BASE_URL + "/api/sandbox", { method: "POST" });
}

export function getSandbox(session: string, signal: AbortSignal): Promise<SandboxSnapshot> {
  return request(BASE_URL + "/api/sandbox/" + encodeURIComponent(session), { signal });
}

export function sandboxAction(
  session: string, operation: "tick" | "chat", requestId: string, message?: string,
): Promise<SandboxSnapshot> {
  return request(BASE_URL + "/api/sandbox/" + encodeURIComponent(session) + "/" + operation, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ request_id: requestId, message }),
  });
}

export function getSandboxPrompt(session: string, id: string): Promise<LlmPromptMessage[] | null> {
  return request(
    BASE_URL + "/api/sandbox/" + encodeURIComponent(session) + "/eval/" + encodeURIComponent(id) + "/prompt",
  );
}

export function saveInitiativeSettings(cooldownMinutes: number, signal: AbortSignal): Promise<{ cooldown_minutes: number }> {
  return request(`${BASE_URL}/api/initiative/settings`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ cooldown_minutes: cooldownMinutes }),
    signal,
  });
}

export async function postChat(
  message: string,
  replyTo?: string,
  discussion?: boolean | null,
  annotation?: ReplyAnnotation,
): Promise<{ event_id: string; annotation_persistence?: "recorded" | "pending" }> {
  const body: ChatRequest = { message };
  if (replyTo !== undefined) body.reply_to = replyTo;
  if (discussion !== undefined) body.discussion = discussion;
  if (annotation !== undefined) body.annotation = annotation;
  return request(`${BASE_URL}/api/chat`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export type PhotoDraft = { file: File; requestId: string };

export type ChatPhoto = {
  id: string;
  timestamp: number;
  caption: string;
  description: string;
};

function photoForm(photo: PhotoDraft, message: string, requestId = photo.requestId): FormData {
  const form = new FormData();
  form.set("image", photo.file);
  form.set("request_id", requestId);
  form.set("message", message);
  return form;
}

export function postChatPhoto(
  photo: PhotoDraft, message: string, replyTo?: string, discussion?: boolean | null,
): Promise<{ event_id: string; annotation_persistence?: "recorded" | "pending" }> {
  const body = photoForm(photo, message);
  if (replyTo !== undefined) body.set("reply_to", replyTo);
  if (discussion !== undefined && discussion !== null) body.set("discussion", String(discussion));
  return request(BASE_URL + "/api/chat/photos", { method: "POST", body });
}

export function postBranchPhoto(
  branch: string, requestId: string, head: string, message: string, photo: PhotoDraft,
): Promise<ConversationTurn> {
  const body = photoForm(photo, message, requestId);
  body.set("expected_head", head);
  return request(BASE_URL + "/api/chat/branches/" + encodeURIComponent(branch) + "/photos", {
    method: "POST", body,
  });
}

function photoQuery(branch: string | null): URLSearchParams {
  const parameters = new URLSearchParams();
  if (branch !== null) parameters.set("branch_id", branch);
  return parameters;
}

export function getChatPhotos(
  branch: string | null, before?: string, signal?: AbortSignal,
): Promise<{ photos: ChatPhoto[]; has_more: boolean }> {
  const parameters = photoQuery(branch);
  if (before !== undefined) parameters.set("before", before);
  return request(BASE_URL + "/api/chat/photos?" + parameters, { signal });
}

export async function getChatPhotoImage(
  id: string, branch: string | null, signal: AbortSignal, thumbnail = false,
): Promise<Blob> {
  const parameters = photoQuery(branch);
  if (thumbnail) parameters.set("thumbnail", "true");
  const res = await checkedFetch(
    BASE_URL + "/api/chat/photos/" + encodeURIComponent(id) + "?" + parameters,
    { signal },
  );
  return res.blob();
}

export type ConversationBranch = {
  id: string;
  parent_id: string | null;
  cut_turn_id: string;
  head_turn_id: string;
  created_at: number;
  name: string | null;
  before_turn: boolean;
};

export type ConversationTurn = {
  id: string;
  position: number;
  timestamp: number;
  inputs: { id: string; text: string; photo_id?: string | null }[];
  reply: string;
  reply_kind: "speak" | "ask" | null;
  annotation: ReplyAnnotation | null;
  answered_attempt_id?: string | null;
};

export function getConversationBranches(signal?: AbortSignal): Promise<ConversationBranch[]> {
  return request(BASE_URL + "/api/chat/branches", { signal });
}

export function getConversationTurns(branch: string | null, before?: number): Promise<{
  turns: ConversationTurn[];
  has_more: boolean;
  head_turn_id: string | null;
}> {
  const parameters = new URLSearchParams();
  if (branch !== null) parameters.set("branch_id", branch);
  if (before !== undefined) parameters.set("before", String(before));
  return request(BASE_URL + "/api/chat/turns?" + parameters.toString());
}

export function forkConversation(
  requestId: string, parent: string | null, cutTurn: string, name: string, beforeTurn: boolean,
): Promise<ConversationBranch> {
  return request(BASE_URL + "/api/chat/branches", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      request_id: requestId, parent_id: parent, cut_turn_id: cutTurn, name, before_turn: beforeTurn,
    }),
  });
}

export function sendConversationBranch(
  branch: string, requestId: string, head: string, message: string, annotation?: ReplyAnnotation,
): Promise<ConversationTurn> {
  return request(BASE_URL + "/api/chat/branches/" + encodeURIComponent(branch) + "/turns", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ request_id: requestId, expected_head: head, message, annotation }),
  });
}

export async function postKnowledgeSource(body: KnowledgeSourceRequest): Promise<KnowledgeSourceResult> {
  return request<KnowledgeSourceResult>(`${BASE_URL}/api/knowledge/sources`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export async function getPendingQuestions(): Promise<{
  server_now: number;
  questions: PendingQuestion[];
}> {
  return request<{ server_now: number; questions: PendingQuestion[] }>(
    `${BASE_URL}/api/questions/pending`,
  );
}

export async function getChatPending(): Promise<ChatPendingSnapshot> {
  const result = parseChatPending(await request<unknown>(`${BASE_URL}/api/chat/pending`));
  if (result === null) throw new Error(frontendPolicy.copy.client.text);
  return result;
}

export async function pauseQuestion(attemptId: string): Promise<PendingQuestion> {
  return request<PendingQuestion>(`${BASE_URL}/api/questions/${encodeURIComponent(attemptId)}/pause`, {
    method: "POST",
  });
}

export async function resumeQuestion(attemptId: string): Promise<PendingQuestion> {
  return request<PendingQuestion>(`${BASE_URL}/api/questions/${encodeURIComponent(attemptId)}/resume`, {
    method: "POST",
  });
}

export async function answerResearchQuestion(
  attemptId: string, answer: string, requestId: string,
): Promise<void> {
  await request(`${BASE_URL}/api/questions/${encodeURIComponent(attemptId)}/answer`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ answer, request_id: requestId }),
  });
}

export async function getState(): Promise<CurrentState> {
  return request<CurrentState>(`${BASE_URL}/api/state`);
}

export async function postObserve(
  observation: PresenceObservation,
  signal?: AbortSignal,
): Promise<{ event_id: string }> {
  return request<{ event_id: string }>(`${BASE_URL}/api/observe`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Nyx-Client": "desktop" },
    body: JSON.stringify(observation),
    signal,
  });
}

export async function getDesires(): Promise<DesireState> {
  return request<DesireState>(`${BASE_URL}/api/desires`);
}

export async function getMemories(kind: MemoryKind | null = null): Promise<Memory[]> {
  const params = kind === null ? "" : `?kind=${kind}`;
  return request<Memory[]>(`${BASE_URL}/api/memories${params}`);
}

export async function getMemorySearch(query: string, kind: MemoryKind | null = null): Promise<Memory[]> {
  const params = new URLSearchParams({ q: query });
  if (kind !== null) params.set("kind", kind);
  return request<Memory[]>(`${BASE_URL}/api/memories/search?${params.toString()}`);
}

export async function getRecentFacts(limit = 64, scope: FactScope = "profile"): Promise<MemoryFact[]> {
  const bounded = Math.max(0, Math.min(64, Math.floor(limit)));
  return request<MemoryFact[]>(`${BASE_URL}/api/memories/facts?limit=${bounded}&scope=${scope}`);
}

export async function getActivity(): Promise<ActivitySnapshot> {
  return request<ActivitySnapshot>(`${BASE_URL}/api/activity`);
}

export async function getActivityResults(params?: {
  limit?: number;
  offset?: number;
  activity_type?: "creation";
}): Promise<Activity[]> {
  const sp = new URLSearchParams();
  if (params?.limit !== undefined) sp.set("limit", String(params.limit));
  if (params?.offset !== undefined) sp.set("offset", String(params.offset));
  if (params?.activity_type !== undefined)
    sp.set("activity_type", params.activity_type);
  const qs = sp.toString();
  return request<Activity[]>(
    `${BASE_URL}/api/activity/results${qs ? `?${qs}` : ""}`,
  );
}

export async function getCreationAnnotations(
  activityId: string,
): Promise<CreationAnnotation[]> {
  return request<CreationAnnotation[]>(
    BASE_URL + "/api/creations/" + encodeURIComponent(activityId) + "/annotations",
  );
}

export async function addCreationAnnotation(
  activityId: string,
  payload: Pick<
    CreationAnnotation,
    "selected_text" | "selection_start" | "selection_end" | "comment"
  >,
): Promise<CreationAnnotation> {
  return request<CreationAnnotation>(
    BASE_URL + "/api/creations/" + encodeURIComponent(activityId) + "/annotations",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
  );
}

export async function getTasks(): Promise<AssignedTask[]> {
  return request<AssignedTask[]>(`${BASE_URL}/api/tasks`);
}

export async function createWebTask(url: string): Promise<AssignedTask> {
  return request<AssignedTask>(`${BASE_URL}/api/tasks/web`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ url }),
  });
}

export async function createBrowserSurveyTask(url: string): Promise<AssignedTask> {
  return request<AssignedTask>(`${BASE_URL}/api/tasks/browser-survey`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ url }),
  });
}

export async function createBookTask(
  bookId: string,
  targetParagraph: number,
): Promise<AssignedTask> {
  return request<AssignedTask>(`${BASE_URL}/api/tasks/book`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      book_id: bookId,
      target_paragraph: targetParagraph,
    }),
  });
}

export async function getEventsLog(params?: {
  limit?: number;
  event_type?: string;
  correlation_id?: string;
  after?: string;
}): Promise<BackendEvent[]> {
  const sp = new URLSearchParams();
  if (params?.limit !== undefined) sp.set("limit", String(params.limit));
  if (params?.event_type !== undefined) sp.set("event_type", params.event_type);
  if (params?.correlation_id !== undefined)
    sp.set("correlation_id", params.correlation_id);
  if (params?.after !== undefined) sp.set("after", params.after);
  const qs = sp.toString();
  return request<BackendEvent[]>(`${BASE_URL}/api/events/log${qs ? `?${qs}` : ""}`);
}

export async function getExpressionHistory(limit = 100): Promise<ExpressionHistory> {
  return request<ExpressionHistory>(`${BASE_URL}/api/expression/history?limit=${limit}`);
}

// ---- 阅读（概览见 docs/facts/reading-system-facts.md）----

export type ScheduledItem = {
  id: string;
  version: number;
  origin: string;
  action: string;
  note: string;
  status: string;
  recurrence: "once" | "daily" | "weekly" | "workdays";
  next_local_time: string | null;
};

type PlanFields = { title: string; completed: boolean };
export type CalendarEvent = PlanFields & {
  kind: "event";
  start: string;
  end: string;
  remind: boolean;
  repeat_daily: boolean;
  repeat_until: string | null;
};
export type PersonalGoal = PlanFields & {
  kind: "short_goal" | "long_goal";
  start: string | null;
  end: string | null;
  checkpoint: string | null;
  progress: string;
};
export type PlanInput = CalendarEvent | PersonalGoal;
export type PersonalPlan = { id: string; version: number } & (
  (CalendarEvent & { occurrence_day?: string; series_start?: string; series_end?: string })
  | (PersonalGoal & { progress_updated_at: number })
);

function planForLocalInputs(item: PersonalPlan): PersonalPlan {
  if (item.kind === "event") {
    return {
      ...item, start: item.start.slice(0, 16), end: item.end.slice(0, 16),
      series_start: item.series_start?.slice(0, 16), series_end: item.series_end?.slice(0, 16),
    };
  }
  return {
    ...item,
    start: item.start?.slice(0, 16) ?? null,
    end: item.end?.slice(0, 16) ?? null,
    checkpoint: item.checkpoint?.slice(0, 16) ?? null,
  };
}

export async function getPersonalPlans(start: string, end: string, signal: AbortSignal): Promise<PersonalPlan[]> {
  const query = new URLSearchParams({ start, end });
  const items = await request<PersonalPlan[]>(`${BASE_URL}/api/plans?${query}`, {
    signal, cache: "no-store",
  });
  return items.map(planForLocalInputs);
}

export async function savePersonalPlan(
  id: string, data: PlanInput, version?: number,
): Promise<PersonalPlan> {
  const query = version === undefined ? "" : `?version=${version}`;
  const saved = await request<PersonalPlan>(`${BASE_URL}/api/plans/${encodeURIComponent(id)}${query}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
  return planForLocalInputs(saved);
}

export async function deletePersonalPlan(id: string, version: number): Promise<void> {
  await checkedFetch(`${BASE_URL}/api/plans/${encodeURIComponent(id)}?version=${version}`, {
    method: "DELETE",
  });
}

export async function completePlanOccurrence(
  id: string, version: number, day: string, completed: boolean,
): Promise<void> {
  await checkedFetch(`${BASE_URL}/api/plans/${encodeURIComponent(id)}/occurrences/${encodeURIComponent(day)}?version=${version}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ completed }),
  });
}

export function getSchedules(signal?: AbortSignal): Promise<ScheduledItem[]> {
  return request(`${BASE_URL}/api/initiative/schedules`, { signal });
}

export function changeSchedule(
  id: string,
  version: number,
  operation: "pause" | "resume" | "skip" | "reschedule" | "cancel",
  localTime?: string,
): Promise<ScheduledItem> {
  return request(`${BASE_URL}/api/initiative/schedules/${encodeURIComponent(id)}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ version, operation, local_time: localTime }),
  });
}

export async function getBooks(): Promise<BookListItem[]> {
  return request<BookListItem[]>(`${BASE_URL}/api/books`);
}

export async function getBookParagraphs(
  bookId: string,
  from: number,
  to: number,
  signal?: AbortSignal,
): Promise<Paragraph[]> {
  return request<Paragraph[]>(
    `${BASE_URL}/api/books/${bookId}/paragraphs?from=${from}&to=${to}`, { signal },
  );
}

export async function getProgress(bookId: string): Promise<Progress> {
  return request<Progress>(`${BASE_URL}/api/progress/${bookId}`);
}

export async function putProgress(
  bookId: string,
  p: ProgressInput,
): Promise<Progress> {
  return request<Progress>(`${BASE_URL}/api/progress/${bookId}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(p),
  });
}

// 唯一 multipart 端点：FormData + file 字段，不设 Content-Type（浏览器自动带 boundary）。
export async function importBook(file: File): Promise<Book> {
  const form = new FormData();
  form.append("file", file);
  return request<Book>(`${BASE_URL}/api/books`, { method: "POST", body: form });
}

export async function evaluateImpulse(
  bookId: string,
  paragraphIndex: number,
  lastParagraphIndex: number,
): Promise<{ triggered: string[] }> {
  return request<{ triggered: string[] }>(`${BASE_URL}/api/impulse/evaluate`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      book_id: bookId,
      paragraph_index: paragraphIndex,
      last_paragraph_index: lastParagraphIndex,
    }),
  });
}

// 章末/整本检测（阅读器追赶循环调用）。
export async function checkChapterBoundary(
  bookId: string,
  nyxPosition: number,
): Promise<{ is_boundary: boolean; book_finished: boolean }> {
  return request<{ is_boundary: boolean; book_finished: boolean }>(
    `${BASE_URL}/api/notes/check-chapter-boundary`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ book_id: bookId, nyx_position: nyxPosition }),
    },
  );
}

// ---- 笔记----

export async function getNotes(bookId: string): Promise<UserNoteWithAnnotations[]> {
  return request<UserNoteWithAnnotations[]>(`${BASE_URL}/api/notes/${bookId}`);
}

export async function createUserNote(p: {
  book_id: string;
  paragraph_id?: string | null;
  content: string;
  selected_text?: string | null;
  selection_start?: number | null;
  selection_end?: number | null;
}): Promise<UserNote> {
  return request<UserNote>(`${BASE_URL}/api/notes/user`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(p),
  });
}

export async function updateUserNote(id: string, content: string, expected_revision?: number): Promise<UserNote> {
  return request<UserNote>(`${BASE_URL}/api/notes/user/${id}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ content, expected_revision }),
  });
}

// 204 No Content：无 body，走 request() 会 res.json() 抛，这里直接 fetch + assertOk。
export async function deleteUserNote(id: string): Promise<void> {
  const res = await checkedFetch(`${BASE_URL}/api/notes/user/${id}`, { method: "DELETE" });
  await assertOk(res);
}

// show_to_nyx 在 LLM 空/失败时回 null（200 null，非错误），故返回 Annotation | null。
export async function showNoteToNyx(noteId: string): Promise<Annotation | null> {
  return request<Annotation | null>(`${BASE_URL}/api/notes/${noteId}/show-to-nyx`, {
    method: "POST",
  });
}

export async function getBookmarks(bookId: string): Promise<Bookmark[]> {
  return request<Bookmark[]>(`${BASE_URL}/api/bookmarks/${bookId}`);
}

export async function createBookmark(
  bookId: string,
  paragraphId: string,
): Promise<Bookmark> {
  return request<Bookmark>(`${BASE_URL}/api/bookmarks`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ book_id: bookId, paragraph_id: paragraphId }),
  });
}

export async function deleteBookmark(id: string): Promise<void> {
  const res = await checkedFetch(`${BASE_URL}/api/bookmarks/${id}`, {
    method: "DELETE",
  });
  await assertOk(res);
}

// ---- eval 记账----

export type CharacterRecord = {
  id: string; name: string;
  status: "STARTING" | "RUNNING" | "FAILED" | "STOPPING" | "ARCHIVED";
  error: string | null; sync_error: string | null; assets: Record<string, string>;
};
type CharacterStatusResponse = {
  characters: CharacterRecord[]; selection_revision: number;
};

export async function getNyx(): Promise<{ character: CharacterRecord | null; revision: number }> {
  const response = await request<CharacterStatusResponse>(BASE_URL + "/api/characters");
  return {
    character: response.characters.find((character) => character.id === "nyx") ?? null,
    revision: response.selection_revision,
  };
}
export function pairDevice(code: string, name: string): Promise<{
  device_id: string; access_token: string;
}> {
  return fetch(`${BASE_URL}/api/devices/pair`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ code, name }),
  }).then(async (res) => {
    if (res.status === 401) throw new Error(frontendPolicy.copy.App.pairing_invalid);
    await assertOk(res);
    return res.json() as Promise<{ device_id: string; access_token: string }>;
  });
}
export function createPairingCode(name: string): Promise<{
  code: string; expires_at: number;
}> {
  return request(`${BASE_URL}/api/devices/pairing`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name }),
  });
}
export type DeviceRecord = {
  id: string; name: string; created_at: number; revoked_at: number | null;
};
export function getDevices(): Promise<DeviceRecord[]> {
  return request(`${BASE_URL}/api/devices`);
}
export function revokeDevice(id: string): Promise<void> {
  return checkedFetch(`${BASE_URL}/api/devices/${encodeURIComponent(id)}`, {
    method: "DELETE",
  }).then(() => undefined);
}
export type CharacterCardDetail = {
  id: string;
  name: string;
  inner_document: import("../types/api").InnerTopic[];
  schema_version: number;
  long_term_desires: { type: string; name: string; description: string; strength: number; subtopics: string[] }[];
  assets: Record<string, string>;
  canon: string;
  character_reference: string;
};
export function getCharacterCard(id: string, signal: AbortSignal): Promise<CharacterCardDetail> {
  return request(`${BASE_URL}/api/characters/${encodeURIComponent(id)}/card`, { signal });
}
export function getConversationMemories(query = "", offset = 0): Promise<ConversationMemory[]> {
  const params = new URLSearchParams({ q: query, offset: String(offset), limit: "100" });
  return request<ConversationMemory[]>(`${BASE_URL}/api/memories/conversations?${params}`);
}

export async function getResearchRuns(): Promise<import("../stores/behaviorStore").ResearchRun[]> {
  return request(`${BASE_URL}/api/research/runs`);
}

export async function getResearchPaths(page: number): Promise<import("../stores/behaviorStore").ResearchPathsPage> {
  return request(`${BASE_URL}/api/research/paths?page=${page}`);
}
export async function getBehaviorReflections(): Promise<import("../stores/behaviorStore").BehaviorReflection[]> {
  return request(`${BASE_URL}/api/behavior/reflections`);
}
export async function getSkillVersions(name: string): Promise<import("../stores/behaviorStore").SkillVersion[]> {
  return request(`${BASE_URL}/api/skills/${encodeURIComponent(name)}/versions`);
}
export async function resumeResearch(id: string): Promise<unknown> {
  return request(`${BASE_URL}/api/research/runs/${encodeURIComponent(id)}/resume`, {
    method: "POST",
  });
}

export async function cancelResearch(id: string): Promise<unknown> {
  return request(`${BASE_URL}/api/research/runs/${encodeURIComponent(id)}/cancel`, { method: "POST" });
}
