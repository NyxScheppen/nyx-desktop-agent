import { useEffect, useState } from "react";
import { getChatPhotos, getConversationBranches, type ChatPhoto, type ConversationBranch } from "../../api/client";
import ChatPhotoImage, { PhotoDialog } from "../chat/ChatPhotoImage";
import { branchLabel } from "../chat/ConversationBranches";
import { formatDateTime } from "../../lib/time";
import frontendPolicy from "../../../../nyx/settings/frontend.json";

const copy = frontendPolicy.copy.ChatPhotos;

function TimelinePhotos({ branch }: { branch: string | null }) {
  const [photos, setPhotos] = useState<ChatPhoto[]>([]);
  const [before, setBefore] = useState<string>();
  const [hasMore, setHasMore] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  const [selected, setSelected] = useState<ChatPhoto | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError("");
    void getChatPhotos(branch, before, controller.signal).then((page) => {
      if (controller.signal.aborted) return;
      setPhotos((current) => before ? [...current, ...page.photos] : page.photos);
      setHasMore(page.has_more);
    }).catch((problem: unknown) => {
      if (!controller.signal.aborted) setError(problem instanceof Error ? problem.message : copy.unavailable);
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [branch, before, retry]);

  return <>
    {loading && <p role="status">{copy.loading}</p>}
    {error && <p role="alert">{error} <button type="button" onClick={() => setRetry(retry + 1)}>{copy.retry}</button></p>}
    {!loading && !error && photos.length === 0 && <p>{copy.empty}</p>}
    <ul className="photo-library__grid">
      {photos.map((photo) => <li key={photo.id}>
        <ChatPhotoImage id={photo.id} branch={branch} alt={photo.description}
          onOpen={() => setSelected(photo)} />
        <time dateTime={new Date(photo.timestamp * 1000).toISOString()}>{formatDateTime(photo.timestamp)}</time>
      </li>)}
    </ul>
    {!error && hasMore && <button type="button" disabled={loading}
      onClick={() => setBefore(photos.at(-1)?.id)}>{copy.more}</button>}
    {selected && <PhotoDialog onClose={() => setSelected(null)}>
      <ChatPhotoImage id={selected.id} branch={branch} alt={selected.description} />
      <time dateTime={new Date(selected.timestamp * 1000).toISOString()}>{formatDateTime(selected.timestamp)}</time>
      {selected.caption && <p className="photo-library__caption">{selected.caption}</p>}
      <div className="photo-library__observation">
        <strong>{copy.observation}</strong>
        <p>{selected.description}</p>
      </div>
    </PhotoDialog>}
  </>;
}

export default function PhotoLibraryPanel() {
  const [branches, setBranches] = useState<ConversationBranch[]>([]);
  const [selected, setSelected] = useState("");
  const [branchError, setBranchError] = useState(false);
  const [reload, setReload] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setBranchError(false);
    void getConversationBranches(controller.signal).then((next) => {
      if (!controller.signal.aborted) setBranches(next);
    }).catch(() => {
      if (!controller.signal.aborted) setBranchError(true);
    });
    return () => controller.abort();
  }, [reload]);

  return <section className="photo-library" aria-labelledby="photo-library-title">
    <header className="photo-library__header">
      <h2 id="photo-library-title">{copy.title}</h2>
      <label>{copy.timeline} <select value={selected} onChange={(event) => setSelected(event.target.value)}>
        <option value="">{copy.main}</option>
        {branches.map((branch) => <option value={branch.id} key={branch.id}>{branchLabel(branch)}</option>)}
      </select></label>
    </header>
    {branchError && <p role="alert">{copy.branch_error} <button type="button" onClick={() => setReload(reload + 1)}>{copy.retry}</button></p>}
    <TimelinePhotos key={selected} branch={selected || null} />
  </section>;
}
