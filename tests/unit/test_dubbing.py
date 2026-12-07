from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from shorteditor.core.config import AppConfig, DubbingConfig
from shorteditor.core.statuses import ClipStatus
from shorteditor.pipeline.download import CommandResult
from shorteditor.pipeline.dubbing import (
    DubbedSegment,
    DubStep,
    assemble_command,
    concat_command,
    fit_duration,
    merge_incomplete_segments,
    pause_after,
    segments_from_words,
    shorten_text,
    split_clauses,
)
from shorteditor.pipeline.render import FitOutcome, build_render_meta
from shorteditor.pipeline.transcribe import TranscribeStep, Word, words_to_json
from shorteditor.pipeline.translation import TranscriptSegment, TranslatedSegment
from shorteditor.pipeline.tts import SynthesizedAudio
from shorteditor.storage.database import initialize_database
from shorteditor.storage.repository import ClipRepository

LOUDNORM_SAMPLE = json.dumps(
    {
        "input_i": "-13.5",
        "input_tp": "-2.1",
        "input_lra": "7.2",
        "input_thresh": "-23.4",
        "target_offset": "-2.5",
    }
)


class StubTranslator:
    async def translate(self, segments, **kwargs: object) -> list[TranslatedSegment]:
        return [
            TranslatedSegment(item.start, item.end, f"ПЕРЕВОД:{item.text}", item.text)
            for item in segments
        ]


class StubTts:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.tmp_path.mkdir(parents=True, exist_ok=True)
        self.calls: list[str] = []
        self.voices: list[str | None] = []

    def detect_gender(self, channel_login: str, audio_paths: list[Path]) -> object:
        class Decision:
            gender = "male"
            f0_hz = None
            uncertain = False

        return Decision()

    async def synthesize(
        self,
        text: str,
        *,
        gender: str = "male",
        language: str | None = None,
        speed: float | None = None,
        voice: str | None = None,
    ) -> tuple[SynthesizedAudio, str, str]:
        self.calls.append(text)
        self.voices.append(voice)
        path = self.tmp_path / f"tts-{len(self.calls)}.wav"
        path.write_bytes(b"RIFF" + bytes(100))
        return SynthesizedAudio(path, 1.0), "stub", "filipp"


def config() -> DubbingConfig:
    return AppConfig().dubbing


def test_segments_from_words_keep_pauses_and_order() -> None:
    words = [
        Word(0.0, 0.4, "hey"),
        Word(0.4, 0.9, "guys"),
        Word(2.0, 2.5, "no", pause_before=True),
        Word(2.5, 3.0, "scope"),
    ]

    segments = segments_from_words(words)

    assert [(item.start, item.end) for item in segments] == [(0.0, 0.9), (2.0, 3.0)]
    assert [item.text for item in segments] == ["hey guys", "no scope"]


def test_merge_incomplete_segments_joins_a_split_sentence() -> None:
    segments = [
        TranscriptSegment(9.8, 14.7, "I saw in"),
        TranscriptSegment(14.7, 15.26, "my shop."),
        TranscriptSegment(16.22, 17.92, "It's already out of style."),
    ]

    merged = merge_incomplete_segments(segments)

    assert [(item.start, item.end, item.text) for item in merged] == [
        (9.8, 15.26, "I saw in my shop."),
        (16.22, 17.92, "It's already out of style."),
    ]


def test_merge_incomplete_segments_respects_sentence_end_and_long_gap() -> None:
    segments = [
        TranscriptSegment(0.0, 1.0, "Done."),
        TranscriptSegment(1.0, 1.5, "Next"),
        TranscriptSegment(2.0, 2.5, "Later"),
    ]

    merged = merge_incomplete_segments(segments)

    assert [item.text for item in merged] == ["Done.", "Next", "Later"]


def test_shorten_text_drops_fillers_and_cuts_on_word_boundary() -> None:
    assert shorten_text("ну как бы всё хорошо", 40) == "всё хорошо"
    assert shorten_text("один два три четыре пять", 12) == "один два…"


