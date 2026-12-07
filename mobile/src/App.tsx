import { useEffect, useRef, useState } from "react";
import { ActivityIndicator, AppState, BackHandler, Button, Linking, SafeAreaView, Text } from "react-native";
import Constants from "expo-constants";
import * as SecureStore from "expo-secure-store";
import * as Speech from "expo-speech";
import WebView, { type WebViewMessageEvent } from "react-native-webview";
import policy from "../../nyx/settings/frontend.json";
import speechPolicy from "../../nyx/settings/speech.json";

const copy = policy.mobileAndroid;
const origin = Constants.expoConfig?.extra?.nyxOrigin as string;
const credentialKey = "nyx-device-token";

export default function App() {
  const web = useRef<WebView>(null);
  const canGoBack = useRef(false);
  const credential = useRef("");
  const credentialWrites = useRef(Promise.resolve());
  const pageReady = useRef(false);
  const mobileDocument = useRef(false);
  const utterance = useRef<string | null>(null);
  const speechStop = useRef(Promise.resolve());
  const [loaded, setLoaded] = useState(false);
  const [failed, setFailed] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);

  function inject(name: string, payload: unknown) {
    if (!pageReady.current) return;
    web.current?.injectJavaScript(
      `if (location.origin === ${JSON.stringify(origin)} &&
        (location.pathname === "/mobile" || location.pathname === "/mobile/")) {
        window.dispatchEvent(new CustomEvent(${JSON.stringify(name)}, { detail: ${JSON.stringify(payload)} }));
      } true;`,
    );
  }

  function stopSpeaking() {
    if (utterance.current === null) return;
    utterance.current = null;
    speechStop.current = speechStop.current.then(() => Speech.stop()).catch(() => {});
  }

  async function speak(id: string, text: string) {
    stopSpeaking();
    utterance.current = id;
    const notify = (status: string, offset?: number) => {
      if (utterance.current !== id) return;
      if (status === "done" || status === "error") utterance.current = null;
      inject("nyx:speech-event", { id, status, offset });
    };
    try {
      await speechStop.current;
      const language = speechPolicy.system.language.toLowerCase();
      const voices = await Speech.getAvailableVoicesAsync();
      if (utterance.current !== id) return;
      const voice = voices.find((item) => item.language.toLowerCase() === language);
      if (!voice) {
        notify("error");
        return;
      }
      Speech.speak(text, {
        voice: voice.identifier,
        onStart: () => notify("started"),
        onBoundary: ({ charIndex }: { charIndex: number }) => notify("boundary", charIndex),
        onDone: () => notify("done"),
        onError: () => notify("error"),
        onStopped: () => notify("error"),
      });
    } catch {
      notify("error");
    }
  }

  useEffect(() => {
    let mounted = true;
    void credentialWrites.current.catch(() => {}).then(
      () => SecureStore.getItemAsync(credentialKey),
    ).then((value) => {
      if (mounted) credential.current = value ?? "";
    }).catch(() => {
      if (mounted) setFailed(true);
    }).finally(() => {
      if (mounted) setLoaded(true);
    });
    const back = BackHandler.addEventListener("hardwareBackPress", () => {
      if (!pageReady.current) return false;
      inject("nyx:back", canGoBack.current);
      return true;
    });
    const state = AppState.addEventListener("change", (next) => {
      if (next === "active") inject("nyx:active", null);
      if (next === "background" && utterance.current !== null) {
        inject("nyx:speech-event", { id: utterance.current, status: "error" });
        stopSpeaking();
      }
    });
    return () => { mounted = false; back.remove(); state.remove(); stopSpeaking(); };
  }, [loadAttempt]);

  function allowed(url: string) {
    try {
      const destination = new URL(url);
      return destination.origin === origin && destination.pathname.replace(/\/$/, "") === "/mobile";
    } catch { return false; }
  }

  async function message(event: WebViewMessageEvent) {
    const source = event.nativeEvent.url;
    // Modern Android WebView reports the sender's origin without a path.
    if (!mobileDocument.current || (source !== origin && !allowed(source))) return;
    let data: { type?: unknown; token?: unknown; id?: unknown; text?: unknown };
    try { data = JSON.parse(event.nativeEvent.data); } catch { return; }
    if (data === null || typeof data !== "object") return;
    if (data.type === "ready") {
      pageReady.current = true;
      inject("nyx:credential", credential.current);
      inject("nyx:speech-capability", null);
      return;
    }
    if (data.type === "speech-stop") {
      if (data.id === utterance.current) stopSpeaking();
      return;
    }
    if (data.type === "speech-start") {
      if (pageReady.current && AppState.currentState !== "background" &&
          typeof data.id === "string" && typeof data.text === "string" &&
          data.text.trim() !== "" && data.text.length <= speechPolicy.max_segment_characters) {
        await speak(data.id, data.text);
      }
      return;
    }
    let token: string;
    if (data.type === "paired" && typeof data.token === "string" && /^[A-Za-z0-9_-]+$/.test(data.token)) {
      token = data.token;
    } else if (data.type === "logout") {
      stopSpeaking();
      token = "";
    } else {
      return;
    }
    credential.current = token;
    const write = credentialWrites.current.catch(() => {}).then(() => token
      ? SecureStore.setItemAsync(credentialKey, token)
      : SecureStore.deleteItemAsync(credentialKey));
    credentialWrites.current = write;
    await write;
  }

  if (!loaded || failed) {
    return <SafeAreaView style={{ flex: 1, alignItems: "center", justifyContent: "center" }}>
      <Text>{failed ? copy.load_error : copy.loading}</Text>
      {failed ? <Button title={copy.retry} onPress={() => {
        setLoaded(false);
        setFailed(false);
        setLoadAttempt((attempt) => attempt + 1);
      }} /> : <ActivityIndicator />}
    </SafeAreaView>;
  }
  return <SafeAreaView style={{ flex: 1 }}>
    <WebView
      ref={web}
      source={{ uri: origin + "/mobile" }}
      originWhitelist={["*"]}
      mixedContentMode="never"
      allowFileAccess={false}
      setSupportMultipleWindows={false}
      onShouldStartLoadWithRequest={(request) => {
        if (allowed(request.url)) return true;
        if (request.isTopFrame !== false && /^https:\/\//i.test(request.url)) void Linking.openURL(request.url).catch(() => {});
        return false;
      }}
      onLoadStart={({ nativeEvent }) => {
        stopSpeaking();
        mobileDocument.current = allowed(nativeEvent.url);
        pageReady.current = false;
      }}
      onNavigationStateChange={(state) => { canGoBack.current = state.canGoBack; }}
      onError={() => { stopSpeaking(); setFailed(true); }}
      onMessage={(event) => void message(event).catch(() => setFailed(true))}
    />
  </SafeAreaView>;
}
