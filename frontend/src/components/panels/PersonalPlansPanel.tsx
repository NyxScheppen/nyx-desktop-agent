import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import frontendPolicy from "../../../../nyx/settings/frontend.json";
import initiativePolicy from "../../../../nyx/settings/initiative.json";
import { captureScope, isScopeCurrent } from "../../api/characterScope";
import {
  ApiRequestError, completePlanOccurrence, deletePersonalPlan, getPersonalPlans, savePersonalPlan,
  type CalendarEvent, type PersonalPlan, type PlanInput,
} from "../../api/client";
import { formatDateTime, localDateKey } from "../../lib/time";
import "./personalPlans.css";

const copy = frontendPolicy.copy.PersonalPlans;
const dailyLabel = frontendPolicy.copy.MobileSchedules.recurrence.daily;
const limits = initiativePolicy.plans;
const weekdays = frontendPolicy.frontend.time.WEEKDAYS;
const mondayFirst = [...weekdays.slice(1), weekdays[0]];
const monthFormat = new Intl.DateTimeFormat("zh-CN", {
  year: "numeric", month: "long", timeZone: "UTC",
});
const dayFormat = new Intl.DateTimeFormat("zh-CN", {
  year: "numeric", month: "long", day: "numeric", weekday: "long", timeZone: "UTC",
});

type Draft = { id: string; version?: number; data: PlanInput };

function calendarDate(day: string): Date {
  return new Date(`${day}T00:00:00Z`);
}

function dateKey(date: Date): string {
  return date.toISOString().slice(0, 10);
}

function overlapsDay(event: CalendarEvent, day: string): boolean {
  const tomorrow = calendarDate(day);
  tomorrow.setUTCDate(tomorrow.getUTCDate() + 1);
  return event.start < `${dateKey(tomorrow)}T00:00` && event.end > `${day}T00:00`;
}

function monthGrid(day: string) {
  const first = calendarDate(day);
  first.setUTCDate(1);
  const previous = new Date(first);
  previous.setUTCMonth(previous.getUTCMonth() - 1);
  const next = new Date(first);
  next.setUTCMonth(next.getUTCMonth() + 1);
  const last = new Date(next);
  last.setUTCDate(0);
  const leading = (first.getUTCDay() + mondayFirst.length - 1) % mondayFirst.length;
  const weekCount = Math.ceil((leading + last.getUTCDate()) / mondayFirst.length);
  const start = new Date(first);
  start.setUTCDate(1 - leading);
  const end = new Date(start);
  end.setUTCDate(start.getUTCDate() + weekCount * mondayFirst.length);
  return { first, previous, next, start, end, weekCount };
}

