import { formatPolicyText } from "./policy";
import frontendPolicy from "../../../nyx/settings/frontend.json";
import activityPolicy from "../../../nyx/settings/activity.json";
import type { Activity, ActivityType } from "../types/api";

// 活动产出文案纯函数。
// 单一来源：ActivityPanel（日程产出）+ StatusBar（主题）+ AnnounceLayer（完成后冒一句）共用。
// 键名 = 后端 progress 键（snake_case 零映射）；字段非预期类型则忽略不崩。

/** 活动主题：progress 里第一个非空字符串（阅读=filename、探索/创作=description、读书=source）。 */
export function activitySubject(a: Activity): string | null {
  const p = a.progress;
  for (const key of ["description", "filename", "source"]) {
    const v = p[key];
    if (typeof v === "string" && v.length > 0) return v;
  }
  return null;
}

/** 活动状态一句话（读当前活动）：「在读《X》/在探索/在创作/在观察你/在静默反思/在休息/空闲」。 */
export function activityStatusText(a: Activity | null): string {
  if (a === null) return frontendPolicy.copy.activityResult.text;
  const subject = activitySubject(a);
  switch (a.type) {
    case "reading":
      return subject !== null ? formatPolicyText(frontendPolicy.templates.activityResult.text, { p0: subject }) : frontendPolicy.copy.activityResult.text_2;
    case "browser_survey":
      return subject !== null ? formatPolicyText(frontendPolicy.templates.activityResult.text_2, { p0: subject }) : frontendPolicy.copy.activityResult.text_3;
    case "free_exploration":
      if (typeof a.progress.intent === "string" && subject !== null) return subject;
      return subject !== null ? formatPolicyText(frontendPolicy.templates.activityResult.text_3, { p0: subject }) : frontendPolicy.copy.activityResult.text_4;
    case "creation":
      return subject !== null ? formatPolicyText(frontendPolicy.templates.activityResult.text_4, { p0: subject }) : frontendPolicy.copy.activityResult.text_5;
    case "observe_user":
      return frontendPolicy.copy.activityResult.text_6;
    case "idle_reflection":
      return frontendPolicy.copy.activityResult.text_7;
    case "rest":
      return frontendPolicy.copy.activityResult.text_8;
  }
}

/** 已完成活动的产出文案（读书 {book,note} / 创作 {title,content} / 探索 {summary,core_discovery}）；无产出返回 null。 */
export function formatResult(a: Activity): string | null {
  if (a.status !== "completed") return null;
  const result = a.progress.result;
  if (typeof result !== "object" || result === null) return null;
  const r = result as Record<string, unknown>;
  if (a.type === "browser_survey") {
    return typeof r.summary === "string" && r.summary.length > 0 ? r.summary : null;
  }
  if (a.type === "reading") {
    const parts: string[] = [];
    if (typeof r.book === "string") parts.push(r.book);
    if (typeof r.note === "string") parts.push(r.note);
    return parts.length > 0 ? parts.join(" — ") : null;
  }
  if (a.type === "creation") {
    return typeof r.title === "string" && r.title.length > 0 ? r.title : null;
  }
  if (a.type === "free_exploration") {
    const parts: string[] = [];
    if (typeof r.summary === "string" && r.summary.length > 0) parts.push(r.summary);
    if (typeof r.core_discovery === "string" && r.core_discovery.length > 0)
      parts.push(r.core_discovery);
    return parts.length > 0 ? parts.join(" — ") : null;
  }
  return null;
}

function creationCheckpoint(a: Activity): Record<string, unknown> {
  const checkpoint = a.progress.creation;
  return typeof checkpoint === "object" && checkpoint !== null
    ? checkpoint as Record<string, unknown>
    : {};
}

function creationResult(a: Activity): Record<string, unknown> {
  const result = a.progress.result;
  return typeof result === "object" && result !== null
    ? result as Record<string, unknown>
    : {};
}

/** 创作形式标签，兼容新计划字段和旧 checkpoint 的 style。 */
export function formatCreationForm(a: Activity): string | null {
  if (a.type !== "creation") return null;
  const result = creationResult(a);
  const checkpoint = creationCheckpoint(a);
  const label = result.form_label ?? checkpoint.form_label ?? checkpoint.style;
  if (typeof label === "string" && label.length > 0) return label;
  const form = result.form ?? checkpoint.form;
  if (typeof form !== "string") return null;
  const forms = activityPolicy.creation.forms as Record<string, { label: string }>;
  return forms[form]?.label ?? form;
}

