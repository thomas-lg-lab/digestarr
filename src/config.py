"""Configuration module for loading and validating application settings from YAML."""

import hashlib
import logging
import os
import re
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TypedDict, cast
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from config_template_history import SHIPPED_COMMENT_FINGERPRINTS

# Type definitions for configuration


class ConfigInput(TypedDict, total=False):
    media_source: str
    tracearr_url: str
    tracearr_api_key: str
    tautulli_url: str
    tautulli_api_key: str
    days_back: int
    cron_schedule: str | None
    discord_webhook_url: str | None
    media_server_url: str
    media_server_id: str | None
    media_server_type: str
    tracearr_server_id: str | None
    run_once: bool
    log_level: str
    initial_batch_size: int | None
    excluded_media_types: list[str]
    include_play_stats: bool
    enable_healthcheck: bool
    health_host: str
    health_port: int


logger = logging.getLogger(__name__)

# Constants
ENV_VAR_PATTERN = re.compile(r"\$\{[^}]+\}")
# Fields whose blank or unresolved value must survive expansion so that validation can
# report it. Credentials are the superset of both sources; _REQUIRED_BY_SOURCE narrows
# them to the selected one, while media_source itself is always required.
REQUIRED_FIELDS = {"media_source", "tautulli_url", "tautulli_api_key", "tracearr_url", "tracearr_api_key"}
MEDIA_SOURCE_TAUTULLI = "tautulli"
MEDIA_SOURCE_TRACEARR = "tracearr"
_VALID_MEDIA_SOURCES = [MEDIA_SOURCE_TAUTULLI, MEDIA_SOURCE_TRACEARR]
_VALID_MEDIA_SERVER_TYPES = ["plex", "jellyfin", "emby"]
_PLEX_DEFAULT_PORT = 32400
_REQUIRED_BY_SOURCE = {
    MEDIA_SOURCE_TAUTULLI: {"tautulli_url", "tautulli_api_key"},
    MEDIA_SOURCE_TRACEARR: {"tracearr_url", "tracearr_api_key"},
}
MEDIA_SOURCE_REQUIRED_MESSAGE = (
    f"media_source is required and has no default: set it to one of {_VALID_MEDIA_SOURCES} in "
    "config.yml, or through the MEDIA_SOURCE environment variable. "
    f"'{MEDIA_SOURCE_TRACEARR}' is recommended and covers Plex, Jellyfin and Emby; "
    f"'{MEDIA_SOURCE_TAUTULLI}' is Plex-only and is what installs upgrading from an earlier "
    "version were running."
)
DEFAULT_CONFIG_PATH = "/app/configs/config.yml"
# Template baked into the image by the Dockerfile; the source of truth for which
# keys a given version understands.
DEFAULT_CONFIG_TEMPLATE_PATH = "/app/config.yml.default"
TOP_LEVEL_KEY_PATTERN = re.compile(r"^([a-z_][a-z0-9_]*):", re.MULTILINE)
_UPGRADE_HEADER = (
    "# ---------------------------------------------------------------------------\n"
    "# Added automatically on upgrade: settings this version understands that were\n"
    "# missing from your config. Edit or remove them as you would any other field.\n"
    "# ---------------------------------------------------------------------------\n"
)

type ConfigScalar = str | int | float | bool | None
type ConfigValue = ConfigScalar | list["ConfigValue"] | dict[str, "ConfigValue"]

_VALID_LOG_LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]

# Media types Tautulli reports and that the summary knows how to render.
# Kept in sync with the formatting branches in app._format_display_title and
# discord_client.DiscordNotifier._group_items_by_type.
_VALID_MEDIA_TYPES = ["movie", "show", "season", "episode", "album", "track"]


def _validate_log_level_str(v: str) -> str:
    """
    Validate and normalise a log level string.

    Args:
        v: Raw log level string

    Returns:
        Uppercased, validated log level string

    Raises:
        ValueError: If the value is not a recognised Python logging level
    """
    v_upper = v.upper()
    if v_upper not in _VALID_LOG_LEVELS:
        raise ValueError(f"log_level must be one of {_VALID_LOG_LEVELS}, got '{v}'")
    return v_upper


def _is_env_var_reference(value: str) -> bool:
    """
    Check if a string value is an environment variable reference.

    Args:
        value: String to check

    Returns:
        True if value matches ${VAR} pattern, False otherwise
    """
    return isinstance(value, str) and bool(ENV_VAR_PATTERN.search(value))


