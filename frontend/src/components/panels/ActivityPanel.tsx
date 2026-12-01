import { formatPolicyText } from "../../lib/policy";
import activityPolicy from "../../../../nyx/settings/activity.json";
import frontendPolicy from "../../../../nyx/settings/frontend.json";
import readingPolicy from "../../../../nyx/settings/reading.json";
import { formatClock, formatDate, formatDateTime } from "../../lib/time";
import { useEffect, useMemo, useRef, useState, type FormEvent, type PointerEvent } from "react";
import { captureScope, isScopeCurrent } from "../../api/characterScope";
import { getActivityResults, getBookParagraphs } from "../../api/client";
import { activitySubject, formatResult, formatTools } from "../../lib/activityResult";
import {
  ACTIVITY_STATUS_LABELS,
  ACTIVITY_TYPE_LABELS,
  ASSIGNED_TASK_STATUS_LABELS,
} from "../../lib/labels";
import { useActivityStore } from "../../stores/activityStore";
import { useReaderStore } from "../../stores/readerStore";
import type { Activity, AssignedTask, BookListItem, Paragraph } from "../../types/api";
import Panel from "../layout/Panel";

function timeLabel(ts: number): string {
  return formatClock(ts);
}

function ExplorationTrace({ activity, onOpen }: { activity: Activity; onOpen: () => void }) {
  if (activity.type !== "free_exploration") return null;
  const trace = formatTools(activity);
  const subject = activitySubject(activity);
  return <>
    {subject && <span className="panel-item__meta">{subject}</span>}
    {typeof activity.progress.error === "string" && <span role="status">{activity.progress.error}</span>}
    {trace && <button type="button" onClick={onOpen}>{activityPolicy.copy.ActivityPanel.button}</button>}
  </>;
}

function taskTarget(task: AssignedTask, books: BookListItem[]): string {
  if (task.type === "web") return task.url ?? activityPolicy.copy.ActivityPanel.text;
  if (task.type === "browser_survey") {
    return formatPolicyText(activityPolicy.templates.ActivityPanel.text, { p0: task.url ?? activityPolicy.copy.ActivityPanel.text_2 });
  }
  if (task.type === "creation") return activityPolicy.copy.ActivityPanel.text_3;
  const book = books.find((item) => item.id === task.book_id);
  const name = book === undefined
    ? task.book_id ?? activityPolicy.copy.ActivityPanel.text_4
    : book.origin === "user"
      ? book.title + " · " + readingPolicy.copy.BookshelfView.user_work_label
      : book.title;
  return task.target_paragraph === null
    ? name
    : formatPolicyText(activityPolicy.templates.ActivityPanel.text_2, { p0: name, p1: task.target_paragraph });
}

function activityWorkOrigin(activity: Activity, books: BookListItem[]): string | null {
  if (activity.type === "creation") return frontendPolicy.copy.CreationPanel.creator_label;
  if (activity.type !== "reading" || typeof activity.progress.book_id !== "string") return null;
  const book = books.find((item) => item.id === activity.progress.book_id);
  return book?.origin === "user" ? readingPolicy.copy.BookshelfView.user_work_label : null;
}

