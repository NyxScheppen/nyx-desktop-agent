import { useEffect, useRef, type ReactNode } from "react";
import { formatPolicyText } from "../../lib/policy";
import frontendPolicy from "../../../../nyx/settings/frontend.json";
import expressionPolicy from "../../../../nyx/settings/expression.json";
import { captureScope, isScopeCurrent } from "../../api/characterScope";
import { useCharacterStore } from "../../stores/characterStore";
import { useChatStore } from "../../stores/chatStore";
import type { ReplyAnnotation } from "../../types/api";

type BranchComposer = {
  draft: string;
  update: (value: string) => void;
  send: () => void;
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
  const discussionMode = useChatStore((s) => s.discussionMode);
  const setDiscussionMode = useChatStore((s) => s.setDiscussionMode);
  const mainAnnotation = useChatStore((s) => s.annotationDraft);
  const updateMainComment = useChatStore((s) => s.updateComment);
  const cancelMainAnnotation = useChatStore((s) => s.cancelAnnotation);
  const sendMainAnnotation = useChatStore((s) => s.sendAnnotation);
  const annotation = branch ? branch.annotation : mainAnnotation;
  const annotationField = useRef<HTMLTextAreaElement>(null);
  const text = branch?.draft ?? mainText;
  const busy = branch?.busy ?? isSending;
  const commentLimit = expressionPolicy.limits.AnnotationPayload_comment_max_length;
  const commentLength = Array.from(annotation?.comment ?? "").length;
  const canSend = !busy && text.trim() !== "" &&
    Array.from(text.trim()).length <= expressionPolicy.limits.ChatPayload_message_max_length;

  useEffect(() => {
    if (annotation?.reply_event_id) annotationField.current?.focus();
  }, [annotation?.reply_event_id, annotation?.quote]);

  const submit = () => {
    if (!canSend) return;
    if (branch) {
      branch.send();
      return;
    }
    const trimmed = text.trim();
    // 成功才清空（03 §2）：失败返回 false 保留原文；且只清「仍是原文」的框，
    // 否则回复期间预打的下一句会被无条件 setText("") 误删。比对 trim 后的值（框里可能还带原始空格）
    const scope = captureScope();
    const generation = useChatStore.getState().generation;
    void sendMessage(trimmed).then((ok) => {
      if (ok && isScopeCurrent(scope) && generation === useChatStore.getState().generation
        && useCharacterStore.getState().draft === text) setMainText("");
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
      <input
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