def _is_secret_file_path(value: str) -> bool:
    """
    Return True if a string value should be treated as a secret-file path.

    POSIX absolute paths (``/run/secrets/...``) are the Docker secrets contract and
    are honoured on every platform. ``Path.is_absolute()`` additionally accepts
    drive-absolute paths on Windows hosts, so the same config works
    in a native Windows checkout; on POSIX such strings stay literal values.
    """
    return value.startswith("/") or Path(value).is_absolute()


def _resolve_value(value: ConfigValue, required_field: str | None = None) -> ConfigValue:
    """
    Resolve a configuration value, reading from file if it's a file path.

    If the value is a string holding an absolute path (POSIX ``/...`` as used by
    Docker secrets, or a drive-absolute path on Windows hosts), attempts to read it
    as a file. Relative paths and other strings are returned unchanged.

    Args:
        value: The value to resolve (can be any type)
        required_field: Required field name for strict secret-file validation

    Returns:
        The resolved value - file contents if applicable, otherwise original value

    Raises:
        ValueError: If secret file exceeds size limit or contains invalid data

    Examples:
        "/run/secrets/api_key" -> reads and returns file content
        "my-api-key" -> returns "my-api-key" as-is
        123 -> returns 123 as-is
    """
    max_secret_size = 10 * 1024  # 10KB max for secret files

    if isinstance(value, str) and _is_secret_file_path(value):
        file_path = Path(value)
        if file_path.exists() and file_path.is_file():
            try:
                # Check file size before reading
                file_size = file_path.stat().st_size
                if file_size > max_secret_size:
                    logger.error(
                        "Secret file %s exceeds maximum size (%d bytes > %d bytes). "
                        "This may not be a valid secret file.",
                        value,
                        file_size,
                        max_secret_size,
                    )
                    raise ValueError(f"Secret file {value} too large: {file_size} bytes")

                content = file_path.read_text(encoding="utf-8").strip()

                # Validate content is reasonable (printable ASCII or UTF-8)
                if not content:
                    if required_field:
                        raise ValueError(
                            f"Required field '{required_field}' references secret file '{value}', "
                            "but the file is empty."
                        )
                    logger.warning("Secret file %s is empty", value)
                    return value

                logger.debug("Successfully read secret from file: %s", value)
                return content
            except OSError as e:
                if required_field:
                    raise ValueError(
                        f"Required field '{required_field}' references secret file '{value}', "
                        f"but it could not be read: {e}"
                    ) from e
                logger.warning("I/O error reading file %s: %s", value, e)
                return value
            except UnicodeDecodeError as e:
                logger.error("Secret file %s contains invalid UTF-8 data: %s", value, e)
                raise ValueError(f"Secret file {value} is not valid text") from None
        else:
            if required_field:
                raise ValueError(
                    f"Required field '{required_field}' references secret file '{value}', "
                    "but the file does not exist or is not a regular file."
                )
            logger.debug("Path %s does not exist, treating as literal value", value)
            return value
    elif isinstance(value, dict):
        return {k: _resolve_value(v) for k, v in value.items()}
    elif isinstance(value, list):
        return [_resolve_value(item) for item in value]

    return value


def _expand_env_vars(data: Mapping[str, ConfigValue]) -> dict[str, ConfigValue]:
    """
    Recursively expand environment variables in dictionary values.

    Supports ${VAR} syntax for environment variable substitution.
    After expansion, also resolves any file paths (for secret files).

    For optional fields:
    - Undefined env vars: Silently omitted (Pydantic defaults apply)
    - Empty env vars: Omitted too, with a DEBUG line. Templates that define every
      variable (Unraid) leave the unused ones blank, so this is not a mistake.
    For required fields: Undefined/empty env vars are kept and caught by validation.

    Args:
        data: Dictionary with potential ${VAR} references

    Returns:
        Dictionary with all environment variables expanded and files resolved
    """
    expanded: dict[str, ConfigValue] = {}
    for key, value in data.items():
        if isinstance(value, str):
            is_env_var_ref = _is_env_var_reference(value)
            expanded_value = os.path.expandvars(value)

            # Check if there are still unresolved env vars after expansion (undefined)
            if ENV_VAR_PATTERN.search(expanded_value):
                if key in REQUIRED_FIELDS:
                    expanded[key] = expanded_value
                # For optional fields, silently omit (expected behavior)
            # Check if env var expanded to empty string (defined but empty)
            elif is_env_var_ref and expanded_value == "":
                if key in REQUIRED_FIELDS:
                    expanded[key] = expanded_value
                else:
                    logger.debug(
                        "Environment variable for field '%s' is defined but empty. Using default value instead.",
                        key,
                    )
            else:
                required_field = key if key in REQUIRED_FIELDS else None
                expanded[key] = _resolve_value(expanded_value, required_field=required_field)
        elif isinstance(value, dict):
            expanded[key] = _expand_env_vars(value)
        elif isinstance(value, list):
            expanded_list: list[ConfigValue] = []
            for item in value:
                if isinstance(item, str):
                    expanded_item: ConfigValue = os.path.expandvars(item)
                else:
                    expanded_item = item
                expanded_list.append(_resolve_value(expanded_item))
            expanded[key] = expanded_list
        else:
            expanded[key] = value

    return expanded


