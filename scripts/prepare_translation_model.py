"""Convert the local EN→RU translator into CTranslate2 format, once.

`ctranslate2.Translator` does not download Hugging Face repos: the upstream
`Helsinki-NLP/opus-mt-en-ru` repo ships PyTorch weights, not `model.bin`.
This script converts it to int8 into `data/models/<repo-name>-ct2`, where
`pipeline.translation.ct2_model_path()` finds it automatically.

Usage:
    .venv312/Scripts/python.exe scripts/prepare_translation_model.py
    .venv312/Scripts/python.exe scripts/prepare_translation_model.py --force
"""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path

from ctranslate2.converters import TransformersConverter
from huggingface_hub import snapshot_download


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="Helsinki-NLP/opus-mt-en-ru")
    parser.add_argument("--output-dir", type=Path, default=None)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    output = args.output_dir or Path("data/models") / f"{Path(args.model).name}-ct2"
    if (output / "model.bin").is_file() and not args.force:
        print(f"already converted: {output} (use --force to redo)")
        return

    print(f"downloading {args.model} ...")
    source = snapshot_download(args.model)
    print(f"converting to {output} (int8) ...")
    output.parent.mkdir(parents=True, exist_ok=True)
    converter = TransformersConverter(source)
    converter.convert(str(output), quantization="int8", force=args.force)

    # `TransformersConverter` writes model.bin + vocabulary but not the
    # SentencePiece models. The single-pair repo (`opus-mt-en-ru`) happens to
    # ship them next to the weights and the converter copies them; the
    # multilingual `tc-big` repos do not, and `pipeline.translation` needs both
    # files to tokenize. Copy them explicitly.
    for name in ("source.spm", "target.spm"):
        target = output / name
        origin = Path(source) / name
        if not target.is_file() and origin.is_file():
            shutil.copyfile(origin, target)
            print(f"copied {name}")

    required = ("model.bin", "source.spm", "target.spm", "shared_vocabulary.json")
    missing = [name for name in required if not (output / name).is_file()]
    if missing:
        raise SystemExit(f"conversion incomplete, missing: {missing}")
    size_mb = (output / "model.bin").stat().st_size / 1_000_000
    print(f"ready: {output} ({size_mb:.1f} MB model.bin)")


if __name__ == "__main__":
    main()
