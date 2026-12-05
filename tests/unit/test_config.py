from pathlib import Path

import pytest
from pydantic import ValidationError

from shorteditor.core.config import AppConfig, ConfigManager, load_config, load_settings


def test_missing_required_environment_key_is_clear(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in (
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_ADMIN_ID",
        "TWITCH_CLIENT_ID",
        "TWITCH_CLIENT_SECRET",
        "R2_ACCOUNT_ID",
        "R2_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
        "R2_BUCKET",
    ):
        monkeypatch.delenv(name, raising=False)

    with pytest.raises(ValidationError) as exc:
        load_settings(tmp_path / "missing.env")

    assert "telegram_bot_token" in str(exc.value)


def test_environment_settings_load_required_values(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    values = {
        "TELEGRAM_BOT_TOKEN": "test-token",
        "TELEGRAM_ADMIN_ID": "123",
        "TWITCH_CLIENT_ID": "client-id",
        "TWITCH_CLIENT_SECRET": "client-secret",
        "R2_ACCOUNT_ID": "account",
        "R2_ACCESS_KEY_ID": "access",
        "R2_SECRET_ACCESS_KEY": "secret",
        "R2_BUCKET": "bucket",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)

    settings = load_settings(tmp_path / "missing.env")

    assert settings.telegram_admin_id == 123
    assert settings.telegram_admin_ids == [123]
    assert settings.r2_bucket == "bucket"


def test_empty_optional_twitch_keys_are_allowed(monkeypatch, tmp_path: Path) -> None:
    values = {
        "TELEGRAM_BOT_TOKEN": "test-token",
        "TELEGRAM_ADMIN_ID": "123",
        "TELEGRAM_STORAGE_CHANNEL_ID": "-1001",
        "TWITCH_CLIENT_ID": "",
        "TWITCH_CLIENT_SECRET": "",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)

    settings = load_settings(tmp_path / "missing.env")

    assert not settings.twitch_client_id
    assert not settings.twitch_client_secret


def test_config_defaults_match_example_values() -> None:
    config = AppConfig.model_validate({})
    example = load_config("config.example.yaml")

    assert config.parser.poll_interval_minutes == 15
    assert config.parser.http_timeout_seconds == 10
    assert config.parser.http_max_attempts == 3
    assert config.parser.candidate_ttl_scan_minutes == 10
    assert config.parser.max_duration_seconds == 60
    assert config.parser.lookback_hours == 168
    assert config.parser.candidate_ttl_hours == 24
    assert config.queue.max_concurrent_renders == 1
    assert config.queue.claim_ttl_minutes == 15
    assert config.queue.poll_interval_seconds == 5
    assert config.notifications.disk_check_minutes == 10
    assert config.notifications.disk_alert_repeat_hours == 6
    assert config.logging.rotation_mb == 50
    assert config.logging.backups == 5
    assert config.transcribe.model == "medium"
    assert config.transcribe.llm_normalize.enabled is False
    assert config.subtitles.font_size == 48
    assert config.subtitles.margin_v_percent == 60
    assert config.render.fit == "contain"
    assert config.render.fps == "auto"
    assert config.publish.provider == "telegram"
    assert config.render.max_size_mb == 45
    assert config.render.crf_step == 4
    assert config.render.max_size_retries == 2

    # The example ships with the HTML source preconfigured for Russian GTA VI
    # clips; library defaults stay neutral (no language/category filters).
    expected = config.model_copy(deep=True)
    expected.parser = config.parser.model_copy(
        update={
            "source": "html",
            "languages": ["ru", "en"],
            "browser_timeout_seconds": 30,
            "categories": ["Grand Theft Auto VI"],
        }
    )
    expected.dubbing = config.dubbing.model_copy(
        update={"glossary": {"GTA": "ГТА", "streamer": "стример"}}
    )
    assert example == expected


def test_invalid_config_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("parser:\n  max_duration_seconds: nope\n", encoding="utf-8")

    with pytest.raises(ValidationError):
        load_config(path)


def test_parser_duration_and_view_boundaries_are_valid() -> None:
    config = AppConfig.model_validate(
        {
            "parser": {
                "min_duration_seconds": 1,
                "max_duration_seconds": 1,
                "min_views": 0,
            }
        }
    )

    assert config.parser.min_duration_seconds == 1
    assert config.parser.max_duration_seconds == 1
    assert config.parser.min_views == 0


@pytest.mark.parametrize(
    "parser",
    [
        {"max_duration_seconds": 0},
        {"max_duration_seconds": 61},
        {"min_duration_seconds": 0},
        {"min_duration_seconds": 6, "max_duration_seconds": 5},
        {"min_views": -1},
    ],
)
def test_parser_duration_and_view_values_outside_allowed_range_are_rejected(
    parser: dict[str, int],
) -> None:
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"parser": parser})


