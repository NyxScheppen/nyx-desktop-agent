import { useEffect, useRef, useState, type ReactNode } from "react";
import { getChatPhotoImage } from "../../api/client";
import frontendPolicy from "../../../../nyx/settings/frontend.json";

const copy = frontendPolicy.copy.ChatPhotos;

export default function ChatPhotoImage({ id, branch, alt, onOpen }: {
  id: string;
  branch: string | null;
  alt: string;
  onOpen?: () => void;
}) {
  const [image, setImage] = useState<{ id: string; branch: string | null; url: string } | null>(null);
  const [failed, setFailed] = useState(false);
  const thumbnail = onOpen !== undefined;

  useEffect(() => {
    const controller = new AbortController();
    let url: string | undefined;
    setFailed(false);
    void getChatPhotoImage(id, branch, controller.signal, thumbnail).then((blob) => {
      if (controller.signal.aborted) return;
      url = URL.createObjectURL(blob);
      setImage({ id, branch, url });
    }).catch(() => {
      if (!controller.signal.aborted) setFailed(true);
    });
    return () => {
      controller.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [id, branch, thumbnail]);

  if (image?.id !== id || image.branch !== branch) {
    return <span className="chat-photo__placeholder">{failed ? copy.unavailable : copy.loading}</span>;
  }
  const picture = <img className="chat-photo__image" src={image.url} alt={alt} />;
  if (!onOpen) return picture;
  return <button type="button" className="chat-photo__open" onClick={onOpen}>{picture}</button>;
}

export function PhotoDialog({ children, onClose }: { children: ReactNode; onClose: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    dialog.current?.showModal();
  }, []);

  return <dialog ref={dialog} className="chat-photo__dialog" aria-label={copy.preview}
    onClose={onClose} onClick={(event) => { if (event.target === event.currentTarget) onClose(); }}>
    <article className="chat-photo__detail">
      <button type="button" className="chat-photo__close" aria-label={copy.close}
        onClick={onClose}>×</button>
      {children}
    </article>
  </dialog>;
}
