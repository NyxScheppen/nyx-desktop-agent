import { formatPolicyText } from "../../lib/policy";
import frontendPolicy from "../../../../nyx/settings/frontend.json";
import { useEffect, useRef, useState } from "react";
import { useTypewriter } from "../../hooks/useTypewriter";
import { useChatStore, type ChatMessage } from "../../stores/chatStore";

type MessageBubbleProps = {
  onOpenBook?: (id: string) => void;
  message: ChatMessage;
  ready: boolean; // 串行逐字门控：等前置同 correlation_id 的 nyx 文本消息都打完才 true
  onTyped: (id: string) => void; // 逐字打完 → markTyped（供后续消息串行等待）
};

// 单条气泡按 role/kind 渲染：
// nyx 文本消息（speak/ask/think/initiate_chat）走 useTypewriter 逐字，打字时末尾闪烁光标；
// user 消息即时；think 弱化（灰色斜体小字）。
// preloaded 历史消息直接全量显示不逐字；逐字打完回调 onTyped 标记，后续消息等 ready。
// 不再挂情绪 sprite（视觉改造：尼克斯消息旁只显示信息）。
export default function MessageBubble({ message, ready, onTyped, onOpenBook }: MessageBubbleProps) {
  const { role, kind, content } = message;
  const isNyxText =
    kind === "speak" ||
    kind === "ask" ||
    kind === "think" ||
    kind === "initiate_chat";
  const preloaded = message.preloaded === true;
  const seen = useChatStore((s) => s.seenIds[message.id] === true);
  const markSeen = useChatStore((s) => s.markSeen);
  // 首次挂载的判定固定到本次挂载：标记已看不应打断正在播放的文字。
  const playOnThisMount = useRef(!seen);
  const typewrite = isNyxText && !preloaded && playOnThisMount.current;
  const [started, setStarted] = useState(false);
  // 迟到的前置消息可以改变队列顺序，已开始的动画继续播完。
  const canType = ready || started;
  const { displayed, done } = useTypewriter(typewrite ? content : "", frontendPolicy.timers.typewriter_ms, canType);
  const text = isNyxText ? (typewrite ? displayed : content) : content;
  // 等待期（ready=false）不显示光标：光标只在逐字进行时闪
  const showCursor = typewrite && canType && !done;
  const selectQuestion = useChatStore((s) => s.selectQuestion);
  const pauseQuestion = useChatStore((s) => s.pauseQuestion);
  const resumeQuestion = useChatStore((s) => s.resumeQuestion);
  const beginAnnotation = useChatStore((s) => s.beginAnnotation);
  const annotationStatus = useChatStore((s) => message.annotation
    ? s.annotationPersistence[JSON.stringify([message.annotation.reply_event_id, message.annotation.comment])]
    : undefined);
  const contentRef = useRef<HTMLSpanElement>(null);
  const serverTimeOffset = useChatStore((s) => s.serverTimeOffset);
  const [now, setNow] = useState(() => Date.now() / 1000);
  const isWaitingInteraction = message.attempt_id !== undefined &&
    message.question_status === "waiting";
  const isQuestion = isWaitingInteraction &&
    (kind === "ask" || kind === "reading_question");
  const isTimedInteraction = isWaitingInteraction &&
    (kind === "ask" || kind === "reading_question" || kind === "initiate_chat");
  const canSelectInteraction = isTimedInteraction;

  useEffect(() => {
    if (!isTimedInteraction || message.paused_at !== null && message.paused_at !== undefined) return;
    const timer = window.setInterval(() => setNow(Date.now() / 1000), frontendPolicy.timers.question_clock_ms);
    return () => window.clearInterval(timer);
  }, [isTimedInteraction, message.paused_at]);

  const remaining = isTimedInteraction && message.expires_at !== undefined
    ? Math.max(
        0,
        message.paused_at !== null && message.paused_at !== undefined
          ? message.expires_at - message.paused_at
          : message.expires_at - now - serverTimeOffset,
      )
    : null;

  useEffect(() => {
    if (typewrite && ready) {
      setStarted(true);
      markSeen(message.id);
    }
  }, [typewrite, ready, message.id, markSeen]);

  useEffect(() => {
    if ((typewrite && done) || (isNyxText && !preloaded && !playOnThisMount.current && ready)) {
      onTyped(message.id);
    }
  }, [typewrite, done, isNyxText, preloaded, ready, message.id, onTyped]);

  return (
    <div
      className={`message-bubble message-bubble--${role} message-bubble--${kind}`}
      onClick={canSelectInteraction ? () => selectQuestion(message.attempt_id ?? null) : undefined}
    >
      {kind === "initiate_chat" && <span className="message-bubble__badge">{
        message.planNudge ? frontendPolicy.copy.PersonalPlans.nudge_badge
          : message.scheduled ? frontendPolicy.initiative.scheduled
          : frontendPolicy.copy.MessageBubble.span
      }</span>}
      {kind === "reading_question" && <span className="message-bubble__badge">{frontendPolicy.copy.MessageBubble.span_2}</span>}
      <span
        ref={contentRef}
        className="message-bubble__content"
        title={kind === "speak" ? frontendPolicy.copy.MessageBubble.text : undefined}
        onClick={kind === "speak" && ready && (!typewrite || done) ? () => {
          const selection = window.getSelection();
          if (selection && !selection.isCollapsed) {
            if (selection.rangeCount !== 1) return;
            const range = selection.getRangeAt(0);
            if (!contentRef.current?.contains(range.startContainer) ||
                !contentRef.current.contains(range.endContainer)) return;
            beginAnnotation(message.id, selection.toString());
          } else {
            beginAnnotation(message.id, content);
          }
        } : undefined}
      >
        {text}
        {showCursor && <span className="cursor-blink" />}
      </span>
      {message.annotation && (
        <div className="message-bubble__annotation">
          <blockquote>{message.annotation.quote}</blockquote>
          <small>{annotationStatus === "recorded" ? frontendPolicy.copy.MessageBubble.text_2 : frontendPolicy.copy.MessageBubble.text_3}</small>
        </div>
      )}
      {kind === "reading_question" && message.selectedText && (
        <p className="message-bubble__quote">{frontendPolicy.copy.MessageBubble.p}{message.selectedText}」</p>
      )}
      {message.bookId && onOpenBook && (
        <button type="button" className="message-bubble__question-action" onClick={(event) => {
          event.stopPropagation();
          if (message.bookId) onOpenBook(message.bookId);
        }}>
          {frontendPolicy.initiative.open_book}
        </button>
      )}
      {isTimedInteraction && remaining !== null && (
        <span className="message-bubble__timer">
          {remaining > 0 ? formatPolicyText(frontendPolicy.templates.MessageBubble.text, { p0: Math.ceil(remaining) }) : frontendPolicy.copy.MessageBubble.text_4}
          {message.paused_at !== null && message.paused_at !== undefined && frontendPolicy.copy.MessageBubble.text_5}
        </span>
      )}
      {isQuestion && message.attempt_id !== undefined && (
        <button
          type="button"
          className="message-bubble__question-action"
          disabled={remaining === 0}
          onClick={(event) => {
            event.stopPropagation();
            void (message.paused_at !== null && message.paused_at !== undefined
              ? resumeQuestion(message.attempt_id as string)
              : pauseQuestion(message.attempt_id as string));
          }}
        >
          {message.paused_at !== null && message.paused_at !== undefined ? frontendPolicy.copy.MessageBubble.text_6 : frontendPolicy.copy.MessageBubble.text_7}
        </button>
      )}
    </div>
  );
}
