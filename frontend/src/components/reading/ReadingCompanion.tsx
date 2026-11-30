import { useEffect, useId, useRef, useState, type CSSProperties, type FormEvent, type PointerEvent } from "react";
import frontendPolicy from "../../../../nyx/settings/frontend.json";
import readingPolicy from "../../../../nyx/settings/reading.json";
import { captureScope, isScopeCurrent } from "../../api/characterScope";
import { formatPolicyText } from "../../lib/policy";
import { useAnnounceStore } from "../../stores/announceStore";
import { useCharacterStore } from "../../stores/characterStore";
import { useChatStore } from "../../stores/chatStore";
import EmotionSprite from "../inner/EmotionSprite";

const dimensions = readingPolicy.frontend.mobileReader.companion;
const copy = readingPolicy.copy.ReaderView;

export default function ReadingCompanion({ bookId, open, position, onJump, onOpenChange }: {
  bookId: string;
  open: boolean;
  position: number | null;
  onJump: () => void;
  onOpenChange: (open: boolean) => void;
}) {
  const role = useCharacterStore((state) => state.registry?.characters.find((item) => item.id === state.registry?.current_id));
  const messages = useChatStore((state) => state.messages);
  const notices = useAnnounceStore((state) => state.items);
  const busy = useChatStore((state) => state.isSending);
  const sendError = useChatStore((state) => state.sendError);
  const sendMessage = useChatStore((state) => state.sendMessage);
  const [draft, setDraft] = useState("");
  const [selected, setSelected] = useState("");
  const [ownError, setOwnError] = useState(false);
  const [height, setHeight] = useState(dimensions.default_height_px);
  const [dragHeight, setDragHeight] = useState<number | null>(null);
  const sectionRef = useRef<HTMLElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const panelId = useId();
  const gesture = useRef<{ id: number; y: number; startHeight: number; height?: number }>();
  const ignoreClick = useRef(false);
  const seen = useRef<string>();
  const name = role?.name ?? frontendPolicy.copy.Mobile.character;
  const turns = messages.filter((message) => message.bookId === bookId &&
    (message.kind === "reading_question" || message.kind === "initiate_chat"));
  const waiting = turns.filter((message) => message.question_status === "waiting" && message.attempt_id && message.paused_at == null);
  const target = waiting.find((message) => message.attempt_id === selected) ?? waiting.at(-1);
  const question = target ?? turns.at(-1);
  const aside = notices.filter((notice) => notice.bookId === bookId).at(-1);
  const latest = aside?.id ?? question?.id;
  const unread = !open && latest !== undefined && latest !== seen.current && (aside !== undefined || question?.preloaded !== true);
  const placeholder = formatPolicyText(readingPolicy.templates.Mobile.companion_reply, { p0: name });
  const visible = dragHeight === null ? open : dragHeight > 0;

  useEffect(() => {
    if (open) seen.current = latest;
  }, [open, latest]);

  function boundedHeight(next: number) {
    const section = sectionRef.current;
    const parent = section?.parentElement;
    if (!section || !parent) return next;
    const headerHeight = section.offsetHeight - (panelRef.current?.offsetHeight ?? 0);
    const available = Math.max(0, parent.clientHeight - dimensions.reader_min_height_px - headerHeight);
    return Math.min(available, Math.max(dimensions.min_height_px, next));
  }

  function commitHeight(next: number) {
    if (next > 0) setHeight(next);
    if (open !== (next > 0)) onOpenChange(next > 0);
  }

  function startDrag(event: PointerEvent<HTMLButtonElement>) {
    if (!event.isPrimary || event.button !== 0) return;
    ignoreClick.current = false;
    gesture.current = { id: event.pointerId, y: event.clientY, startHeight: panelRef.current?.offsetHeight ?? 0 };
    event.currentTarget.setPointerCapture(event.pointerId);
  }

  function moveDrag(event: PointerEvent<HTMLButtonElement>) {
    const drag = gesture.current;
    if (!drag || drag.id !== event.pointerId) return;
    const distance = drag.y - event.clientY;
    if (drag.height === undefined && Math.abs(distance) < dimensions.drag_threshold_px) return;
    const next = drag.startHeight + distance;
    drag.height = next < dimensions.collapse_threshold_px ? 0 : boundedHeight(next);
    setDragHeight(drag.height);
  }

  function finishDrag(event: PointerEvent<HTMLButtonElement>) {
    const drag = gesture.current;
    if (!drag || drag.id !== event.pointerId) return;
    gesture.current = undefined;
    setDragHeight(null);
    if (drag.height !== undefined && event.type === "pointerup") {
      ignoreClick.current = true;
      commitHeight(drag.height);
    }
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || !draft.trim()) return;
    const scope = captureScope();
    const text = draft;
    setOwnError(false);
    const sent = await sendMessage(text.trim(), target?.attempt_id ?? null);
    if (!isScopeCurrent(scope)) return;
    if (sent) setDraft((current) => current === text ? "" : current);
    setOwnError(!sent);
  }

  return <section className="nyx-mobile__companion" ref={sectionRef} style={{
    "--companion-height": `${dragHeight ?? height}px`,
    "--reader-min-height": `${dimensions.reader_min_height_px}px`,
  } as CSSProperties}>
    <div className="nyx-mobile__companion-header">
      <span className="nyx-mobile__companion-portrait" aria-hidden="true"><EmotionSprite size="circle" /></span>
      <strong className="nyx-mobile__companion-name">{name}{unread && <span className="nyx-mobile__unread" role="img" aria-label={copy.mobile_new_message} />}</strong>
      <button className="reader-tool nyx-mobile__companion-toggle" type="button" aria-controls={panelId}
        aria-expanded={visible} aria-label={visible ? copy.mobile_collapse_companion : copy.mobile_expand_companion}
        aria-description={copy.mobile_resize_companion}
        onPointerDown={startDrag} onPointerMove={moveDrag} onPointerUp={finishDrag}
        onPointerCancel={finishDrag} onLostPointerCapture={finishDrag}
        onClick={(event) => {
          if (!ignoreClick.current || event.detail === 0) onOpenChange(!open);
          ignoreClick.current = false;
        }}
        onKeyDown={(event) => {
          if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;
          event.preventDefault();
          const current = panelRef.current?.offsetHeight ?? 0;
          const next = event.key === "ArrowUp"
            ? boundedHeight(current + dimensions.keyboard_step_px)
            : current <= dimensions.min_height_px ? 0 : boundedHeight(current - dimensions.keyboard_step_px);
          commitHeight(next);
        }} />
      {position !== null && <button className="reader-tool reader__nyx-position" type="button" onClick={onJump}
        aria-label={formatPolicyText(readingPolicy.templates.Mobile.jump_to_position, { p0: name, p1: position })}>
        {formatPolicyText(readingPolicy.templates.Mobile.position, { p0: position })}
      </button>}
    </div>
    <div className="nyx-mobile__companion-panel" id={panelId} ref={panelRef} hidden={!visible}>
      <div className="nyx-mobile__companion-log" aria-live="polite">
        {aside && <p>{aside.text}</p>}
        {question && <p>{question.content}</p>}
      </div>
      <form className="nyx-mobile__companion-form" onSubmit={(event) => void submit(event)}>
        {waiting.length > 1 && <label>
          {frontendPolicy.copy.Mobile.question}
          <select value={target?.attempt_id ?? ""} onChange={(event) => setSelected(event.target.value)}>
            {waiting.map((message) => <option key={message.id} value={message.attempt_id}>{message.content}</option>)}
          </select>
        </label>}
        <input className="chat-input__field" aria-label={placeholder} placeholder={placeholder} value={draft} onChange={(event) => setDraft(event.target.value)} />
        <button className="chat-input__send" type="submit" disabled={busy || !draft.trim()}>{frontendPolicy.copy.ChatInput.text}</button>
        {ownError && sendError && <p role="alert">{sendError}</p>}
      </form>
    </div>
  </section>;
}
