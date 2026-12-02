import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import evalPolicy from "../../../../nyx/settings/eval.json";
import expressionPolicy from "../../../../nyx/settings/expression.json";
import { ApiRequestError, getSandbox, getSandboxPrompt, sandboxAction, startSandbox, type SandboxSnapshot } from "../../api/client";
import { ACTIVITY_STATUS_LABELS, ACTIVITY_TYPE_LABELS, DESIRE_TYPE_LABELS } from "../../lib/labels";
import { formatPolicyText } from "../../lib/policy";
import { formatClock, formatDateTime, localDateKey } from "../../lib/time";
import type { ChatMessage } from "../../stores/chatStore";
import MessageList from "../chat/MessageList";
import EvalPanel, { ActualEvalPanel } from "./EvalPanel";
import TestResults from "./TestResults";
import "./companionSimulation.css";

const copy = evalPolicy.sandbox.copy;
const reviewTabs = ["chat", "eval", "actualEval", "tests"] as const;
const stateTabs = ["activity", "memory", "reflection", "desire"] as const;
export type ReviewTab = typeof reviewTabs[number];
type StateTab = typeof stateTabs[number];
type Command = { id: string; kind: "tick" | "chat"; message?: string };

function moveTab<T extends string>(
  event: KeyboardEvent<HTMLButtonElement>, items: readonly T[], index: number,
  prefix: string, select: (tab: T) => void,
) {
  const last = items.length - 1;
  const destinations = new Map([
    ["ArrowLeft", index === 0 ? last : index - 1], ["ArrowRight", index === last ? 0 : index + 1],
    ["Home", 0], ["End", last],
  ]);
  const target = destinations.get(event.key);
  if (target === undefined) return;
  event.preventDefault();
  select(items[target]);
  document.getElementById(prefix + items[target])?.focus();
}

function StateRecords({ snapshot, active }: { snapshot: SandboxSnapshot; active: StateTab }) {
  const rows = active === "activity" ? snapshot.activities.map((item) => ({
    id: item.id, at: item.started_at, title: ACTIVITY_TYPE_LABELS[item.type],
    description: ACTIVITY_STATUS_LABELS[item.status],
  })) : active === "memory" ? snapshot.memories.map((item) => ({
    id: item.id, at: item.created_at, title: item.summary, description: item.content,
  })) : active === "reflection" ? [...snapshot.reflections, ...snapshot.behavior_reflections]
    .filter((item) => item.summary)
    .sort((a, b) => b.created_at - a.created_at)
    .map((item) => ({ id: item.id, at: item.created_at, title: item.summary, description: "" }))
    : [...snapshot.desires.short_term, ...snapshot.desires.long_term].map((item) => ({
      id: item.id, at: item.created_at, title: "name" in item ? item.name : DESIRE_TYPE_LABELS[item.type], description: item.description,
    }));

  return rows.length ? <ul className="panel-list sandbox-state-list">
    {rows.map(({ id, at, title, description }) => <li key={id} className="panel-item">
      <small>{formatDateTime(at)}</small>
      <strong>{title}</strong>
      {description && description !== title && <p>{description}</p>}
    </li>)}
  </ul> : active === "desire" && snapshot.desires.values.length ? <ul className="panel-list sandbox-state-list">
    {snapshot.desires.values.map((item) => <li key={item.type} className="panel-item">
      {DESIRE_TYPE_LABELS[item.type] ?? item.type} · {item.value.toFixed(2)}
    </li>)}
  </ul> : <p>{copy.empty}</p>;
}

function toChat(snapshot: SandboxSnapshot | null): ChatMessage[] {
  return (snapshot?.messages ?? []).flatMap((event) => {
    const user = event.type === "user_message";
    const text = user ? event.content.message : event.content.content;
    if (typeof text !== "string" || !text) return [];
    const kind = event.type === "user_message" ? "message"
      : event.type === "mutter" ? "speak" : event.type;
    return [{
      id: event.id, role: user ? "user" : "nyx", kind, content: text,
      correlation_id: event.correlation_id, timestamp: event.timestamp, preloaded: true,
    }];
  });
}