function MonthCalendar({ day, grid, events, disabled, onSelect }: {
  day: string;
  grid: ReturnType<typeof monthGrid>;
  events: CalendarEvent[] | undefined;
  disabled: boolean;
  onSelect: (day: string) => void;
}) {
  const title = useId();
  const today = localDateKey(new Date());
  const { first, previous, next, start, weekCount } = grid;

  return (
    <section className="personal-plans__calendar" aria-labelledby={title}>
      <header className="personal-plans__calendar-header">
        <h3 id={title}>{monthFormat.format(first)}</h3>
        <div className="personal-plans__month-controls">
          <button type="button" aria-label={copy.previous_month} disabled={disabled}
            onClick={() => onSelect(dateKey(previous))}>‹</button>
          <button type="button" disabled={disabled} onClick={() => onSelect(today)}>{copy.today}</button>
          <button type="button" aria-label={copy.next_month} disabled={disabled}
            onClick={() => onSelect(dateKey(next))}>›</button>
        </div>
      </header>
      <table aria-labelledby={title}>
        <thead><tr>
          {mondayFirst.map((weekday) => <th key={weekday} scope="col">{weekday}</th>)}
        </tr></thead>
        <tbody>
          {Array.from({ length: weekCount }, (_, week) => (
            <tr key={week}>
              {mondayFirst.map((weekday, column) => {
                const date = new Date(start);
                date.setUTCDate(start.getUTCDate() + week * mondayFirst.length + column);
                const key = dateKey(date);
                const scheduled = events?.some((event) => overlapsDay(event, key));
                const label = dayFormat.format(date);
                return (
                  <td key={weekday}>
                    <button type="button" disabled={disabled}
                      aria-label={scheduled ? `${label} · ${copy.scheduled_day}` : label}
                      aria-pressed={key === day} aria-current={key === today ? "date" : undefined}
                      className={date.getUTCMonth() === first.getUTCMonth() ? undefined : "is-outside-month"}
                      onClick={() => onSelect(key)}>
                      {date.getUTCDate()}
                      {scheduled && <span className="personal-plans__day-dot" aria-hidden="true" />}
                    </button>
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}

function eventTimeLabel(value: string, day: string): string {
  return value.slice(0, 10) === day ? value.slice(11) : value.replace("T", " ");
}

export default function PersonalPlansPanel() {
  const [tab, setTab] = useState<"events" | "goals">("events");
  const [day, setDay] = useState(() => localDateKey(new Date()));
  const [snapshot, setSnapshot] = useState<{ key: string; items: PersonalPlan[] } | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const mounted = useRef(false);
  const form = useRef<HTMLFormElement>(null);
  const grid = monthGrid(day);
  const windowStart = dateKey(grid.start);
  const windowEnd = dateKey(grid.end);
  const windowKey = `${windowStart}/${windowEnd}/${loadAttempt}`;
  const items = snapshot?.key === windowKey ? snapshot.items : null;

  useEffect(() => {
    mounted.current = true;
    const scope = captureScope();
    const controller = new AbortController();
    void getPersonalPlans(windowStart, windowEnd, controller.signal).then((plans) => {
      if (!controller.signal.aborted && isScopeCurrent(scope)) {
        setSnapshot({ key: windowKey, items: plans });
      }
    }).catch(() => {
      if (!controller.signal.aborted && isScopeCurrent(scope)) setError(copy.load_error);
    });
    return () => {
      mounted.current = false;
      controller.abort();
    };
  }, [windowEnd, windowKey, windowStart]);

  useEffect(() => {
    if (draft && form.current) {
      form.current.querySelector<HTMLInputElement>('input[name="title"]')?.focus();
    }
  }, [draft?.id]);

  async function mutate(action: () => Promise<PersonalPlan | void>) {
    if (busy) return;
    const scope = captureScope();
    const isCurrent = () => mounted.current && isScopeCurrent(scope);
    setError("");
    setBusy(true);
    try {
      const saved = await action();
      if (!isCurrent()) return;
      if (saved?.kind === "event" && !overlapsDay(saved, day) && (
        !saved.repeat_daily || saved.start.slice(0, 10) > day
        || (saved.repeat_until !== null && saved.repeat_until < day)
      )) setDay(saved.start.slice(0, 10));
      setDraft(null);
      setLoadAttempt((current) => current + 1);
    } catch (reason) {
      if (!isCurrent()) return;
      if (reason instanceof ApiRequestError && reason.status === 409) {
        setDraft(null);
        setError(copy.conflict);
        setLoadAttempt((current) => current + 1);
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
      const data = item.kind === "event" && item.series_start && item.series_end
        ? { ...item, start: item.series_start, end: item.series_end, completed: limits.completed_default }
        : item;
      setDraft({ id: item.id, version: item.version, data });
      return;
    }
    const base = { title: "", completed: limits.completed_default };
    const data: PlanInput = tab === "events"
      ? {
        ...base, kind: "event", start: `${day}T`, end: `${day}T`, remind: limits.event_nudge_default,
        repeat_daily: limits.event_repeat_daily_default, repeat_until: null,
      }
      : { ...base, kind: "short_goal", start: null, end: null, checkpoint: null, progress: "" };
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
    if (data.kind === "event" && data.repeat_until && data.repeat_until < data.start.slice(0, 10)) {
      setError(limits.copy.invalid_repeat_until);
      return;
    }
    if (data.kind !== "event" && data.end) {
      if (!data.start) {
        setError(limits.copy.goal_start_required);
        return;
      }
      if (data.end <= data.start) {
        setError(limits.copy.invalid_goal_interval);
        return;
      }
    }
    void mutate(() => savePersonalPlan(id, data, version));
  }

  const events = items?.filter((item) => item.kind === "event")
    .sort((a, b) => a.start.localeCompare(b.start));
  const goals = items?.filter((item) => item.kind !== "event")
    .sort((a, b) => Number(a.completed) - Number(b.completed)
      || b.progress_updated_at - a.progress_updated_at);
  const visible = tab === "events" ? events?.filter((item) => overlapsDay(item, day)) : goals;
  const data = draft?.data;
  const [startDate, startTime] = data?.kind === "event" ? data.start.split("T") : [];
  const [endDate, endTime] = data?.kind === "event" ? data.end.split("T") : [];
  const agendaTitle = useId();
  const repeatLabel = useId();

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
        {items !== null && tab === "goals" && (
          <button type="button" className="personal-plans__add" disabled={busy || !!draft}
            onClick={() => startEdit()}>
            {copy.add_goal}
          </button>
        )}
      </div>
      {error && <p role="alert">{error}</p>}
      {items === null && (error
        ? <button type="button" onClick={() => { setError(""); setLoadAttempt((n) => n + 1); }}>
          {copy.retry}
        </button>
        : <p role="status">{copy.loading}</p>)}
      {tab === "events" && (
        <MonthCalendar day={day} grid={grid} events={events} disabled={busy || !!draft}
          onSelect={(selected) => { setDay(selected); setError(""); }} />
      )}
      <section className="personal-plans__agenda"
        aria-labelledby={tab === "events" ? agendaTitle : undefined}>
      {tab === "events" && (
        <header className="personal-plans__agenda-header">
          <div>
            <h3 id={agendaTitle}>{copy.daily_schedule}</h3>
            <time dateTime={day}>{dayFormat.format(calendarDate(day))}</time>
          </div>
          <button type="button" className="personal-plans__add" disabled={items === null || busy || !!draft}
            onClick={() => startEdit()}>
            {copy.add_event}
          </button>
        </header>
      )}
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
                <div className="personal-plans__times">
                  {draft.version !== undefined && (
                    <label>{copy.event_start_date}
                      <input type="date" value={startDate} required
                        onChange={(event) => setDraft({
                          ...draft, data: { ...data, start: `${event.target.value}T${startTime}` },
                        })} />
                    </label>
                  )}
                  <label>{copy.event_start}
                    <input type="time" value={startTime} required
                      onChange={(event) => setDraft({
                        ...draft, data: { ...data, start: `${startDate}T${event.target.value}` },
                      })} />
                  </label>
                  <label>{copy.event_end}
                    <input type="time" value={endTime} required
                      onChange={(event) => setDraft({
                        ...draft, data: { ...data, end: `${endDate}T${event.target.value}` },
                      })} />
                  </label>
                  <label>{copy.event_end_date}
                    <input type="date" value={endDate} required min={startDate || undefined}
                      onChange={(event) => setDraft({
                        ...draft, data: { ...data, end: `${event.target.value}T${endTime}` },
                      })} />
                  </label>
                </div>
                <label>
                  <span id={repeatLabel}>{copy.repeat}</span>
                  <select aria-labelledby={repeatLabel} value={data.repeat_daily ? "daily" : "once"} onChange={(event) => {
                    const repeatDaily = event.target.value === "daily";
                    setDraft({
                      ...draft, data: { ...data, repeat_daily: repeatDaily,
                        repeat_until: repeatDaily ? data.repeat_until : null },
                    });
                  }}>
                    <option value="once">{copy.repeat_once}</option>
                    <option value="daily">{dailyLabel}</option>
                  </select>
                </label>
                {data.repeat_daily && (
                  <label>{copy.repeat_until}
                    <input type="date" value={data.repeat_until ?? ""} min={startDate || undefined}
                      onChange={(event) => setDraft({
                        ...draft, data: { ...data, repeat_until: event.target.value || null },
                      })} />
                  </label>
                )}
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
                <label>{copy.event_start}
                  <input type="datetime-local" value={data.start ?? ""}
                    required={draft.version === undefined || !!data.end}
                    onChange={(event) => setDraft({
                      ...draft, data: { ...data, start: event.target.value || null },
                    })} />
                </label>
                <label>{copy.goal_end}
                  <input type="datetime-local" value={data.end ?? ""} min={data.start ?? undefined}
                    onChange={(event) => setDraft({
                      ...draft, data: { ...data, end: event.target.value || null },
                    })} />
                </label>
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
        <p className="personal-plans__empty">{tab === "events" ? copy.no_events : copy.no_goals}</p>
      )}
      <ul className="personal-plans__list">
        {visible?.map((item) => {
          const occurrenceDay = item.kind === "event" ? item.occurrence_day : undefined;
          const repeats = item.kind === "event" && item.repeat_daily;
          return (
          <li key={occurrenceDay ? `${item.id}/${occurrenceDay}` : item.id}>
            <div className="personal-plans__heading">
              <strong>{item.title}</strong>
              {item.kind !== "event" && <span>{copy[item.kind]}</span>}
              {repeats && <span>{dailyLabel}{item.repeat_until && <> {copy.repeat_until_prefix} <time dateTime={item.repeat_until}>{item.repeat_until}</time></>}</span>}
              {item.completed && <span>{copy.completed}</span>}
            </div>
            {item.kind === "event" ? (
              <p>
                <time dateTime={item.start}>{eventTimeLabel(item.start, day)}</time>
                {" – "}
                <time dateTime={item.end}>{eventTimeLabel(item.end, day)}</time>
              </p>
            ) : (
              <>
                {item.start && <p>{copy.event_start} <time dateTime={item.start}>
                  {item.start.replace("T", " ")}
                </time></p>}
                {item.end && <p>{copy.event_end} <time dateTime={item.end}>
                  {item.end.replace("T", " ")}
                </time></p>}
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
              <button type="button" disabled={busy || !!draft} onClick={() => startEdit(item)}>
                {repeats ? copy.edit_series : copy.edit}
              </button>
              <button type="button" disabled={busy || !!draft}
                onClick={() => void mutate(
                  () => occurrenceDay
                    ? completePlanOccurrence(item.id, item.version, occurrenceDay, !item.completed)
                    : savePersonalPlan(item.id, { ...item, completed: !item.completed }, item.version),
                )}>
                {item.completed ? copy.reopen : copy.mark_complete}
              </button>
              <button type="button" disabled={busy || !!draft} onClick={() => {
                if (window.confirm(repeats ? copy.confirm_remove_series : copy.confirm_remove)) {
                  void mutate(() => deletePersonalPlan(item.id, item.version));
                }
              }}>{repeats ? copy.remove_series : copy.remove}</button>
            </div>
          </li>
          );
        })}
      </ul>
      </section>
    </div>
  );
}
