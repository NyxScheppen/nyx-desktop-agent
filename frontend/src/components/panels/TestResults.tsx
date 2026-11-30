import { useEffect, useState } from "react";
import evalPolicy from "../../../../nyx/settings/eval.json";
import frontendPolicy from "../../../../nyx/settings/frontend.json";
import { getAcceptanceReport, type AcceptanceReport } from "../../api/client";
import "./testResults.css";

const copy = evalPolicy.e2e.copy;
const title = frontendPolicy.frontend.RightDock.ENTRIES.find((entry) => entry.view === "test-results")?.label;

type Result =
  | { status: "loading" }
  | { status: "failed"; error: string }
  | { status: "loaded"; report: AcceptanceReport | null };

export default function TestResults({ mobile }: { mobile: boolean }) {
  const [result, setResult] = useState<Result>({ status: "loading" });
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    void getAcceptanceReport(controller.signal).then((report) => {
      if (!controller.signal.aborted) setResult({ status: "loaded", report });
    }).catch((reason: unknown) => {
      if (!controller.signal.aborted) setResult({
        status: "failed",
        error: reason instanceof Error ? reason.message : evalPolicy.e2e.unavailable,
      });
    });
    return () => controller.abort();
  }, [revision]);

  const report = result.status === "loaded" ? result.report : null;
  return (
    <article className="test-results" aria-label={title} aria-busy={result.status === "loading"}>
      <header className="test-results__header">
        {!mobile && <h1>{title}</h1>}
        <button type="button" disabled={result.status === "loading"} onClick={() => {
          setResult({ status: "loading" });
          setRevision((value) => value + 1);
        }}>{copy.refresh}</button>
      </header>
      {result.status === "loading" && <p role="status">{copy.loading}</p>}
      {result.status === "failed" && <p role="alert">{result.error}</p>}
      {result.status === "loaded" && !report && <p role="status">{copy.empty}</p>}
      {report && <>
        <dl className="test-results__times">
          <div><dt>{copy.started}</dt><dd>
            <time dateTime={report.started_at}>{new Date(report.started_at).toLocaleString()}</time>
          </dd></div>
          <div><dt>{copy.finished}</dt><dd>
            <time dateTime={report.finished_at}>{new Date(report.finished_at).toLocaleString()}</time>
          </dd></div>
        </dl>
        <table>
          <thead><tr>
            <th scope="col">{copy.driver}</th>
            <th scope="col">{copy.status}</th>
            <th scope="col">{copy.duration}</th>
          </tr></thead>
          <tbody>
            {report.drivers.map((driver) => (
              <tr key={driver.name} data-status={driver.status}>
                <th scope="row">{driver.name}</th>
                <td>{copy.labels[driver.status]}</td>
                <td>{driver.duration_ms === null ? "—" : `${(driver.duration_ms / 1000).toLocaleString()} ${copy.seconds}`}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </>}
    </article>
  );
}