def _media_server_type_from_url(url: str) -> str | None:
    """
    Name the server a URL plainly belongs to, or None when it could be any of them.

    A server named in the host or path settles it (app.plex.tv, http://jellyfin:8096,
    https://example.com/emby), as a word of its own: complex.lan names no server.
    Failing that, only Plex has a port of its own: Jellyfin and Emby both listen on 8096.
    """
    try:
        parts = urlsplit(url if "://" in url else f"//{url}")
        port = parts.port
    except ValueError:
        return None

    words = set(re.split(r"[^a-z]+", f"{parts.hostname or ''}{parts.path}".lower()))
    named = [server_type for server_type in _VALID_MEDIA_SERVER_TYPES if server_type in words]
    if len(named) == 1:
        return named[0]
    if not named and port == _PLEX_DEFAULT_PORT:
        return "plex"
    return None


class Config(BaseModel):
    """
    Application configuration with validation.

    All configuration values are loaded from config.yml with support for:
    - Static values in YAML
    - Environment variable interpolation: ${VAR_NAME}
    - Docker secrets: ${VAR} where VAR points to a file path
    """

    # Media source selection
    media_source: str = Field(
        ...,
        description=f"Where recently added media is read from ({', '.join(_VALID_MEDIA_SOURCES)})",
    )

    # Tracearr Configuration (required when media_source is tracearr)
    tracearr_url: str = Field("", description="Full URL to the Tracearr instance (e.g. http://tracearr:3000)")
    tracearr_api_key: str = Field("", description="Tracearr public API token (trr_pub_...)")

    # Tautulli Configuration (required when media_source is tautulli)
    tautulli_url: str = Field("", description="Full URL to Tautulli instance (e.g., http://localhost:8181)")
    tautulli_api_key: str = Field("", description="Tautulli API key for authentication")

    # Core Settings (Optional with defaults)
    days_back: int = Field(default=7, description="Number of days to look back for media releases (default: 7)", ge=1)

    # Scheduling (Optional with defaults)
    cron_schedule: str | None = Field(
        default="0 16 * * SUN",
        description="CRON expression for scheduled execution (default: '0 16 * * SUN' - weekly Sunday 4pm)",
    )

    # Discord Configuration (Optional)
    discord_webhook_url: str | None = Field(None, description="Discord webhook URL for notifications")

    # Media server links (Optional)
    media_server_url: str = Field(
        "https://app.plex.tv",
        description="Media server URL used to build deep links (Plex, Jellyfin or Emby)",
    )
    media_server_id: str | None = Field(
        None,
        description="Media server identifier; required for Plex links, optional for Jellyfin and Emby",
    )
    media_server_type: str = Field(
        "jellyfin",
        description=(
            "Server media_server_url points at, whose copy is kept when a title is on several "
            f"servers ({', '.join(_VALID_MEDIA_SERVER_TYPES)}); read from media_server_url when "
            "not set, and jellyfin when the URL does not tell"
        ),
    )
    tracearr_server_id: str | None = Field(
        None,
        description="Tracearr id of the server media_server_url points at, when several share media_server_type",
    )

    # Execution Mode (Optional)
    run_once: bool = Field(False, description="Set to true for one-shot execution instead of scheduled")

    # Advanced Settings (Optional)
    log_level: str = Field("INFO", description="Logging verbosity level")
    initial_batch_size: int | None = Field(
        None, description="Override batch size for Tautulli API fetching", ge=1, le=10000
    )
    excluded_media_types: list[str] = Field(
        default_factory=list,
        description=("Media types to omit from the summary entirely " f"(any of: {', '.join(_VALID_MEDIA_TYPES)})"),
    )

    @field_validator("excluded_media_types", mode="before")
    @classmethod
    def coerce_excluded_media_types(cls, v: object) -> object:
        """
        Accept a comma-separated string as well as a YAML list.

        Environment variable interpolation (${EXCLUDED_MEDIA_TYPES}) always yields a
        string, so Docker users can set EXCLUDED_MEDIA_TYPES=track,album and get the
        same result as a YAML list in config.yml.
        """
        if isinstance(v, str):
            return [part for part in (piece.strip() for piece in v.split(",")) if part]
        return v

    @field_validator("excluded_media_types")
    @classmethod
    def validate_excluded_media_types(cls, v: list[str]) -> list[str]:
        """Normalise media types to lowercase and reject unknown ones."""
        normalised: list[str] = []
        for media_type in v:
            candidate = media_type.strip().lower()
            if candidate not in _VALID_MEDIA_TYPES:
                raise ValueError(f"excluded_media_types must contain only {_VALID_MEDIA_TYPES}, got '{media_type}'")
            if candidate not in normalised:
                normalised.append(candidate)
        return normalised

    include_play_stats: bool = Field(
        False,
        description=(f"Add a play stats section to the digest (requires media_source: {MEDIA_SOURCE_TRACEARR})"),
    )

    # Health Endpoint (Optional, scheduled mode only)
    enable_healthcheck: bool = Field(False, description="Serve GET /health for container liveness probes")
    health_host: str = Field(
        "127.0.0.1",
        min_length=1,
        description="Interface the health endpoint binds to; loopback keeps it unreachable from the network",
    )
    health_port: int = Field(8080, description="Port for the health endpoint", ge=1, le=65535)

    @field_validator("media_server_type")
    @classmethod
    def validate_media_server_type(cls, v: str) -> str:
        """Normalise the media server type and reject unknown ones."""
        candidate = v.strip().lower()
        if candidate not in _VALID_MEDIA_SERVER_TYPES:
            raise ValueError(f"media_server_type must be one of {_VALID_MEDIA_SERVER_TYPES}, got '{v}'")
        return candidate

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, v: str) -> str:
        """Validate log level is one of the standard Python logging levels."""
        return _validate_log_level_str(v)

    @model_validator(mode="after")
    def validate_cron_schedule_required(self) -> Config:
        """Validate that cron_schedule is provided when run_once is False."""
        if not self.run_once and not self.cron_schedule:
            raise ValueError(
                "cron_schedule is required when run_once is False. "
                "Either set run_once: true or provide a cron_schedule."
            )
        return self

    @model_validator(mode="before")
    @classmethod
    def require_explicit_media_source(cls, data: object) -> object:
        """
        Reject a missing, blank or unresolved media_source before field validation.

        Which credentials are needed follows from the source, so the choice is the
        user's to make rather than one to inherit from a default. An absent key has to
        be caught here: a field validator never runs for a value that was not supplied.
        """
        if not isinstance(data, dict):
            return data
        candidate = data.get("media_source")
        if not isinstance(candidate, str) or not candidate.strip() or ENV_VAR_PATTERN.search(candidate):
            raise ValueError(MEDIA_SOURCE_REQUIRED_MESSAGE)
        return data

    @field_validator("media_source")
    @classmethod
    def validate_media_source(cls, v: str) -> str:
        """Normalise the media source and reject anything unimplemented."""
        candidate = v.strip().lower()
        if candidate not in _VALID_MEDIA_SOURCES:
            raise ValueError(f"media_source must be one of {_VALID_MEDIA_SOURCES}, got '{v}'")
        return candidate

    @model_validator(mode="after")
    def validate_selected_source_is_configured(self) -> Config:
        """
        Require only the fields the selected source actually needs.

        The unselected source's fields may legitimately be blank, or still hold an
        unresolved ${VAR} reference because REQUIRED_FIELDS covers both sources.
        """
        for field_name in sorted(_REQUIRED_BY_SOURCE[self.media_source]):
            value = getattr(self, field_name)
            if not value:
                raise ValueError(
                    f"{field_name} is required when media_source is '{self.media_source}'. "
                    "Set it in config.yml or via its environment variable."
                )
            match = ENV_VAR_PATTERN.search(value)
            if match:
                raise ValueError(
                    f"Unresolved environment variable: {match.group(0)} in required field "
                    f"'{field_name}'. Ensure the environment variable is set or provide a "
                    "value in config.yml."
                )

        return self

    @model_validator(mode="after")
    def derive_media_server_type(self) -> Config:
        """
        Read the server type from media_server_url when it was never stated.

        The two settings describe the same server, so a default of their own for each
        could contradict the other: the untouched configuration would pair Plex's URL
        with another server's type. An address such as http://10.0.0.2:8096 does not
        tell which server it is; the field default then stands, and Tracearr installs,
        the only ones the type matters to, are told to state it.
        """
        if "media_server_type" in self.model_fields_set:
            return self

        derived = _media_server_type_from_url(self.media_server_url)
        if derived:
            self.media_server_type = derived
        elif self.media_source == MEDIA_SOURCE_TRACEARR:
            logger.warning(
                "media_server_type is not set and media_server_url (%s) does not tell which server it "
                "is, so '%s' is assumed; if it is another server, set media_server_type or links to "
                "titles shared between servers may not open",
                self.media_server_url,
                self.media_server_type,
            )
        return self

    @model_validator(mode="after")
    def warn_play_stats_unsupported(self) -> Config:
        """
        Warn rather than fail when play stats are asked of a source that lacks them.

        Only Tracearr reports watch history, but refusing to start over an optional
        digest section would be a harsh way to learn that — the section is skipped
        and the rest of the run goes ahead.
        """
        if self.include_play_stats and self.media_source != MEDIA_SOURCE_TRACEARR:
            logger.warning(
                "include_play_stats is enabled but media_source is '%s', which reports no "
                "watch history; the play stats section will be skipped. Switch to '%s' to use it.",
                self.media_source,
                MEDIA_SOURCE_TRACEARR,
            )
        return self


