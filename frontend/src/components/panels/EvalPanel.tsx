import evalPolicy from "../../../../nyx/settings/eval.json";
import { useEffect, useState } from "react";
import { label, OUTPUT_TYPE_LABELS } from "../../lib/labels";
import type { EvalRecord, EvalStats, LlmPromptMessage } from "../../types/api";
import { getEvalHistory, getEvalPrompt, getEvalTotalTokens } from "../../api/client";
import Panel from "../layout/Panel";

const copy = evalPolicy.copy.EvalPanel;
type FetchPrompt = (id: string) => Promise<LlmPromptMessage[] | null>;
type EvalData = { records: EvalRecord[]; stats: EvalStats };

function EvalRecordItem({ record, fetchPrompt }: { record: EvalRecord; fetchPrompt: FetchPrompt }) {
  const [prompt, setPrompt] = useState<LlmPromptMessage[] | null>();
  const [loading, setLoading] = useState(false);
  const [promptError, setPromptError] = useState<string>();

  async function loadPrompt() {
    if (loading || prompt !== undefined) return;
    setLoading(true);
    setPromptError(undefined);
    try {
      setPrompt(await fetchPrompt(record.id));
    } catch (error) {
      setPromptError(error instanceof Error && error.message ? error.message : copy.unavailable);
    } finally {
      setLoading(false);
    }
  }

  return (
    <li className="panel-item eval-record">
      <details
        onToggle={(event) => {
          if (event.currentTarget.open) void loadPrompt();
        }}
      >
        <summary className="eval-record__summary">
          <span className="panel-item__main">
            {label(OUTPUT_TYPE_LABELS, record.output_type)}
          </span>
          <span className="panel-item__meta">
            OOC {record.ooc_keyword.toFixed(2)}
            {record.ooc_embed !== null
              ? ` · embed ${record.ooc_embed.toFixed(2)}`
              : ""}
            {" · "}
            {record.prompt_tokens}+{record.completion_tokens} token
          </span>
        </summary>
        <div className="eval-prompt" aria-live="polite">
          {loading ? (
            <p className="eval-prompt__status">{evalPolicy.copy.EvalPanel.p}</p>
          ) : promptError !== undefined ? (
            <div className="eval-prompt__status error-text">
              <span>{promptError}</span>
              <button type="button" onClick={() => void loadPrompt()}>
                {evalPolicy.sandbox.copy.retry}
              </button>
            </div>
          ) : prompt === null ? (
            <p className="eval-prompt__status">{evalPolicy.copy.EvalPanel.p_2}</p>
          ) : prompt?.length === 0 ? (
            <p className="eval-prompt__status">{evalPolicy.copy.EvalPanel.p_3}</p>
          ) : prompt !== undefined && prompt !== null ? (
            prompt.map((message, index) => (
              <section className="eval-prompt__message" key={`${index}-${message.role}`}>
                <h3>{message.role}</h3>
                <pre>{message.content}</pre>
              </section>
            ))
          ) : null}
        </div>
      </details>
    </li>
  );
}

export function ActualEvalPanel() {
  const [data, setData] = useState<EvalData>();
  const [error, setError] = useState<string>();
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    void Promise.all([getEvalHistory(signal), getEvalTotalTokens(signal)]).then(([records, stats]) => {
      if (!signal.aborted) setData({ records, stats });
    }).catch((problem: unknown) => {
      if (signal.aborted) return;
      setError(problem instanceof Error && problem.message ? problem.message : copy.unavailable);
      controller.abort();
    });
    return () => controller.abort();
  }, [attempt]);

  if (data) return <EvalPanel {...data} fetchPrompt={getEvalPrompt} />;
  return (
    <Panel title={copy.title}>
      {error ? <p role="alert" className="error-text">
        {error} <button type="button" onClick={() => {
          setError(undefined);
          setAttempt((value) => value + 1);
        }}>{evalPolicy.sandbox.copy.retry}</button>
      </p> : <p role="status">{copy.loading}</p>}
    </Panel>
  );
}

export default function EvalPanel({ records, stats, fetchPrompt }: EvalData & { fetchPrompt: FetchPrompt }) {
  const [type, setType] = useState("");
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(0);
  const filtered = records.filter((record) =>
    (type === "" || record.output_type === type) &&
    [record.module, record.model, record.call_id, label(OUTPUT_TYPE_LABELS, record.output_type)]
      .some((value) => value.toLowerCase().includes(query.trim().toLowerCase())),
  );
  const pageSize = evalPolicy.frontend.EvalPanel.page_size;
  const pages = Math.max(1, Math.ceil(filtered.length / pageSize));
  const currentPage = Math.min(page, pages - 1);

  return (
    <Panel title={evalPolicy.copy.EvalPanel.title}>
      <p className="panel-item">
          <span className="panel-item__main">{evalPolicy.copy.EvalPanel.span}</span>
          <span className="panel-item__meta">
            {stats.total_tokens}（prompt {stats.prompt_tokens} / completion{" "}
            {stats.completion_tokens}）
          </span>
      </p>
      <div className="panel-toolbar">
        <input className="panel-input" type="search" aria-label={evalPolicy.copy.EvalPanel.aria_label} placeholder={evalPolicy.copy.EvalPanel.placeholder} value={query} onChange={(event) => { setQuery(event.target.value); setPage(0); }} />
        <select className="panel-input" aria-label={evalPolicy.copy.EvalPanel.aria_label_2} value={type} onChange={(event) => { setType(event.target.value); setPage(0); }}>
          <option value="">{evalPolicy.copy.EvalPanel.option}</option>
          {Object.entries(OUTPUT_TYPE_LABELS).map(([value, name]) => <option key={value} value={value}>{name}</option>)}
        </select>
      </div>
      {records.length === 0 ? (
        <p className="panel-item">{evalPolicy.copy.EvalPanel.p_4}</p>
      ) : filtered.length === 0 ? (
        <p className="panel-item">{evalPolicy.copy.EvalPanel.p_5}</p>
      ) : (
        <ul className="panel-list">
          {filtered.slice(currentPage * pageSize, (currentPage + 1) * pageSize).map((r) => (
            <EvalRecordItem key={r.id} record={r} fetchPrompt={fetchPrompt} />
          ))}
        </ul>
      )}
      {filtered.length > 0 && <div className="ledger-pagination">
        <button type="button" disabled={currentPage === 0} onClick={() => setPage(currentPage - 1)}>{evalPolicy.copy.EvalPanel.button}</button>
        <span>{currentPage + 1} / {pages}</span>
        <button type="button" disabled={currentPage + 1 >= pages} onClick={() => setPage(currentPage + 1)}>{evalPolicy.copy.EvalPanel.button_2}</button>
      </div>}
    </Panel>
  );
}
