import { invoke } from "@tauri-apps/api/core";
import speechPolicy from "../../../nyx/settings/speech.json";
import { isTauriRuntime } from "./desktopWindow";
import { hasAndroidSpeech, postToAndroid } from "./mobileBridge";

type SpeechEvents = {
  start: () => void;
  finish: () => void;
  fail: () => void;
  blocked: () => void;
};

type Output = { pause: () => void; resume: () => void };

const language = speechPolicy.system.language;

function browserSpeech(text: string, signal: AbortSignal, events: SpeechEvents): Output {
  const synth = window.speechSynthesis;
  if (!synth || typeof SpeechSynthesisUtterance !== "function") {
    queueMicrotask(events.fail);
    return { pause() {}, resume() {} };
  }
  const utterance = new SpeechSynthesisUtterance(text);
  utterance.lang = language;
  utterance.onstart = events.start;
  utterance.onend = events.finish;
  utterance.onerror = events.fail;
  let spoken = false;
  function trySpeak() {
    const voice = synth.getVoices().find(
      (item) => item.localService && item.lang.toLowerCase() === language.toLowerCase(),
    );
    if (!voice || signal.aborted || spoken) return;
    spoken = true;
    synth.removeEventListener("voiceschanged", trySpeak);
    utterance.voice = voice;
    synth.resume();
    synth.speak(utterance!);
  }
  signal.addEventListener("abort", () => {
    synth.removeEventListener("voiceschanged", trySpeak);
    utterance.onstart = utterance.onend = utterance.onerror = null;
    if (spoken) synth.cancel();
  }, { once: true });
  synth.addEventListener("voiceschanged", trySpeak);
  queueMicrotask(trySpeak);
  return { pause: () => synth.pause(), resume: () => { synth.resume(); events.start(); } };
}

function androidSpeech(text: string, signal: AbortSignal, events: SpeechEvents): Output {
  let id: string | null = null;
  let offset = 0;
  let startOffset = 0;
  function play() {
    id = crypto.randomUUID();
    startOffset = offset;
    postToAndroid("speech-start", { id, text: text.slice(startOffset) });
  }
  function stop() {
    if (id === null) return;
    postToAndroid("speech-stop", { id });
    id = null;
  }
  function receive(event: Event) {
    const data = (event as CustomEvent<{ id: string; status: string; offset?: number }>).detail;
    if (!data || id === null || data.id !== id) return;
    if (data.status === "started") events.start();
    if (data.status === "boundary" && typeof data.offset === "number" && Number.isSafeInteger(data.offset) &&
        data.offset >= 0 && startOffset + data.offset < text.length) {
      offset = startOffset + data.offset;
    }
    if (data.status === "done" || data.status === "error") {
      id = null;
      if (data.status === "done") events.finish();
      else events.fail();
    }
  }
  window.addEventListener("nyx:speech-event", receive);
  signal.addEventListener("abort", () => {
    window.removeEventListener("nyx:speech-event", receive);
    stop();
  }, { once: true });
  play();
  return { pause: stop, resume: play };
}

function windowsSpeech(text: string, signal: AbortSignal, events: SpeechEvents): Output {
  const audio = new Audio();
  let url: string | undefined;
  function play() {
    void audio.play().then(events.start, (error: unknown) => {
      if (signal.aborted) return;
      if (error instanceof DOMException && error.name === "NotAllowedError") events.blocked();
      else events.fail();
    });
  }
  signal.addEventListener("abort", () => {
    audio.onended = audio.onerror = null;
    audio.pause();
    audio.removeAttribute("src");
    audio.load();
    if (url) URL.revokeObjectURL(url);
  }, { once: true });
  audio.onended = events.finish;
  audio.onerror = events.fail;
  void invoke<ArrayBuffer>("synthesize_system_speech", { text }).then((bytes) => {
    if (signal.aborted) return;
    url = URL.createObjectURL(new Blob([bytes], { type: "audio/wav" }));
    audio.src = url;
    play();
  }, events.fail);
  return { pause: () => audio.pause(), resume: play };
}

export function speakSystem(text: string, signal: AbortSignal, events: SpeechEvents): Output {
  if (hasAndroidSpeech()) return androidSpeech(text, signal, events);
  if (isTauriRuntime() && /Windows/i.test(navigator.userAgent)) {
    return windowsSpeech(text, signal, events);
  }
  return browserSpeech(text, signal, events);
}