def _extract_key_blocks(template: str) -> dict[str, str]:
    """
    Split a config template into per-key blocks, each carrying its own comments.

    The comment lines immediately above a key document what it does, so they travel
    with the key when it is copied into a user's config.

    Args:
        template: Full text of the template file

    Returns:
        Mapping of top-level key name to its comment block plus key line
    """
    blocks: dict[str, str] = {}
    pending: list[str] = []

    for line in template.splitlines():
        if line.startswith("#"):
            pending.append(line)
            continue
        if not line.strip():
            # A blank line ends a comment block that is not attached to a key.
            pending = []
            continue

        match = TOP_LEVEL_KEY_PATTERN.match(line)
        if match:
            blocks[match.group(1)] = "\n".join([*pending, line])
        pending = []

    return blocks


def comment_fingerprint(name: str, comment_lines: Sequence[str]) -> str:
    """Identify a comment region a template version shipped, by its name and its text."""
    return hashlib.sha256("\n".join([name, *comment_lines]).encode("utf-8")).hexdigest()[:16]


# Hyphenated, so that it cannot be mistaken for a key.
FILE_HEADER_REGION = "file-header"


def preamble_region(key: str) -> str:
    """Name of the detached comments (section banner, notes) that lead up to a key."""
    return f"preamble:{key}"


