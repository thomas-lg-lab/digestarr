"""Unit tests for configuration module."""

import logging
import os
import re
import tempfile
from pathlib import Path
from typing import cast
from unittest.mock import patch

import pytest
import yaml
from pydantic import ValidationError

from src.config import (
    Config,
    ConfigValue,
    _expand_env_vars,
    _extract_key_blocks,
    _is_env_var_reference,
    _resolve_value,
    comment_fingerprint,
    comment_regions,
    get_bootstrap_log_level,
    load_config,
    sync_missing_config_keys,
)
from src.config_template_history import SHIPPED_COMMENT_FINGERPRINTS

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestEnvVarReference:
    """Tests for _is_env_var_reference function."""

    @pytest.mark.unit
    def test_valid_env_var_reference(self):
        """Test that valid ${VAR} patterns are detected."""
        assert _is_env_var_reference("${MY_VAR}")
        assert _is_env_var_reference("prefix_${MY_VAR}_suffix")
        assert _is_env_var_reference("${VAR1}_${VAR2}")

    @pytest.mark.unit
    def test_invalid_env_var_reference(self):
        """Test that non-env-var strings are not detected."""
        assert not _is_env_var_reference("plain_string")
        assert not _is_env_var_reference("$VAR")  # Missing braces
        assert not _is_env_var_reference("{VAR}")  # Missing $
        assert not _is_env_var_reference("")
        assert not _is_env_var_reference(123)  # type: ignore


class TestResolveValue:
    """Tests for _resolve_value function."""

    @pytest.mark.unit
    def test_resolve_plain_string(self):
        """Test that plain strings are returned as-is."""
        assert _resolve_value("plain_string") == "plain_string"

    @pytest.mark.unit
    def test_resolve_plain_values(self):
        """Test that non-string values are returned as-is."""
        assert _resolve_value(123) == 123
        assert _resolve_value(True) is True
        assert _resolve_value(None) is None

    @pytest.mark.unit
    def test_resolve_file_path(self):
        """Test reading value from file (Docker secrets pattern)."""
        with tempfile.NamedTemporaryFile(mode="w", delete=False) as f:
            f.write("secret_value\n")
            temp_path = f.name

        try:
            result = _resolve_value(temp_path)
            assert result == "secret_value"
        finally:
            Path(temp_path).unlink()

    @pytest.mark.unit
    def test_resolve_nonexistent_file_path(self):
        """Test that non-existent file paths are returned as-is."""
        fake_path = "/nonexistent/path/to/secret"
        assert _resolve_value(fake_path) == fake_path

    @pytest.mark.unit
    def test_resolve_relative_path_is_literal(self, tmp_path, monkeypatch):
        """Relative paths are never read as secret files, even if such a file exists."""
        monkeypatch.chdir(tmp_path)
        (tmp_path / "secret").write_text("should_not_be_read")
        assert _resolve_value("secret") == "secret"

    @pytest.mark.unit
    def test_resolve_native_absolute_path(self, tmp_path):
        """Platform-native absolute paths (drive-absolute on Windows) are read like POSIX ones."""
        secret_file = tmp_path / "native_secret"
        secret_file.write_text("native_value\n")
        assert _resolve_value(str(secret_file)) == "native_value"

    @pytest.mark.unit
    def test_resolve_dict_recursively(self):
        """Test recursive resolution in dictionaries."""
        with tempfile.NamedTemporaryFile(mode="w", delete=False) as f:
            f.write("nested_secret")
            temp_path = f.name

        try:
            data = {"key1": "value1", "key2": temp_path, "nested": {"key3": temp_path}}
            result = _resolve_value(data)
            assert isinstance(result, dict)
            result_dict = cast(dict[str, ConfigValue], result)
            assert result_dict["key1"] == "value1"
            assert result_dict["key2"] == "nested_secret"
            nested = result_dict["nested"]
            assert isinstance(nested, dict)
            nested_dict = cast(dict[str, ConfigValue], nested)
            assert nested_dict["key3"] == "nested_secret"
        finally:
            Path(temp_path).unlink()

    @pytest.mark.unit
    def test_resolve_list_recursively(self):
        """Test recursive resolution in lists."""
        with tempfile.NamedTemporaryFile(mode="w", delete=False) as f:
            f.write("list_secret")
            temp_path = f.name

        try:
            data = ["value1", temp_path, 123]
            result = _resolve_value(data)
            assert result == ["value1", "list_secret", 123]
        finally:
            Path(temp_path).unlink()


class TestExpandEnvVars:
    """Tests for _expand_env_vars function."""

    @pytest.mark.unit
    def test_expand_defined_env_var(self):
        """Test expansion of defined environment variables."""
        with patch.dict(os.environ, {"TEST_VAR": "test_value"}):
            data = {"key": "${TEST_VAR}"}
            result = _expand_env_vars(data)
            assert result["key"] == "test_value"

    @pytest.mark.unit
    def test_expand_undefined_env_var_required_field(self):
        """Test that undefined env vars in required fields are kept."""
        data = {"tautulli_url": "${UNDEFINED_VAR}"}
        result = _expand_env_vars(data)
        assert result["tautulli_url"] == "${UNDEFINED_VAR}"

    @pytest.mark.unit
    def test_expand_undefined_env_var_optional_field(self):
        """Test that undefined env vars in optional fields are omitted."""
        data = {"discord_webhook_url": "${UNDEFINED_VAR}"}
        result = _expand_env_vars(data)
        assert "discord_webhook_url" not in result

    @pytest.mark.unit
    def test_expand_empty_env_var_required_field(self):
        """Test that empty env vars in required fields are kept."""
        with patch.dict(os.environ, {"TEST_VAR": ""}):
            data = {"tautulli_url": "${TEST_VAR}"}
            result = _expand_env_vars(data)
            assert result["tautulli_url"] == ""

    @pytest.mark.unit
    def test_expand_empty_env_var_optional_field(self, caplog):
        """
        A blank optional variable is omitted without a warning: the Unraid template
        defines every variable and tells users to leave the unused ones empty.
        """
        with patch.dict(os.environ, {"TEST_VAR": ""}), caplog.at_level(logging.DEBUG):
            data = {"discord_webhook_url": "${TEST_VAR}"}
            result = _expand_env_vars(data)

        assert "discord_webhook_url" not in result
        assert [(r.levelno, "defined but empty" in r.getMessage()) for r in caplog.records] == [(logging.DEBUG, True)]

    @pytest.mark.unit
    def test_expand_nested_dict(self):
        """Test recursive expansion in nested dictionaries."""
        with patch.dict(os.environ, {"VAR1": "value1", "VAR2": "value2"}):
            data = {"outer": "${VAR1}", "nested": {"inner": "${VAR2}"}}
            result = _expand_env_vars(data)
            assert result["outer"] == "value1"
            nested = result["nested"]
            assert isinstance(nested, dict)
            nested_dict = cast(dict[str, ConfigValue], nested)
            assert nested_dict["inner"] == "value2"

    @pytest.mark.unit
    def test_expand_list(self):
        """Test expansion in lists."""
        with patch.dict(os.environ, {"VAR1": "value1"}):
            data = cast(dict[str, ConfigValue], {"items": ["${VAR1}", "static", "${VAR1}"]})
            result = _expand_env_vars(data)
            assert result["items"] == ["value1", "static", "value1"]

    @pytest.mark.unit
    def test_list_non_string_items_are_passed_through(self):
        """Non-string list items (int, bool, None) should pass through unchanged."""
        data = cast(dict[str, ConfigValue], {"items": [42, True, None]})
        result = _expand_env_vars(data)
        assert result["items"] == [42, True, None]


