import { useState } from "react";
import frontendPolicy from "../../../../nyx/settings/frontend.json";
import fixture from "../../fixtures/companion-continuity.json";
import neutral from "../../assets/expressions/neutral.png";
import { formatPolicyText } from "../../lib/policy";
import "./companionSimulation.css";

const copy = frontendPolicy.copy.CompanionSimulation;
const dayTemplate = frontendPolicy.templates.CompanionSimulation.day;
const { stages, branch } = fixture;
const messages: Record<string, { speaker: string; text: string }> = fixture.messages;
const retained = stages.filter((stage) => stage.day <= branch.cutDay).flatMap((stage) => {
  if (stage.day < branch.cutDay) return stage.messages;
  return stage.messages.slice(0, stage.messages.indexOf(branch.cutAfter) + 1);
});

function Conversation({ ids }: { ids: string[] }) {
  return (
    <ol className="companion-simulation__messages">
      {ids.map((id, index) => {
        const { speaker, text } = messages[id];
        return (
          <li className={"companion-simulation__message companion-simulation__message--" + speaker}
            key={id + "-" + index}>
            <span>{speaker === "user" ? copy.user : copy.character}</span>
            <p>{text}</p>
          </li>
        );
      })}
    </ol>
  );
}

export default function CompanionSimulation() {
  const [step, setStep] = useState(0);
  const [branched, setBranched] = useState(false);
  const stage = stages[step];
  const isForkStep = stage.day === branch.atDay;
  const onBranch = isForkStep && branched;
  const visible = onBranch ? branch : stage;
  const day = formatPolicyText(dayTemplate, { p0: stage.day });

  function visit(next: number) {
    setStep(next);
    setBranched(false);
  }

  return (
    <article className="companion-simulation" aria-labelledby="companion-simulation-title">
      <header className="companion-simulation__header">
        <div>
          <h1 id="companion-simulation-title">{copy.title}</h1>
          <p>{copy.description}</p>
        </div>
        <img src={neutral} alt="" width="80" height="80" />
      </header>
      <div className="companion-simulation__layout">
        <nav className="companion-simulation__timeline" aria-label={copy.timeline}>
          {stages.map((item, index) => (
            <button key={item.day} type="button" aria-current={step === index ? "step" : undefined}
              onClick={() => visit(index)}>
              <span>{formatPolicyText(dayTemplate, { p0: item.day })}</span>
              <strong>{item.title}</strong>
            </button>
          ))}
        </nav>
        <div className="companion-simulation__step">
          <header className="companion-simulation__stage">
            <div>
              <span>{day}</span>
              <h2>{stage.title}</h2>
            </div>
            {isForkStep && (
              <div className="companion-simulation__lanes" role="group" aria-label={copy.conversation}>
                <button type="button" aria-pressed={!onBranch} onClick={() => setBranched(false)}>{copy.main}</button>
                <button type="button" aria-pressed={onBranch} onClick={() => setBranched(true)}>{copy.branch}</button>
              </div>
            )}
          </header>
          <div className="companion-simulation__content" key={String(step) + "-" + String(onBranch)}>
            <section className="companion-simulation__chat" aria-label={copy.conversation}>
              {onBranch && (
                <details className="companion-simulation__retained">
                  <summary>{copy.history}</summary>
                  <Conversation ids={retained} />
                </details>
              )}
              {onBranch && <h3>{copy.afterFork}</h3>}
              {visible.messages.length > 0 ? <Conversation ids={visible.messages} /> : (
                <p className="companion-simulation__empty">{copy.noMessages}</p>
              )}
            </section>
            <aside className="companion-simulation__state">
              <h3>{copy.state}</h3>
              <p>{visible.memory}</p>
              <h3>{copy.details}</h3>
              <ul>{visible.notes.map((note) => <li key={note}>{note}</li>)}</ul>
            </aside>
          </div>
          <footer className="companion-simulation__actions">
            <button type="button" disabled={step === 0} onClick={() => visit(step - 1)}>{copy.previous}</button>
            {step === stages.length - 1 ? (
              <button type="button" onClick={() => visit(0)}>{copy.restart}</button>
            ) : (
              <button type="button" onClick={() => visit(step + 1)}>{copy.next}</button>
            )}
          </footer>
        </div>
      </div>
    </article>
  );
}