/** 创作规划确定的主题。旧记录没有规划主题时返回 null。 */
export function formatCreationTheme(a: Activity): string | null {
  if (a.type !== "creation") return null;
  const result = creationResult(a);
  const checkpoint = creationCheckpoint(a);
  const theme = result.theme ?? checkpoint.theme;
  return typeof theme === "string" && theme.length > 0 ? theme : null;
}

export function creationParent(a: Activity) {
  const { mode, parent_id, parent_title } = creationResult(a);
  if ((mode !== "continue" && mode !== "revise") ||
      typeof parent_id !== "string" || typeof parent_title !== "string") return null;
  return { mode, id: parent_id, title: parent_title };
}

export function creationReadingTitle(a: Activity): string | null {
  const { reading_source } = creationResult(a);
  if (typeof reading_source !== "object" || reading_source === null) return null;
  const { title } = reading_source as Record<string, unknown>;
  return typeof title === "string" && title.length > 0 ? title : null;
}

/** 已完成活动的落盘路径；当前读书与创作产出可带 path。 */
export function formatOutputPath(a: Activity): string | null {
  if (a.status !== "completed") return null;
  const result = a.progress.result;
  if (typeof result !== "object" || result === null) return null;
  const path = (result as Record<string, unknown>).path;
  return typeof path === "string" && path.length > 0 ? path : null;
}

/** 产出面板正文：完整产出文本（多行），与 formatResult 的单行摘要互补。
 *  读书→笔记、创作→内容、探索→核心发现+知识逐条；无产出返回 null。 */
export function formatOutputBody(a: Activity): string | null {
  if (a.status !== "completed") return null;
  const result = a.progress.result;
  if (typeof result !== "object" || result === null) return null;
  const r = result as Record<string, unknown>;
  if (a.type === "browser_survey") {
    return typeof r.result_text === "string" ? r.result_text : null;
  }
  if (a.type === "reading") {
    return typeof r.note === "string" && r.note.length > 0 ? r.note : null;
  }
  if (a.type === "creation") {
    return typeof r.content === "string" && r.content.length > 0 ? r.content : null;
  }
  if (a.type === "free_exploration") {
    const lines: string[] = [];
    if (typeof r.core_discovery === "string" && r.core_discovery.length > 0)
      lines.push(formatPolicyText(frontendPolicy.templates.activityResult.text_5, { p0: r.core_discovery }));
    if (Array.isArray(r.knowledge)) {
      for (const k of r.knowledge) {
        if (typeof k !== "object" || k === null) continue;
        const kk = k as Record<string, unknown>;
        const topic = typeof kk.topic === "string" ? kk.topic : "";
        const content = typeof kk.content === "string" ? kk.content : "";
        if (content.length === 0) continue;
        lines.push(topic.length > 0 ? `【${topic}】${content}` : content);
      }
    }
    if (lines.length === 0 && typeof r.summary === "string" && r.summary.length > 0)
      lines.push(r.summary);
    return lines.length > 0 ? lines.join("\n") : null;
  }
  return null;
}

/** 单次工具调用的文案（{name, args} → 「联网搜索「X」」）；无法识别返回 null。 */
function formatToolCall(name: string, args: Record<string, unknown>): string | null {
  switch (name) {
    case "web_search":
      return formatPolicyText(frontendPolicy.templates.activityResult.text_6, { p0: typeof args.query === "string" ? args.query : "" });
    case "local_search":
      return formatPolicyText(frontendPolicy.templates.activityResult.text_7, { p0: typeof args.query === "string" ? args.query : "" });
    case "web_fetch":
      return formatPolicyText(frontendPolicy.templates.activityResult.text_8, { p0: typeof args.url === "string" ? args.url : "" });
    case "file_io":
      return formatPolicyText(frontendPolicy.templates.activityResult.text_9, { p0: args.action === "read" ? frontendPolicy.copy.activityResult.text_9 : frontendPolicy.copy.activityResult.text_10, p1: typeof args.path === "string" ? args.path : "" });
    default:
      return name.length > 0 ? name : null;
  }
}