class TestConfigModel:
    """Tests for Config Pydantic model validation."""

    @pytest.mark.unit
    def test_minimal_valid_config(self):
        """Test creating config with only required fields."""
        config = Config.model_validate(
            {
                "media_source": "tautulli",
                "tautulli_url": "http://localhost:8181",
                "tautulli_api_key": "test_api_key",
                "run_once": True,  # Avoid needing cron_schedule
            }
        )
        assert config.tautulli_url == "http://localhost:8181"
        assert config.tautulli_api_key == "test_api_key"
        assert config.days_back == 7  # Default value
        assert config.run_once is True

    @pytest.mark.unit
    def test_missing_required_field(self):
        """Test that missing required fields raise ValidationError."""
        with pytest.raises(ValidationError) as exc_info:
            Config.model_validate(
                {"media_source": "tautulli", "tautulli_url": "http://localhost:8181", "run_once": True}
            )  # Missing api_key

        assert "tautulli_api_key" in str(exc_info.value)

    @pytest.mark.unit
    @pytest.mark.parametrize("field", ["tautulli_url", "tautulli_api_key"])
    def test_empty_required_field_rejected(self, field):
        """Test that empty strings for required fields raise ValidationError."""
        data = {
            "media_source": "tautulli",
            "tautulli_url": "http://localhost:8181",
            "tautulli_api_key": "test_key",
            "run_once": True,
        }
        data[field] = ""
        with pytest.raises(ValidationError) as exc_info:
            Config.model_validate(data)
        assert field in str(exc_info.value)

    @pytest.mark.unit
    def test_log_level_validation_valid(self):
        """Test that valid log levels are accepted."""
        for level in ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]:
            config = Config.model_validate(
                {
                    "media_source": "tautulli",
                    "tautulli_url": "http://localhost:8181",
                    "tautulli_api_key": "test_key",
                    "log_level": level,
                    "run_once": True,
                }
            )
            assert config.log_level == level

    @pytest.mark.unit
    def test_log_level_validation_case_insensitive(self):
        """Test that log level validation is case-insensitive."""
        config = Config.model_validate(
            {
                "media_source": "tautulli",
                "tautulli_url": "http://localhost:8181",
                "tautulli_api_key": "test_key",
                "log_level": "info",
                "run_once": True,
            }
        )
        assert config.log_level == "INFO"

    @pytest.mark.unit
    def test_log_level_validation_invalid(self):
        """Test that invalid log levels raise ValidationError."""
        with pytest.raises(ValidationError) as exc_info:
            Config.model_validate(
                {
                    "media_source": "tautulli",
                    "tautulli_url": "http://localhost:8181",
                    "tautulli_api_key": "test_key",
                    "log_level": "INVALID",
                    "run_once": True,
                }
            )

        assert "log_level" in str(exc_info.value)


