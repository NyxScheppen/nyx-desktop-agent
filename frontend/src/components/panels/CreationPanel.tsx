import frontendPolicy from "../../../../nyx/settings/frontend.json";
import activityPolicy from "../../../../nyx/settings/activity.json";
import readingPolicy from "../../../../nyx/settings/reading.json";
import { formatDateTime } from "../../lib/time";
import { useEffect, useRef, useState } from "react";
import { addCreationAnnotation, createBookTask, getCreationAnnotations, importBook } from "../../api/client";
import { captureScope, isScopeCurrent } from "../../api/characterScope";
import {
  formatCreationForm,
  creationParent,
  creationReadingTitle,
  formatCreationTheme,
  formatOutputBody,
  formatOutputPath,
  formatResult,
} from "../../lib/activityResult";
import { useActivityStore } from "../../stores/activityStore";
import { useReaderStore } from "../../stores/readerStore";
import Panel from "../layout/Panel";
import FlowPages from "../layout/FlowPages";
import type { CreationAnnotation } from "../../types/api";

type CreationSelection = {
  selected_text: string;
  selection_start: number;
  selection_end: number;
};

const copy = frontendPolicy.copy.CreationPanel;
const limits = activityPolicy.limits;

function UserWorks() {
  const books = useReaderStore((state) => state.books);
  const loadBooks = useReaderStore((state) => state.loadBooks);
  const booksError = useReaderStore((state) => state.booksError);
  const upload = useRef<HTMLInputElement>(null);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => { void loadBooks(); }, [loadBooks]);

  async function run(action: () => Promise<string | null>) {
    const scope = captureScope();
    setBusy(true);
    setError(null);
    setStatus(null);
    try {
      const result = await action();
      if (isScopeCurrent(scope)) setStatus(result);
    } catch (failure) {
      if (isScopeCurrent(scope)) setError(String(failure instanceof Error ? failure.message : failure));
    } finally {
      if (isScopeCurrent(scope)) setBusy(false);
    }
  }

  return <section className="creation-user-works">
    <h3>{copy.my_works}</h3>
    <input ref={upload} type="file" accept={readingPolicy.text_work.extensions.join(",")} hidden onChange={(event) => {
      const file = event.target.files?.[0];
      event.target.value = "";
      if (file) void run(async () => {
        const scope = captureScope();
        await importBook(file);
        if (isScopeCurrent(scope)) await loadBooks();
        return null;
      });
    }} />
    <button type="button" className="reading-btn" disabled={busy}
      onClick={() => upload.current?.click()}>{copy.upload_work}</button>
    {(error ?? booksError) && <p className="error-text" role="alert">{error ?? booksError}</p>}
    {status && <p role="status">{status}</p>}
    <ul className="panel-list">
      {books.filter((book) => book.origin === "user").map((book) => <li className="panel-item" key={book.id}>
        <span className="panel-item__main">{book.title}</span>
        <span className="panel-item__meta">{readingPolicy.copy.BookshelfView.user_work_label}</span>
        <button type="button" className="reading-btn" disabled={busy} onClick={() => void run(async () => {
          const task = await createBookTask(book.id, book.total_paragraphs);
          return task.status === "completed" ? copy.work_read : copy.work_queued;
        })}>{copy.show_work}</button>
      </li>)}
    </ul>
  </section>;
}

function dateTimeLabel(timestamp: number): string {
  return formatDateTime(timestamp);
}

