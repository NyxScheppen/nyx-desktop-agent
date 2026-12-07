#[tauri::command]
pub async fn synthesize_system_speech(text: String) -> Result<tauri::ipc::Response, ()> {
    #[cfg(target_os = "windows")]
    {
        let bytes = tauri::async_runtime::spawn_blocking(move || windows_speech::synthesize(&text))
            .await
            .map_err(|_| ())??;
        Ok(tauri::ipc::Response::new(bytes))
    }
    #[cfg(not(target_os = "windows"))]
    {
        let _ = text;
        Err(())
    }
}

#[cfg(target_os = "windows")]
mod windows_speech {
    use std::sync::OnceLock;
    use windows::core::HSTRING;
    use windows::Media::SpeechSynthesis::SpeechSynthesizer;
    use windows::Storage::Streams::DataReader;
    use windows::Win32::System::WinRT::{RoInitialize, RoUninitialize, RO_INIT_MULTITHREADED};

    #[derive(serde::Deserialize)]
    struct Policy {
        max_segment_characters: usize,
        system: SystemSpeech,
    }

    #[derive(serde::Deserialize)]
    struct SystemSpeech {
        language: String,
    }

    pub(super) fn synthesize(text: &str) -> Result<Vec<u8>, ()> {
        static POLICY: OnceLock<Policy> = OnceLock::new();
        let policy = POLICY.get_or_init(|| {
            serde_json::from_str(include_str!("../../../nyx/settings/speech.json"))
                .expect("invalid speech system policy")
        });
        if text.trim().is_empty() || text.encode_utf16().count() > policy.max_segment_characters {
            return Err(());
        }
        unsafe { RoInitialize(RO_INIT_MULTITHREADED) }.map_err(|_| ())?;
        let result = speak_to_wave(text, &policy.system.language);
        unsafe { RoUninitialize() };
        result
    }

    fn speak_to_wave(text: &str, language: &str) -> Result<Vec<u8>, ()> {
        let synthesizer = SpeechSynthesizer::new().map_err(|_| ())?;
        let matches = |voice: &windows::Media::SpeechSynthesis::VoiceInformation| {
            voice
                .Language()
                .is_ok_and(|tag| tag.to_string_lossy().eq_ignore_ascii_case(language))
        };
        let voice = SpeechSynthesizer::DefaultVoice()
            .ok()
            .filter(matches)
            .or_else(|| {
                SpeechSynthesizer::AllVoices()
                    .ok()?
                    .into_iter()
                    .find(matches)
            })
            .ok_or(())?;
        synthesizer.SetVoice(&voice).map_err(|_| ())?;
        let stream = synthesizer
            .SynthesizeTextToStreamAsync(&HSTRING::from(text))
            .and_then(|operation| operation.get())
            .map_err(|_| ())?;
        let size = u32::try_from(stream.Size().map_err(|_| ())?).map_err(|_| ())?;
        let reader = DataReader::CreateDataReader(&stream.GetInputStreamAt(0).map_err(|_| ())?)
            .map_err(|_| ())?;
        let loaded = reader
            .LoadAsync(size)
            .and_then(|operation| operation.get())
            .map_err(|_| ())?;
        if size == 0 || loaded != size {
            return Err(());
        }
        let mut wave = vec![0; size as usize];
        reader.ReadBytes(&mut wave).map_err(|_| ())?;
        Ok(wave)
    }

    #[cfg(test)]
    #[test]
    #[ignore = "requires a Chinese Windows voice pack"]
    fn installed_voice_produces_wave() {
        let wave = synthesize("今天我给你念一小段书。").unwrap();
        assert!(wave.starts_with(b"RIFF"));
        assert_eq!(&wave[8..12], b"WAVE");
        assert!(wave.len() > 44);
    }
}