class TestBootstrapLogLevel:
    """Tests for get_bootstrap_log_level helper."""

    @pytest.mark.unit
    def test_bootstrap_log_level_from_config_file(self):
        """Reads and normalizes a valid log level from config file."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False) as f:
            yaml.safe_dump({"log_level": "debug"}, f)
            temp_path = f.name

        try:
            assert get_bootstrap_log_level(temp_path) == "DEBUG"
        finally:
            Path(temp_path).unlink()

    @pytest.mark.unit
    def test_bootstrap_log_level_invalid_value_falls_back_to_info(self):
        """Invalid log level falls back to INFO."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False) as f:
            yaml.safe_dump({"log_level": "verbose"}, f)
            temp_path = f.name

        try:
            assert get_bootstrap_log_level(temp_path) == "INFO"
        finally:
            Path(temp_path).unlink()

    @pytest.mark.unit
    def test_bootstrap_log_level_missing_file_falls_back_to_info(self):
        """Missing config file falls back to INFO."""
        assert get_bootstrap_log_level("/nonexistent/config.yml") == "INFO"

    @pytest.mark.unit
    def test_bootstrap_log_level_from_env_var(self):
        """Expands env var references in log_level before validation."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False) as f:
            yaml.safe_dump({"log_level": "${TEST_LOG_LEVEL}"}, f)
            temp_path = f.name

        try:
            with patch.dict(os.environ, {"TEST_LOG_LEVEL": "WARNING"}):
                assert get_bootstrap_log_level(temp_path) == "WARNING"
        finally:
            Path(temp_path).unlink()

    @pytest.mark.unit
    def test_bootstrap_log_level_non_dict_yaml_falls_back_to_info(self):
        """YAML that is not a mapping (e.g. a list) falls back to INFO."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False) as f:
            yaml.safe_dump(["not", "a", "dict"], f)
            temp_path = f.name

        try:
            assert get_bootstrap_log_level(temp_path) == "INFO"
        finally:
            Path(temp_path).unlink()

    @pytest.mark.unit
    def test_bootstrap_log_level_unreadable_file_falls_back_to_info(self, tmp_path):
        """File that cannot be read (permissions) falls back to INFO gracefully."""
        secret_file = tmp_path / "config.yml"
        secret_file.write_text("log_level: DEBUG\n")

        with patch.object(Path, "open", side_effect=OSError("Permission denied")):
            assert get_bootstrap_log_level(str(secret_file)) == "INFO"

    @pytest.mark.unit
    def test_bootstrap_log_level_integer_value_falls_back_to_info(self):
        """Non-string log_level (e.g. integer) falls back to INFO."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False) as f:
            yaml.safe_dump({"log_level": 10}, f)
            temp_path = f.name

        try:
            assert get_bootstrap_log_level(temp_path) == "INFO"
        finally:
            Path(temp_path).unlink()


class TestConfigValidation:
    """Additional validation tests for Config model."""

    @pytest.mark.unit
    def test_cron_schedule_required_when_not_run_once(self):
        """Test that cron_schedule is required when run_once is False."""
        with pytest.raises(ValidationError) as exc_info:
            Config.model_validate(
                {
                    "media_source": "tautulli",
                    "tautulli_url": "http://localhost:8181",
                    "tautulli_api_key": "test_key",
                    "run_once": False,
                    "cron_schedule": None,
                }
            )

        assert "cron_schedule is required" in str(exc_info.value)

    @pytest.mark.unit
    def test_cron_schedule_not_required_when_run_once(self):
        """Test that cron_schedule is optional when run_once is True."""
        config = Config.model_validate(
            {
                "media_source": "tautulli",
                "tautulli_url": "http://localhost:8181",
                "tautulli_api_key": "test_key",
                "run_once": True,
                "cron_schedule": None,
            }
        )
        assert config.run_once is True
        assert config.cron_schedule is None

    @pytest.mark.unit
    def test_days_back_validation_positive(self):
        """Test that days_back must be positive."""
        with pytest.raises(ValidationError) as exc_info:
            Config.model_validate(
                {
                    "media_source": "tautulli",
                    "tautulli_url": "http://localhost:8181",
                    "tautulli_api_key": "test_key",
                    "days_back": 0,
                    "run_once": True,
                }
            )

        assert "days_back" in str(exc_info.value)

    @pytest.mark.unit
    def test_initial_batch_size_validation_range(self):
        """Test that initial_batch_size is within valid range."""
        # Valid range
        config = Config.model_validate(
            {
                "media_source": "tautulli",
                "tautulli_url": "http://localhost:8181",
                "tautulli_api_key": "test_key",
                "initial_batch_size": 500,
                "run_once": True,
            }
        )
        assert config.initial_batch_size == 500

        # Too small
        with pytest.raises(ValidationError):
            Config.model_validate(
                {
                    "media_source": "tautulli",
                    "tautulli_url": "http://localhost:8181",
                    "tautulli_api_key": "test_key",
                    "initial_batch_size": 0,
                    "run_once": True,
                }
            )

        # Too large
        with pytest.raises(ValidationError):
            Config.model_validate(
                {
                    "media_source": "tautulli",
                    "tautulli_url": "http://localhost:8181",
                    "tautulli_api_key": "test_key",
                    "initial_batch_size": 10001,
                    "run_once": True,
                }
            )

    @pytest.mark.unit
    def test_unresolved_env_var_detection_in_required_fields(self):
        """Test detection of unresolved env vars in required fields."""
        with pytest.raises(ValidationError) as exc_info:
            Config.model_validate(
                {
                    "media_source": "tautulli",
                    "tautulli_url": "${UNSET_VAR}",
                    "tautulli_api_key": "test_key",
                    "run_once": True,
                }
            )

        error_msg = str(exc_info.value)
        assert "Unresolved environment variable" in error_msg
        assert "${UNSET_VAR}" in error_msg

    @pytest.mark.unit
    def test_default_values(self):
        """Test that default values are correctly applied."""
        config = Config.model_validate(
            {
                "media_source": "tautulli",
                "tautulli_url": "http://localhost:8181",
                "tautulli_api_key": "test_key",
                "run_once": True,
            }
        )
        assert config.days_back == 7
        assert config.media_server_url == "https://app.plex.tv"
        assert config.log_level == "INFO"
        assert config.discord_webhook_url is None
        assert config.media_server_id is None


class TestLoadConfig:
    """Tests for load_config function."""

    @pytest.mark.unit
    def test_load_valid_config_file(self):
        """Test loading a valid configuration file."""
        config_data = {
            "media_source": "tautulli",
            "tautulli_url": "http://localhost:8181",
            "tautulli_api_key": "test_api_key",
            "run_once": True,
            "days_back": 14,
        }

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False) as f:
            yaml.dump(config_data, f)
            temp_path = f.name

        try:
            config = load_config(temp_path)
            assert config.tautulli_url == "http://localhost:8181"
            assert config.days_back == 14
            assert config.run_once is True
        finally:
            Path(temp_path).unlink()

    @pytest.mark.unit
    def test_load_config_with_env_vars(self):
        """Test loading config with environment variable interpolation."""
        config_data = {
            "media_source": "tautulli",
            "tautulli_url": "${TEST_TAUTULLI_URL}",
            "tautulli_api_key": "${TEST_TAUTULLI_KEY}",
            "run_once": True,
        }

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False) as f:
            yaml.dump(config_data, f)
            temp_path = f.name

        try:
            with patch.dict(os.environ, {"TEST_TAUTULLI_URL": "http://env-url:8181", "TEST_TAUTULLI_KEY": "env-key"}):
                config = load_config(temp_path)
                assert config.tautulli_url == "http://env-url:8181"
                assert config.tautulli_api_key == "env-key"
        finally:
            Path(temp_path).unlink()

    @pytest.mark.unit
    def test_load_config_with_docker_secrets(self):
        """Test loading config with Docker secrets (file paths)."""
        # Create secret files
        with tempfile.TemporaryDirectory() as temp_dir:
            secret_file = Path(temp_dir) / "api_key_secret"
            secret_file.write_text("secret_from_file")

            config_data = {
                "media_source": "tautulli",
                "tautulli_url": "http://localhost:8181",
                "tautulli_api_key": "${API_KEY_FILE}",
                "run_once": True,
            }

            config_file = Path(temp_dir) / "config.yml"
            config_file.write_text(yaml.dump(config_data))

            with patch.dict(os.environ, {"API_KEY_FILE": str(secret_file)}):
                config = load_config(str(config_file))
                assert config.tautulli_api_key == "secret_from_file"

    @pytest.mark.unit
    def test_load_config_file_not_found(self):
        """Test that FileNotFoundError is raised for missing config."""
        with pytest.raises(FileNotFoundError):
            load_config("/nonexistent/config.yml")

    @pytest.mark.unit
    def test_load_config_invalid_yaml(self):
        """Test that invalid YAML raises an error."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False) as f:
            f.write("invalid: yaml: content: {{{}}")
            temp_path = f.name

        try:
            with pytest.raises(yaml.YAMLError):
                load_config(temp_path)
        finally:
            Path(temp_path).unlink()

    @pytest.mark.unit
    def test_load_config_validation_failure(self):
        """Test that invalid config data raises ValidationError."""
        config_data = {
            "media_source": "tautulli",
            "tautulli_url": "http://localhost:8181",
            # Missing required tautulli_api_key
            "run_once": True,
        }

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False) as f:
            yaml.dump(config_data, f)
            temp_path = f.name

        try:
            with pytest.raises(ValidationError):
                load_config(temp_path)
        finally:
            Path(temp_path).unlink()

    @pytest.mark.unit
    def test_load_config_fails_for_missing_required_secret_file(self):
        """Required fields pointing to missing secret files should fail fast."""
        config_data = {
            "media_source": "tautulli",
            "tautulli_url": "http://localhost:8181",
            "tautulli_api_key": "/nonexistent/path/to/secret",
            "run_once": True,
        }

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False) as f:
            yaml.dump(config_data, f)
            temp_path = f.name

        try:
            with pytest.raises(ValueError, match="does not exist or is not a regular file"):
                load_config(temp_path)
        finally:
            Path(temp_path).unlink()

    @pytest.mark.unit
    def test_load_config_fails_for_empty_required_secret_file(self):
        """Required fields pointing to empty secret files should fail fast."""
        with tempfile.TemporaryDirectory() as temp_dir:
            empty_secret = Path(temp_dir) / "empty_secret"
            empty_secret.write_text("\n")

            config_data = {
                "media_source": "tautulli",
                "tautulli_url": "http://localhost:8181",
                "tautulli_api_key": str(empty_secret),
                "run_once": True,
            }

            config_file = Path(temp_dir) / "config.yml"
            config_file.write_text(yaml.dump(config_data))

            with pytest.raises(ValueError, match="file is empty"):
                load_config(str(config_file))


