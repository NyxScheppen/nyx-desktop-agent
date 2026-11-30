import { Fragment, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import expressionPolicy from "../../../../nyx/settings/expression.json";
import frontendPolicy from "../../../../nyx/settings/frontend.json";
import { formatMessageTime, shouldShowTimeDivider } from "../../lib/time";
import { useChatStore } from "../../stores/chatStore";
import type { ChatMessage } from "../../stores/chatStore";
import MessageBubble from "./MessageBubble";
import { useBehaviorStore } from "../../stores/behaviorStore";
import { ResearchTrace } from "../panels/BehaviorPanel";

type MessageListProps = {
  onOpenBook?: (id: string) => void;
  messages: ChatMessage[];
  readOnly?: boolean;
  now?: Date;
  branch?: boolean;
  historyControl?: ReactNode;
  actions?: (message: ChatMessage) => ReactNode;
  onAnnotate?: (id: string, quote: string) => void;
};

type SelectedSpeech = { id: string; quote: string; x: number; y: number; above: boolean };

// nyx 文本消息种类（speak/ask/think/initiate_chat）：打字机的候选集合。
const NYX_TEXT_KINDS: ReadonlySet<ChatMessage["kind"]> = new Set([
  "speak",
  "ask",
  "think",
  "initiate_chat",
]);

// 串行逐字（03 §3）：每条 nyx 文本消息等「同 correlation_id 且在其之前」的
// nyx 文本消息都打完（入 typedIds）才就绪；user 消息与 preloaded 历史恒就绪。
// 纯函数导出供测试。
export function isReady(
  message: ChatMessage,
  index: number,
  messages: ChatMessage[],
  typedIds: Record<string, true>,
): boolean {
  if (message.preloaded || !NYX_TEXT_KINDS.has(message.kind)) {
    return true;
  }
  return !messages.slice(0, index).some(
    (m) =>
      NYX_TEXT_KINDS.has(m.kind) &&
      !m.preloaded &&
      m.correlation_id === message.correlation_id &&
      !typedIds[m.id],
  );
}

// 微信式列表（视觉改造）：全部消息按序渲染，随内容增长同步滚到底——新消息
// 与打字机逐字都触发（见下方 MutationObserver）。历史往上滑看（滚动条隐藏，见 index.css）。
export default function MessageList({
  messages, now = new Date(), onOpenBook, readOnly, branch, historyControl, actions, onAnnotate,
}: MessageListProps) {
  const typedIds = useChatStore((s) => s.typedIds);
  const markTyped = useChatStore((s) => s.markTyped);
  const runs = useBehaviorStore((s) => s.runs);
  const listRef = useRef<HTMLDivElement | null>(null);
  const stickToBottom = useRef(true);
  const firstMessage = useRef<string>();
  const previousHeight = useRef(0);
  const beginAnnotation = useChatStore((s) => s.beginAnnotation);
  const [speech, setSpeech] = useState<SelectedSpeech | null>(null);
  const [copyError, setCopyError] = useState(false);
  const copy = frontendPolicy.copy.MessageBubble;

  useLayoutEffect(() => {
    const list = listRef.current;
    if (!list) return;
    const first = messages[0]?.id;
    if (!stickToBottom.current && first !== firstMessage.current &&
        messages.some((item) => item.id === firstMessage.current)) {
      list.scrollTop += list.scrollHeight - previousHeight.current;
    }
    firstMessage.current = first;
    previousHeight.current = list.scrollHeight;
  }, [messages]);

  useEffect(() => {
    const list = listRef.current;
    if (readOnly || !list) return;
    function checkSelection() {
      const selection = window.getSelection();
      if (!selection || selection.isCollapsed || selection.rangeCount !== 1) {
        setSpeech(null);
        return;
      }
      const range = selection.getRangeAt(0);
      const start = range.startContainer;
      const span = (start instanceof Element ? start : start.parentElement)
        ?.closest<HTMLElement>("[data-speak-id]");
      const id = span?.dataset.speakId;
      const quote = selection.toString().trim();
      if (!id || !quote || !list?.contains(span) || !span?.contains(range.endContainer)) {
        setSpeech(null);
        return;
      }
      const rect = range.getBoundingClientRect();
      const bounds = list.getBoundingClientRect();
      if (rect.bottom <= bounds.top || rect.top >= bounds.bottom) {
        setSpeech(null);
        return;
      }
      const above = rect.bottom > window.innerHeight / 2;
      const x = Math.max(82, Math.min(window.innerWidth - 82, (rect.left + rect.right) / 2));
      setSpeech({ id, quote, x, y: above ? rect.top : rect.bottom, above });
      setCopyError(false);
    }
    function escape(event: KeyboardEvent) {
      if (event.key === "Escape") setSpeech(null);
    }
    document.addEventListener("selectionchange", checkSelection);
    document.addEventListener("keydown", escape);
    window.addEventListener("resize", checkSelection);
    list.addEventListener("scroll", checkSelection);
    return () => {
      document.removeEventListener("selectionchange", checkSelection);
      document.removeEventListener("keydown", escape);
      window.removeEventListener("resize", checkSelection);
      list.removeEventListener("scroll", checkSelection);
    };
  }, [readOnly]);

  // 随内容增长滚到底：观察滚动容器自身 DOM 变化，新消息（childList）与
  // 打字机逐字（characterData）都触发。但仅当用户已在底部才跟随——上滑看历史时
  // 不被逐字拉回底（scroll 事件把 stickToBottom 置 false，回到底部再恢复）。
  useEffect(() => {
    const el = listRef.current;
    if (!el) return;
    el.scrollTop = el.scrollHeight;
    const onScroll = () => {
      stickToBottom.current =
        el.scrollHeight - el.scrollTop - el.clientHeight < 40;
    };
    el.addEventListener("scroll", onScroll);
    const observer = new MutationObserver(() => {
      if (stickToBottom.current) el.scrollTop = el.scrollHeight;
    });
    observer.observe(el, { childList: true, subtree: true, characterData: true });
    return () => {
      el.removeEventListener("scroll", onScroll);
      observer.disconnect();
    };
  }, []);

  return (
    <div className="message-list" ref={listRef}>
      {historyControl}
      {messages.map((m, i) => (
        <Fragment key={m.id}>
          {shouldShowTimeDivider(m, messages[i - 1] ?? null) && (
            <div className="message-time-divider">
              <span>{formatMessageTime(m.timestamp, now)}</span>
            </div>
          )}
          <MessageBubble
            onOpenBook={onOpenBook}
            message={m}
            readOnly={readOnly}
            branch={branch}
            ready={isReady(m, i, messages, typedIds)}
            onTyped={markTyped}
          />
          {actions?.(m)}
          {!readOnly && !branch && m.role === "user" && runs.filter((run) => run.correlation_id === m.correlation_id)
            .map((run) => <ResearchTrace key={run.id} run={run} />)}
        </Fragment>
      ))}
      {speech && <div className={`speech-selection${speech.above ? " speech-selection--above" : ""}`}
        role="group" aria-label={copy.selection_actions} style={{ left: speech.x, top: speech.y }}
        onPointerDown={(event) => event.preventDefault()}>
        <button type="button"
          disabled={Array.from(speech.quote).length > expressionPolicy.limits.AnnotationPayload_quote_max_length}
          onClick={() => {
            (onAnnotate ?? beginAnnotation)(speech.id, speech.quote);
            window.getSelection()?.removeAllRanges();
            setSpeech(null);
          }}>{copy.annotate}</button>
        <button type="button" onClick={() => {
          void (async () => {
            try {
              if (navigator.clipboard) {
                await navigator.clipboard.writeText(speech.quote);
              } else if (!document.execCommand("copy")) {
                setCopyError(true);
                return;
              }
              window.getSelection()?.removeAllRanges();
              setSpeech(null);
            } catch {
              setCopyError(true);
            }
          })();
        }}>{copy.copy}</button>
        {copyError && <small role="alert">{copy.copy_error}</small>}
      </div>}
    </div>
  );
}
