// 后端类型的 TS 镜像：字段名 = 后端 JSON 键（snake_case 零映射）。
// 情绪枚举值（与后端 StrEnum 一致）：runtime 数组 + 派生类型（单一来源，避免两份清单漂移）
export const EMOTION_CATEGORIES = [
  "neutral",
  "happy",
  "sad",
  "angry",
  "worried",
  "shy",
  "sleepy",
  "thinking",
] as const;

export type EmotionCategory = (typeof EMOTION_CATEGORIES)[number];

/** 运行时收窄：wire JSON 可能发非法枚举值，用同一份清单校验后再当 EmotionCategory 用。 */
export function isEmotionCategory(v: unknown): v is EmotionCategory {
  return (
    typeof v === "string" &&
    (EMOTION_CATEGORIES as readonly string[]).includes(v)
  );
}

export type EnergyState = "energetic" | "okay" | "tired" | "exhausted" | "drained";

export type PresenceObservation = {
  sample_id?: string;
  character_id?: string;
  selection_revision?: number;
  presence: Presence;
  window_title: string;
  idle_seconds: number;
  sampled_at: number;
};

export type Presence = "online" | "away" | "busy";

export interface ReplyAnnotation {
  reply_event_id: string;
  quote: string;
  comment: string;
}

export function isReplyAnnotation(value: unknown): value is ReplyAnnotation {
  if (typeof value !== "object" || value === null) return false;
  const item = value as Record<string, unknown>;
  return ([ ["reply_event_id", 128], ["quote", 2000], ["comment", 2000] ] as const)
    .every(([key, limit]) => typeof item[key] === "string" &&
      item[key].trim().length > 0 && Array.from(item[key]).length <= limit);
}

export interface ChatRequest {
  message: string;
  discussion?: boolean | null;
  reply_to?: string;
  annotation?: ReplyAnnotation;
}

export type InnerTopic = {
  section: string;
  id: string;
  title: string;
  content: string;
};
export type InnerDocument = {
  topics: InnerTopic[];
  revision: number;
  updated_at: number;
};

export type CurrentState = {
  valence: number; // [-1, 1]
  arousal: number; // [0, 1]
  emotion: EmotionCategory;
  inner_document: InnerDocument;
  energy: number; // [0, 100]
  energy_state: EnergyState;
  current_activity: string | null; // ActivityType 值；核心先行仅展示，用 string 放宽
  active_desires: unknown[]; // 核心先行不消费，占位
};

/** SSE 帧公共头。 */
type SseBase = {
  event_id: string; // 事件唯一 id
  correlation_id: string; // 溯源：上游 correlation_id（根事件 = 自身 id）
  timestamp: number; // 后端 Event.timestamp，epoch 秒
};

/** 文本事件类型：internal_text_event 包装成 {"content": string}。 */
export type TextEventType =
  | "speak"
  | "ask"
  | "think"
  | "mutter"
  | "initiate_chat";

/** 文本事件帧：content 为纯文本。 */
export type TextEvent<T extends TextEventType> = SseBase & {
  event: T;
  content: string;
  kind?: "chat_ask" | "reading_question" | "initiate_chat" | "scheduled" | "research_question";
  book_id?: string;
  schedule_id?: string;
  plan_id?: string;
  attempt_id?: string;
  expires_at?: number;
  reply_complete?: true;
  reply_to_event_ids?: string[];
  answered_attempt_id?: string;
  is_question?: boolean;
};

type ReplyDispositionEvent = SseBase & {
  event: "reply_disposition";
  decision: "recorded" | "deferred";
};

export type ChatPendingSnapshot = {
  server_now: number;
  items: { event_id: string; timestamp: number;
    status: "pending" | "processing" | "retry_wait" | "dead_letter" }[];
  truncated: boolean;
};