class TestResolveValueOptionalSecretEdgeCases:
    """Tests for _resolve_value when optional (non-required) secret files have issues."""

    @pytest.mark.unit
    def test_empty_optional_secret_logs_warning_and_returns_path(self, tmp_path, caplog):
        """Empty file for an optional (non-required) field should warn and return original path."""
        empty_file = tmp_path / "empty_opt"
        empty_file.write_text("   \n")

        caplog.set_level("WARNING")
        result = _resolve_value(str(empty_file))  # no required_field
        # Should return the original path unchanged (not raise)
        assert result == str(empty_file)
        assert any("empty" in r.message for r in caplog.records)

    @pytest.mark.unit
    def test_os_error_on_optional_secret_logs_warning_and_returns_path(self, tmp_path, caplog):
        """OSError reading an optional field secret file should warn and return original path."""
        secret_file = tmp_path / "secret_opt"
        secret_file.write_text("value")

        with patch.object(Path, "read_text", side_effect=OSError("Permission denied")):
            caplog.set_level("WARNING")
            result = _resolve_value(str(secret_file))  # no required_field
            assert result == str(secret_file)
            assert any("I/O error" in r.message for r in caplog.records)

    @pytest.mark.unit
    def test_unicode_decode_error_in_secret_file_raises_value_error(self, tmp_path):
        """Binary (non-UTF-8) secret file should raise ValueError with helpful message."""
        binary_file = tmp_path / "binary_secret"
        binary_file.write_bytes(b"\xff\xfe\x00")

        with pytest.raises(ValueError, match="not valid text"):
            _resolve_value(str(binary_file))


class TestResolveValueSecretEdgeCases:
    """Tests for _resolve_value edge cases with secret files."""

    @pytest.mark.unit
    def test_oversized_secret_file_raises_value_error(self, tmp_path):
        """Secret file exceeding 10 KB should raise ValueError."""
        large_file = tmp_path / "large_secret"
        large_file.write_bytes(b"x" * (10 * 1024 + 1))  # 10241 bytes

        with pytest.raises(ValueError, match="too large"):
            _resolve_value(str(large_file))

    @pytest.mark.unit
    def test_os_error_on_required_field_raises_value_error(self, tmp_path):
        """OSError reading a required-field secret file should raise ValueError."""
        secret_file = tmp_path / "secret"
        secret_file.write_text("some-secret")

        with (
            patch.object(Path, "read_text", side_effect=OSError("Permission denied")),
            pytest.raises(ValueError, match="could not be read"),
        ):
            _resolve_value(str(secret_file), required_field="tautulli_api_key")

    @pytest.mark.unit
    def test_empty_required_field_secret_raises_value_error(self, tmp_path):
        """Empty secret file for a required field should raise ValueError."""
        empty_file = tmp_path / "empty_secret"
        empty_file.write_text("   \n  ")  # Only whitespace → stripped to ''

        with pytest.raises(ValueError, match="file is empty"):
            _resolve_value(str(empty_file), required_field="tautulli_api_key")


class TestLoadConfigEdgeCases:
    """Tests for load_config edge cases with degenerate YAML inputs."""

    @pytest.mark.unit
    def test_empty_yaml_file_raises_value_error(self, tmp_path):
        """Empty YAML file should raise ValueError (yaml.safe_load returns None)."""
        config_file = tmp_path / "empty.yml"
        config_file.write_text("")

        with pytest.raises(ValueError, match="empty"):
            load_config(str(config_file))

    @pytest.mark.unit
    def test_non_dict_yaml_root_raises_value_error(self, tmp_path):
        """YAML with a list (not mapping) at root should raise ValueError."""
        config_file = tmp_path / "list.yml"
        config_file.write_text(yaml.dump(["item1", "item2"]))

        with pytest.raises(ValueError, match="mapping"):
            load_config(str(config_file))


class TestExcludedMediaTypes:
    """Tests for the excluded_media_types field and its validators."""

    @pytest.mark.unit
    def test_defaults_to_empty_list(self):
        """Test that the field is empty by default, keeping behaviour unchanged."""
        config = Config(media_source="tautulli", tautulli_url="http://localhost:8181", tautulli_api_key="key")
        assert config.excluded_media_types == []

    @pytest.mark.unit
    def test_accepts_valid_types(self):
        """Test that known media types are accepted as a list."""
        config = Config(
            media_source="tautulli",
            tautulli_url="http://localhost:8181",
            tautulli_api_key="key",
            excluded_media_types=["track", "album"],
        )
        assert config.excluded_media_types == ["track", "album"]

    @pytest.mark.unit
    def test_normalises_case_and_whitespace(self):
        """Test that entries are lowercased and stripped."""
        config = Config(
            media_source="tautulli",
            tautulli_url="http://localhost:8181",
            tautulli_api_key="key",
            excluded_media_types=["  TRACK ", "Album"],
        )
        assert config.excluded_media_types == ["track", "album"]

    @pytest.mark.unit
    def test_deduplicates_entries(self):
        """Test that repeated types collapse to a single entry."""
        config = Config(
            media_source="tautulli",
            tautulli_url="http://localhost:8181",
            tautulli_api_key="key",
            excluded_media_types=["track", "TRACK"],
        )
        assert config.excluded_media_types == ["track"]

    @pytest.mark.unit
    def test_rejects_unknown_type(self):
        """Test that an unknown media type fails validation rather than being ignored."""
        with pytest.raises(ValidationError, match="excluded_media_types"):
            Config(
                media_source="tautulli",
                tautulli_url="http://localhost:8181",
                tautulli_api_key="key",
                excluded_media_types=["movie", "bogus"],
            )

    @pytest.mark.unit
    def test_accepts_comma_separated_string(self):
        """Test the env-var form, where ${VAR} interpolation yields a string."""
        config = Config(
            media_source="tautulli",
            tautulli_url="http://localhost:8181",
            tautulli_api_key="key",
            excluded_media_types=cast(list[str], "track, album"),
        )
        assert config.excluded_media_types == ["track", "album"]

    @pytest.mark.unit
    def test_empty_string_yields_empty_list(self):
        """Test that an empty env var does not produce a bogus entry."""
        config = Config(
            media_source="tautulli",
            tautulli_url="http://localhost:8181",
            tautulli_api_key="key",
            excluded_media_types=cast(list[str], ""),
        )
        assert config.excluded_media_types == []

    @pytest.mark.unit
    def test_logs_exclusions_at_startup(self, caplog):
        """Test that load_config reports the configured exclusions."""
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "config.yml"
            config_path.write_text(
                yaml.safe_dump(
                    {
                        "media_source": "tautulli",
                        "tautulli_url": "http://localhost:8181",
                        "tautulli_api_key": "key",
                        "excluded_media_types": ["track"],
                    }
                )
            )
            with caplog.at_level("INFO"):
                config = load_config(str(config_path))

        assert config.excluded_media_types == ["track"]
        assert "Excluding media types from the summary: track" in caplog.text