def comment_regions(lines: Sequence[str]) -> list[tuple[str, int, int]]:
    """
    Locate every comment region of a config file, as (name, start, end) line ranges.

    Three kinds, so that each can be told apart from what a user wrote: the comments
    attached to a key (named after the key), the detached comments leading up to
    those (its preamble: a section banner, a note) and the banner that opens the file.

    Args:
        lines: The file, split on newlines

    Returns:
        The regions in file order; end is exclusive, and an attached region ends on its key line
    """
    upgrade_header = _UPGRADE_HEADER.splitlines()
    regions: list[tuple[str, int, int]] = []

    for index, line in enumerate(lines):
        match = TOP_LEVEL_KEY_PATTERN.match(line)
        if not match:
            continue
        key = match.group(1)

        attached = index
        while attached > 0 and lines[attached - 1].startswith("#"):
            attached -= 1
        # The upgrade header is written flush against the first key it introduces,
        # and what precedes it is where the user's own file ended.
        if lines[attached : attached + len(upgrade_header)] == upgrade_header:
            regions.append((key, attached + len(upgrade_header), index))
            continue

        preamble = attached
        while preamble > 0 and (not lines[preamble - 1].strip() or lines[preamble - 1].startswith("#")):
            preamble -= 1
        if preamble == 0 and attached > 0 and lines[0].startswith("#"):
            preamble = next(i for i in range(attached) if not lines[i].strip())
            regions.append((FILE_HEADER_REGION, 0, preamble))

        # A blank gap is not a region: filling one would plant section banners among
        # keys that an upgrade appended in another order than the template's.
        if any(lines[i].startswith("#") for i in range(preamble, attached)):
            regions.append((preamble_region(key), preamble, attached))
        regions.append((key, attached, index))

    return regions


