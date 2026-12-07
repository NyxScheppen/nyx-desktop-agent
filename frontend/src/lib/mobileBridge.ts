import { useConnectionStore } from "../stores/connectionStore";

type AndroidWindow = Window & { ReactNativeWebView?: { postMessage: (payload: string) => void } };

let androidSpeech = false;

export function hasAndroidSpeech(): boolean {
  return androidSpeech;
}

export function postToAndroid(type: string, data?: { token?: string; id?: string; text?: string }): void {
  (window as AndroidWindow).ReactNativeWebView?.postMessage(JSON.stringify({ type, ...data }));
}

export function connectAndroid(): (() => void) | undefined {
  if (!(window as AndroidWindow).ReactNativeWebView) return;
  function credential(event: Event) {
    const token: unknown = (event as CustomEvent).detail;
    if (typeof token === "string" && token) useConnectionStore.getState().setToken(token);
  }
  function speechCapability() { androidSpeech = true; }
  window.addEventListener("nyx:credential", credential);
  window.addEventListener("nyx:speech-capability", speechCapability);
  const unsubscribe = useConnectionStore.subscribe((state, old) => {
    if (old.token && (!state.token || (!old.required && state.required))) {
      postToAndroid("logout");
    }
  });
  postToAndroid("ready");
  return () => {
    unsubscribe();
    androidSpeech = false;
    window.removeEventListener("nyx:credential", credential);
    window.removeEventListener("nyx:speech-capability", speechCapability);
  };
}