export function hasValidReplyCoverage(data: Record<string, unknown>, root: string): boolean {
  if (!("reply_complete" in data) && !("reply_to_event_ids" in data)) return true;
  const ids = data.reply_to_event_ids;
  return data.reply_complete === true && Array.isArray(ids) && ids.length >= 1 && ids.length <= 32
    && ids.every((id: unknown) => typeof id === "string" && id.length > 0)
    && new Set(ids).size === ids.length && ids[0] === root;
}

export function parseChatPending(data: unknown): ChatPendingSnapshot | null {
  if (!isRecord(data) || !isFiniteNumber(data.server_now)
    || !Number.isFinite(new Date(data.server_now * 1000).getTime())
    || typeof data.truncated !== "boolean" || !Array.isArray(data.items) || data.items.length > 1000) return null;
  const ids = new Set<string>();
  for (const item of data.items as unknown[]) {
    if (!isRecord(item) || typeof item.event_id !== "string" || !item.event_id
      || ids.has(item.event_id) || !isFiniteNumber(item.timestamp)
      || !Number.isFinite(new Date(item.timestamp * 1000).getTime())
      || typeof item.status !== "string"
      || !["pending", "processing", "retry_wait", "dead_letter"].includes(item.status)) return null;
    ids.add(item.event_id);
  }
  return data as ChatPendingSnapshot;
}

export type QuestionStatus = "waiting" | "claimed" | "answered" | "expired" | "failed";

export type PendingQuestion = {
  attempt_id: string;
  kind: "chat_ask" | "reading_question" | "initiate_chat" | "scheduled" | "research_question";
  text: string;
  created_at: number;
  expires_at?: number;
  status: QuestionStatus;
  paused_at: number | null;
  server_now: number;
};

/** 用户消息回显：后端 main.py 裸 {"message": string}（非 internal_text_event，键名不同）。 */
export type UserMessageEvent = SseBase & {
  event: "user_message";
  message: string;
  photo_id?: string;
  annotation?: ReplyAnnotation;
};

export type AnnotationFeedbackEvent = SseBase & ReplyAnnotation & {
  event: "annotation_feedback";
  user_event_id: string;
};

/** 情感更新帧：{valence, arousal, emotion}。 */
export type EmotionUpdateEvent = SseBase & {
  event: "emotion_update";
  valence: number;
  arousal: number;
  emotion: EmotionCategory;
};

/** 反思完成帧：摘要与文档变化标志，用于刷新内在状态和反思记录。 */
export type ReflectionDoneEvent = SseBase & {
  event: "reflection_done";
  summary: string;
  document_changed: boolean;
};

// ---- 阅读事件（概览见 docs/facts/reading-system-facts.md）----
export type QuestionSubtype =
  | "question_knowledge"
  | "question_personal"
  | "question_reflective"
  | "quote_question";

/** 读到精彩处碎碎念：{content, book_id, paragraph_index}。 */
export type ReadingMutterEvent = SseBase & {
  event: "reading_mutter";
  content: string;
  book_id: string;
  paragraph_index: number;
};

/** 冲动提问：subtype 四子型之一；selected_text 仅 quote_question 非空。 */
export type ReadingQuestionEvent = SseBase & {
  event: "reading_question";
  content: string;
  subtype: QuestionSubtype;
  book_id: string;
  paragraph_index: number;
  selected_text: string | null;
  attempt_id?: string;
  expires_at?: number;
};

/** 记忆联想（每个命中记忆一条）：snippet 为 summary/content 截断 ~80 字。 */
export type ReadingAssociationEvent = SseBase & {
  event: "reading_association";
  memory_id: string;
  snippet: string;
  book_id: string;
  paragraph_index: number;
};

/** 后台/其他窗口写入后的阅读进度广播；revision 是服务端单调 CAS 版本。 */
export type ReadingProgressEvent = SseBase & {
  event: "reading_progress";
  book_id: string;
  user_position: number;
  nyx_position: number;
  reading_speed: number;
  read_count: number;
  revision: number;
};