def test_assemble_command_delays_each_segment_without_overlap() -> None:
    segments = [
        DubbedSegment(0.0, 1.0, "раз", "one", "a.wav", 1.0, 1.0, "stub", "filipp"),
        DubbedSegment(2.0, 3.0, "два", "two", "b.wav", 1.0, 1.0, "stub", "filipp"),
    ]

    command = assemble_command(segments, 5.0, Path("dub.m4a"))

    assert "adelay=0|0" in " ".join(command)
    assert "adelay=2000|2000" in " ".join(command)
    assert "amix=inputs=2" in " ".join(command)
    assert "atrim=0:1.000" in " ".join(command)
    assert command[-1] == "dub.m4a"


def test_split_clauses_keeps_punctuation_and_merges_stumps() -> None:
    text = "Ладно, не будь стервой, не будь стервой, я тебя ударю, не будь сукой."

    clauses = split_clauses(text, max_chars=48)

    # «Ладно,» is too short to stand alone and is folded into its neighbour.
    assert clauses == ["Ладно, не будь стервой,", "не будь стервой, я тебя ударю,", "не будь сукой."]
    assert " ".join(clauses) == text


def test_split_clauses_leaves_a_single_breath_alone() -> None:
    assert split_clauses("Коротко.") == ["Коротко."]
    assert split_clauses("Дай мне мои деньги!") == ["Дай мне мои деньги!"]


def test_split_clauses_hard_splits_a_run_on_clause() -> None:
    text = "и снова послал тебя и снова послал тебя и снова послал тебя"

    clauses = split_clauses(text, max_chars=24)

    assert len(clauses) > 1
    assert all(len(clause) <= 24 for clause in clauses)
    assert " ".join(clauses) == text


def test_pause_after_separates_a_comma_from_a_full_stop() -> None:
    assert pause_after("не будь стервой,") == 0.06
    assert pause_after("не будь сукой.") == 0.12
    assert pause_after("дай мне деньги!»") == 0.12


def test_concat_command_inserts_silence_between_clauses() -> None:
    pieces = [
        (Path("a.wav"), 0.06),
        (Path("b.wav"), 0.12),
        (Path("c.wav"), 0.0),
    ]

    command = concat_command(pieces, Path("seg.wav"), 48000)

    joined = " ".join(command)
    assert "anullsrc=r=48000:cl=mono:d=0.060" in joined
    assert "anullsrc=r=48000:cl=mono:d=0.120" in joined
    # Two gaps between three clauses -> concat sees five inputs.
    assert "concat=n=5:v=0:a=1" in joined
    # Piper pads every utterance with ~0.25 s of silence; five clauses of that
    # would be two seconds of dead air, so each piece is trimmed first.
    assert joined.count("silenceremove=start_periods=1") == 6
    assert command[-1] == "seg.wav"


@pytest.mark.asyncio
async def test_short_segment_is_not_stretched_to_fill_its_slot(tmp_path: Path) -> None:
    """Russian is shorter than English; slowing it to 0.85 made the dub slur (D-069)."""
    calls: list[list[str]] = []

    async def runner(args: list[str], timeout: float) -> CommandResult:
        calls.append(args)
        # 1.2 s of speech in a 2 s slot: the old code stretched it to 0.85.
        return CommandResult(returncode=0, stdout="1.2\n", stderr="")

    source = tmp_path / "clause.wav"
    source.write_bytes(b"RIFF" + bytes(100))

    path, rate = await fit_duration(
        source,
        2.0,
        config(),
        tmp_path / "tempo.wav",
        runner=runner,  # type: ignore[arg-type]
    )

    assert rate == 1.0
    assert path == source
    assert not any("atempo" in " ".join(call) for call in calls)