export default function CreationPanel() {
  const results = useActivityStore((state) => state.results);
  const error = useActivityStore((state) => state.error);
  const loading = useActivityStore((state) => state.resultsLoading);
  const hasMore = useActivityStore((state) => state.hasMoreResults);
  const refresh = useActivityStore((state) => state.refresh);
  const loadMore = useActivityStore((state) => state.loadMoreResults);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [annotations, setAnnotations] = useState<CreationAnnotation[]>([]);
  const [selection, setSelection] = useState<CreationSelection | null>(null);
  const [annotationDraft, setAnnotationDraft] = useState("");
  const [annotationError, setAnnotationError] = useState<string | null>(null);
  const [annotationLoading, setAnnotationLoading] = useState(false);
  const [annotationSaving, setAnnotationSaving] = useState(false);
  const bodyRef = useRef<HTMLDivElement>(null);
  const annotationGeneration = useRef(0);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const creations = results?.filter((activity) => activity.type === "creation") ?? null;
  const selected = creations?.find((activity) => activity.id === selectedId);
  const parent = selected && creationParent(selected);
  const parentIsLoaded = parent && creations?.some((activity) => activity.id === parent.id);
  const readingTitle = selected && creationReadingTitle(selected);

  useEffect(() => {
    const generation = ++annotationGeneration.current;
    setAnnotations([]);
    setAnnotationSaving(false);
    if (selected === undefined) {
      setAnnotationLoading(false);
      setSelection(null);
      setAnnotationDraft("");
      setAnnotationError(null);
      return;
    }
    const scope = captureScope();
    const current = () => generation === annotationGeneration.current && isScopeCurrent(scope);
    setAnnotationLoading(true);
    setAnnotationError(null);
    setSelection(null);
    setAnnotationDraft("");
    void getCreationAnnotations(selected.id)
      .then((items) => {
        if (current()) setAnnotations(items);
      })
      .catch(() => {
        if (current()) {
          setAnnotationError(copy.annotation_error);
        }
      })
      .finally(() => {
        if (current()) setAnnotationLoading(false);
      });
    return () => {
      annotationGeneration.current++;
    };
  }, [selected?.id]);

  const captureSelection = () => {
    const root = bodyRef.current;
    const browserSelection = window.getSelection();
    if (!root || !browserSelection || browserSelection.isCollapsed || annotationSaving) return;
    const range = browserSelection.getRangeAt(0);
    if (!root.contains(range.commonAncestorContainer)) return;
    const prefix = document.createRange();
    prefix.selectNodeContents(root);
    prefix.setEnd(range.startContainer, range.startOffset);
    const selectedText = range.toString();
    if (!selectedText.trim()) return;
    if (Array.from(selectedText).length > limits.CreationAnnotationPayload_text_max_length) {
      setSelection(null);
      setAnnotationError(copy.annotation_selection_too_long);
      return;
    }
    setAnnotationError(null);
    const start = prefix.toString().length;
    setSelection({
      selected_text: selectedText,
      selection_start: start,
      selection_end: start + selectedText.length,
    });
  };

  const saveAnnotation = async () => {
    if (!selected || !selection || !annotationDraft.trim()) return;
    const scope = captureScope();
    const generation = annotationGeneration.current;
    const current = () => generation === annotationGeneration.current && isScopeCurrent(scope);
    setAnnotationSaving(true);
    setAnnotationError(null);
    try {
      const saved = await addCreationAnnotation(selected.id, {
        ...selection,
        comment: annotationDraft.trim(),
      });
      if (!current()) return;
      setAnnotations((current) => [...current, saved]);
      setSelection(null);
      setAnnotationDraft("");
      window.getSelection()?.removeAllRanges();
    } catch {
      if (current()) {
        setAnnotationError(copy.annotation_error);
      }
    } finally {
      if (current()) setAnnotationSaving(false);
    }
  };

  return (
    <Panel title={frontendPolicy.copy.CreationPanel.title} className="paged-panel creation-panel">
      {error !== null && <p className="error-text">{error}</p>}
      <FlowPages key={selected?.id ?? "shelf"} onLoadMore={!selected && hasMore ? () => void loadMore() : undefined} loading={loading}>
      {selected === undefined && <UserWorks />}
      {creations === null ? (
        frontendPolicy.copy.CreationPanel.text
      ) : creations.length === 0 ? (
        <p className="panel-item">{frontendPolicy.copy.CreationPanel.p}</p>
      ) : selected !== undefined ? (
        <article className="creation-detail">
          <button type="button" className="reader-tool" onClick={() => setSelectedId(null)}>{frontendPolicy.copy.CreationPanel.button}</button>
          <h3>{formatResult(selected)}</h3>
          <time>{dateTimeLabel(selected.ended_at ?? selected.started_at)}</time>
          <span className="panel-badge">{frontendPolicy.copy.CreationPanel.creator_label}</span>
          {formatCreationForm(selected) !== null && <p className="panel-item__meta">{frontendPolicy.copy.CreationPanel.form}{formatCreationForm(selected)}</p>}
          {formatCreationTheme(selected) !== null && <p className="panel-item__meta">{frontendPolicy.copy.CreationPanel.theme}{formatCreationTheme(selected)}</p>}
          {parent && (
            <p className="panel-item__meta">
              {parent.mode === "revise" ? copy.revises_work : copy.continues_work}{" "}
              {parentIsLoaded ? (
                <button type="button" className="reader-tool" onClick={() => setSelectedId(parent.id)}>
                  {parent.title}
                </button>
              ) : parent.title}
            </p>
          )}
          {readingTitle && <p className="panel-item__meta">{copy.reading_inspiration}《{readingTitle}》</p>}
          <p className="panel-item__meta">{frontendPolicy.copy.CreationPanel.p_2}{selected.id}</p>
          <div
            className="creation-record__body"
            ref={bodyRef}
            onMouseUp={captureSelection}
            onTouchEnd={captureSelection}
            onKeyUp={captureSelection}
            tabIndex={0}
          >{formatOutputBody(selected)}</div>
          <section className="creation-annotations" aria-label={frontendPolicy.copy.CreationPanel.annotation_title}>
            <p className="panel-item__meta">{frontendPolicy.copy.CreationPanel.annotation_instruction}</p>
            {selection !== null && <blockquote className="note-item__quote">{selection.selected_text}</blockquote>}
            <textarea
              className="note-composer__input"
              aria-label={frontendPolicy.copy.CreationPanel.annotation_title}
              placeholder={frontendPolicy.copy.CreationPanel.annotation_placeholder}
              value={annotationDraft}
              disabled={annotationSaving}
              onChange={(event) => setAnnotationDraft(event.target.value)}
            />
            <button
              type="button"
              className="reading-btn"
              disabled={annotationLoading || annotationSaving || selection === null || !annotationDraft.trim() ||
                Array.from(annotationDraft.trim()).length > limits.CreationAnnotationPayload_comment_max_length}
              onClick={() => void saveAnnotation()}
            >
              {frontendPolicy.copy.CreationPanel.annotation_save}
            </button>
            {annotationError !== null && <p className="error-text" role="status">{annotationError}</p>}
            {annotations.length > 0 && <ul className="note-list">
              {annotations.map((annotation) => <li key={annotation.id} className="note-item">
                <blockquote className="note-item__quote">{annotation.selected_text}</blockquote>
                <p className="note-item__content">{annotation.comment}</p>
              </li>)}
            </ul>}
          </section>
          {formatOutputPath(selected) !== null && <p className="panel-item__meta" title={formatOutputPath(selected) ?? undefined}>{frontendPolicy.copy.CreationPanel.p_3}{formatOutputPath(selected)}</p>}
        </article>
      ) : (
        <ul className="creation-shelf">
          {creations.map((activity) => {
            const title = formatResult(activity);
            const body = formatOutputBody(activity);
            if (title === null || body === null) return null;
            return (
              <li key={activity.id} className="creation-shelf__item">
                <button type="button" onClick={() => setSelectedId(activity.id)}>
                  <span className="creation-shelf__monogram" aria-hidden="true">{title.charAt(0)}</span>
                  <span className="panel-item__main">{title}</span>
                  <span className="panel-badge">{frontendPolicy.copy.CreationPanel.creator_label}</span>
                  <span className="panel-item__meta">{dateTimeLabel(activity.ended_at ?? activity.started_at)}</span>
                  {formatCreationForm(activity) !== null && <span className="panel-item__meta">{formatCreationForm(activity)}</span>}
                </button>
              </li>
            );
          })}
        </ul>
      )}
      </FlowPages>
    </Panel>
  );
}
