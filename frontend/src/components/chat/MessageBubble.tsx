import { formatPolicyText } from "../../lib/policy";
import frontendPolicy from "../../../../nyx/settings/frontend.json";
import { useEffect, useRef, useState, type FormEvent } from "react";
import ChatPhotoImage, { PhotoDialog } from "./ChatPhotoImage";
import { useTypewriter } from "../../hooks/useTypewriter";
import { canReplyToQuestion, useChatStore, type ChatMessage } from "../../stores/chatStore";
import ReplySpeech, { canSpeakReply } from "./ReplySpeech";

type MessageBubbleProps = {
  onOpenBook?: (id: string) => void;
  message: ChatMessage;
  readOnly?: boolean;
  branch?: boolean;
  ready: boolean; // 串行逐字门控：等前置同 correlation_id 的 nyx 文本消息都打完才 true
  onTyped: (id: string) => void; // 逐字打完 → markTyped（供后续消息串行等待）
};

// 单条气泡按 role/kind 渲染：
// nyx 文本消息（speak/ask/think/initiate_chat）走 useTypewriter 逐字，打字时末尾闪烁光标；
// user 消息即时；think 弱化（灰色斜体小字）。
// preloaded 历史消息直接全量显示不逐字；逐字打完回调 onTyped 标记，后续消息等 ready。
// 不再挂情绪 sprite（视觉改造：尼克斯消息旁只显示信息）。
export default function MessageBubble({ message, ready, onTyped, onOpenBook, readOnly, branch }: MessageBubbleProps) {
  const { role, kind, content } = message;
  const [largePhoto, setLargePhoto] = useState(false);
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
  const [researchAnswer, setResearchAnswer] = useState("");
  const [researchAnswerBusy, setResearchAnswerBusy] = useState(false);
  const [researchAnswerError, setResearchAnswerError] = useState("");
  const [researchAnswerSent, setResearchAnswerSent] = useState(false);
  const researchAnswerRequestId = useRef<string | null>(null);
  // 迟到的前置消息可以改变队列顺序，已开始的动画继续播完。
  const canType = ready || started;
  const { displayed, done } = useTypewriter(typewrite ? content : "", frontendPolicy.timers.typewriter_ms, canType);
  const text = isNyxText ? (typewrite ? displayed : content) : content;
  // 等待期（ready=false）不显示光标：光标只在逐字进行时闪
  const showCursor = typewrite && canType && !done;
  const selectQuestion = useChatStore((s) => s.selectQuestion);
  const answerResearchQuestion = useChatStore((s) => s.answerResearchQuestion);
  const pauseQuestion = useChatStore((s) => s.pauseQuestion);
  const resumeQuestion = useChatStore((s) => s.resumeQuestion);
  const annotationStatus = useChatStore((s) => message.annotation
    ? s.annotationPersistence[JSON.stringify([message.annotation.reply_event_id, message.annotation.comment])]
    : undefined);
  const serverTimeOffset = useChatStore((s) => s.serverTimeOffset);
  const [now, setNow] = useState(() => Date.now() / 1000);
  const isWaitingInteraction = message.attempt_id !== undefined &&
    message.question_status === "waiting";
  const isQuestion = isWaitingInteraction && !message.researchQuestion &&
    (kind === "ask" || kind === "reading_question");
  const isTimedInteraction = isWaitingInteraction && message.expires_at !== undefined;
  const submitResearchAnswer = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!message.attempt_id || !researchAnswer.trim() || researchAnswerBusy) return;
    const requestId = researchAnswerRequestId.current ?? crypto.randomUUID();
    researchAnswerRequestId.current = requestId;
    setResearchAnswerBusy(true);
    setResearchAnswerError("");
    void answerResearchQuestion(message.attempt_id, researchAnswer, requestId)
      .then((accepted) => {
        if (!accepted) {
          setResearchAnswerError(
            frontendPolicy.copy.MessageBubble.research_answer_retry,
          );
          return;
        }
        setResearchAnswer("");
        setResearchAnswerSent(true);
        researchAnswerRequestId.current = null;
      })
      .catch((reason: unknown) => {
        setResearchAnswerError(reason instanceof Error ? reason.message : String(reason));
      })
      .finally(() => setResearchAnswerBusy(false));
  };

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
    >
      {kind === "initiate_chat" && <span className="message-bubble__badge">{
        message.planNudge ? frontendPolicy.copy.PersonalPlans.nudge_badge
          : message.scheduled ? frontendPolicy.initiative.scheduled
          : frontendPolicy.copy.MessageBubble.span
      }</span>}
      {kind === "reading_question" && <span className="message-bubble__badge">{frontendPolicy.copy.MessageBubble.span_2}</span>}
      {message.photoId && <ChatPhotoImage id={message.photoId} branch={message.photoBranch ?? null}
        alt={frontendPolicy.copy.ChatPhotos.message} onOpen={() => setLargePhoto(true)} />}
      {largePhoto && message.photoId && <PhotoDialog onClose={() => setLargePhoto(false)}>
        <ChatPhotoImage id={message.photoId} branch={message.photoBranch ?? null}
          alt={frontendPolicy.copy.ChatPhotos.message} />
      </PhotoDialog>}
      <span
        className="message-bubble__content"
        data-speak-id={!readOnly && kind === "speak" && !isWaitingInteraction && ready &&
          (!typewrite || done) ? message.id : undefined}
      >
        {text}
        {showCursor && <span className="cursor-blink" />}
      </span>
      {!readOnly && canSpeakReply(message) && ready && (!typewrite || done) &&
        <ReplySpeech message={message} />}
      {message.annotation && (
        <div className="message-bubble__annotation">
          <blockquote>{message.annotation.quote}</blockquote>
          {!branch && <small>{annotationStatus === "recorded" ? frontendPolicy.copy.MessageBubble.text_2 : frontendPolicy.copy.MessageBubble.text_3}</small>}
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
      {!readOnly && !branch && !message.researchQuestion && ready && (!typewrite || done)
        && canReplyToQuestion(message, now + serverTimeOffset) && (
          <button type="button" className="message-bubble__question-action" onClick={(event) => {
            event.stopPropagation();
            selectQuestion(message.attempt_id ?? null);
          }}>
            {frontendPolicy.copy.MessageBubble.reply_to_question}
          </button>
        )}
      {!readOnly && !branch && ready && (!typewrite || done)
        && message.researchQuestion && isWaitingInteraction && message.attempt_id && (
          <form className="message-bubble__research-answer" onSubmit={submitResearchAnswer}>
            <textarea
              aria-label={frontendPolicy.copy.MessageBubble.research_answer_label}
              placeholder={frontendPolicy.copy.MessageBubble.research_answer_placeholder}
              value={researchAnswer}
              onChange={(event) => setResearchAnswer(event.target.value)}
              required
              disabled={researchAnswerBusy}
            />
            {researchAnswerError && <p role="alert">{researchAnswerError}</p>}
            <button type="submit" disabled={researchAnswerBusy || !researchAnswer.trim()}>
              {researchAnswerBusy
                ? frontendPolicy.copy.MessageBubble.research_answer_submitting
                : frontendPolicy.copy.MessageBubble.research_answer_submit}
            </button>
          </form>
        )}
      {message.researchQuestion && researchAnswerSent && (
        <small className="message-bubble__research-answer-status" role="status">
          {frontendPolicy.copy.MessageBubble.research_answer_submitted}
        </small>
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