type OpaqueEventType =
  | "clock_tick"
  | "observation_state"
  | "behavior_reflection"
  | "behavior_progress"
  | "research_progress"
  | "reflection"
  | "memory_created"
  | "memory_promoted"
  | "desire_generated"
  | "desire_satisfied"
  | "desire_expired"
  | "activity_start"
  | "activity_progress"
  | "activity_end"
  | "activity_interrupted"
  | "task_updated";
type OpaqueEvent = SseBase & { event: OpaqueEventType } & Record<string, unknown>;

/** SSE 帧：按 event 值判别联合——键名错位在编译期即拦（曾放过 user_message 读 content 的 bug）。 */
export type SseEvent =
  | TextEvent<"speak">
  | TextEvent<"ask">
  | TextEvent<"think">
  | TextEvent<"mutter">
  | TextEvent<"initiate_chat">
  | ReplyDispositionEvent
  | UserMessageEvent
  | AnnotationFeedbackEvent
  | EmotionUpdateEvent
  | ReflectionDoneEvent
  | ReadingMutterEvent
  | ReadingQuestionEvent
  | ReadingAssociationEvent
  | ReadingProgressEvent
  | OpaqueEvent;

export type ConnectionState = "connecting" | "open" | "closed";

const OPAQUE_EVENT_TYPES = new Set<OpaqueEventType>([
  "clock_tick",
  "observation_state",
  "reflection",
  "behavior_reflection",
  "behavior_progress",
  "research_progress",
  "memory_created",
  "memory_promoted",
  "desire_generated",
  "desire_satisfied",
  "desire_expired",
  "activity_start",
  "activity_progress",
  "activity_end",
  "activity_interrupted",
  "task_updated",
]);

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function isFiniteNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function isPositiveInteger(value: unknown): value is number {
  return isFiniteNumber(value) && Number.isInteger(value) && value >= 1;
}

function isNonNegativeInteger(value: unknown): value is number {
  return isFiniteNumber(value) && Number.isInteger(value) && value >= 0;
}

function isQuestionSubtype(value: unknown): value is QuestionSubtype {
  return (
    value === "question_knowledge" ||
    value === "question_personal" ||
    value === "question_reflective" ||
    value === "quote_question"
  );
}