export default function CompanionSimulation({ mobile, initial = "chat" }: {
  mobile: boolean; initial?: ReviewTab;
}) {
  const [tab, setTab] = useState<ReviewTab>(initial);
  const [state, setState] = useState<StateTab>("activity");
  const [expanded, setExpanded] = useState(!mobile);
  const [snapshot, setSnapshot] = useState<SandboxSnapshot | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [draft, setDraft] = useState("");
  const [pending, setPending] = useState<Command | null>(null);
  const mounted = useRef(false);
  const running = useRef(false);
  const chat = useMemo(() => toChat(snapshot), [snapshot?.messages]);

  async function run(action: () => Promise<SandboxSnapshot>, onSuccess?: () => void) {
    if (running.current) return;
    running.current = true;
    setBusy(true);
    setError("");
    try {
      const next = await action();
      if (!mounted.current) return;
      setSnapshot(next);
      onSuccess?.();
    } catch (problem) {
      if (!mounted.current) return;
      if (problem instanceof ApiRequestError && problem.status === 404) {
        setSnapshot(null);
        setPending(null);
      }
      setError(problem instanceof Error ? problem.message : copy.unavailable);
    } finally {
      running.current = false;
      if (mounted.current) setBusy(false);
    }
  }

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  useEffect(() => { setTab(initial); }, [initial]);

  const hasSession = snapshot !== null;
  const sandboxActive = tab === "chat" || tab === "eval";
  useEffect(() => {
    if ((tab === "chat" || tab === "eval") && !hasSession) void run(startSandbox);
  }, [tab, hasSession]);

  const session = snapshot?.session;
  useEffect(() => {
    if (!session || busy || !sandboxActive || error) return;
    let read: AbortController | null = null;
    const timer = window.setInterval(() => {
      if (read || running.current || document.hidden) return;
      const controller = new AbortController();
      read = controller;
      void getSandbox(session, controller.signal).then((next) => {
        if (!controller.signal.aborted && !running.current) setSnapshot(next);
      }).catch((problem: unknown) => {
        if (!controller.signal.aborted && !running.current) {
          setError(problem instanceof Error ? problem.message : copy.unavailable);
        }
      }).finally(() => { read = null; });
    }, evalPolicy.sandbox.poll_interval_ms);
    return () => {
      window.clearInterval(timer);
      read?.abort();
    };
  }, [session, busy, sandboxActive, error]);

  function send(command: Command) {
    if (!session || running.current) return;
    setPending(command);
    void run(() => sandboxAction(session, command.kind, command.id, command.message), () => {
      setPending(null);
      if (command.kind === "chat") setDraft((value) => value.trim() === command.message ? "" : value);
    });
  }

  const now = snapshot ? new Date(snapshot.now * 1000) : null;
  const elapsed = snapshot && now
    ? (Date.parse(localDateKey(now)) - Date.parse(localDateKey(new Date(snapshot.started_at * 1000)))) / 86_400_000 + 1
    : 1;
  const clock = snapshot && now && formatPolicyText(evalPolicy.sandbox.templates.clock, {
    p0: elapsed, p1: formatClock(snapshot.now).slice(0, 5),
  });

  return <section className="sandbox-review" aria-label={copy.title}>
    <div className="sandbox-tabs" role="tablist" aria-label={copy.title}>
      {reviewTabs.map((item, index) => <button key={item} id={"review-tab-" + item} type="button" role="tab"
        aria-selected={tab === item} aria-controls={"review-pane-" + item} tabIndex={tab === item ? 0 : -1}
        onClick={() => setTab(item)} onKeyDown={(event) => moveTab(event, reviewTabs, index, "review-tab-", setTab)}>
        {copy[item]}
      </button>)}
    </div>
    {sandboxActive && <div aria-live="polite" className="sandbox-feedback">
      {busy && <small>{snapshot ? copy.busy : copy.loading}</small>}
      {error && <p className="error-text">{error} <button type="button" disabled={busy}
        onClick={() => pending && session ? send(pending) : void run(startSandbox)}>{copy.retry}</button></p>}
    </div>}
    <section id="review-pane-chat" role="tabpanel" className={"sandbox-layout" + (expanded ? "" : " sandbox-layout--folded")}
      aria-labelledby="review-tab-chat" hidden={tab !== "chat"}>
      <section className="sandbox-chat" aria-label={copy.chat}>
        <header className="sandbox-clock">
          <span aria-hidden="true">◷</span><time aria-label={copy.clock}>{clock ?? "—"}</time>
          <button type="button" disabled={!snapshot || busy || pending !== null} title={copy.advance} aria-label={copy.advance}
            onClick={() => send({ id: crypto.randomUUID(), kind: "tick" })}>+</button>
        </header>
        <MessageList messages={chat} now={snapshot ? new Date(snapshot.now * 1000) : undefined} readOnly />
        <form className="chat-input" onSubmit={(event) => {
          event.preventDefault();
          const message = draft.trim();
          if (message && !pending && Array.from(message).length <= expressionPolicy.limits.ChatPayload_message_max_length) send({ id: crypto.randomUUID(), kind: "chat", message });
        }}>
          <input className="chat-input__field" aria-label={copy.message} placeholder={copy.message}
            value={draft} onChange={(event) => setDraft(event.target.value)} />
          <button className="chat-input__send" type="submit"
            disabled={!snapshot || busy || pending !== null || !draft.trim() ||
              Array.from(draft.trim()).length > expressionPolicy.limits.ChatPayload_message_max_length}>
            {copy.send}
          </button>
        </form>
      </section>
      <section className="sandbox-inspector" aria-label={copy.state}>
        <button className="sandbox-toggle" type="button" aria-expanded={expanded} aria-controls="sandbox-state"
          onClick={() => setExpanded(!expanded)}>{copy.state}<span aria-hidden="true" /></button>
        <div id="sandbox-state" hidden={!expanded}>
          <div className="sandbox-tabs" role="tablist" aria-label={copy.state}>
            {stateTabs.map((item, index) => <button key={item} id={"sandbox-tab-" + item} type="button" role="tab"
              aria-selected={state === item} aria-controls="sandbox-state-panel" tabIndex={state === item ? 0 : -1}
              onClick={() => setState(item)} onKeyDown={(event) => moveTab(event, stateTabs, index, "sandbox-tab-", setState)}>
              {copy[item]}
            </button>)}
          </div>
          <div id="sandbox-state-panel" role="tabpanel" aria-labelledby={"sandbox-tab-" + state} tabIndex={0}>
            {snapshot && <StateRecords snapshot={snapshot} active={state} />}
          </div>
        </div>
      </section>
    </section>
    <div className="sandbox-report" id="review-pane-eval" role="tabpanel" aria-labelledby="review-tab-eval" hidden={tab !== "eval"}>
      {tab === "eval" && snapshot && <EvalPanel key={snapshot.session} records={snapshot.eval} stats={snapshot.tokens}
        fetchPrompt={(id) => getSandboxPrompt(snapshot.session, id)} />}
    </div>
    <div className="sandbox-report" id="review-pane-actualEval" role="tabpanel" aria-labelledby="review-tab-actualEval" hidden={tab !== "actualEval"}>
      {tab === "actualEval" && <ActualEvalPanel />}
    </div>
    <div className="sandbox-report" id="review-pane-tests" role="tabpanel" aria-labelledby="review-tab-tests" hidden={tab !== "tests"}>
      {tab === "tests" && <TestResults />}
    </div>
  </section>;
}
