import { postBranchPhoto, type PhotoDraft } from "../../api/client";
import { useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import expressionPolicy from "../../../../nyx/settings/expression.json";
import { captureScope, isScopeCurrent } from "../../api/characterScope";
import {
  forkConversation, getConversationBranches, getConversationTurns, sendConversationBranch,
  type ConversationBranch, type ConversationTurn,
} from "../../api/client";
import { useChatStore, type ChatMessage } from "../../stores/chatStore";
import type { ReplyAnnotation } from "../../types/api";
import ChatInput from "./ChatInput";
import MessageList from "./MessageList";
import "./conversationBranches.css";

const copy = expressionPolicy.conversation_branches.copy;
const nameLimit = expressionPolicy.conversation_branches.name_max_length;
const messageLimit = expressionPolicy.limits.ChatPayload_message_max_length;

type BranchAction = { turn: string; edit: boolean };

export function branchLabel(branch: ConversationBranch): string {
  const id = branch.id.slice(0, 8);
  if (!branch.name) return [copy.label, new Date(branch.created_at * 1000).toLocaleString(), id].join(" · ");
  return branch.before_turn ? [branch.name, id].join(" · ") : branch.name;
}

function branchMessages(turns: ConversationTurn[], branch: string): ChatMessage[] {
  return turns.flatMap((turn) => {
    const common = { correlation_id: turn.id, timestamp: turn.timestamp, preloaded: true };
    const inputs: ChatMessage[] = turn.inputs.map((input) => ({
      ...common, id: turn.id + "/" + input.id, role: "user", kind: "message", content: input.text,
      annotation: turn.annotation ?? undefined,
      photoId: input.photo_id ?? undefined, photoBranch: branch,
    }));
    return [...inputs, {
      ...common, id: turn.id, role: "nyx", kind: turn.reply_kind === "speak" ? "speak" : "ask",
      content: turn.reply, replyToIds: inputs.map((input) => input.id),
    }];
  });
}

export default function ConversationBranches({ messages, now, onOpenBook, mobile }: {
  messages: ChatMessage[];
  now: Date;
  onOpenBook: (id: string) => void;
  mobile?: boolean;
}) {
  const [branches, setBranches] = useState<ConversationBranch[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const [head, setHead] = useState<string | null>(null);
  const [turns, setTurns] = useState<ConversationTurn[]>([]);
  const [hasMore, setHasMore] = useState(false);
  const [draft, setDraft] = useState("");
  const [annotation, setAnnotation] = useState<ReplyAnnotation | null>(null);
  const [action, setAction] = useState<BranchAction | null>(null);
  const [actionText, setActionText] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const running = useRef(false);
  const mounted = useRef(false);
  const retry = useRef<{ key: string; id: string } | null>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const editField = useRef<HTMLTextAreaElement>(null);
  const nameField = useRef<HTMLInputElement>(null);
  const sendingMain = useChatStore((store) => store.isSending);
  const markQuestionAnswered = useChatStore((store) => store.markQuestionAnswered);
  const visible = useMemo(() => selected === null ? messages : branchMessages(turns, selected), [selected, messages, turns]);
  const replyTargets = useMemo(() => {
    const users = new Set(visible.filter((item) => item.role === "user").map((item) => item.id));
    const terminals = new Map<string, { id: string; inputs: string[] }>();
    for (const item of visible) {
      if (item.replyToIds?.some((id) => users.has(id))) {
        terminals.set(item.correlation_id, { id: item.id, inputs: item.replyToIds });
      }
    }
    return new Map([...terminals.values()].flatMap((reply) =>
      reply.inputs.map((id) => [id, reply.id] as const)));
  }, [visible]);
  const cuts = new Set(replyTargets.values());

  async function load(branch: string, current: () => boolean, before?: number) {
    const result = await getConversationTurns(branch, before);
    if (!current()) return;
    setTurns((visible) => before === undefined ? result.turns : [...result.turns, ...visible]);
    setSelected(branch);
    setHead(result.head_turn_id);
    setHasMore(result.has_more);
  }

  async function run(operation: (current: () => boolean) => Promise<void>): Promise<boolean> {
    if (running.current) return false;
    running.current = true;
    const scope = captureScope();
    const current = () => mounted.current && isScopeCurrent(scope);
    setBusy(true);
    setError("");
    try {
      await operation(current);
      return current();
    } catch (problem) {
      if (current()) setError(problem instanceof Error ? problem.message : String(problem));
      return false;
    } finally {
      running.current = false;
      if (current()) setBusy(false);
    }
  }

  function refresh() {
    void run(async (current) => {
      const available = await getConversationBranches();
      if (!current()) return;
      setBranches(available);
      if (selected) await load(selected, current);
    });
  }

  useEffect(() => {
    mounted.current = true;
    refresh();
    return () => { mounted.current = false; };
  }, []);

  useEffect(() => {
    if (!action) return;
    dialog.current?.showModal();
    (action.edit ? editField.current : nameField.current)?.focus();
  }, [action]);

  function requestId(key: string) {
    if (retry.current?.key !== key) retry.current = { key, id: crypto.randomUUID() };
    return retry.current.id;
  }

  function openAction(turn: string, edit: boolean, text = "") {
    setError("");
    setActionText(text);
    setAction({ turn, edit });
  }

  function closeAction() {
    dialog.current?.close();
    setAction(null);
  }

  async function addReply(branch: string, expectedHead: string, text: string,
    current: () => boolean, note?: ReplyAnnotation, photo?: PhotoDraft) {
    const identity = requestId(JSON.stringify([branch, expectedHead, text, note, photo?.requestId]));
    const turn = photo
      ? await postBranchPhoto(branch, identity, expectedHead, text, photo)
      : await sendConversationBranch(branch, identity, expectedHead, text, note);
    if (!current()) return;
    setTurns((old) => [...old.filter((item) => item.id !== turn.id), turn]);
    setHead(turn.id);
    if (turn.answered_attempt_id) markQuestionAnswered(turn.answered_attempt_id);
    if (note) {
      setAnnotation((value) => value?.reply_event_id === note.reply_event_id &&
        value.quote === note.quote && value.comment.trim() === text ? null : value);
    } else setDraft((value) => value.trim() === text ? "" : value);
    retry.current = null;
  }

  function fork(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const text = actionText.trim();
    if (!action || !text || Array.from(text).length > (action.edit ? messageLimit : nameLimit)) return;
    void run(async (current) => {
      const name = action.edit ? copy.edited : text;
      const identity = requestId(JSON.stringify([selected, action.turn, name, action.edit]));
      const branch = await forkConversation(identity, selected, action.turn, name, action.edit);
      if (!current()) return;
      setBranches((old) => [branch, ...old.filter((item) => item.id !== branch.id)]);
      await load(branch.id, current);
      if (!current()) return;
      closeAction();
      setAnnotation(null);
      setDraft(action.edit ? text : "");
      retry.current = null;
      if (action.edit) await addReply(branch.id, branch.head_turn_id, text, current);
    });
  }

  function send(photo?: PhotoDraft, note?: ReplyAnnotation): Promise<boolean> {
    const text = (note?.comment ?? draft).trim();
    if (!selected || !head || (!text && !photo)) return Promise.resolve(false);
    return run((current) => addReply(
      selected, head, text, current, note && { ...note, comment: text }, photo,
    ));
  }

  const timeline = <label className="chat-input__mode chat-input__branch">
    <span>{copy.label}</span>
    <select aria-label={copy.title} value={selected ?? ""} disabled={busy || sendingMain}
      onChange={(event) => {
        const branch = event.target.value;
        void run(async (current) => {
          if (branch) await load(branch, current);
          else setSelected(null);
          if (!current()) return;
          setError("");
          setAnnotation(null);
          setDraft("");
        });
      }}>
      <option value="">{copy.main}</option>
      {branches.map((branch) => <option key={branch.id} value={branch.id}>
        {branchLabel(branch)}
      </option>)}
    </select>
  </label>;

  return <>
    <MessageList key={selected ?? "main"} messages={visible} now={now} branch={selected !== null}
      onOpenBook={onOpenBook}
      onAnnotate={selected === null ? undefined : (id, quote) => {
        setAnnotation({ reply_event_id: id, quote, comment: "" });
      }}
      historyControl={selected !== null && hasMore && turns[0] && (
        <button className="conversation-history-more" type="button" disabled={busy}
          onClick={() => { void run((current) => load(selected, current, turns[0].position)); }}>{copy.earlier}</button>
      )}
      actions={(message) => {
        const edit = message.role === "user";
        const target = edit ? replyTargets.get(message.id) : cuts.has(message.id) ? message.id : undefined;
        if (!target) return null;
        return <button type="button" className={`conversation-action${edit ? " conversation-action--user" : ""}`}
          disabled={busy || sendingMain} aria-label={edit ? copy.edit : copy.fork} title={edit ? copy.edit : copy.fork}
          onClick={() => openAction(target, edit, edit ? message.content : "")}>
          {edit ? <svg viewBox="0 0 24 24" aria-hidden="true">
            <path d="m16 4 4 4M3 21l4.5-1 13-13a2.8 2.8 0 0 0-4-4l-13 13L3 21Z" />
          </svg> : <svg viewBox="0 0 24 24" aria-hidden="true">
            <path d="M6 8v8m12-8c0 3.3-2.7 6-6 6H6" />
            <circle cx="6" cy="5" r="2.25" /><circle cx="18" cy="5" r="2.25" /><circle cx="6" cy="19" r="2.25" />
          </svg>}
        </button>;
      }}
    />
    {error && !action && <p className="conversation-error" role="alert">{error}{" "}
      <button type="button" disabled={busy} onClick={refresh}>{copy.refresh}</button></p>}
    <ChatInput key={`composer:${selected ?? "main"}`} showReplyHint={!mobile} timeline={timeline} branch={selected === null ? undefined : {
      draft, update: setDraft, send, busy,
      annotation,
      updateAnnotation: (comment) => setAnnotation((value) => value && { ...value, comment }),
      cancelAnnotation: () => setAnnotation(null),
      sendAnnotation: () => { if (annotation) void send(undefined, annotation); },
    }} />
    <dialog className="conversation-branch-dialog" ref={dialog} aria-labelledby="conversation-branch-title"
      onCancel={(event) => {
        event.preventDefault();
        if (!busy) closeAction();
      }}>
      {action && <form onSubmit={fork}>
        <h2 id="conversation-branch-title">{action.edit ? copy.edit_title : copy.name_title}</h2>
        <p>{action.edit ? copy.edit_help : copy.help}</p>
        {action.edit ? <textarea ref={editField} aria-label={copy.edit} value={actionText}
          onChange={(event) => setActionText(event.target.value)} required /> :
          <label>{copy.name_label}<input ref={nameField} type="text" value={actionText}
            onChange={(event) => setActionText(event.target.value)} required /></label>}
        {error && <p role="alert">{error}</p>}
        <div>
          <button type="button" disabled={busy} onClick={closeAction}>{copy.cancel}</button>
          <button type="submit" disabled={busy || !actionText.trim() ||
            Array.from(actionText.trim()).length > (action.edit ? messageLimit : nameLimit)}>
            {busy ? copy.busy : action.edit ? copy.edit_send : copy.create}
          </button>
        </div>
      </form>}
    </dialog>
  </>;
}