class TestSyncMissingConfigKeys:
    """Tests for reconciling an existing config.yml with the bundled template."""

    TEMPLATE = """# Tautulli instance URL
tautulli_url: ${TAUTULLI_URL}

# Tautulli API key
tautulli_api_key: ${TAUTULLI_API_KEY}

# HTTP health endpoint for container liveness probes
# Default: false
enable_healthcheck: ${ENABLE_HEALTHCHECK}

# Media types to exclude entirely
excluded_media_types: ${EXCLUDED_MEDIA_TYPES}

# A key whose value is a nested block, to prove indented lines are not
# mistaken for top-level keys.
retry:
  attempts: 3
"""

    def _write(self, tmp_path, config_text, template_text=None):
        config_file = tmp_path / "config.yml"
        template_file = tmp_path / "config.yml.default"
        config_file.write_text(config_text, encoding="utf-8")
        template_file.write_text(self.TEMPLATE if template_text is None else template_text, encoding="utf-8")
        return config_file, template_file

    @pytest.mark.unit
    def test_appends_only_missing_keys(self, tmp_path):
        """Keys absent from the user's file are added; existing ones are untouched."""
        config_file, template_file = self._write(
            tmp_path,
            "tautulli_url: ${TAUTULLI_URL}\ntautulli_api_key: ${TAUTULLI_API_KEY}\n",
        )

        added = sync_missing_config_keys(str(config_file), str(template_file))

        assert sorted(added) == ["enable_healthcheck", "excluded_media_types", "retry"]
        text = config_file.read_text(encoding="utf-8")
        assert "enable_healthcheck: ${ENABLE_HEALTHCHECK}" in text
        assert "excluded_media_types: ${EXCLUDED_MEDIA_TYPES}" in text
        # existing keys must not be duplicated
        assert text.count("tautulli_url:") == 1

    @pytest.mark.unit
    def test_reproduces_the_reported_failure(self, tmp_path):
        """
        A pre-v1.4.0 config plus ENABLE_HEALTHCHECK=true must end up enabling the
        endpoint — the exact scenario from the bug report, end to end.
        """
        config_file, template_file = self._write(
            tmp_path,
            "media_source: tautulli\ntautulli_url: ${TAUTULLI_URL}\ntautulli_api_key: ${TAUTULLI_API_KEY}\nrun_once: true\n",
        )

        with patch.dict(
            os.environ,
            {
                "TAUTULLI_URL": "http://tautulli:8181",
                "TAUTULLI_API_KEY": "key",
                "ENABLE_HEALTHCHECK": "true",
            },
        ):
            # before the fix this silently loaded enable_healthcheck=False
            assert load_config(str(config_file)).enable_healthcheck is False

            sync_missing_config_keys(str(config_file), str(template_file))

            assert load_config(str(config_file)).enable_healthcheck is True

    @pytest.mark.unit
    def test_config_predating_media_source_stops_with_actionable_guidance(self, tmp_path, monkeypatch):
        """
        The upgrade break: a config written before the source became pluggable has no
        media_source, and the sync only appends it as ${MEDIA_SOURCE}. Until the user
        picks one the run must stop, naming the choice rather than "field required".
        """
        monkeypatch.delenv("MEDIA_SOURCE", raising=False)
        template = self.TEMPLATE + "\n# Where recently added media is read from\nmedia_source: ${MEDIA_SOURCE}\n"
        config_file, template_file = self._write(
            tmp_path,
            "tautulli_url: ${TAUTULLI_URL}\ntautulli_api_key: ${TAUTULLI_API_KEY}\nrun_once: true\n",
            template,
        )
        env = {"TAUTULLI_URL": "http://tautulli:8181", "TAUTULLI_API_KEY": "key"}

        with patch.dict(os.environ, env):
            with pytest.raises(ValidationError, match="media_source is required and has no default"):
                load_config(str(config_file))

            assert "media_source" in sync_missing_config_keys(str(config_file), str(template_file))

            with pytest.raises(ValidationError, match="media_source is required and has no default"):
                load_config(str(config_file))

        with patch.dict(os.environ, {**env, "MEDIA_SOURCE": "tautulli"}):
            assert load_config(str(config_file)).media_source == "tautulli"

    @pytest.mark.unit
    def test_carries_the_documenting_comments(self, tmp_path):
        """An appended key keeps the comments that explain it."""
        config_file, template_file = self._write(tmp_path, "tautulli_url: ${TAUTULLI_URL}\n")

        sync_missing_config_keys(str(config_file), str(template_file))

        assert "# HTTP health endpoint for container liveness probes" in config_file.read_text(encoding="utf-8")

    @pytest.mark.unit
    def test_noop_when_nothing_is_missing(self, tmp_path):
        """An up-to-date config is left byte-for-byte alone."""
        config_file, template_file = self._write(tmp_path, self.TEMPLATE)
        before = config_file.read_text(encoding="utf-8")

        assert sync_missing_config_keys(str(config_file), str(template_file)) == []
        assert config_file.read_text(encoding="utf-8") == before

    STALE_HEALTH_COMMENTS = ["# Health endpoint (experimental)", "# Default: off"]
    UNTOUCHED_HEALTH_KEY = "enable_healthcheck: ${ENABLE_HEALTHCHECK}"

    @pytest.fixture
    def stale_health_comments_shipped(self, monkeypatch):
        fingerprint = comment_fingerprint("enable_healthcheck", self.STALE_HEALTH_COMMENTS)
        monkeypatch.setattr("src.config.SHIPPED_COMMENT_FINGERPRINTS", frozenset({fingerprint}))

    def _config_with_health_comments(self, comments, key_line=UNTOUCHED_HEALTH_KEY):
        block = "\n".join([*comments, key_line])
        return self.TEMPLATE.replace(
            "# HTTP health endpoint for container liveness probes\n# Default: false\n"
            "enable_healthcheck: ${ENABLE_HEALTHCHECK}",
            block,
        )

    @pytest.mark.unit
    def test_refreshes_comments_an_earlier_version_shipped(self, tmp_path, stale_health_comments_shipped, caplog):
        """An upgraded install must not keep describing a setting the way an old release did."""
        config_file, template_file = self._write(
            tmp_path, self._config_with_health_comments(self.STALE_HEALTH_COMMENTS)
        )

        with caplog.at_level(logging.INFO):
            assert sync_missing_config_keys(str(config_file), str(template_file)) == []

        assert config_file.read_text(encoding="utf-8") == self.TEMPLATE
        assert "Refreshed outdated comments" in caplog.text
        assert "enable_healthcheck" in caplog.text
        assert not list(tmp_path.glob("*.tmp"))

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("comments", "key_line"),
        [
            ([*STALE_HEALTH_COMMENTS, "# mine: asked by ops"], UNTOUCHED_HEALTH_KEY),
            (["# my own note"], UNTOUCHED_HEALTH_KEY),
            (STALE_HEALTH_COMMENTS, "enable_healthcheck: true"),
        ],
        ids=["shipped block the user added to", "user comment", "value the user changed"],
    )
    def test_leaves_alone_what_the_user_may_have_written(
        self, tmp_path, stale_health_comments_shipped, comments, key_line
    ):
        """Only a block that is byte for byte a shipped one, above an untouched key, is ours to rewrite."""
        text = self._config_with_health_comments(comments, key_line)
        config_file, template_file = self._write(tmp_path, text)

        sync_missing_config_keys(str(config_file), str(template_file))

        assert config_file.read_text(encoding="utf-8") == text

    @pytest.mark.unit
    def test_refreshes_the_first_key_under_the_upgrade_header(self, tmp_path, stale_health_comments_shipped):
        """The header is written flush against the first appended key and must survive its refresh."""
        old_template = self._config_with_health_comments(self.STALE_HEALTH_COMMENTS)
        config_file, old_template_file = self._write(tmp_path, "tautulli_url: ${TAUTULLI_URL}\n", old_template)
        sync_missing_config_keys(str(config_file), str(old_template_file))
        upgraded_by_old_version = config_file.read_text(encoding="utf-8")
        assert "# Default: off" in upgraded_by_old_version

        old_template_file.write_text(self.TEMPLATE, encoding="utf-8")
        sync_missing_config_keys(str(config_file), str(old_template_file))

        expected = upgraded_by_old_version.replace(
            "\n".join(self.STALE_HEALTH_COMMENTS),
            "# HTTP health endpoint for container liveness probes\n# Default: false",
        )
        assert config_file.read_text(encoding="utf-8") == expected
        assert "# Added automatically on upgrade" in expected

    @pytest.mark.unit
    def test_refresh_failure_keeps_the_file_and_still_appends(self, tmp_path, stale_health_comments_shipped):
        """The refresh is cosmetic; the append that follows is what makes settings reachable."""
        text = "tautulli_url: ${TAUTULLI_URL}\n\n" + "\n".join(
            [*self.STALE_HEALTH_COMMENTS, "enable_healthcheck: ${ENABLE_HEALTHCHECK}\n"]
        )
        config_file, template_file = self._write(tmp_path, text)

        with patch("src.config.Path.replace", side_effect=OSError("busy")):
            added = sync_missing_config_keys(str(config_file), str(template_file))

        assert "excluded_media_types" in added
        assert config_file.read_text(encoding="utf-8").startswith(text)
        assert not list(tmp_path.glob("*.tmp"))

    OLD_BANNERS = "# Old file banner\n" "# two fields are required\n" "\n" "# --- REQUIRED ---\n" "\n"
    NEW_BANNERS = "# New file banner\n" "\n" "# --- Tautulli (Plex only) ---\n" "# in maintenance\n" "\n"

    def _ship_old_banners(self, monkeypatch):
        monkeypatch.setattr(
            "src.config.SHIPPED_COMMENT_FINGERPRINTS",
            frozenset(
                {
                    comment_fingerprint("file-header", ["# Old file banner", "# two fields are required"]),
                    comment_fingerprint("preamble:tautulli_url", ["", "# --- REQUIRED ---", ""]),
                }
            ),
        )

    @pytest.mark.unit
    def test_refreshes_the_file_banner_and_section_banners(self, tmp_path, monkeypatch):
        """They are not attached to a key, yet an upgraded install must not keep the old ones either."""
        self._ship_old_banners(monkeypatch)
        config_file, template_file = self._write(
            tmp_path, self.OLD_BANNERS + self.TEMPLATE, self.NEW_BANNERS + self.TEMPLATE
        )

        sync_missing_config_keys(str(config_file), str(template_file))

        assert config_file.read_text(encoding="utf-8") == self.NEW_BANNERS + self.TEMPLATE

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "banners",
        [
            "# Old file banner\n# two fields are required\n# and my own line\n\n# --- REQUIRED ---\n# mine too\n\n",
            "# My notes on this server\n\n# my section\n\n",
            "\n",
        ],
        ids=["shipped banners the user added to", "user banners", "blank gap"],
    )
    def test_leaves_alone_banners_the_user_may_have_written(self, tmp_path, monkeypatch, banners):
        """A blank gap counts: filling it would plant banners among keys appended in another order."""
        self._ship_old_banners(monkeypatch)
        config_file, template_file = self._write(tmp_path, banners + self.TEMPLATE, self.NEW_BANNERS + self.TEMPLATE)

        sync_missing_config_keys(str(config_file), str(template_file))

        assert config_file.read_text(encoding="utf-8") == banners + self.TEMPLATE

    RETIRED_COMMENTS = ["# Plex URL", "# Default: https://app.plex.tv"]

    def _config_with_retired_key(self, comments, key_line):
        return self.TEMPLATE + "\n" + "\n".join([*comments, key_line]) + "\n\n# kept\nother: 1\n"

    @pytest.mark.unit
    def test_removes_a_key_this_version_no_longer_reads(self, tmp_path, monkeypatch, caplog):
        """Left in place, it reads as a setting that still does something."""
        monkeypatch.setattr(
            "src.config.SHIPPED_COMMENT_FINGERPRINTS",
            frozenset({comment_fingerprint("plex_url", self.RETIRED_COMMENTS)}),
        )
        config_file, template_file = self._write(
            tmp_path, self._config_with_retired_key(self.RETIRED_COMMENTS, "plex_url: ${PLEX_URL}")
        )

        with caplog.at_level(logging.INFO):
            sync_missing_config_keys(str(config_file), str(template_file))

        assert config_file.read_text(encoding="utf-8") == self.TEMPLATE + "\n# kept\nother: 1\n"
        assert "no longer reads" in caplog.text
        assert "plex_url" in caplog.text

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("comments", "key_line"),
        [
            (RETIRED_COMMENTS, "plex_url: http://plex:32400"),
            ([*RETIRED_COMMENTS, "# mine"], "plex_url: ${PLEX_URL}"),
            (RETIRED_COMMENTS, "unknown_to_any_version: ${UNKNOWN_TO_ANY_VERSION}"),
        ],
        ids=["value the user set", "comment the user added", "key no version shipped"],
    )
    def test_keeps_an_unread_key_the_user_touched(self, tmp_path, monkeypatch, comments, key_line):
        monkeypatch.setattr(
            "src.config.SHIPPED_COMMENT_FINGERPRINTS",
            frozenset({comment_fingerprint("plex_url", self.RETIRED_COMMENTS)}),
        )
        text = self._config_with_retired_key(comments, key_line)
        config_file, template_file = self._write(tmp_path, text)

        sync_missing_config_keys(str(config_file), str(template_file))

        assert config_file.read_text(encoding="utf-8") == text

    @pytest.mark.unit
    def test_second_run_changes_nothing(self, tmp_path):
        """What one start appends or rewrites must not be rewritten again by the next."""
        config_file = tmp_path / "config.yml"
        config_file.write_text("tautulli_url: ${TAUTULLI_URL}\n", encoding="utf-8")
        template = str(REPO_ROOT / "configs" / "config.yml")

        sync_missing_config_keys(str(config_file), template)
        after_first_run = config_file.read_text(encoding="utf-8")

        assert sync_missing_config_keys(str(config_file), template) == []
        assert config_file.read_text(encoding="utf-8") == after_first_run

    @pytest.mark.unit
    def test_refreshes_the_stale_comments_of_a_real_upgraded_install(self, tmp_path):
        """The wording reported on an install upgraded since before Tracearr support."""
        stale = (
            "# Where recently added media is read from: tautulli (default) or tracearr\n"
            "media_source: ${MEDIA_SOURCE}\n"
            "\n"
            "# Plex server URL for generating clickable media links\n"
            "# Default: https://app.plex.tv\n"
            "media_server_url: ${MEDIA_SERVER_URL}\n"
            "\n"
            "# Plex server machine identifier\n"
            "# Default: Auto-detected via Tautulli\n"
            "media_server_id: ${MEDIA_SERVER_ID}\n"
            "\n"
            "# Plex server URL for generating clickable media links\n"
            "# Default: https://app.plex.tv\n"
            "plex_url: ${PLEX_URL}\n"
        )
        config_file = tmp_path / "config.yml"
        config_file.write_text(stale, encoding="utf-8")

        sync_missing_config_keys(str(config_file), str(REPO_ROOT / "configs" / "config.yml"))

        text = config_file.read_text(encoding="utf-8")
        for outdated in ("tautulli (default)", "Plex server URL", "Auto-detected via Tautulli", "plex_url"):
            assert outdated not in text
        blocks = _extract_key_blocks((REPO_ROOT / "configs" / "config.yml").read_text(encoding="utf-8"))
        for key in ("media_source", "media_server_url", "media_server_id"):
            assert blocks[key] in text

    @pytest.mark.unit
    def test_noop_when_template_absent(self, tmp_path):
        """Outside the image there is no template; this must not be an error."""
        config_file = tmp_path / "config.yml"
        config_file.write_text("tautulli_url: x\n", encoding="utf-8")

        assert sync_missing_config_keys(str(config_file), str(tmp_path / "absent.yml")) == []

    @pytest.mark.unit
    def test_noop_when_config_absent(self, tmp_path):
        """A fresh install is seeded by the entrypoint, not by this function."""
        template_file = tmp_path / "config.yml.default"
        template_file.write_text(self.TEMPLATE, encoding="utf-8")

        assert sync_missing_config_keys(str(tmp_path / "absent.yml"), str(template_file)) == []

    @pytest.mark.unit
    def test_handles_missing_trailing_newline(self, tmp_path):
        """A config not ending in a newline must not have a key glued onto its last line."""
        config_file, template_file = self._write(tmp_path, "tautulli_url: ${TAUTULLI_URL}")

        sync_missing_config_keys(str(config_file), str(template_file))

        assert "tautulli_url: ${TAUTULLI_URL}\n" in config_file.read_text(encoding="utf-8")

    @pytest.mark.unit
    def test_read_only_config_warns_and_continues(self, tmp_path, caplog):
        """An unwritable config must warn with the missing keys, not crash startup."""
        config_file, template_file = self._write(tmp_path, "tautulli_url: ${TAUTULLI_URL}\n")

        real_open = Path.open

        def deny_append(self, mode="r", *args, **kwargs):
            # Only the write-back is denied; reads must still work so the function
            # reaches the append and reports the keys it could not add.
            if "a" in mode:
                raise OSError("read-only file system")
            return real_open(self, mode, *args, **kwargs)

        with patch("pathlib.Path.open", deny_append), caplog.at_level("WARNING"):
            assert sync_missing_config_keys(str(config_file), str(template_file)) == []

        assert "could not be added automatically" in caplog.text
        assert "enable_healthcheck" in caplog.text

    @pytest.mark.unit
    def test_unreadable_files_warn_and_continue(self, tmp_path, caplog):
        """If the config or template cannot be read, startup must proceed regardless."""
        config_file, template_file = self._write(tmp_path, "tautulli_url: ${TAUTULLI_URL}\n")

        with patch("pathlib.Path.read_text", side_effect=OSError("I/O error")), caplog.at_level("WARNING"):
            assert sync_missing_config_keys(str(config_file), str(template_file)) == []

        assert "Could not compare config with the bundled template" in caplog.text

    @pytest.mark.unit
    def test_nested_values_are_not_treated_as_keys(self, tmp_path):
        """Indented lines belong to their parent key and must not become keys of their own."""
        config_file, template_file = self._write(tmp_path, "tautulli_url: ${TAUTULLI_URL}\n")

        added = sync_missing_config_keys(str(config_file), str(template_file))

        assert "attempts" not in added
        assert "retry" in added
        text = config_file.read_text(encoding="utf-8")
        # the nested value is not carried over on its own
        assert "\nattempts:" not in text


