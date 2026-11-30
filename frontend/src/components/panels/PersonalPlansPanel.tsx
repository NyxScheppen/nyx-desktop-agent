import { useEffect, useRef, useState, type FormEvent } from "react";
import frontendPolicy from "../../../../nyx/settings/frontend.json";
import initiativePolicy from "../../../../nyx/settings/initiative.json";
import { captureScope, isScopeCurrent } from "../../api/characterScope";
import {
  ApiRequestError, deletePersonalPlan, getPersonalPlans, savePersonalPlan,
  type PersonalPlan, type PlanInput,
} from "../../api/client";
import { formatDateTime } from "../../lib/time";
import "./personalPlans.css";

const copy = frontendPolicy.copy.PersonalPlans;
const limits = initiativePolicy.plans;

type Draft = { id: string; version?: number; data: PlanInput };

export default function PersonalPlansPanel() {
  const [tab, setTab] = useState<"events" | "goals">("events");
  const [items, setItems] = useState<PersonalPlan[] | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const mounted = useRef(false);
  const form = useRef<HTMLFormElement>(null);

  useEffect(() => {
    mounted.current = true;
    const scope = captureScope();
    const controller = new AbortController();
    void getPersonalPlans(controller.signal).then((plans) => {
      if (!controller.signal.aborted && isScopeCurrent(scope)) setItems(plans);
    }).catch(() => {
      if (!controller.signal.aborted && isScopeCurrent(scope)) setError(copy.load_error);
    });
    return () => {
      mounted.current = false;
      controller.abort();
    };
  }, [loadAttempt]);

  useEffect(() => {
    if (draft && form.current) {
      form.current.querySelector<HTMLInputElement>('input[name="title"]')?.focus();
    }
  }, [draft?.id]);

  async function mutate(action: () => Promise<PersonalPlan | undefined>, id: string) {
    if (busy) return;
    const scope = captureScope();
    const isCurrent = () => mounted.current && isScopeCurrent(scope);
    setError("");
    setBusy(true);
    try {
      const saved = await action();
      if (!isCurrent()) return;
      setItems((current) => {
        const remaining = (current ?? []).filter((item) => item.id !== id);
        return saved ? [...remaining, saved] : remaining;
      });
      setDraft(null);
    } catch (reason) {
      if (!isCurrent()) return;
      if (reason instanceof ApiRequestError && reason.status === 409) {
        try {
          const latest = await getPersonalPlans();
          if (!isCurrent()) return;
          setItems(latest);
          setDraft(null);
          setError(copy.conflict);
        } catch {
          if (isCurrent()) setError(copy.load_error);
        }
      } else {
        setError(copy.save_error);
      }
    } finally {
      if (isCurrent()) setBusy(false);
    }
  }

  function startEdit(item?: PersonalPlan) {
    setError("");
    if (item) {
      setDraft({ id: item.id, version: item.version, data: item });
      return;
    }
    const base = { title: "", completed: limits.completed_default };
    const data: PlanInput = tab === "events"
      ? { ...base, kind: "event", start: "", end: "", remind: limits.event_nudge_default }
      : { ...base, kind: "short_goal", checkpoint: null, progress: "" };
    setDraft({ id: crypto.randomUUID(), data });
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!draft) return;
    const { data, id, version } = draft;
    if (!data.title.trim()) {
      setError(limits.copy.blank_title);
      return;
    }
    if (data.kind === "event" && data.end <= data.start) {
      setError(limits.copy.invalid_interval);
      return;
    }
    void mutate(() => savePersonalPlan(id, data, version), id);
  }

  const events = items?.filter((item) => item.kind === "event")
    .sort((a, b) => a.start.localeCompare(b.start));
  const goals = items?.filter((item) => item.kind !== "event")
    .sort((a, b) => Number(a.completed) - Number(b.completed)
      || b.progress_updated_at - a.progress_updated_at);
  const visible = tab === "events" ? events : goals;
  const data = draft?.data;

  return (
    <div className="personal-plans">
      <div className="personal-plans__actions">
        {(["events", "goals"] as const).map((key) => (
          <button key={key} type="button" aria-pressed={tab === key} disabled={busy}
            onClick={() => {
              setTab(key);
              setDraft(null);
              if (items !== null) setError("");
            }}>
            {copy[key]}
          </button>
        ))}
        {items !== null && (
          <button type="button" className="personal-plans__add" disabled={busy || !!draft}
            onClick={() => startEdit()}>
            {tab === "events" ? copy.add_event : copy.add_goal}
          </button>
        )}
      </div>
      {error && <p role="alert">{error}</p>}
      {items === null && (error
        ? <button type="button" onClick={() => { setError(""); setLoadAttempt((n) => n + 1); }}>
          {copy.retry}
        </button>
        : <p role="status">{copy.loading}</p>)}
      {data && draft && (
        <form ref={form} className="personal-plans__form" onSubmit={submit}>
          <fieldset disabled={busy}>
            <label>
              {data.kind === "event" ? copy.event_title : copy.goal_title}
              <input name="title" value={data.title} required maxLength={limits.title_max_chars}
                onChange={(event) => setDraft({
                  ...draft, data: { ...data, title: event.target.value },
                })} />
            </label>
            {data.kind === "event" ? (
              <>
                <p className="personal-plans__hint">{copy.timezone}</p>
                <label>{copy.event_start}
                  <input type="datetime-local" value={data.start} required
                    onChange={(event) => setDraft({
                      ...draft, data: { ...data, start: event.target.value },
                    })} />
                </label>
                <label>{copy.event_end}
                  <input type="datetime-local" value={data.end} required min={data.start || undefined}
                    onChange={(event) => setDraft({
                      ...draft, data: { ...data, end: event.target.value },
                    })} />
                </label>
                <label className="personal-plans__check">
                  <input type="checkbox" checked={data.remind}
                    onChange={(event) => setDraft({
                      ...draft, data: { ...data, remind: event.target.checked },
                    })} />
                  {copy.event_nudge}
                </label>
              </>
            ) : (
              <>
                <label>{copy.goal_period}
                  <select value={data.kind} onChange={(event) => setDraft({
                    ...draft,
                    data: { ...data, kind: event.target.value === "long_goal" ? "long_goal" : "short_goal" },
                  })}>
                    <option value="short_goal">{copy.short_goal}</option>
                    <option value="long_goal">{copy.long_goal}</option>
                  </select>
                </label>
                <p className="personal-plans__hint">{copy.timezone}</p>
                <label>{copy.checkpoint}
                  <input type="datetime-local" value={data.checkpoint ?? ""}
                    onChange={(event) => setDraft({
                      ...draft, data: { ...data, checkpoint: event.target.value || null },
                    })} />
                </label>
                <label>{copy.progress}
                  <textarea value={data.progress} maxLength={limits.progress_max_chars}
                    onChange={(event) => setDraft({
                      ...draft, data: { ...data, progress: event.target.value },
                    })} />
                </label>
              </>
            )}
            <div className="personal-plans__actions">
              <button type="submit">{copy.save}</button>
              <button type="button" onClick={() => { setDraft(null); setError(""); }}>{copy.cancel}</button>
            </div>
          </fieldset>
        </form>
      )}
      {visible?.length === 0 && !draft && (
        <p>{tab === "events" ? copy.no_events : copy.no_goals}</p>
      )}
      <ul className="personal-plans__list">
        {visible?.map((item) => (
          <li key={item.id}>
            <div className="personal-plans__heading">
              <strong>{item.title}</strong>
              {item.kind !== "event" && <span>{copy[item.kind]}</span>}
              {item.completed && <span>{copy.completed}</span>}
            </div>
            {item.kind === "event" ? (
              <p>
                <time dateTime={item.start}>{item.start.replace("T", " ")}</time>
                {" – "}
                <time dateTime={item.end}>{item.end.replace("T", " ")}</time>
              </p>
            ) : (
              <>
                {item.checkpoint && <p>{copy.checkpoint} <time dateTime={item.checkpoint}>
                  {item.checkpoint.replace("T", " ")}
                </time></p>}
                {item.progress && <p className="personal-plans__progress">{item.progress}</p>}
                {item.progress && <p className="personal-plans__hint">
                  {copy.progress_updated} {formatDateTime(item.progress_updated_at)}
                </p>}
              </>
            )}
            <div className="personal-plans__actions">
              <button type="button" disabled={busy || !!draft} onClick={() => startEdit(item)}>{copy.edit}</button>
              <button type="button" disabled={busy || !!draft}
                onClick={() => void mutate(
                  () => savePersonalPlan(item.id, { ...item, completed: !item.completed }, item.version),
                  item.id,
                )}>
                {item.completed ? copy.reopen : copy.mark_complete}
              </button>
              <button type="button" disabled={busy || !!draft} onClick={() => {
                if (window.confirm(copy.confirm_remove)) {
                  void mutate(async () => {
                    await deletePersonalPlan(item.id, item.version);
                    return undefined;
                  }, item.id);
                }
              }}>{copy.remove}</button>
            </div>
          </li>
        ))}
      </ul>
    </div>
  );
}