@pytest.mark.asyncio
async def test_stretch_to_slot_restores_the_old_behaviour(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    async def runner(args: list[str], timeout: float) -> CommandResult:
        calls.append(args)
        return CommandResult(returncode=0, stdout="1.2\n", stderr="")

    dubbing = config()
    dubbing.tts = dubbing.tts.model_copy(update={"stretch_to_slot": True})
    source = tmp_path / "clause.wav"
    source.write_bytes(b"RIFF" + bytes(100))

    _, rate = await fit_duration(
        source,
        2.0,
        dubbing,
        tmp_path / "tempo.wav",
        runner=runner,  # type: ignore[arg-type]
    )

    assert rate == 0.85
    assert any("atempo=0.8500" in " ".join(call) for call in calls)


@pytest.mark.asyncio
async def test_fit_duration_clamps_atempo_to_configured_range(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    async def runner(args: list[str], timeout: float) -> CommandResult:
        calls.append(args)
        # Probe returns 2 s; the 1 s slot would need 2.0, so it must clamp to 1.15.
        return CommandResult(returncode=0, stdout="2.0\n", stderr="")

    source = tmp_path / "source.wav"
    source.write_bytes(b"RIFF" + bytes(100))

    path, rate = await fit_duration(
        source,
        1.0,
        config(),
        tmp_path / "tempo.wav",
        runner=runner,  # type: ignore[arg-type]
    )

    assert rate == 1.15
    assert path.name == "tempo.wav"
    assert any("atempo=1.1500" in " ".join(call) for call in calls)


@pytest.mark.asyncio
async def test_segment_that_fits_is_passed_through_only_when_it_is_wav(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    async def runner(args: list[str], timeout: float) -> CommandResult:
        calls.append(args)
        # Probe says 1 s for a 1 s slot, so no atempo is needed at all.
        return CommandResult(returncode=0, stdout="1.0\n", stderr="")

    wav = tmp_path / "hash.wav"
    wav.write_bytes(b"RIFF" + bytes(100))
    untouched, rate = await fit_duration(
        wav,
        1.0,
        config(),
        tmp_path / "seg_0001.wav",
        runner=runner,  # type: ignore[arg-type]
    )

    assert untouched == wav
    assert rate == 1.0
    assert not any("atempo" in " ".join(call) for call in calls)

    # edge-tts hands back MP3: copying those bytes into `seg_0001.wav` would make
    # the documented extension lie, so it is re-encoded once without `atempo`.
    mp3 = tmp_path / "hash.mp3"
    mp3.write_bytes(b"ID3" + bytes(100))
    calls.clear()
    converted, rate = await fit_duration(
        mp3,
        1.0,
        config(),
        tmp_path / "seg_0001.wav",
        runner=runner,  # type: ignore[arg-type]
    )

    assert converted == tmp_path / "seg_0001.wav"
    assert rate == 1.0
    ffmpeg = calls[-1]
    assert "-af" not in ffmpeg
    assert ffmpeg[ffmpeg.index("-i") + 1] == str(mp3)
    assert ffmpeg[-1] == str(tmp_path / "seg_0001.wav")


def test_render_meta_merges_dubbing_block_and_bumps_schema(tmp_path: Path) -> None:
    fit = FitOutcome(tmp_path / "render.mp4", 24, 1, 1000, False)
    payload = build_render_meta(
        clip_id="clip-1",
        clip_url="https://example.test/clip",
        version=1,
        file="render.mp4",
        fps="30",
        duration_sec=3.0,
        subtitles_mode="lines",
        hook_text=None,
        fit=fit,
        config=AppConfig().render,
        dubbing={"provider": "edge", "voice": "ru-RU-DmitryNeural"},
    )

    assert payload["schema_version"] == 2
    assert payload["dubbing"] == {"provider": "edge", "voice": "ru-RU-DmitryNeural"}
    assert payload["render"]["file"] == "render.mp4"


@pytest.mark.asyncio
async def test_dubstep_builds_track_and_moves_to_rendering(tmp_path: Path) -> None:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    clip_id = "en-clip"
    await repository.create_clip(clip_id, language="en", channel_login="streamer")
    for target in (
        ClipStatus.SENT_TO_ADMIN,
        ClipStatus.APPROVED,
        ClipStatus.DOWNLOADING,
        ClipStatus.TRANSCRIBING,
        ClipStatus.DUBBING,
    ):
        await repository.transition(clip_id, target)
    await repository.save_transcript(
        clip_id,
        words_to_json([Word(0.0, 1.0, "nice"), Word(2.0, 3.0, "clutch")]),
    )
    source = tmp_path / "downloads" / clip_id / "source.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"source")

    async def runner(args: list[str], timeout: float) -> CommandResult:
        if args[0] == "ffmpeg":
            if args[-1] == "-":
                return CommandResult(returncode=0, stdout="", stderr=LOUDNORM_SAMPLE)
            output = Path(args[-1])
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(b"RIFF" + bytes(100))
            return CommandResult(returncode=0, stdout="", stderr="")
        duration = "4.0" if args[-1].endswith("source.mp4") else "1.0"
        return CommandResult(returncode=0, stdout=f"{duration}\n", stderr="")

    tts = StubTts(tmp_path / "tts")
    step = DubStep(
        repository,
        StubTranslator(),
        lambda _: tts,  # type: ignore[arg-type,return-value]
        config(),
        cache_root=tmp_path / "cache",
        downloads_directory=tmp_path / "downloads",
        audio_directory=tmp_path / "audio",
        runner=runner,  # type: ignore[arg-type]
    )

    await step(clip_id)

    clip = await repository.get_clip(clip_id)
    assert clip is not None and clip.status is ClipStatus.RENDERING
    cache = tmp_path / "cache" / clip_id
    assert (cache / "dub.m4a").is_file()
    payload = json.loads((cache / "dubbing.json").read_text(encoding="utf-8"))
    assert [item["start"] for item in payload["segments"]] == [0.0, 2.0]
    assert [item["text"] for item in payload["segments"]] == [
        "ПЕРЕВОД:nice",
        "ПЕРЕВОД:clutch",
    ]
    assert tts.calls == ["ПЕРЕВОД:nice", "ПЕРЕВОД:clutch"]
    dub = await repository.get_dub(clip_id)
    assert dub is not None and dub.version == 1 and dub.status == "done"


@pytest.mark.asyncio
async def test_shortening_does_not_reuse_voice_from_another_provider(tmp_path: Path) -> None:
    """A retry after fallback must let the next provider pick its own voice."""
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    clip_id = "en-fallback"
    await repository.create_clip(clip_id, language="en", channel_login="streamer")
    for target in (
        ClipStatus.SENT_TO_ADMIN,
        ClipStatus.APPROVED,
        ClipStatus.DOWNLOADING,
        ClipStatus.TRANSCRIBING,
        ClipStatus.DUBBING,
    ):
        await repository.transition(clip_id, target)
    await repository.save_transcript(
        clip_id,
        words_to_json([Word(0.0, 1.0, "ну как бы всё хорошо")]),
    )
    source = tmp_path / "downloads" / clip_id / "source.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"source")

    async def runner(args: list[str], timeout: float) -> CommandResult:
        if args[0] == "ffmpeg":
            if args[-1] == "-":
                return CommandResult(returncode=0, stdout="", stderr=LOUDNORM_SAMPLE)
            output = Path(args[-1])
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(b"RIFF" + bytes(100))
            return CommandResult(returncode=0, stdout="", stderr="")
        name = Path(args[-1]).name
        if name == "source.mp4":
            duration = "4.0"
        elif name in {"tts-1.wav", "seg_0001_tempo.wav"}:
            duration = "2.0"
        else:
            duration = "1.0"
        return CommandResult(returncode=0, stdout=f"{duration}\n", stderr="")

    tts = StubTts(tmp_path / "tts")
    step = DubStep(
        repository,
        StubTranslator(),
        lambda _: tts,  # type: ignore[arg-type,return-value]
        config(),
        cache_root=tmp_path / "cache",
        downloads_directory=tmp_path / "downloads",
        audio_directory=tmp_path / "audio",
        runner=runner,  # type: ignore[arg-type]
    )

    await step(clip_id)

    assert len(tts.calls) == 2
    assert tts.calls[0] != tts.calls[1]
    # The stub returned voice "filipp" on the first call; passing it to the
    # second provider would get that provider rejected in real life.
    assert tts.voices == [None, None]


class StubTranscriber:
    async def transcribe(self, audio: Path, *, language: str | None = None) -> list[Word]:
        return [Word(0.0, 0.5, "привет" if language == "ru" else "hello")]

    async def detect_language(self, audio: Path) -> tuple[str, float] | None:
        return ("ru", 0.9)


async def prepare_transcribing_clip(
    repository: ClipRepository, clip_id: str, language: str, tmp_path: Path
) -> None:
    await repository.create_clip(clip_id, language=language)
    for target in (
        ClipStatus.SENT_TO_ADMIN,
        ClipStatus.APPROVED,
        ClipStatus.DOWNLOADING,
        ClipStatus.TRANSCRIBING,
    ):
        await repository.transition(clip_id, target)
    audio = tmp_path / "audio" / clip_id / "audio.wav"
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(b"RIFF" + bytes(100))


@pytest.mark.asyncio
async def test_ru_clip_skips_dubbing_and_goes_to_rendering(tmp_path: Path) -> None:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await prepare_transcribing_clip(repository, "ru-clip", "ru", tmp_path)

    step = TranscribeStep(
        repository,
        SimpleNamespace(),
        StubTranscriber(),
        audio_directory=tmp_path / "audio",
        downloads_directory=tmp_path / "downloads",
        dubbing=config(),
    )

    await step("ru-clip")

    assert await repository.get_status("ru-clip") is ClipStatus.RENDERING


@pytest.mark.asyncio
async def test_en_clip_goes_to_dubbing(tmp_path: Path) -> None:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await prepare_transcribing_clip(repository, "en-clip", "en", tmp_path)

    class EnglishTranscriber(StubTranscriber):
        async def detect_language(self, audio: Path) -> tuple[str, float] | None:
            return ("en", 0.9)

    step = TranscribeStep(
        repository,
        SimpleNamespace(),
        EnglishTranscriber(),
        audio_directory=tmp_path / "audio",
        downloads_directory=tmp_path / "downloads",
        dubbing=config(),
    )

    await step("en-clip")

    assert await repository.get_status("en-clip") is ClipStatus.DUBBING


@pytest.mark.asyncio
async def test_revision_of_en_clip_queues_dubbing_not_rendering(tmp_path: Path) -> None:
    from shorteditor.bot.review import request_revision

    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await repository.create_clip("en-clip", language="en")
    for target in (
        ClipStatus.SENT_TO_ADMIN,
        ClipStatus.APPROVED,
        ClipStatus.DOWNLOADING,
        ClipStatus.TRANSCRIBING,
        ClipStatus.DUBBING,
        ClipStatus.RENDERING,
        ClipStatus.SENT_FOR_REVIEW,
    ):
        await repository.transition("en-clip", target)

    outcome = await request_revision(
        repository,
        "en-clip",
        dubbing=config(),
    )

    assert outcome.value == "applied"
    assert await repository.get_status("en-clip") is ClipStatus.DUBBING


@pytest.mark.asyncio
async def test_mixer_uses_sidechain_and_two_pass_loudnorm(tmp_path: Path) -> None:
    from shorteditor.pipeline.mixing import DubMixer, parse_loudnorm_json

    calls: list[list[str]] = []

    async def runner(args: list[str], timeout: float) -> CommandResult:
        calls.append(args)
        if args[-1] == "-":
            return CommandResult(returncode=0, stdout="", stderr=LOUDNORM_SAMPLE)
        output = Path(args[-1])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"RIFF" + bytes(100))
        return CommandResult(returncode=0, stdout="", stderr="")

    mixed, report = await DubMixer(config().audio, runner=runner).mix(  # type: ignore[arg-type]
        tmp_path / "source.mp4", tmp_path / "dub.m4a", tmp_path / "mixed.wav"
    )

    assert mixed.name == "mixed.wav"
    assert report.duck_mode == "sidechain" and report.fallback_used is False
    assert report.integrated_lufs == -13.5
    assert "sidechaincompress" in calls[0][calls[0].index("-filter_complex") + 1]
    assert "measured_I=-13.5" in calls[1][calls[1].index("-filter_complex") + 1]
    assert parse_loudnorm_json(LOUDNORM_SAMPLE)["measured_TP"] == "-2.1"


@pytest.mark.asyncio
async def test_mixer_falls_back_to_dub_only_when_all_mixes_fail(tmp_path: Path) -> None:
    from shorteditor.pipeline.mixing import DubMixer

    async def runner(args: list[str], timeout: float) -> CommandResult:
        return CommandResult(returncode=1, stdout="", stderr="ffmpeg failed")

    dub = tmp_path / "dub.m4a"
    dub.write_bytes(b"RIFF" + bytes(100))
    mixed, report = await DubMixer(config().audio, runner=runner).mix(  # type: ignore[arg-type]
        tmp_path / "source.mp4", dub, tmp_path / "mixed.wav"
    )

    assert mixed == dub
    assert report.duck_mode == "dub_only" and report.fallback_used is True


def test_render_command_uses_second_audio_input_for_dub() -> None:
    from shorteditor.pipeline.render import build_render_command

    cfg = AppConfig().render
    with_dub = build_render_command(
        Path("source.mp4"),
        Path("render.mp4"),
        cfg,
        fps=30,
        audio_track=Path("mixed.wav"),
    )
    without = build_render_command(Path("source.mp4"), Path("render.mp4"), cfg, fps=30)

    assert "mixed.wav" in with_dub
    assert with_dub[with_dub.index("mixed.wav") - 1] == "-i"
    assert with_dub[with_dub.index("[vout]") + 1 : with_dub.index("[vout]") + 3] == [
        "-map",
        "1:a",
    ]
    assert "0:a?" in without
    assert "mixed.wav" not in without


def _mix_runner(calls: list[list[str]], *, mean_before: str = "-20.0", mean_after: str = "-36.0"):
    async def runner(args: list[str], timeout: float) -> CommandResult:
        calls.append(args)
        if "-af" in args:
            return CommandResult(returncode=0, stdout="", stderr=LOUDNORM_SAMPLE)
        graph = args[args.index("-filter_complex") + 1] if "-filter_complex" in args else ""
        if "volumedetect" in graph:
            level = mean_after if args.count("-i") == 2 else mean_before
            return CommandResult(
                returncode=0,
                stdout="",
                stderr=f"[Parsed_volumedetect_0 @ 0x0] mean_volume: {level} dB",
            )
        if args[-1] == "-":
            return CommandResult(returncode=0, stdout="", stderr=LOUDNORM_SAMPLE)
        output = Path(args[-1])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"RIFF" + bytes(100))
        return CommandResult(returncode=0, stdout="", stderr="")

    return runner


@pytest.mark.asyncio
async def test_mixer_reports_final_loudness_and_measured_ducking(tmp_path: Path) -> None:
    from shorteditor.pipeline.mixing import DubMixer

    calls: list[list[str]] = []
    mixed, report = await DubMixer(
        config().audio,
        runner=_mix_runner(calls),  # type: ignore[arg-type]
    ).mix(tmp_path / "source.mp4", tmp_path / "dub.m4a", tmp_path / "mixed.wav")

    assert mixed.name == "mixed.wav"
    assert report.integrated_lufs == -13.5
    assert report.true_peak_db == -2.1
    assert report.measured_duck_db == -16.0
    assert report.as_meta()["measured_duck_db"] == -16.0
    assert len(calls) == 5  # two mix passes, output loudness, original and ducked levels


@pytest.mark.asyncio
async def test_mixer_uses_constant_ducking_when_sidechain_is_rejected(tmp_path: Path) -> None:
    from shorteditor.pipeline.mixing import DubMixer

    graphs: list[str] = []
    inner = _mix_runner([])

    async def runner(args: list[str], timeout: float) -> CommandResult:
        if "-filter_complex" in args:
            graph = args[args.index("-filter_complex") + 1]
            graphs.append(graph)
            if "sidechaincompress" in graph:
                return CommandResult(returncode=1, stdout="", stderr="bad graph")
        return await inner(args, timeout)

    _, report = await DubMixer(
        config().audio,
        runner=runner,  # type: ignore[arg-type]
    ).mix(tmp_path / "source.mp4", tmp_path / "dub.m4a", tmp_path / "mixed.wav")

    assert report.duck_mode == "constant"
    assert report.fallback_used is True
    assert any("volume=16dB" in graph for graph in graphs)


@pytest.mark.asyncio
async def test_mixer_warns_when_loudness_leaves_the_target_window(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from shorteditor.pipeline.mixing import DubMixer

    async def runner(args: list[str], timeout: float) -> CommandResult:
        if "-af" in args:
            return CommandResult(
                returncode=0,
                stdout="",
                stderr=json.dumps(
                    {
                        "input_i": "-12.0",
                        "input_tp": "-0.5",
                        "input_lra": "7.2",
                        "input_thresh": "-23.4",
                        "target_offset": "-2.5",
                    }
                ),
            )
        if "-filter_complex" in args and "volumedetect" in args[args.index("-filter_complex") + 1]:
            return CommandResult(returncode=0, stdout="", stderr="mean_volume: -20.0 dB")
        if args[-1] == "-":
            return CommandResult(returncode=0, stdout="", stderr=LOUDNORM_SAMPLE)
        output = Path(args[-1])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"RIFF" + bytes(100))
        return CommandResult(returncode=0, stdout="", stderr="")

    with caplog.at_level("WARNING"):
        await DubMixer(config().audio, runner=runner).mix(  # type: ignore[arg-type]
            tmp_path / "source.mp4", tmp_path / "dub.m4a", tmp_path / "mixed.wav"
        )

    assert [record.metric for record in caplog.records if record.levelname == "WARNING"] == [
        "integrated_lufs",
        "true_peak_db",
    ]


def test_parse_mean_volume_handles_silence_and_garbage() -> None:
    from shorteditor.pipeline.mixing import parse_mean_volume

    assert parse_mean_volume("mean_volume: -23.4 dB") == -23.4
    assert parse_mean_volume("mean_volume: -inf dB") is None
    assert parse_mean_volume("nothing here") is None


def test_review_caption_marks_dubbing_and_warns_on_constant() -> None:
    from shorteditor.bot.cards import format_dubbing_line, format_review_caption

    line = format_dubbing_line(
        {
            "source_language": "en",
            "target_language": "ru",
            "voice": "filipp",
            "voice_gender": "male",
        }
    )
    assert line.startswith("🌐 EN→RU · AI-озвучка")
    assert "⚠️" not in line

    constant = format_dubbing_line(
        {"source_language": "en", "target_language": "ru", "duck_mode": "constant"}
    )
    assert "игра приглушена постоянно" in constant

    caption = format_review_caption(
        title="Clip",
        channel_name="streamer",
        version=1,
        mode="plain",
        hook_text=None,
        size_bytes=1024,
        dubbing={"source_language": "en", "target_language": "ru", "duck_mode": "sidechain"},
    )
    assert "🌐 EN→RU · AI-озвучка" in caption


def _mix_runner(calls: list[list[str]], *, mean_before: str = "-20.0", mean_after: str = "-36.0"):
    async def runner(args: list[str], timeout: float) -> CommandResult:
        calls.append(args)
        if "-af" in args:
            return CommandResult(returncode=0, stdout="", stderr=LOUDNORM_SAMPLE)
        graph = args[args.index("-filter_complex") + 1] if "-filter_complex" in args else ""
        if "volumedetect" in graph:
            level = mean_after if args.count("-i") == 2 else mean_before
            return CommandResult(
                returncode=0,
                stdout="",
                stderr=f"[Parsed_volumedetect_0 @ 0x0] mean_volume: {level} dB",
            )
        if args[-1] == "-":
            return CommandResult(returncode=0, stdout="", stderr=LOUDNORM_SAMPLE)
        output = Path(args[-1])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"RIFF" + bytes(100))
        return CommandResult(returncode=0, stdout="", stderr="")

    return runner


def test_drift_counts_only_overflow_not_silence_padding() -> None:
    from shorteditor.pipeline.dubbing import DubbedSegment, drift_ms

    def segment(start: float, end: float, duration: float) -> DubbedSegment:
        return DubbedSegment(
            start=start,
            end=end,
            text="текст",
            source_text="text",
            path="seg.wav",
            duration_sec=duration,
            atempo=1.0,
            provider="stub",
            voice="filipp",
        )

    assert drift_ms([segment(0.0, 2.0, 0.8)]) == 0
    assert drift_ms([segment(0.0, 2.0, 2.0)]) == 0
    assert drift_ms([segment(0.0, 2.0, 2.45)]) == 450
    assert drift_ms([segment(0.0, 1.0, 0.5), segment(1.0, 2.0, 1.3)]) == 300
