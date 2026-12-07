"""SPEC-DUBBING §6.6 pronunciation spike: 5 phrases × both free providers.

Run locally (the sandbox has no network and cannot listen):

    .venv312/Scripts/python.exe scripts/tts_spike.py --provider edge --out data/dubbing/spike
    .venv312/Scripts/python.exe scripts/tts_spike.py --provider silero --out data/dubbing/spike

edge-tts uses a free API and needs no key; Silero runs fully offline (torch is
required). Listen to the generated files and fill the table in docs/HANDOFF.md.
The script never guesses quality: it only produces the samples and a manifest.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import subprocess
from pathlib import Path

from shorteditor.core.config import AppConfig
from shorteditor.pipeline.tts import TtsService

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


def _service(provider: str, out: Path) -> TtsService:
    """Use the same retry/backoff chain as production, not a raw one-shot call.

    edge-tts closes connections in bursts (D-065); a direct
    `Communicate.save()` fails the whole spike on a 1006 that the bot itself
    would ride out.
    """
    dubbing = AppConfig().dubbing.model_copy(deep=True)
    dubbing.tts = dubbing.tts.model_copy(
        update={"provider": provider, "fallback_provider": provider}
    )
    return TtsService(dubbing, clip_id=f"spike-{provider}", cache_root=out / "cache", attempts=5)


async def _synthesize(service: TtsService, text: str, voice: str, path: Path) -> None:
    audio, _, used_voice = await service.synthesize(text, voice=voice)
    if used_voice != voice:  # pragma: no cover - defensive, service honours override
        raise SystemExit(f"requested voice {voice}, got {used_voice}")
    shutil.copyfile(audio.path, path)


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
    parser.add_argument("--provider", choices=("edge", "silero"), required=True)
    parser.add_argument("--out", type=Path, default=Path("data/dubbing/spike"))
    parser.add_argument(
        "--voice",
        default=None,
        help="override provider voice; defaults to ru-RU-DmitryNeural / ru_dmitriy",
    )
    args = parser.parse_args()
    voice = args.voice or ("ru-RU-DmitryNeural" if args.provider == "edge" else "ru_dmitriy")

    args.out.mkdir(parents=True, exist_ok=True)
    service = _service(args.provider, args.out)
    manifest: dict[str, object] = {"provider": args.provider, "voice": voice, "samples": []}
    for name, text in PHRASES.items():
        # Communicate.save() writes MP3; Silero writes WAV. Keep the truth in the name.
        suffix = ".mp3" if args.provider == "edge" else ".wav"
        path = args.out / f"{name}_{args.provider}{suffix}"
        await _synthesize(service, text, voice, path)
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
