"""SPEC-DUBBING §6.6 pronunciation spike: 5 phrases × both providers.

Run locally (the sandbox has no network/audio listening):

    .venv312/Scripts/python.exe scripts/tts_spike.py --provider edge --out data/dubbing/spike
    YANDEX_TTS_API_KEY=... .venv312/Scripts/python.exe scripts/tts_spike.py --provider yandex --out data/dubbing/spike

Listen to the generated files and fill the table in docs/HANDOFF.md. The script
never guesses quality: it only produces the samples and writes a manifest.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

PHRASES = {
    "01_profanity": "Ах ты, блядь, чё ты сделал, сука, пиздец как красиво",
    "02_terms": "Клатч, GG, no scope, speedrun — всё в одном эпизоде",
    "03_long": (
        "Слушай, я сейчас зайду сзади, кину гранату, подожду секунду и сразу "
        "выскочу на точку, потому что они точно сидят за углом и ждут, когда "
        "мы начнём стрелять первыми"
    ),
    "04_numbers": "Там было 2К на кике и ещё 10 лямов за night market",
    "05_nickname": "Ну привет, это же SameRiver, залетай на стрим, погнали",
}


def _yandex_bytes(text: str, voice: str, key: str) -> bytes:
    body = urlencode(
        {
            "text": text,
            "lang": "ru",
            "voice": voice,
            "speed": 1.0,
            "format": "wav",
            "sampleRate": 48000,
        }
    ).encode("utf-8")
    request = Request(
        "https://tts.api.cloud.yandex.net/speech/v1/tts:synthesize",
        data=body,
        headers={
            "Authorization": f"Api-Key {key}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    with urlopen(request, timeout=120) as response:
        return response.read()


async def _edge_file(text: str, voice: str, path: Path) -> None:
    try:
        import edge_tts
    except ImportError as exc:
        raise SystemExit("edge-tts is missing: pip install .[dubbing]") from exc
    await edge_tts.Communicate(text, voice, rate="+0%").save(str(path))


def _duration(path: Path) -> float | None:
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        return float(result.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=("yandex", "edge"), required=True)
    parser.add_argument("--out", type=Path, default=Path("data/dubbing/spike"))
    parser.add_argument(
        "--voice",
        default=None,
        help="override provider voice; defaults to ru-RU-DmitryNeural / filipp",
    )
    args = parser.parse_args()
    voice = args.voice or ("ru-RU-DmitryNeural" if args.provider == "edge" else "filipp")
    key = os.getenv("YANDEX_TTS_API_KEY", "")
    if args.provider == "yandex" and not key:
        raise SystemExit("YANDEX_TTS_API_KEY is not set")

    args.out.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, object] = {"provider": args.provider, "voice": voice, "samples": []}
    for name, text in PHRASES.items():
        path = args.out / f"{name}_{args.provider}.wav"
        if args.provider == "yandex":
            data = await asyncio.to_thread(_yandex_bytes, text, voice, key)
            path.write_bytes(data)
        else:
            await _edge_file(text, voice, path)
        samples = manifest["samples"]
        assert isinstance(samples, list)
        samples.append(
            {
                "phrase": name,
                "text": text,
                "path": str(path.resolve()),
                "duration_sec": _duration(path),
            }
        )
        print(f"{name}: {path} ({_duration(path)} s)")
    (args.out / f"manifest_{args.provider}.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    asyncio.run(main())