def test_config_reload_applies_parser_changes(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("parser:\n  min_views: 100\n", encoding="utf-8")
    manager = ConfigManager(config_path=path)

    first = manager.reload()
    path.write_text("parser:\n  min_views: 500\n", encoding="utf-8")
    second = manager.reload()

    assert first.parser.min_views == 100
    assert second.parser.min_views == 500


def test_config_overlay_overrides_only_parser_values(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    overlay_path = tmp_path / "parser_overrides.yaml"
    config_path.write_text(
        "parser:\n  min_views: 100\n  lookback_hours: 12\nqueue:\n  max_attempts: 4\n",
        encoding="utf-8",
    )
    overlay_path.write_text("parser:\n  min_views: 250\n", encoding="utf-8")

    config = ConfigManager(config_path, overlay_path=overlay_path).load()

    assert config.parser.min_views == 250
    assert config.parser.lookback_hours == 12
    assert config.queue.max_attempts == 4


def test_update_parser_writes_overlay_and_new_manager_loads_it(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    overlay_path = tmp_path / "parser_overrides.yaml"
    config_path.write_text("parser:\n  min_views: 100\n", encoding="utf-8")
    overlay_path.write_text("parser:\n  lookback_hours: 6\n", encoding="utf-8")
    manager = ConfigManager(config_path, overlay_path=overlay_path)
    manager.load()

    updated = manager.update_parser({"min_views": 300})
    reloaded = ConfigManager(config_path, overlay_path=overlay_path).load_or_defaults()

    assert updated.parser.min_views == 300
    assert manager.parser.min_views == 300
    assert reloaded.parser.min_views == 300
    assert reloaded.parser.lookback_hours == 6
    assert "lookback_hours: 6" in overlay_path.read_text(encoding="utf-8")
    assert "min_views: 300" in overlay_path.read_text(encoding="utf-8")
    assert list(tmp_path.glob(".*.tmp")) == []


@pytest.mark.parametrize(
    ("initial", "changes"),
    [
        ({}, {"max_duration_seconds": 61}),
        ({}, {"min_views": -1}),
        ({"min_duration_seconds": 10, "max_duration_seconds": 20}, {"max_duration_seconds": 5}),
    ],
)
def test_invalid_parser_update_does_not_write_overlay(
    tmp_path: Path,
    initial: dict[str, int],
    changes: dict[str, int],
) -> None:
    config_path = tmp_path / "config.yaml"
    overlay_path = tmp_path / "parser_overrides.yaml"
    parser_yaml = "\n".join(f"  {key}: {value}" for key, value in initial.items())
    config_text = f"parser:\n{parser_yaml}\n" if parser_yaml else "parser: {}\n"
    config_path.write_text(config_text, encoding="utf-8")
    overlay_path.write_text("parser:\n  lookback_hours: 8\n", encoding="utf-8")
    original_overlay = overlay_path.read_text(encoding="utf-8")
    manager = ConfigManager(config_path, overlay_path=overlay_path)
    manager.load()

    with pytest.raises(ValidationError):
        manager.update_parser(changes)

    assert overlay_path.read_text(encoding="utf-8") == original_overlay
    assert list(tmp_path.glob(".*.tmp")) == []


def test_load_or_defaults_uses_defaults_and_overlay_without_config(tmp_path: Path) -> None:
    overlay_path = tmp_path / "parser_overrides.yaml"
    overlay_path.write_text("parser:\n  min_views: 321\n", encoding="utf-8")

    config = ConfigManager(
        tmp_path / "missing.yaml",
        overlay_path=overlay_path,
    ).load_or_defaults()

    assert config.parser.min_views == 321
    assert config.queue.max_attempts == AppConfig().queue.max_attempts


def test_load_or_defaults_uses_defaults_without_config_or_overlay(tmp_path: Path) -> None:
    config = ConfigManager(tmp_path / "missing.yaml").load_or_defaults()

    assert config == AppConfig()


def test_load_still_requires_config_file(tmp_path: Path) -> None:
    manager = ConfigManager(tmp_path / "missing.yaml", overlay_path=tmp_path / "overlay.yaml")

    with pytest.raises(FileNotFoundError):
        manager.load()


def test_update_parser_requires_overlay_path(tmp_path: Path) -> None:
    manager = ConfigManager(tmp_path / "missing.yaml")

    with pytest.raises(RuntimeError, match="Overlay path is not configured"):
        manager.update_parser({"min_views": 200})


@pytest.mark.parametrize("fps", ["auto", 60])
def test_render_fps_accepts_auto_and_valid_integer(fps: str | int) -> None:
    config = AppConfig.model_validate({"render": {"fps": fps}})

    assert config.render.fps == fps


def test_render_fps_rejects_120() -> None:
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"render": {"fps": 120}})


@pytest.mark.parametrize("ttl", [0, 169])
def test_candidate_ttl_rejects_out_of_range(ttl: int) -> None:
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"parser": {"candidate_ttl_hours": ttl}})


def test_queue_claim_ttl_rejects_values_below_one() -> None:
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"queue": {"claim_ttl_minutes": 0}})


def test_queue_poll_interval_rejects_values_below_one() -> None:
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"queue": {"poll_interval_seconds": 0}})


def test_candidate_ttl_scan_interval_rejects_values_below_one() -> None:
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"parser": {"candidate_ttl_scan_minutes": 0}})


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("http_timeout_seconds", 0.9),
        ("http_max_attempts", 0),
        ("http_max_attempts", 6),
    ],
)
def test_parser_http_config_rejects_out_of_range(key: str, value: float) -> None:
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"parser": {key: value}})


def test_disk_check_interval_rejects_values_below_one() -> None:
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"notifications": {"disk_check_minutes": 0}})


def test_disk_alert_repeat_rejects_values_below_one() -> None:
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"notifications": {"disk_alert_repeat_hours": 0}})


def test_disk_free_alert_percent_rejects_out_of_range() -> None:
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"notifications": {"disk_free_alert_percent": 0}})


def test_llm_normalize_defaults_to_disabled() -> None:
    config = AppConfig.model_validate({})

    assert config.transcribe.llm_normalize.enabled is False


def test_unknown_config_key_is_rejected() -> None:
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"parser": {"unknown_key": True}})
