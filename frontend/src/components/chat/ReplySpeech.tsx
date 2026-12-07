import { useEffect } from "react";
import speechPolicy from "../../../../nyx/settings/speech.json";
import type { ChatMessage } from "../../stores/chatStore";
import { speechParts, startSpeech, stopSpeech, toggleSpeech, useSpeechStore } from "../../stores/speechStore";

const copy = speechPolicy.copy;

export function canSpeakReply(message: ChatMessage) {
  return message.role === "nyx" && message.content.trim() !== "" &&
    (message.kind === "speak" || message.kind === "ask" ||
      message.kind === "initiate_chat" || message.kind === "reading_question");
}

export default function ReplySpeech({ message }: { message: ChatMessage }) {
  const key = "reply:" + message.id;
  const playback = useSpeechStore((s) => s.playback?.key === key ? s.playback : null);
  const status = playback?.status;
  useEffect(() => () => stopSpeech(key), [key]);
  const label = status === "playing" ? copy.pause : status === "paused" ? copy.resume :
    status === "failed" ? copy.retry : status === "loading" ? copy.stop : copy.play_reply;

  return <div className="reply-speech">
    <button type="button" className="message-bubble__question-action" aria-label={label} title={label}
      onClick={(event) => {
        event.stopPropagation();
        if (status === "loading") stopSpeech(key);
        else if (status === "playing" || status === "paused") toggleSpeech(key);
        else startSpeech(key, async function* () {
          for (const text of speechParts(message.content)) yield { text };
        });
      }}>
      <span aria-hidden="true">{status === "playing" ? "Ⅱ" : status === "loading" ? "■" : "▶"}</span>
    </button>
    {playback?.message && <small role="status">{playback.message}</small>}
  </div>;
}