/** 产出面板工具轨迹：result.tools（数组）→ 「联网搜索「X」 → 抓取网页 Y」；无 tools 返回 null。 */
export function formatTools(a: Activity): string | null {
  const exploration = a.progress.exploration;
  if (typeof exploration === "object" && exploration !== null) {
    const checkpoint = exploration as Record<string, unknown>;
    if (Array.isArray(checkpoint.actions)) {
      const lines: string[] = [];
      const labels: Record<string, string> = {
        select_topic: frontendPolicy.copy.activityResult.select_topic, rewrite: frontendPolicy.copy.activityResult.rewrite, follow_up: frontendPolicy.copy.activityResult.follow_up,
        source_check: frontendPolicy.copy.activityResult.source_check, read: frontendPolicy.copy.activityResult.read, search: frontendPolicy.copy.activityResult.search,
        digest_source: frontendPolicy.copy.activityResult.digest_source, finalize: frontendPolicy.copy.activityResult.finalize, finish: frontendPolicy.copy.activityResult.finish,
      };
      for (const raw of checkpoint.actions) {
        if (typeof raw !== "object" || raw === null) continue;
        const action = raw as Record<string, unknown>;
        const name = typeof action.name === "string" ? action.name : "";
        const args = typeof action.args === "object" && action.args !== null
          ? action.args as Record<string, unknown> : {};
        const label = labels[name] ?? formatToolCall(name, args);
        if (label === null) continue;
        const state = action.status === "running" ? frontendPolicy.copy.activityResult.text_11
          : action.status === "interrupted" ? frontendPolicy.copy.activityResult.text_12
          : action.status === "rejected" ? frontendPolicy.copy.activityResult.text_13
          : action.ok === false ? frontendPolicy.copy.activityResult.text_14 : frontendPolicy.copy.activityResult.text_15;
        const parts = [typeof action.text === "string" ? action.text : "",
          typeof action.location === "string" ? action.location : "",
          typeof action.result === "string" ? action.result : "",
          typeof action.reason === "string" ? action.reason : ""].filter(Boolean);
        lines.push(`${label}（${state}）${parts.length ? `：${parts.join(" · ")}` : ""}`);
      }
      const reason = checkpoint.failure_reason || checkpoint.stop_reason;
      if (typeof reason === "string" && reason) lines.push(formatPolicyText(frontendPolicy.templates.activityResult.text_10, { p0: reason }));
      if (Array.isArray(checkpoint.unresolved_questions)) {
        for (const question of checkpoint.unresolved_questions) {
          if (typeof question === "string" && question) lines.push(formatPolicyText(frontendPolicy.templates.activityResult.text_11, { p0: question }));
        }
      }
      return lines.length ? lines.join("\n") : null;
    }
  }
  const result = a.progress.result;
  if (typeof result !== "object" || result === null) return null;
  const r = result as Record<string, unknown>;
  if (!Array.isArray(r.tools)) return null;
  const parts: string[] = [];
  for (const t of r.tools) {
    if (typeof t !== "object" || t === null) continue;
    const tc = t as Record<string, unknown>;
    const name = typeof tc.name === "string" ? tc.name : "";
    const args =
      typeof tc.args === "object" && tc.args !== null
        ? (tc.args as Record<string, unknown>)
        : {};
    const label = formatToolCall(name, args);
    if (label === null) continue;
    parts.push(tc.ok === false ? formatPolicyText(frontendPolicy.templates.activityResult.text_12, { p0: label }) : label);
  }
  return parts.length > 0 ? parts.join(" → ") : null;
}

// 完成后「主动冒一句」的前缀：只有会产出 result 的三类活动。
const ANNOUNCE_PREFIX: Partial<Record<ActivityType, string>> = frontendPolicy.frontend.activityResult.ANNOUNCE_PREFIX as Partial<Record<ActivityType, string>>;

/** 活动完成后主动冒一句的文案（前缀 + formatResult）；无产出返回 null。 */
export function activityAnnouncement(a: Activity): string | null {
  if (a.status !== "completed") return null;
  const result = formatResult(a);
  if (result === null) return null;
  const prefix = ANNOUNCE_PREFIX[a.type];
  return prefix !== undefined ? `${prefix}${result}` : null;
}
