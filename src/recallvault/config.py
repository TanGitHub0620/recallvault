"""Validated configuration. Reading defaults never creates user files."""

from __future__ import annotations

import os
from pathlib import Path
import re
import tempfile
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
import yaml


class ConfigModel(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True, hide_input_in_errors=True)


class VaultConfig(ConfigModel):
    path: str = Field(default_factory=lambda: str(Path.home() / "RecallVault"))
    language: str = "zh"


class ServerConfig(ConfigModel):
    host: str = "127.0.0.1"
    port: int = Field(default=18890, ge=1, le=65535)


class GitConfig(ConfigModel):
    enabled: bool = True
    executable: str = ""
    remote: str = ""
    auto_commit: bool = True
    auto_sync: bool = False


class EmbeddingConfig(ConfigModel):
    url: str = ""
    api_key: SecretStr = Field(default_factory=lambda: SecretStr(""))
    model: str = ""
    dimensions: int = Field(default=0, ge=0)


class RerankerConfig(ConfigModel):
    url: str = ""
    api_key: SecretStr = Field(default_factory=lambda: SecretStr(""))
    model: str = ""
    provider: str = "cohere"


class ModelsConfig(ConfigModel):
    embedding: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    reranker: RerankerConfig = Field(default_factory=RerankerConfig)


class RetrievalConfig(ConfigModel):
    top_k: int = Field(default=8, ge=1)
    fts_weight: float = Field(default=1.0, ge=0)
    vec_weight: float = Field(default=1.0, ge=0)
    min_score: float = 0.05
    relative_cutoff: float = Field(default=0.35, ge=0, le=1)
    max_activities_ratio: float = Field(default=0.35, ge=0, le=1)


class ConsolidationConfig(ConfigModel):
    remind_after_days: int = Field(default=14, ge=0)
    remind_inbox_count: int = Field(default=5, ge=0)


class MaintenanceConfig(ConfigModel):
    harvest_sources: list[str] = Field(default_factory=lambda: ["antigravity", "codex"])
    harvest_default_window_hours: int = Field(default=24, ge=1, le=8760)
    harvest_min_chars: int = Field(default=60, ge=0)
    harvest_max_chars_per_note: int = Field(default=6000, ge=500, le=50000)
    recent_warn_kb: int = Field(default=20, ge=1)
    keep_backups: int = Field(default=10, ge=1, le=200)
    antigravity_brain_dir: str = ""
    codex_sessions_dir: str = ""

    @field_validator("harvest_sources")
    @classmethod
    def valid_sources(cls, values):
        if any(value not in {"antigravity", "codex"} for value in values):
            raise ValueError("Unsupported harvest source")
        return list(dict.fromkeys(values))


class AppConfig(ConfigModel):
    vault: VaultConfig = Field(default_factory=VaultConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    git: GitConfig = Field(default_factory=GitConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    retrieval: RetrievalConfig = Field(default_factory=RetrievalConfig)
    consolidation: ConsolidationConfig = Field(default_factory=ConsolidationConfig)
    maintenance: MaintenanceConfig = Field(default_factory=MaintenanceConfig)


def config_path(path: str | Path | None = None) -> Path:
    return Path(path or os.environ.get("RECALLVAULT_CONFIG") or "~/.recallvault/config.yaml").expanduser()


def load_config(path: str | Path | None = None) -> AppConfig:
    target = config_path(path)
    if not target.exists():
        return AppConfig()
    data = yaml.safe_load(target.read_text(encoding="utf-8-sig"))
    return AppConfig.model_validate({} if data is None else data)


def _plain(value: Any) -> Any:
    if isinstance(value, SecretStr):
        return value.get_secret_value()
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value


def save_config(config: AppConfig, path: str | Path | None = None) -> Path:
    target = config_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    content = yaml.safe_dump(_plain(config.model_dump()), allow_unicode=True, sort_keys=False)
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=target.parent, delete=False) as stream:
            name = stream.name
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, target)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)
    return target


def masked_config_dict(config: AppConfig) -> dict[str, Any]:
    data = _plain(config.model_dump())

    def mask(value: dict[str, Any]) -> None:
        for key, item in value.items():
            if key == "api_key":
                value[key] = "***" if item else ""
            elif isinstance(item, dict):
                mask(item)

    mask(data)
    return data


def _masked_or_empty(value: Any) -> bool:
    if isinstance(value, SecretStr):
        value = value.get_secret_value()
    if value is None or value == "":
        return True
    if not isinstance(value, str):
        return False
    value = value.strip()
    return not value or value.lower() in {"<redacted>", "[redacted]"} or bool(re.fullmatch(r"(?:\*+|.{0,3}\*{3,}.{0,4})", value))


def apply_config_patch(config: AppConfig, patch: dict[str, Any]) -> AppConfig:
    """Return a validated copy; empty/masked keys never erase a saved secret."""
    data = _plain(config.model_dump())

    def merge(current: dict[str, Any], changes: dict[str, Any]) -> None:
        for key, value in changes.items():
            if key == "api_key" and _masked_or_empty(value):
                continue
            if isinstance(value, dict) and isinstance(current.get(key), dict):
                merge(current[key], value)
            else:
                current[key] = value

    merge(data, patch)
    return AppConfig.model_validate(data)
