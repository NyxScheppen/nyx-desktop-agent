import { create } from "zustand";
import speechPolicy from "../../../nyx/settings/speech.json";
import { captureScope, isScopeCurrent } from "../api/characterScope";
import { speakSystem } from "../lib/systemSpeech";

type Segment = { text: string; paragraph?: number; onFinished?: () => void };
type Source = (signal: AbortSignal) => AsyncGenerator<Segment>;
type Playback = {
  key: string;
  status: "loading" | "playing" | "paused" | "failed";
  paragraph: number | undefined;
  message: string;
};

export const useSpeechStore = create<{ playback: Playback | null }>(() => ({ playback: null }));
const copy = speechPolicy.copy;

type Session = {
  key: string;
  scope: ReturnType<typeof captureScope>;
  controller: AbortController;
  segments: AsyncGenerator<Segment>;
  output?: ReturnType<typeof speakSystem>;
  cancelOutput?: () => void;
  waitForOutput?: () => void;
};

let active: Session | null = null;

export function* speechParts(text: string): Generator<string> {
  const limit = speechPolicy.max_segment_characters;
  let offset = 0;
  while (offset < text.length) {
    let end = Math.min(text.length, offset + limit);
    if (end < text.length) {
      // Keep surrogate pairs intact when a sentence exceeds the request limit.
      if (text.charCodeAt(end) >= 0xdc00 && text.charCodeAt(end) <= 0xdfff) end--;
      for (let i = end - 1; i > offset; i--) {
        if (speechPolicy.sentence_endings.includes(text[i])) {
          end = i + 1;
          break;
        }
      }
    }
    const part = text.slice(offset, end).trim();
    if (part !== "") yield part;
    offset = end;
  }
}

function cleanup(session: Session) {
  active = null;
  session.controller.abort();
  session.cancelOutput?.();
}

export function stopSpeech(key?: string) {
  if (active && (key === undefined || active.key === key)) cleanup(active);
  const { playback } = useSpeechStore.getState();
  if (key === undefined || playback?.key === key) {
    useSpeechStore.setState({ playback: null });
  }
}

function current(session: Session): boolean {
  if (active !== session) return false;
  if (!isScopeCurrent(session.scope)) {
    stopSpeech(session.key);
    return false;
  }
  return true;
}

function show(session: Session, status: Playback["status"], message = "", paragraph?: number) {
  useSpeechStore.setState({ playback: { key: session.key, status, message, paragraph } });
}

function fail(session: Session, message: string, paragraph?: number) {
  if (!current(session)) return;
  cleanup(session);
  show(session, "failed", message, paragraph);
}

function playSegment(session: Session, segment: Segment) {
  const { paragraph, text, onFinished } = segment;
  const output = new AbortController();
  const valid = () => !output.signal.aborted && current(session);
  let timeout: number | undefined;
  session.cancelOutput = () => {
    window.clearTimeout(timeout);
    output.abort();
    session.output = undefined;
  };
  session.waitForOutput = () => {
    show(session, "loading", copy.loading, paragraph);
    timeout = window.setTimeout(() => {
      if (valid()) fail(session, copy.system_unavailable, paragraph);
    }, speechPolicy.system.start_timeout_ms);
  };
  session.waitForOutput();
  session.output = speakSystem(text, output.signal, {
    start: () => {
      if (!valid()) return;
      window.clearTimeout(timeout);
      show(session, "playing", "", paragraph);
    },
    finish: () => {
      if (!valid()) return;
      session.cancelOutput?.();
      onFinished?.();
      void advance(session);
    },
    fail: () => {
      if (valid()) fail(session, copy.system_unavailable, paragraph);
    },
    blocked: () => {
      if (!valid()) return;
      window.clearTimeout(timeout);
      show(session, "paused", copy.requires_play, paragraph);
    },
  });
}

async function advance(session: Session) {
  if (!current(session)) return;
  const paragraph = useSpeechStore.getState().playback?.paragraph;
  show(session, "loading", copy.loading, paragraph);
  try {
    for (let next = await session.segments.next(); !next.done; next = await session.segments.next()) {
      if (!current(session)) return;
      const segment = next.value;
      if (segment.text !== "") {
        playSegment(session, segment);
        return;
      }
      segment.onFinished?.();
      if (!current(session)) return;
    }
    if (current(session)) stopSpeech(session.key);
  } catch {
    fail(session, copy.playback_error, paragraph);
  }
}

export function startSpeech(key: string, source: Source) {
  stopSpeech();
  const controller = new AbortController();
  const session = {
    key,
    scope: captureScope(),
    controller,
    segments: source(controller.signal),
  };
  active = session;
  void advance(session);
}

export function toggleSpeech(key: string) {
  const session = active;
  const { playback } = useSpeechStore.getState();
  if (!session || session.key !== key || playback?.key !== key || !current(session)) return;
  if (playback.status === "paused") {
    session.waitForOutput?.();
    session.output?.resume();
  } else if (playback.status === "playing") {
    session.output?.pause();
    show(session, "paused", "", playback.paragraph);
  }
}