/** SSE 信任边界：只把结构完整的业务帧交给 store，非法载荷直接跳过。 */
export function parseSseEvent(type: string, data: unknown): SseEvent | null {
  if (!isRecord(data)) return null;
  const { event_id, correlation_id, timestamp } = data;
  if (
    typeof event_id !== "string" ||
    typeof correlation_id !== "string" ||
    !isFiniteNumber(timestamp) ||
    !Number.isFinite(new Date(timestamp * 1000).getTime())
  ) {
    return null;
  }
  const base = { event_id, correlation_id, timestamp };
  if (type === "reply_disposition") {
    const decision = data.decision;
    return correlation_id && (decision === "recorded" || decision === "deferred")
      ? { ...base, event: type, decision }
      : null;
  }
  if (["speak", "ask", "think", "mutter", "initiate_chat"].includes(type)) {
    if ((type === "speak" || type === "ask") && !hasValidReplyCoverage(data, correlation_id)) return null;
    return typeof data.content === "string"
      ? ({
          ...base,
          event: type,
          content: data.content,
          ...(data.kind === "research_question" ? { kind: data.kind } : {}),
          ...(typeof data.book_id === "string" ? { book_id: data.book_id } : {}),
          ...(typeof data.schedule_id === "string" ? { schedule_id: data.schedule_id } : {}),
          ...(typeof data.plan_id === "string" ? { plan_id: data.plan_id } : {}),
          ...(typeof data.attempt_id === "string" ? { attempt_id: data.attempt_id } : {}),
          ...(isFiniteNumber(data.expires_at) ? { expires_at: data.expires_at } : {}),
          ...(typeof data.is_question === "boolean" ? { is_question: data.is_question } : {}),
          ...(data.reply_complete === true ? {
            reply_complete: true, reply_to_event_ids: data.reply_to_event_ids,
            ...(typeof data.answered_attempt_id === "string"
              ? { answered_attempt_id: data.answered_attempt_id } : {}),
          } : {}),
        } as SseEvent)
      : null;
  }
  if (type === "user_message") {
    if (data.annotation != null && !isReplyAnnotation(data.annotation)) return null;
    if (data.photo_id != null && typeof data.photo_id !== "string") return null;
    return typeof data.message === "string"
      ? ({ ...base, event: type, message: data.message,
          ...(isReplyAnnotation(data.annotation) ? { annotation: data.annotation } : {}),
          ...(typeof data.photo_id === "string" ? { photo_id: data.photo_id } : {}),
        } as UserMessageEvent)
      : null;
  }
  if (type === "annotation_feedback") {
    return isReplyAnnotation(data) && typeof data.user_event_id === "string"
      ? { ...base, event: type, reply_event_id: data.reply_event_id,
          quote: data.quote, comment: data.comment, user_event_id: data.user_event_id }
      : null;
  }
  if (type === "emotion_update") {
    return isFiniteNumber(data.valence) &&
      isFiniteNumber(data.arousal) &&
      isEmotionCategory(data.emotion)
      ? ({ ...base, event: type, valence: data.valence, arousal: data.arousal, emotion: data.emotion } as EmotionUpdateEvent)
      : null;
  }
  if (type === "reflection_done") {
    return typeof data.summary === "string" && typeof data.document_changed === "boolean"
      ? ({ ...base, event: type, summary: data.summary, document_changed: data.document_changed } as ReflectionDoneEvent)
      : null;
  }
  if (type === "reading_mutter") {
    return typeof data.content === "string" && typeof data.book_id === "string" && isPositiveInteger(data.paragraph_index)
      ? ({ ...base, event: type, content: data.content, book_id: data.book_id, paragraph_index: data.paragraph_index } as ReadingMutterEvent)
      : null;
  }
  if (type === "reading_question") {
    return typeof data.content === "string" && isQuestionSubtype(data.subtype) &&
      typeof data.book_id === "string" && isPositiveInteger(data.paragraph_index) &&
      (data.selected_text === null || typeof data.selected_text === "string")
      ? ({
          ...base,
          event: type,
          content: data.content,
          subtype: data.subtype,
          book_id: data.book_id,
          paragraph_index: data.paragraph_index,
          selected_text: data.selected_text,
          ...(typeof data.attempt_id === "string" ? { attempt_id: data.attempt_id } : {}),
          ...(isFiniteNumber(data.expires_at) ? { expires_at: data.expires_at } : {}),
        } as ReadingQuestionEvent)
      : null;
  }
  if (type === "reading_association") {
    return typeof data.memory_id === "string" && typeof data.snippet === "string" &&
      typeof data.book_id === "string" && isPositiveInteger(data.paragraph_index)
      ? ({ ...base, event: type, memory_id: data.memory_id, snippet: data.snippet, book_id: data.book_id, paragraph_index: data.paragraph_index } as ReadingAssociationEvent)
      : null;
  }
  if (type === "reading_progress") {
    return typeof data.book_id === "string" && isPositiveInteger(data.user_position) &&
      isPositiveInteger(data.nyx_position) && isPositiveInteger(data.reading_speed) &&
      isNonNegativeInteger(data.read_count) && isNonNegativeInteger(data.revision)
      ? ({ ...base, event: type, book_id: data.book_id, user_position: data.user_position, nyx_position: data.nyx_position, reading_speed: data.reading_speed, read_count: data.read_count, revision: data.revision } as ReadingProgressEvent)
      : null;
  }
  return OPAQUE_EVENT_TYPES.has(type as OpaqueEventType)
    ? ({ ...base, event: type } as OpaqueEvent)
    : null;
}

