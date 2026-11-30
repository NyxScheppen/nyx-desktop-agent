import characterPolicy from "../../../nyx/settings/character.json";
import { useBehaviorStore } from "./behaviorStore";
import { create } from "zustand";
import { getNyx, type CharacterRecord } from "../api/client";
import { bindScope, captureScope, invalidateScope } from "../api/characterScope";
import { useActivityStore } from "./activityStore";
import { useAnnounceStore } from "./announceStore";
import { useChatStore } from "./chatStore";
import { useDesireStore } from "./desireStore";
import { useInnerLifeStore } from "./innerLifeStore";
import { useMemoryStore } from "./memoryStore";
import { useReaderStore } from "./readerStore";
import { useConnectionStore } from "./connectionStore";

type CharacterState = {
  character: CharacterRecord | null;
  generation: number;
  error: string | null;
  draft: string;
  initialize: () => Promise<void>;
  refresh: () => Promise<void>;
  setDraft: (text: string) => void;
};

const UI_KEY = characterPolicy.frontend.characterStore.UI_KEY;
function readUi(): { drafts: Record<string, string>; lastBooks: Record<string, string> } {
  try {
    const saved = JSON.parse(localStorage.getItem(UI_KEY) ?? "{}");
    const strings = (value: unknown): Record<string, string> =>
      value && typeof value === "object" && !Array.isArray(value)
        ? Object.fromEntries(Object.entries(value).filter(([, v]) => typeof v === "string"))
        : {};
    return { drafts: strings(saved?.drafts), lastBooks: strings(saved?.lastBooks) };
  } catch { return { drafts: {}, lastBooks: {} }; }
}
const savedUi = readUi();
function saveUi(): void {
  try { localStorage.setItem(UI_KEY, JSON.stringify(savedUi)); }
  catch { /* Local storage unavailable: retain the in-memory draft. */ }
}

async function restoreBook(): Promise<void> {
  const selected = captureScope();
  const book = selected && savedUi.lastBooks.nyx;
  if (!book) return;
  await useReaderStore.getState().loadBooks();
  if (captureScope() === selected && useReaderStore.getState().books.some((b) => b.id === book)) {
    await useReaderStore.getState().openBook(book);
  }
}

function resetDisplays(): void {
  useBehaviorStore.setState(useBehaviorStore.getInitialState());
  useChatStore.getState().reset();
  useReaderStore.getState().closeBook();
  useReaderStore.setState(useReaderStore.getInitialState());
  useActivityStore.setState(useActivityStore.getInitialState());
  useAnnounceStore.setState(useAnnounceStore.getInitialState());
  useDesireStore.setState(useDesireStore.getInitialState());
  useInnerLifeStore.setState(useInnerLifeStore.getInitialState());
  useMemoryStore.setState(useMemoryStore.getInitialState());
}

export const useCharacterStore = create<CharacterState>((set, get) => {
  let refreshRevision = 0;
  return {
    character: null, generation: 0, error: null, draft: savedUi.drafts.nyx ?? "",
    initialize: async () => {
      invalidateScope();
      await get().refresh();
    },
    refresh: async () => {
      const request = ++refreshRevision;
      const token = useConnectionStore.getState().token;
      const isCurrent = () => request === refreshRevision &&
        token === useConnectionStore.getState().token &&
        !useConnectionStore.getState().required;
      try {
        const { character, revision } = await getNyx();
        if (!isCurrent()) return;
        const scope = captureScope();
        const ready = character?.status === "RUNNING";
        const changed = ready ? scope?.revision !== revision : scope !== null;
        if (changed) {
          invalidateScope();
          resetDisplays();
          if (ready) bindScope({ id: character.id, revision });
          set((s) => ({ generation: s.generation + 1 }));
        }
        set({ character, error: null });
        if (changed && ready) await restoreBook();
      } catch (error) {
        if (isCurrent()) set({ error: String(error) });
      }
    },
    setDraft: (text) => {
      savedUi.drafts.nyx = text;
      saveUi();
      set({ draft: text });
    },
  };
});

useReaderStore.subscribe((state, previous) => {
  if (captureScope() && state.bookId && state.bookId !== previous.bookId) {
    savedUi.lastBooks.nyx = state.bookId;
    saveUi();
  }
});