def _refresh_shipped_comments(existing: str, template: str) -> tuple[str, list[str], list[str]]:
    """
    Bring the comments of a config file up to the installed version's wording.

    A region is rewritten only when nothing in it can be the user's: it is, byte for
    byte, what an earlier version shipped under that name. The comments attached to
    a key also need its line to still be the template's, and a key this version no
    longer reads goes with them when it is still the reference it shipped as.

    Args:
        existing: Full text of the user's config.yml
        template: Full text of the installed version's template

    Returns:
        The updated text, the regions rewritten and the retired keys removed
    """
    lines = existing.split("\n")
    template_lines = template.split("\n")
    template_regions = comment_regions(template_lines)
    wanted = {name: template_lines[start:end] for name, start, end in template_regions}
    key_lines = {name: template_lines[end] for name, _, end in template_regions if name.isidentifier()}
    refreshed: list[str] = []
    removed: list[str] = []

    # Bottom-up, so that a replacement does not shift the lines still to visit.
    for name, start, end in reversed(comment_regions(lines)):
        current = lines[start:end]
        if comment_fingerprint(name, current) not in SHIPPED_COMMENT_FINGERPRINTS:
            continue

        if name in wanted:
            if current != wanted[name] and (name not in key_lines or lines[end] == key_lines[name]):
                lines[start:end] = wanted[name]
                refreshed.append(name)
        elif name.isidentifier() and lines[end] == f"{name}: ${{{name.upper()}}}":
            blank_above = start > 0 and not lines[start - 1].strip()
            del lines[start - blank_above : end + 1]
            removed.append(name)

    return "\n".join(lines), refreshed[::-1], removed[::-1]


def _refresh_config_comments(config_file: Path, existing: str, template: str) -> str:
    """
    Rewrite config.yml with refreshed comments, and return the text now on disk.

    Purely cosmetic, so a failure leaves the file as it was.
    """
    updated, refreshed, removed = _refresh_shipped_comments(existing, template)
    if not refreshed and not removed:
        return existing

    # Written beside the file and moved over it: a crash mid-write must not leave a
    # truncated config behind.
    temporary = config_file.with_name(f"{config_file.name}.tmp")
    try:
        temporary.write_text(updated, encoding="utf-8")
        shutil.copymode(config_file, temporary)
        temporary.replace(config_file)
    except OSError as e:
        temporary.unlink(missing_ok=True)
        logger.debug("Could not refresh the comments of %s: %s", config_file, e)
        return existing

    if refreshed:
        logger.info("Refreshed outdated comments in %s: %s", config_file, ", ".join(refreshed))
    if removed:
        logger.info("Removed settings this version no longer reads from %s: %s", config_file, ", ".join(removed))
    return updated