class TestMediaSourceSelection:
    """Tests for which credentials a given media source requires."""

    @pytest.mark.unit
    def test_omitting_the_source_is_an_error(self):
        """There is no default: the source is an explicit choice."""
        with pytest.raises(ValidationError, match="media_source is required and has no default"):
            Config(tautulli_url="http://tautulli:8181", tautulli_api_key="key")

    @pytest.mark.unit
    @pytest.mark.parametrize("blank", ["", "   ", None])
    def test_a_blank_source_is_an_error(self, blank):
        """A key left empty is as unchosen as a missing one."""
        with pytest.raises(ValidationError, match="media_source is required and has no default"):
            Config(tautulli_url="http://tautulli:8181", tautulli_api_key="key", media_source=blank)

    @pytest.mark.unit
    def test_an_unresolved_source_reference_is_an_error(self):
        """An unset ${MEDIA_SOURCE} must name the real problem, not the enum."""
        with pytest.raises(ValidationError, match="media_source is required and has no default"):
            Config(
                tautulli_url="http://tautulli:8181",
                tautulli_api_key="key",
                media_source="${MEDIA_SOURCE}",
            )

    @pytest.mark.unit
    def test_tautulli_remains_selectable(self):
        """Choosing the former default explicitly still works."""
        config = Config(tautulli_url="http://tautulli:8181", tautulli_api_key="key", media_source="tautulli")

        assert config.media_source == "tautulli"

    @pytest.mark.unit
    def test_rejects_an_unknown_source(self):
        """A typo must fail at startup, not silently read from nowhere."""
        with pytest.raises(ValidationError, match="media_source must be one of"):
            Config(tautulli_url="http://tautulli:8181", tautulli_api_key="key", media_source="plex")

    @pytest.mark.unit
    def test_normalises_case(self):
        """Accept the value however it was typed."""
        config = Config(tracearr_url="http://tracearr:3000", tracearr_api_key="k", media_source="  TraceArr ")

        assert config.media_source == "tracearr"

    @pytest.mark.unit
    def test_tautulli_credentials_are_required_for_tautulli(self):
        """The selected source must actually be configured."""
        with pytest.raises(ValidationError, match="tautulli_api_key is required"):
            Config(media_source="tautulli", tautulli_url="http://tautulli:8181")

    @pytest.mark.unit
    def test_tracearr_credentials_are_required_for_tracearr(self):
        """Switching source switches which fields are mandatory."""
        with pytest.raises(ValidationError, match="tracearr_api_key is required"):
            Config(media_source="tracearr", tracearr_url="http://tracearr:3000")

    @pytest.mark.unit
    def test_tautulli_fields_are_not_required_for_tracearr(self):
        """A Tracearr-only install should not have to invent Tautulli credentials."""
        config = Config(media_source="tracearr", tracearr_url="http://tracearr:3000", tracearr_api_key="k")

        assert config.tautulli_url == ""

    @pytest.mark.unit
    def test_unresolved_reference_in_the_unselected_source_is_tolerated(self):
        """
        REQUIRED_FIELDS covers both sources, so ${TRACEARR_URL} survives expansion for a
        Tautulli user. That must not fail the run.
        """
        config = Config(
            media_source="tautulli",
            tautulli_url="http://tautulli:8181",
            tautulli_api_key="key",
            tracearr_url="${TRACEARR_URL}",
        )

        assert config.media_source == "tautulli"

    @pytest.mark.unit
    def test_unresolved_reference_in_the_selected_source_is_an_error(self):
        """An unset variable for the source actually in use must be reported."""
        with pytest.raises(ValidationError, match="Unresolved environment variable"):
            Config(media_source="tracearr", tracearr_url="${TRACEARR_URL}", tracearr_api_key="k")


