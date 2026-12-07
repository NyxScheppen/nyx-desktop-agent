"""Create a candidate voice and write chat and reading samples to a new folder."""

import argparse
import asyncio
from pathlib import Path

from nyx.policy import policy
from nyx.speech import SpeechClient, SpeechNotConfigured, SpeechUnavailable


async def _preview(description: str, output: Path) -> None:
    client = SpeechClient()
    voice, chat = await client.design(
        description, policy("speech", "preview.chat", str)
    )
    (output / "chat.wav").write_bytes(chat)
    (output / "voice_id.txt").write_text(voice + "\n", encoding="utf-8")
    print(f"NYX_SPEECH_VOICE_ID={voice}", flush=True)
    reading = await client.synthesize(
        policy("speech", "preview.reading", str), voice=voice
    )
    (output / "reading.mp3").write_bytes(reading)
    print(output.resolve())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_dir", type=Path, help="New folder for the samples")
    parser.add_argument(
        "--description", default=policy("speech", "preview.description", str)
    )
    args = parser.parse_args()
    description: str = args.description.strip()
    if not description or len(description) > policy(
        "speech", "preview.prompt_max_characters", int
    ):
        parser.error("The voice description has an invalid length.")
    output: Path = args.output_dir
    try:
        output.mkdir()
        asyncio.run(_preview(description, output))
    except SpeechNotConfigured:
        parser.exit(
            1, "Set DASHSCOPE_API_KEY and NYX_SPEECH_WORKSPACE_ID for Beijing.\n"
        )
    except SpeechUnavailable:
        parser.exit(1, "Model Studio did not return a usable audio sample.\n")
    except OSError as error:
        parser.exit(1, f"{error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