def sync_missing_config_keys(
    config_path: str = DEFAULT_CONFIG_PATH,
    template_path: str = DEFAULT_CONFIG_TEMPLATE_PATH,
) -> list[str]:
    """
    Append config keys the installed version knows about but the user's file lacks.

    The entrypoint only seeds config.yml when it is absent, so an installation that
    predates a release keeps a file without the newer keys. Since environment
    variables reach the app only through ${VAR} references inside that file, those
    settings would otherwise be silently unreachable.

    Keys are only appended, with the comments that document them. Nothing the user
    wrote is modified: the one change to existing content is to what an earlier
    version shipped and the user left as it was. Those comments are brought up to
    date, and a key this version no longer reads is removed.

    Args:
        config_path: Path to the user's config.yml
        template_path: Path to the version's template (config.yml.default)

    Returns:
        The key names that were added, empty if there was nothing to do
    """
    config_file = Path(config_path)
    template_file = Path(template_path)

    if not config_file.exists() or not template_file.exists():
        # Fresh installs are seeded from the template by the entrypoint, and the
        # template is absent outside the image (e.g. local development).
        return []

    try:
        existing = config_file.read_text(encoding="utf-8")
        template = template_file.read_text(encoding="utf-8")
    except OSError as e:
        logger.warning("Could not compare config with the bundled template: %s", e)
        return []

    blocks = _extract_key_blocks(template)
    existing = _refresh_config_comments(config_file, existing, template)
    existing_keys = set(TOP_LEVEL_KEY_PATTERN.findall(existing))
    missing = [key for key in blocks if key not in existing_keys]

    if not missing:
        return []

    addition = "\n\n".join(blocks[key] for key in missing)
    separator = "" if existing.endswith("\n") else "\n"

    try:
        with config_file.open("a", encoding="utf-8") as f:
            f.write(f"{separator}\n{_UPGRADE_HEADER}{addition}\n")
    except OSError as e:
        logger.warning(
            "New settings (%s) are missing from %s and could not be added automatically: %s. "
            "Add them by hand to configure these options.",
            ", ".join(missing),
            config_path,
            e,
        )
        return []

    logger.info("Added new settings to %s: %s", config_path, ", ".join(missing))
    return missing


def load_config(config_path: str = DEFAULT_CONFIG_PATH) -> Config:
    """
    Load and validate configuration from YAML file.

    Supports:
    - Environment variable interpolation: ${VAR_NAME}
    - Docker secrets: variables pointing to file paths are automatically read

    Args:
        config_path: Path to config.yml file (default: /app/configs/config.yml)

    Returns:
        Validated Config instance

    Raises:
        FileNotFoundError: If config file doesn't exist
        yaml.YAMLError: If YAML parsing fails
        pydantic.ValidationError: If configuration validation fails

    Examples:
        >>> config = load_config()
        >>> print(config.tautulli_url)
        http://localhost:8181
    """
    config_file = Path(config_path)

    if not config_file.exists():
        error_msg = (
            f"Configuration file not found: {config_path}\n"
            "Please create a config.yml file based on configs/config.yml in the repository."
        )
        raise FileNotFoundError(error_msg)

    logger.info("Loading configuration from %s", config_path)
    with config_file.open("r") as f:
        raw_config = yaml.safe_load(f)

    if raw_config is None:
        raise ValueError("Configuration file is empty")
    if not isinstance(raw_config, dict):
        raise ValueError("config.yml must contain a mapping/object at the root " "(not a list, string, or other type)")

    # Expand environment variables and resolve file paths
    expanded_config = cast(ConfigInput, _expand_env_vars(raw_config))

    # Validate and create Config instance
    config = Config.model_validate(expanded_config)

    logger.info("✅ Configuration loaded and validated successfully")
    logger.info(
        "Config: source=%s, days_back=%d, log_level=%s, run_once=%s, discord=%s, cron=%s",
        config.media_source,
        config.days_back,
        config.log_level,
        config.run_once,
        "configured" if config.discord_webhook_url else "not configured",
        config.cron_schedule if not config.run_once else "N/A (run_once)",
    )
    if config.include_play_stats:
        logger.info("Play stats section enabled")
    if config.excluded_media_types:
        logger.info("Excluding media types from the summary: %s", ", ".join(config.excluded_media_types))

    return config


def get_bootstrap_log_level(config_path: str = DEFAULT_CONFIG_PATH) -> str:
    """
    Read log_level from config file before full validation.

    This enables early logger setup so load-time logs can honor configured verbosity.
    Falls back to INFO for any missing/invalid/unreadable value.

    Args:
        config_path: Path to config.yml file

    Returns:
        Uppercased log level string (DEBUG, INFO, WARNING, ERROR, CRITICAL)
    """
    try:
        config_file = Path(config_path)
        if not config_file.exists():
            return "INFO"

        with config_file.open("r") as f:
            raw_config = yaml.safe_load(f)

        if not isinstance(raw_config, dict):
            return "INFO"

        expanded = _expand_env_vars({"log_level": raw_config.get("log_level", "INFO")})
        level = expanded.get("log_level", "INFO")

        if not isinstance(level, str):
            return "INFO"

        return _validate_log_level_str(level.strip())
    except Exception:
        return "INFO"