// ---- 欲望（nyx/types.py DesireState）----
export type DesireType = "interaction" | "exploration" | "creation" | "rest";
export type DesireStatus =
  | "pending"
  | "active"
  | "awaiting_reply"
  | "satisfied"
  | "expired"
  | "suppressed";

export type Goal = {
  action: "read" | "write" | "observe" | "converse" | "rest"; // GoalAction
  count: number;
  topic: string | null;
  completion_condition: string | null;
};

export type ShortTermDesire = {
  id: string;
  created_at: number;
  type: DesireType;
  strength: number;
  description: string;
  goal: Goal | null;
  retry_count: number;
  status: DesireStatus;
  goal_progress: number;
  parent_long_term_id: string | null;
};

export type LongTermDesire = {
  id: string;
  created_at: number;
  type: DesireType;
  name: string;
  description: string;
  strength: number;
  progress: number;
  subtopics: string[];
};

export type DesireValue = {
  type: DesireType;
  value: number;
  expression_weight: number;
  suppression_threshold: number;
  updated_at: number;
};

export type DesireState = {
  values: DesireValue[];
  short_term: ShortTermDesire[];
  long_term: LongTermDesire[];
};

// ---- 记忆（nyx/types.py Memory）----
export type MemoryType = "short_term" | "long_term";
export type SearchMode = "keyword" | "vector" | "association";
export type MemoryKind =
  | "episode"
  | "user_profile"
  | "knowledge"
  | "reading"
  | "activity"
  | "interaction"
  | "lesson"
  | "behavior_reflection"
  | "behavior_progress"
  | "research_progress"
  | "reflection";
export type FactScope = "profile" | "conversation" | "knowledge";

export type Memory = {
  id: string;
  created_at: number;
  content: string;
  kind: MemoryKind;
  topics: string[];
  summary: string;
  freshness: number;
  type: MemoryType;
  recall_count: number;
  sources: SearchMode[];
};

export type ConversationMemory = {
  id: string;
  started_at: number;
  ended_at: number;
  raw_content: string;
  summary: string;
  long_term: boolean;
  active: boolean;
  recall_count: number;
};

export type MemoryFact = {
  id: string;
  subject: string;
  subject_type: string;
  predicate: string;
  object_value: string;
  object_type: string;
  valid_from: number;
  valid_until: number | null;
  source_memory_id: string | null;
  created_at: number;
  polarity: number;
  scope: FactScope;
  source_segment_id: string | null;
  source_chunk_id: string | null;
};

export type KnowledgeSourceRequest = { text?: string; url?: string };
export type KnowledgeChunk = {
  chunk_id: string;
  source_topic: string;
  source_name: string;
  location: string | null;
  content: string;
};
export type KnowledgeSourceResult = {
  created_memories: number;
  created_facts: number;
  chunks: KnowledgeChunk[];
  errors?: string[];
};

// ---- 活动（nyx/types.py Activity）----
export type ActivityType =
  | "reading"
  | "browser_survey"
  | "free_exploration"
  | "creation"
  | "observe_user"
  | "idle_reflection"
  | "rest";
export type ActivityStatus =
  | "pending"
  | "running"
  | "paused"
  | "abandoned"
  | "completed"
  | "incomplete";

export type Activity = {
  id: string;
  type: ActivityType;
  schedule_block_id: string;
  status: ActivityStatus;
  progress: Record<string, unknown>; // 形状随 type 而异
  started_at: number;
  ended_at: number | null;
};

export type CreationAnnotation = {
  id: string;
  activity_id: string;
  selected_text: string;
  selection_start: number;
  selection_end: number;
  comment: string;
  created_at: number;
};

export type ActivitySnapshot = {
  current: Activity | null;
  schedule: Activity[];
};

export type AssignedTaskType = "web" | "book" | "browser_survey" | "creation";
export type AssignedTaskStatus = "pending" | "running" | "completed" | "failed";