class TestIncludePlayStats:
    """Tests for the play stats flag and the source it depends on."""

    @staticmethod
    def _config(**overrides):
        base = {
            "media_source": "tracearr",
            "tracearr_url": "http://tracearr:3000",
            "tracearr_api_key": "trr_pub_x",
            "run_once": True,
        }
        base.update(overrides)
        return Config.model_validate(base)

    @pytest.mark.unit
    def test_the_section_is_off_by_default(self):
        """An existing install should see no change until it opts in."""
        assert self._config().include_play_stats is False

    @pytest.mark.unit
    def test_tracearr_enables_it_without_complaint(self, caplog):
        """The supported source should produce no warning."""
        with caplog.at_level(logging.WARNING):
            config = self._config(include_play_stats=True)

        assert config.include_play_stats is True
        assert "play stats" not in caplog.text

    @pytest.mark.unit
    def test_another_source_warns_instead_of_failing(self, caplog):
        """
        Only Tracearr reports watch history, but refusing to start over an optional
        section would be a harsh way to learn that.
        """
        with caplog.at_level(logging.WARNING):
            config = Config.model_validate(
                {
                    "media_source": "tautulli",
                    "tautulli_url": "http://tautulli:8181",
                    "tautulli_api_key": "secret",
                    "run_once": True,
                    "include_play_stats": True,
                }
            )

        assert config.include_play_stats is True
        assert "reports no watch history" in caplog.text

    @pytest.mark.unit
    def test_loading_announces_the_section(self, caplog):
        """The startup log should say the digest will carry play stats."""
        config_data = {
            "media_source": "tracearr",
            "tracearr_url": "http://tracearr:3000",
            "tracearr_api_key": "trr_pub_x",
            "run_once": True,
            "include_play_stats": True,
        }

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False) as handle:
            yaml.dump(config_data, handle)
            temp_path = handle.name

        try:
            with caplog.at_level(logging.INFO):
                config = load_config(temp_path)
        finally:
            Path(temp_path).unlink()

        assert config.include_play_stats is True
        assert "Play stats section enabled" in caplog.text