export default function ActivityPanel({ view = "activity" }: { view?: "activity" | "tasks" | "task-compose" | "task-list" }) {
  const data = useActivityStore((state) => state.data);
  const tasks = useActivityStore((state) => state.tasks);
  const error = useActivityStore((state) => state.error);
  const taskError = useActivityStore((state) => state.taskError);
  const creatingTask = useActivityStore((state) => state.creatingTask);
  const refresh = useActivityStore((state) => state.refresh);
  const assignWebTask = useActivityStore((state) => state.createWebTask);
  const assignBrowserSurveyTask = useActivityStore((state) => state.createBrowserSurveyTask);
  const assignBookTask = useActivityStore((state) => state.createBookTask);
  const books = useReaderStore((state) => state.books);
  const booksError = useReaderStore((state) => state.booksError);
  const loadBooks = useReaderStore((state) => state.loadBooks);

  const [taskPageView, setTaskPageView] = useState<"records" | "compose">(view === "task-compose" ? "compose" : "records");
  const [webUrl, setWebUrl] = useState("");
  const [surveyUrl, setSurveyUrl] = useState("");
  const [bookId, setBookId] = useState("");
  const [target, setTarget] = useState("1");
  const [preview, setPreview] = useState<Paragraph[]>([]);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);
  const [taskQuery, setTaskQuery] = useState("");
  const [taskPage, setTaskPage] = useState(0);
  const [history, setHistory] = useState<Activity[] | null>(null);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [showHistory, setShowHistory] = useState(false);
  const [selectedExplorationId, setSelectedExplorationId] = useState<string | null>(null);
  const timelineRef = useRef<HTMLUListElement>(null);
  const dragOrigin = useRef<{ x: number; scroll: number } | null>(null);

  useEffect(() => {
    void refresh();
    void loadBooks();
  }, [loadBooks, refresh]);

  useEffect(() => {
    if (books.length === 0) {
      setBookId("");
      return;
    }
    if (books.some((book) => book.id === bookId)) return;
    const first = books[0];
    setBookId(first.id);
    setTarget(String(Math.max(1, first.user_position)));
  }, [bookId, books]);

  const selectedBook = useMemo(
    () => books.find((book) => book.id === bookId) ?? null,
    [bookId, books],
  );
  const targetParagraph = Number(target);
  const targetIsValid =
    selectedBook !== null &&
    Number.isInteger(targetParagraph) &&
    targetParagraph >= 1 &&
    targetParagraph <= selectedBook.total_paragraphs;

  useEffect(() => {
    if (selectedBook === null || !targetIsValid) {
      setPreview([]);
      setPreviewError(null);
      return;
    }
    let active = true;
    const scope = captureScope();
    setPreviewError(null);
    void getBookParagraphs(
      selectedBook.id,
      Math.max(1, targetParagraph - 1),
      Math.min(selectedBook.total_paragraphs, targetParagraph + 1),
    )
      .then((paragraphs) => {
        if (active && isScopeCurrent(scope)) setPreview(paragraphs);
      })
      .catch((reason: unknown) => {
        if (!active || !isScopeCurrent(scope)) return;
        setPreview([]);
        setPreviewError(reason instanceof Error ? reason.message : String(reason));
      });
    return () => {
      active = false;
    };
  }, [selectedBook, targetIsValid, targetParagraph]);

  const changeBook = (nextBookId: string) => {
    const nextBook = books.find((book) => book.id === nextBookId);
    setBookId(nextBookId);
    setTarget(String(Math.max(1, nextBook?.user_position ?? 1)));
  };

  const submitTask = async (event: FormEvent<HTMLFormElement>, taskMode: "web" | "book" | "browser_survey") => {
    event.preventDefault();
    const scope = captureScope();
    setFormError(null);
    if (taskMode === "web" || taskMode === "browser_survey") {
      const value = (taskMode === "web" ? webUrl : surveyUrl).trim();
      if (value.length === 0) {
        setFormError(activityPolicy.copy.ActivityPanel.text_5);
        return;
      }
      const created = taskMode === "web"
        ? await assignWebTask(value)
        : await assignBrowserSurveyTask(value);
      if (created && isScopeCurrent(scope)) {
        if (taskMode === "web") setWebUrl("");
        else setSurveyUrl("");
      }
      return;
    }
    if (selectedBook === null || !targetIsValid) {
      setFormError(activityPolicy.copy.ActivityPanel.text_6);
      return;
    }
    await assignBookTask(selectedBook.id, targetParagraph);
  };

  const timeline = data === null ? [] : [...data.schedule];
  const selectedExploration = [...timeline, ...(history ?? [])].find((activity) => activity.id === selectedExplorationId);
  const selectedTask = tasks?.find((task) => task.id === selectedTaskId);
  const filteredTasks = (tasks ?? []).filter((task) => taskTarget(task, books).toLowerCase().includes(taskQuery.trim().toLowerCase()));
  const taskPages = Math.max(1, Math.ceil(filteredTasks.length / 5));
  const currentTaskPage = Math.min(taskPage, taskPages - 1);
  const showTaskPage = view === "tasks" || view === "task-compose" || view === "task-list";
  const showComposer = showTaskPage && taskPageView === "compose";
  const showTaskList = showTaskPage && taskPageView === "records";
  const dragTimeline = (event: PointerEvent<HTMLUListElement>) => {
    if (dragOrigin.current === null || timelineRef.current === null) return;
    timelineRef.current.scrollLeft = dragOrigin.current.scroll + dragOrigin.current.x - event.clientX;
  };
  const loadHistory = async () => {
    if (historyLoading) return;
    setHistoryLoading(true);
    try {
      setHistory(await getActivityResults({ limit: 100 }));
    } catch (reason) {
      setFormError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setHistoryLoading(false);
    }
  };

  return (
    <Panel title={showTaskPage ? activityPolicy.copy.ActivityPanel.text_7 : activityPolicy.copy.ActivityPanel.text_8} className={showTaskPage ? "task-page" : "activity-page"}>
      {showTaskPage && <div className="task-page-tabs" role="tablist" aria-label={activityPolicy.copy.ActivityPanel.aria_label}>
        <button type="button" role="tab" aria-selected={showTaskList} className={showTaskList ? "panel-tab panel-tab--active" : "panel-tab"} onClick={() => setTaskPageView("records")}>{activityPolicy.copy.ActivityPanel.button_2}</button>
        <button type="button" role="tab" aria-selected={showComposer} className={showComposer ? "panel-tab panel-tab--active" : "panel-tab"} onClick={() => setTaskPageView("compose")}>{activityPolicy.copy.ActivityPanel.button_3}</button>
      </div>}

      {showComposer && <section className="task-composer">
        <div className="task-composer__header"><h3>{activityPolicy.copy.ActivityPanel.button_3}</h3></div>
        <div className="task-form-grid">
          <form className="task-form" onSubmit={(event) => void submitTask(event, "web")}>
            <h4>{activityPolicy.copy.ActivityPanel.text}</h4>
            <label className="task-field"><span>{activityPolicy.copy.ActivityPanel.span}</span><input type="url" value={webUrl} placeholder="https://" onChange={(event) => setWebUrl(event.target.value)} /></label>
            <button type="submit" className="task-submit" disabled={creatingTask}>{creatingTask ? activityPolicy.copy.ActivityPanel.text_9 : activityPolicy.copy.ActivityPanel.text_10}</button>
          </form>
          <form className="task-form" onSubmit={(event) => void submitTask(event, "book")}>
            <h4>{activityPolicy.copy.ActivityPanel.h4}</h4>
            <div className="task-form__row">
              <label className="task-field">
                <span>{activityPolicy.copy.ActivityPanel.h4}</span>
                <select value={bookId} disabled={books.length === 0} onChange={(event) => changeBook(event.target.value)}>
                  {books.length === 0 && <option value="">{activityPolicy.copy.ActivityPanel.option}</option>}
                  {books.map((book) => <option key={book.id} value={book.id}>
                    {book.title}{book.origin === "user" ? " · " + readingPolicy.copy.BookshelfView.user_work_label : ""}
                  </option>)}
                </select>
              </label>
              <label className="task-field task-field--target"><span>{activityPolicy.copy.ActivityPanel.span_2}</span><input type="number" min={1} max={selectedBook?.total_paragraphs ?? 1} value={target} onChange={(event) => setTarget(event.target.value)} /></label>
            </div>
            {preview.length > 0 && <ol className="task-preview" aria-label={activityPolicy.copy.ActivityPanel.aria_label_2}>{preview.map((paragraph) => <li key={paragraph.id} className={paragraph.index === targetParagraph ? "task-preview__item task-preview__item--target" : "task-preview__item"}><span>{activityPolicy.copy.ActivityPanel.span_3}{paragraph.index}{activityPolicy.copy.ActivityPanel.span_4}</span><p>{paragraph.text}</p></li>)}</ol>}
            {previewError !== null && <p className="error-text">{previewError}</p>}
            <button type="submit" className="task-submit" disabled={creatingTask || !targetIsValid}>{creatingTask ? activityPolicy.copy.ActivityPanel.text_9 : activityPolicy.copy.ActivityPanel.text_11}</button>
          </form>
          <form className="task-form" onSubmit={(event) => void submitTask(event, "browser_survey")}>
            <h4>{activityPolicy.copy.ActivityPanel.h4_2}</h4>
            <label className="task-field"><span>{activityPolicy.copy.ActivityPanel.span}</span><input type="url" value={surveyUrl} placeholder="https://" onChange={(event) => setSurveyUrl(event.target.value)} /></label>
            <button type="submit" className="task-submit" disabled={creatingTask}>{creatingTask ? activityPolicy.copy.ActivityPanel.text_9 : activityPolicy.copy.ActivityPanel.text_12}</button>
          </form>
        </div>
        {(formError ?? taskError ?? booksError) !== null && <p className="error-text">{formError ?? taskError ?? booksError}</p>}
      </section>}

      {showTaskList && <>
        <section className="task-list">
          <h3>{activityPolicy.copy.ActivityPanel.text_7}</h3>
          <input className="panel-input" type="search" aria-label={activityPolicy.copy.ActivityPanel.aria_label_3} placeholder={activityPolicy.copy.ActivityPanel.placeholder} value={taskQuery} onChange={(event) => { setTaskQuery(event.target.value); setTaskPage(0); }} />
          {tasks === null && <p>{activityPolicy.copy.ActivityPanel.p}</p>}
          {tasks !== null && tasks.length === 0 && <p>{activityPolicy.copy.ActivityPanel.p_2}</p>}
          <ul>
            {filteredTasks.slice(currentTaskPage * 5, currentTaskPage * 5 + 5).map((task) => (
              <li key={task.id} className="task-list__item">
                <button type="button" className="task-list__select" aria-label={formatPolicyText(activityPolicy.templates.ActivityPanel.text_3, { p0: taskTarget(task, books) })} onClick={() => setSelectedTaskId(task.id)}>
                <div>
                  <span className="task-list__target">
                    {taskTarget(task, books)}
                  </span>
                  <span className="panel-item__meta">
                    {timeLabel(task.created_at)}
                  </span>
                </div>
                <span className={`task-status task-status--${task.status}`}>
                  {ASSIGNED_TASK_STATUS_LABELS[task.status]}
                </span>
                </button>
                {task.error !== null && (
                  <p className="error-text">{task.error}</p>
                )}
              </li>
            ))}
          </ul>
          {tasks !== null && tasks.length > 0 && filteredTasks.length === 0 && <p>{activityPolicy.copy.ActivityPanel.p_3}</p>}
          {filteredTasks.length > 0 && <div className="ledger-pagination">
            <button type="button" disabled={currentTaskPage === 0} onClick={() => setTaskPage(currentTaskPage - 1)}>{activityPolicy.copy.ActivityPanel.button_4}</button>
            <span>{currentTaskPage + 1} / {taskPages}</span>
            <button type="button" disabled={currentTaskPage + 1 >= taskPages} onClick={() => setTaskPage(currentTaskPage + 1)}>{activityPolicy.copy.ActivityPanel.button_5}</button>
          </div>}
        </section>
      {selectedTask !== undefined && <aside className="task-detail" aria-label={activityPolicy.copy.ActivityPanel.aria_label_4}>
        <button type="button" className="task-detail__close" onClick={() => setSelectedTaskId(null)} aria-label={activityPolicy.copy.ActivityPanel.aria_label_5}>×</button>
        <h3>{taskTarget(selectedTask, books)}</h3>
        <p>{ASSIGNED_TASK_STATUS_LABELS[selectedTask.status]}</p>
        <p>{activityPolicy.copy.ActivityPanel.p_4}{formatDateTime(selectedTask.created_at)}</p>
        {selectedTask.error !== null && <p className="error-text">{selectedTask.error}</p>}
        {typeof (selectedTask.checkpoint.result as Record<string, unknown> | undefined)?.summary === "string" && <p>{String((selectedTask.checkpoint.result as Record<string, unknown>).summary)}</p>}
      </aside>}
      </>}

      {view === "activity" && <>
      <div className="activity-day">
        <div className="activity-day__date"><strong>{activityPolicy.copy.ActivityPanel.strong}</strong><time>{formatDate(Date.now() / 1000)}</time></div>
        <button
          type="button"
          className="panel-refresh activity-history-toggle"
          aria-expanded={showHistory}
          onClick={() => {
            if (showHistory) {
              setShowHistory(false);
            } else {
              setShowHistory(true);
              void loadHistory();
            }
          }}
          disabled={historyLoading}
        >
          {historyLoading ? activityPolicy.copy.ActivityPanel.text_13 : showHistory ? activityPolicy.copy.ActivityPanel.text_14 : activityPolicy.copy.ActivityPanel.text_15}
        </button>
      </div>
      {error !== null && <p className="error-text">{error}</p>}
      {formError !== null && <p className="error-text">{formError}</p>}
      {data === null ? (
        activityPolicy.copy.ActivityPanel.text_16
      ) : timeline.length === 0 ? (
        <p className="panel-item">{activityPolicy.copy.ActivityPanel.p_5}</p>
      ) : (
        <ul className="timeline" ref={timelineRef} tabIndex={0} aria-label={activityPolicy.copy.ActivityPanel.aria_label_6}
          onKeyDown={(event) => { if (event.key === "ArrowRight" || event.key === "ArrowLeft") { event.preventDefault(); event.currentTarget.scrollBy({ left: event.key === "ArrowRight" ? 180 : -180, behavior: "smooth" }); } }}
          onPointerDown={(event) => { if (event.button !== 0 || (event.target instanceof Element && event.target.closest("button, details, a, input"))) return; dragOrigin.current = { x: event.clientX, scroll: event.currentTarget.scrollLeft }; event.currentTarget.setPointerCapture(event.pointerId); }}
          onPointerMove={dragTimeline}
          onPointerUp={() => { dragOrigin.current = null; }}
          onPointerCancel={() => { dragOrigin.current = null; }}
          onLostPointerCapture={() => { dragOrigin.current = null; }}>
          {timeline.map((activity, index) => {
            const isCurrent = activity.status === "running";
            const result = formatResult(activity);
            return (
              <li
                key={activity.id}
                className={`timeline__item${isCurrent ? " timeline__item--current" : ""}${Math.floor(index / 3) % 2 === 1 ? " timeline__item--up" : ""}${index % 3 === 2 ? " timeline__item--column-end" : ""}${index === timeline.length - 1 ? " timeline__item--last" : ""}`}
                style={{ gridColumn: Math.floor(index / 3) + 1, gridRow: Math.floor(index / 3) % 2 === 0 ? index % 3 + 1 : 3 - index % 3 }}
              >
                <span className="timeline__dot" />
                <div className="panel-item">
                  <span className="panel-item__main">
                    {ACTIVITY_TYPE_LABELS[activity.type]}{" "}
                    <span className="panel-badge">
                      {ACTIVITY_STATUS_LABELS[activity.status]}
                    </span>
                    {isCurrent && (
                      <span className="timeline__now">{activityPolicy.copy.ActivityPanel.span_5}</span>
                    )}
                  </span>
                  <span className="panel-item__meta">
                    {timeLabel(activity.started_at)}
                  </span>
                  {activityWorkOrigin(activity, books) !== null && (
                    <span className="panel-item__meta">{activityWorkOrigin(activity, books)}</span>
                  )}
                  {result !== null && (
                    <span className="panel-item__meta timeline__result">{result}</span>
                  )}
                  <ExplorationTrace activity={activity} onOpen={() => setSelectedExplorationId(activity.id)} />
                </div>
              </li>
            );
          })}
        </ul>
      )}
      {selectedExploration && <section className="activity-history" aria-label={activityPolicy.copy.ActivityPanel.button}>
        <button type="button" className="panel-refresh" onClick={() => setSelectedExplorationId(null)}>{activityPolicy.copy.ActivityPanel.button_6}</button>
        <h3>{activityPolicy.copy.ActivityPanel.button}</h3>
        <pre style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere", font: "inherit" }}>{formatTools(selectedExploration)}</pre>
      </section>}
      {showHistory && history !== null && <section className="activity-history" aria-label={activityPolicy.copy.ActivityPanel.aria_label_7}>
        <h3>{activityPolicy.copy.ActivityPanel.aria_label_7}</h3>
        {history.length === 0 ? <p className="panel-item">{activityPolicy.copy.ActivityPanel.p_6}</p> : <ul className="panel-list">
          {history.map((activity) => <li key={activity.id} className="panel-item">
            <span className="panel-item__main">{ACTIVITY_TYPE_LABELS[activity.type]} <span className="panel-badge">{ACTIVITY_STATUS_LABELS[activity.status]}</span></span>
            <span className="panel-item__meta">{formatDateTime(activity.started_at)}</span>
            {activityWorkOrigin(activity, books) !== null && <span className="panel-item__meta">{activityWorkOrigin(activity, books)}</span>}
            {formatResult(activity) !== null && <span className="panel-item__meta">{formatResult(activity)}</span>}
            <ExplorationTrace activity={activity} onOpen={() => setSelectedExplorationId(activity.id)} />
          </li>)}
        </ul>}
      </section>}
      </>}
    </Panel>
  );
}