export type AssignedTask = {
  id: string;
  type: AssignedTaskType;
  status: AssignedTaskStatus;
  url: string | null;
  book_id: string | null;
  target_paragraph: number | null;
  checkpoint: Record<string, unknown>;
  error: string | null;
  created_at: number;
  updated_at: number;
};

// ---- 阅读（nyx/types.py Book/Paragraph/ReadingProgress/BookListItem）----
export type Book = {
  id: string;
  title: string;
  author: string;
  filename: string;
  content_hash: string;
  total_paragraphs: number;
  created_at: number;
  updated_at: number;
  origin: "external" | "user";
};

export type BookListItem = {
  id: string;
  title: string;
  author: string;
  filename: string;
  total_paragraphs: number;
  user_position: number; // 读到第几段；未读 0
  last_read_at: number | null; // 未读 null（书架排序键）
  origin: "external" | "user";
};

export type Paragraph = {
  id: string;
  book_id: string;
  index: number; // 1-based
  text: string;
  is_chapter_start: boolean;
  blocks?: ParagraphBlock[];
  marks?: TextMark[];
};

export type ParagraphBlock = {
  kind: "paragraph" | "heading" | "blockquote" | "list_item" | "pre";
  start: number;
  end: number;
  level: number | null;
};

export type TextMark = {
  start: number;
  end: number;
  bold: boolean;
  italic: boolean;
};

export type Progress = {
  book_id: string;
  user_position: number;
  nyx_position: number;
  reading_speed: number; // 字符/秒（10–200，默认 50）
  read_count: number; // 读完几遍（0=未读完，>=1 可重读）
  updated_at: number;
  revision: number;
};

export type ProgressInput = {
  user_position: number;
  nyx_position: number;
  reading_speed: number;
  expected_revision: number;
};

// ---- 笔记（nyx/types.py Annotation/UserNote）----
export type Annotation = {
  id: string;
  user_note_id: string;
  content: string;
  created_at: number;
};

export type UserNote = {
  revision?: number;
  id: string;
  book_id: string | null; // 书删后 SET NULL
  paragraph_id: string | null; // 段删后 SET NULL；自由记无段也为 None
  content: string;
  selected_text: string | null;
  paragraph_index?: number | null;
  selection_start?: number | null;
  selection_end?: number | null;
  created_at: number;
  updated_at: number;
};

// GET /api/notes/{book_id} 每条附带批注列表（created_at DESC）。
export type UserNoteWithAnnotations = UserNote & { annotations: Annotation[] };

export type Bookmark = {
  id: string;
  book_id: string;
  paragraph_id: string;
  paragraph_index: number;
  preview: string;
  created_at: number;
};

// ---- 事件溯源（底层模块总线契约 / nyx/types.py Event，对应 GET /api/events/log）----
export type BackendEvent = {
  id: string;
  timestamp: number;
  source: "external" | "internal";
  type: string; // EventType 值
  content: Record<string, unknown>;
  correlation_id: string;
};

export type ExpressionHistory = {
  all: BackendEvent[];
  mutter: BackendEvent[];
  initiate_chat: BackendEvent[];
};

// ---- eval 记账（nyx/types.py EvalRecord/EvalStats）----
export type EvalRecord = {
  id: string;
  created_at: number;
  call_id: string; // 一次 complete() 唯一；think/speak 共享
  module: string;
  output_type: string; // 产出类型（speak/think/initiate_chat/…）
  model: string;
  correlation_id: string;
  ooc_keyword: number; // 关键词 OOC 分 [0,1]，1=完全贴合
  ooc_embed: number | null; // 历史 embedding OOC 分；新记录恒为 null
  prompt_tokens: number;
  completion_tokens: number;
};

export type LlmPromptMessage = {
  role: "system" | "user" | "assistant";
  content: string;
};

export type EvalStats = {
  total_tokens: number;
  prompt_tokens: number;
  completion_tokens: number;
};
