import { useEffect, useLayoutEffect, useRef, useState, type FormEvent } from "react";
import expressionPolicy from "../../../../nyx/settings/expression.json";
import { captureScope, isScopeCurrent } from "../../api/characterScope";
import {
  forkConversation, getConversationBranches, getConversationTurns, sendConversationBranch,
  type ConversationBranch, type ConversationTurn,
} from "../../api/client";
import "./conversationBranches.css";

const copy = expressionPolicy.conversation_branches.copy;

export default function ConversationBranches() {
  const [branches, setBranches] = useState<ConversationBranch[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const [head, setHead] = useState<string | null>(null);
  const [turns, setTurns] = useState<ConversationTurn[]>([]);
  const [hasMore, setHasMore] = useState(false);
  const [draft, setDraft] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const running = useRef(false);
  const mounted = useRef(false);
  const retry = useRef<{ key: string; id: string } | null>(null);
  const history = useRef<HTMLDivElement>(null);
  const previousScroll = useRef<{ top: number; height: number } | null>(null);

  async function load(branch: string | null, current: () => boolean, before?: number) {
    const result = await getConversationTurns(branch, before);
    if (!current()) return;
    const panel = history.current;
    previousScroll.current = before === undefined || panel === null
      ? null
      : { top: panel.scrollTop, height: panel.scrollHeight };
    setTurns((visible) => before === undefined ? result.turns : [...result.turns, ...visible]);
    setSelected(branch);
    setHead(result.head_turn_id);
    setHasMore(result.has_more);
  }

  async function run(operation: (current: () => boolean) => Promise<void>) {
    if (running.current) return;
    running.current = true;
    const scope = captureScope();
    const current = () => mounted.current && isScopeCurrent(scope);
    setBusy(true);
    setError("");
    try {
      await operation(current);
    } catch (problem) {
      if (current()) setError(problem instanceof Error ? problem.message : String(problem));
    } finally {
      running.current = false;
      if (current()) setBusy(false);
    }
  }

  function refresh(branch: string | null) {
    void run(async (current) => {
      const available = await getConversationBranches();
      if (!current()) return;
      setBranches(available);
      await load(branch, current);
    });
  }

  useEffect(() => {
    mounted.current = true;
    refresh(null);
    return () => { mounted.current = false; };
  }, []);

  useLayoutEffect(() => {
    const panel = history.current;
    const previous = previousScroll.current;
    if (panel === null) return;
    panel.scrollTop = previous === null
      ? panel.scrollHeight
      : previous.top + panel.scrollHeight - previous.height;
    previousScroll.current = null;
  }, [turns]);

  function requestId(key: string) {
    if (retry.current?.key !== key) retry.current = { key, id: crypto.randomUUID() };
    return retry.current.id;
  }

  function fork(turn: ConversationTurn) {
    void run(async (current) => {
      const identity = requestId(JSON.stringify([selected, turn.id]));
      const branch = await forkConversation(identity, selected, turn.id);
      if (!current()) return;
      setBranches((available) => [branch, ...available.filter((item) => item.id !== branch.id)]);
      await load(branch.id, current);
      if (current()) {
        retry.current = null;
        setDraft("");
      }
    });
  }

  function send(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (selected === null || head === null || !draft.trim()) return;
    void run(async (current) => {
      const identity = requestId(JSON.stringify([selected, head, draft]));
      const turn = await sendConversationBranch(selected, identity, head, draft);
      if (!current()) return;
      setTurns((visible) => [...visible.filter((item) => item.id !== turn.id), turn]);
      setHead(turn.id);
      setDraft("");
      retry.current = null;
    });
  }

  return (
    <section className="conversation-branches" aria-label={copy.title} aria-busy={busy}>
      <div className="conversation-branches__navigation">
        <select
          aria-label={copy.title}
          value={selected ?? ""}
          disabled={busy}
          onChange={(event) => {
            const branch = event.target.value || null;
            void run(async (current) => {
              await load(branch, current);
              if (current()) setDraft("");
            });
          }}
        >
          <option value="">{copy.main}</option>
          {branches.map((branch) => (
            <option value={branch.id} key={branch.id}>
              {copy.label} · {new Date(branch.created_at * 1000).toLocaleString()} · {branch.id.slice(0, 8)}
            </option>
          ))}
        </select>
        <button type="button" disabled={busy} onClick={() => refresh(selected)}>
          {copy.refresh}
        </button>
      </div>
      <p className="conversation-branches__help">{copy.help}</p>
      <div className="conversation-branches__history" ref={history}>
        {hasMore && turns[0] && (
          <button type="button" disabled={busy}
            onClick={() => { void run((current) => load(selected, current, turns[0].position)); }}>
            {copy.earlier}
          </button>
        )}
        {!busy && !error && turns.length === 0 && <p>{copy.empty_history}</p>}
        {turns.map((turn) => (
          <article key={turn.id} className="conversation-branches__turn">
            <time dateTime={new Date(turn.timestamp * 1000).toISOString()}>
              {new Date(turn.timestamp * 1000).toLocaleString()}
            </time>
            {turn.inputs.map((input) => (
              <p key={input.id} className="message-bubble message-bubble--user">{input.text}</p>
            ))}
            <p className="message-bubble message-bubble--nyx">{turn.reply}</p>
            <button type="button" disabled={busy} onClick={() => fork(turn)}>{copy.fork}</button>
          </article>
        ))}
      </div>
      {error && <p role="alert">{error}</p>}
      {selected !== null && (
        <form className="conversation-branches__composer" onSubmit={send}>
          <textarea value={draft} disabled={busy} onChange={(event) => setDraft(event.target.value)}
            aria-label={copy.placeholder} placeholder={copy.placeholder}
            maxLength={expressionPolicy.limits.ChatPayload_message_max_length} />
          <button type="submit" disabled={busy || !head || !draft.trim()}>
            {busy ? copy.busy : copy.send}
          </button>
        </form>
      )}
    </section>
  );
}