class TestMediaServerType:
    """media_server_type names the server the links point at."""

    @staticmethod
    def _config(**kwargs):
        return Config(media_source="tracearr", tracearr_url="http://tracearr:3000", tracearr_api_key="k", **kwargs)

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            (None, "plex"),
            ("https://app.plex.tv", "plex"),
            ("http://10.0.0.2:32400", "plex"),
            ("plex.example.com", "plex"),
            ("http://jellyfin:8096", "jellyfin"),
            ("https://media.example.com/jellyfin", "jellyfin"),
            ("http://emby:8096", "emby"),
            ("http://jellyfin:32400", "jellyfin"),
            ("http://10.0.0.2:8096", "jellyfin"),
            ("http://plex-and-emby.example.com", "jellyfin"),
            ("http://plex2.example.com", "plex"),
            ("http://complex.lan:8096", "jellyfin"),
            ("https://media.simplex.net", "jellyfin"),
            ("http://10.0.0.2:not-a-port", "jellyfin"),
        ],
    )
    def test_is_read_from_the_url_when_not_set(self, url, expected):
        """So that the defaults agree: the untouched URL is Plex's, and so is the type."""
        kwargs = {} if url is None else {"media_server_url": url}
        assert self._config(**kwargs).media_server_type == expected

    @pytest.mark.unit
    @pytest.mark.parametrize("url", ["https://app.plex.tv", "http://emby:8096", "http://10.0.0.2:8096"])
    def test_explicit_type_is_kept_whatever_the_url(self, url, caplog):
        with caplog.at_level(logging.WARNING):
            config = self._config(media_server_url=url, media_server_type="jellyfin")

        assert config.media_server_type == "jellyfin"
        assert "media_server_type is not set" not in caplog.text

    @pytest.mark.unit
    def test_is_normalised(self):
        """Case and stray spaces are forgiven, as for media_source."""
        assert self._config(media_server_type=" Plex ").media_server_type == "plex"

    @pytest.mark.unit
    def test_unknown_type_is_rejected(self):
        """A typo would otherwise silently keep the wrong server's copies."""
        with pytest.raises(ValidationError, match="media_server_type must be one of"):
            self._config(media_server_type="kodi")

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("kwargs", "warns"),
        [
            ({}, False),
            ({"media_server_url": "http://10.0.0.2:32400"}, False),
            ({"media_server_url": "http://emby:8096"}, False),
            ({"media_server_url": "http://jellyfin:8096"}, False),
            ({"media_server_url": "http://10.0.0.2:8096"}, True),
            ({"media_server_url": "http://10.0.0.2:8096", "media_server_type": "emby"}, False),
        ],
    )
    def test_warns_only_when_the_url_does_not_tell_the_type(self, caplog, kwargs, warns):
        """An Emby server reached by IP would otherwise lose its shared-title links silently."""
        with caplog.at_level(logging.WARNING):
            self._config(**kwargs)

        assert ("media_server_type is not set" in caplog.text) is warns

    @pytest.mark.unit
    def test_tautulli_install_is_not_warned(self, caplog):
        """The type only picks between Tracearr servers; Tautulli is Plex only."""
        with caplog.at_level(logging.WARNING):
            Config(
                media_source="tautulli",
                tautulli_url="http://tautulli:8181",
                tautulli_api_key="k",
                media_server_url="http://10.0.0.2:8096",
            )

        assert "media_server_type is not set" not in caplog.text


class TestSettingsStayInStep:
    """Every setting is wired and documented in each file a user configures it from."""

    FIELDS = sorted(Config.model_fields)

    @staticmethod
    def _read(name):
        return (REPO_ROOT / name).read_text(encoding="utf-8")

    @pytest.mark.unit
    def test_template_wires_every_field_to_its_environment_variable(self):
        blocks = _extract_key_blocks(self._read("configs/config.yml"))

        assert {key: block.split("\n")[-1] for key, block in blocks.items()} == {
            field: f"{field}: ${{{field.upper()}}}" for field in self.FIELDS
        }

    @pytest.mark.unit
    def test_env_example_lists_every_variable(self):
        listed = re.findall(r"^(?:# )?([A-Z_]+)=", self._read(".env.example"), re.MULTILINE)

        assert sorted(set(listed) - {"TZ"}) == sorted(field.upper() for field in self.FIELDS)

    @pytest.mark.unit
    def test_unraid_template_defines_every_variable(self):
        targets = re.findall(r'Target="([A-Z_]+)"', self._read("my-digestarr.xml"))

        assert sorted(set(targets) - {"TZ", "PUID", "PGID"}) == sorted(field.upper() for field in self.FIELDS)

    @pytest.mark.unit
    def test_reference_tables_cover_every_field(self):
        reference = self._read("CONFIGURATION.md")

        for field in self.FIELDS:
            assert re.search(
                rf"^\| \**`{field}`\** ", reference, re.MULTILINE
            ), f"{field} missing from the fields table"
            assert f"| `{field.upper()}`" in reference, f"{field.upper()} missing from the variable mapping"

    @pytest.mark.unit
    def test_template_comments_are_recorded_as_shipped(self):
        """
        An install only gets its stale comments refreshed when the text it holds is
        known to have shipped, so every wording has to be recorded before it is replaced.
        """
        lines = self._read("configs/config.yml").split("\n")
        missing = {
            name: fingerprint
            for name, start, end in comment_regions(lines)
            if (fingerprint := comment_fingerprint(name, lines[start:end])) not in SHIPPED_COMMENT_FINGERPRINTS
        }

        assert not missing, f"add to SHIPPED_COMMENT_FINGERPRINTS in src/config_template_history.py: {missing}"
