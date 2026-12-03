import { useEffect, useRef, useState, type ReactNode } from "react";
import { formatPolicyText } from "../../lib/policy";
import frontendPolicy from "../../../../nyx/settings/frontend.json";
import expressionPolicy from "../../../../nyx/settings/expression.json";
import { captureScope, isScopeCurrent } from "../../api/characterScope";
import { useCharacterStore } from "../../stores/characterStore";
import { useChatStore } from "../../stores/chatStore";
import type { ReplyAnnotation } from "../../types/api";

import type { PhotoDraft } from "../../api/client";
import visionPolicy from "../../../../nyx/settings/vision.json";

const photoCopy = frontendPolicy.copy.ChatPhotos;

type BranchComposer = {
  draft: string;
  update: (value: string) => void;
  send: (photo?: PhotoDraft) => Promise<boolean>;
  busy: boolean;
  annotation: ReplyAnnotation | null;
  updateAnnotation: (value: string) => void;
  cancelAnnotation: () => void;
  sendAnnotation: () => void;
};

// 提交期间防连击；等待回复期间可以继续补充。
export default function ChatInput({ showReplyHint = true, timeline, branch }: {
  showReplyHint?: boolean;
  timeline?: ReactNode;
  branch?: BranchComposer;
} = {}) {
  const mainText = useCharacterStore((s) => s.draft);
  const setMainText = useCharacterStore((s) => s.setDraft);
  const name = useCharacterStore((s) => s.character?.name ?? "Nyx");
  const isReplying = useChatStore((s) => s.isReplying);
  const isSending = useChatStore((s) => s.isSending);
  const replyNotice = useChatStore((s) => s.replyNotice);
  const sendError = useChatStore((s) => s.sendError);
  const sendMessage = useChatStore((s) => s.sendMessage);
  const replyTarget = useChatStore((s) => s.replyTargetId === null ? undefined
    : s.messages.find((message) => message.attempt_id === s.replyTargetId));
  const selectQuestion = useChatStore((s) => s.selectQuestion);
  const discussionMode = useChatStore((s) => s.discussionMode);
  const setDiscussionMode = useChatStore((s) => s.setDiscussionMode);
  const mainAnnotation = useChatStore((s) => s.annotationDraft);
  const updateMainComment = useChatStore((s) => s.updateComment);
  const cancelMainAnnotation = useChatStore((s) => s.cancelAnnotation);
  const sendMainAnnotation = useChatStore((s) => s.sendAnnotation);
  const annotation = branch ? branch.annotation : mainAnnotation;
  const annotationField = useRef<HTMLTextAreaElement>(null);
  const picker = useRef<HTMLInputElement>(null);
  const messageField = useRef<HTMLInputElement>(null);
  const [photo, setPhoto] = useState<PhotoDraft>();
  const [preview, setPreview] = useState<string>();
  const [photoError, setPhotoError] = useState("");
  const sentPhoto = useRef<{ photo: PhotoDraft; text: string; requestId: string }>();
  const generation = useChatStore((s) => s.generation);
  const text = branch?.draft ?? mainText;
  const busy = branch?.busy ?? isSending;
  const commentLimit = expressionPolicy.limits.AnnotationPayload_comment_max_length;
  const commentLength = Array.from(annotation?.comment ?? "").length;
  const canSend = !busy && (text.trim() !== "" || photo !== undefined) &&
    Array.from(text.trim()).length <= expressionPolicy.limits.ChatPayload_message_max_length;

  useEffect(() => {
    if (annotation?.reply_event_id) annotationField.current?.focus();
  }, [annotation?.reply_event_id, annotation?.quote]);

  useEffect(() => {
    if (!branch && replyTarget) messageField.current?.focus();
  }, [branch, replyTarget?.attempt_id]);

  useEffect(() => {
    setPhoto(undefined);
    setPhotoError("");
    sentPhoto.current = undefined;
  }, [generation]);

  useEffect(() => {
    if (!photo) {
      setPreview(undefined);
      return;
    }
    const url = URL.createObjectURL(photo.file);
    setPreview(url);
    return () => URL.revokeObjectURL(url);
  }, [photo]);

  const submit = () => {
    if (!canSend) return;
    const trimmed = text.trim();
    if (branch) {
      void branch.send(photo).then((ok) => {
        if (ok) setPhoto((current) => current === photo ? undefined : current);
      });
      return;
    }
    if (photo && (sentPhoto.current?.photo !== photo || sentPhoto.current.text !== trimmed)) {
      sentPhoto.current = { photo, text: trimmed, requestId: crypto.randomUUID() };
    }
    const upload = photo && sentPhoto.current
      ? { ...photo, requestId: sentPhoto.current.requestId } : undefined;
    // 成功才清空（03 §2）：失败返回 false 保留原文；且只清「仍是原文」的框，
    // 否则回复期间预打的下一句会被无条件 setText("") 误删。比对 trim 后的值（框里可能还带原始空格）
    const scope = captureScope();
    const generation = useChatStore.getState().generation;
    void sendMessage(trimmed, undefined, upload).then((ok) => {
      if (!ok || !isScopeCurrent(scope) || generation !== useChatStore.getState().generation) return;
      if (useCharacterStore.getState().draft === text) setMainText("");
      setPhoto((current) => current === photo ? undefined : current);
    });
  };

  return (
    <div className="chat-input">
      <div className="chat-input__tools"><label className="chat-input__mode">
        <span>{frontendPolicy.copy.ChatInput.span}</span>
        <select
          aria-label={frontendPolicy.copy.ChatInput.span}
          disabled={branch !== undefined}
          value={branch ? "auto" : discussionMode === true ? "on" : discussionMode === false ? "off" : "auto"}
          onChange={(event) => setDiscussionMode(event.target.value === "on" ? true : event.target.value === "off" ? false : null)}
        >
          <option value="auto">{frontendPolicy.copy.ChatInput.option}</option>
          <option value="on">{frontendPolicy.copy.ChatInput.option_2}</option>
          <option value="off">{frontendPolicy.copy.ChatInput.option_3}</option>
        </select>
      </label>
      {timeline}</div>
      {!branch && replyTarget && !annotation && (
        <div className="chat-input__annotation">
          <span>{frontendPolicy.copy.ChatInput.reply_target}</span>
          <button type="button" onClick={() => selectQuestion(null)}>
            {frontendPolicy.copy.ChatInput.cancel_reply_target}
          </button>
          <blockquote>{replyTarget.content}</blockquote>
        </div>
      )}
      {annotation && (
        <div className="chat-input__annotation">
          <blockquote>{annotation.quote}</blockquote>
          <textarea
            ref={annotationField}
            aria-label={frontendPolicy.copy.ChatInput.aria_label}
            value={annotation.comment}
            onChange={(event) => (branch?.updateAnnotation ?? updateMainComment)(event.target.value)}
            placeholder={frontendPolicy.copy.ChatInput.placeholder}
          />
          <small>{commentLength}/{commentLimit}</small>
          <button type="button" onClick={branch?.cancelAnnotation ?? cancelMainAnnotation}>{frontendPolicy.copy.ChatInput.button}</button>
          <button type="button" disabled={busy || !annotation.comment.trim() || commentLength > commentLimit}
            onClick={() => { if (branch) branch.sendAnnotation(); else void sendMainAnnotation(); }}>{frontendPolicy.copy.ChatInput.button_2}</button>
        </div>
      )}
      {photo && preview && <div className="chat-input__photo-preview">
        <img src={preview} alt={photoCopy.preview} />
        <button type="button" disabled={busy} onClick={() => setPhoto(undefined)}>{photoCopy.remove}</button>
      </div>}
      {photoError && <p role="alert" className="error-text chat-input__error">{photoError}</p>}
      <input type="file" hidden ref={picker} accept={visionPolicy.chat.accept}
        aria-label={photoCopy.select} onChange={(event) => {
          const file = event.target.files?.[0];
          event.target.value = "";
          if (!file) return;
          if (file.size > visionPolicy.chat.max_bytes) {
            setPhotoError(visionPolicy.chat.errors.too_large);
            return;
          }
          setPhotoError("");
          setPhoto({ file, requestId: crypto.randomUUID() });
        }} />
      <button type="button" className="chat-input__attach" aria-label={photoCopy.select}
        title={photoCopy.select} disabled={busy} onClick={() => picker.current?.click()}>
        <svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" aria-hidden="true">
          <rect x="3" y="3" width="18" height="18" rx="3" />
          <path d="m3 17 5-5 4 4 4-5 5 5" />
          <circle cx="9" cy="8" r="1" />
        </svg>
      </button>
      <input
        ref={messageField}
        className="chat-input__field"
        aria-label={branch ? expressionPolicy.conversation_branches.copy.placeholder : undefined}
        value={text}
        onChange={(e) => (branch?.update ?? setMainText)(e.target.value)}
        onKeyDown={(e) => {
          // 中文输入法回车确认候选字也会派发 keydown（isComposing=true），须跳过防误发送
          if (e.key === "Enter" && !e.nativeEvent.isComposing) submit();
        }}
        placeholder={branch ? expressionPolicy.conversation_branches.copy.placeholder
          : formatPolicyText(frontendPolicy.templates.ChatInput.text, { p0: name })}
      />
      <button
        type="button"
        className="chat-input__send"
        disabled={!canSend}
        onClick={submit}
      >
        {busy ? "…" : frontendPolicy.copy.ChatInput.text}
      </button>
      {!branch && sendError !== null && <p className="error-text chat-input__error">{sendError}</p>}
      {!branch && replyNotice !== null && <p className="error-text chat-input__error">{replyNotice}</p>}
      {!branch && showReplyHint && isReplying && <small>{frontendPolicy.copy.ChatInput.small}</small>}
    </div>
  );
}
