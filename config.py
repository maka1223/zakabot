"""配置加载：全部来自 .env / 环境变量，未填写时给出安全默认值。"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


class ConfigError(RuntimeError):
    pass


def _env(name: str, default: str = "") -> str:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip()


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = _env(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on", "y"}


@dataclass(frozen=True)
class ModelSpec:
    id: str
    label: str
    model: str
    base_url: str
    api_key: str
    vision: bool = False


@dataclass(frozen=True)
class LinkSpec:
    label: str
    url: str


@dataclass
class Config:
    bot_token: str
    admin_ids: set[int]
    models: list[ModelSpec]
    require_channels: list[str]
    channel_links: list[LinkSpec]
    system_prompt: str
    context_messages: int
    context_chars: int
    stream: bool
    stream_interval: float
    rate_per_min: int
    rate_cooldown: float
    group_mode: str
    db_path: Path
    log_level: str
    default_model_id: str = ""

    def model_by_id(self, model_id: str) -> ModelSpec | None:
        for spec in self.models:
            if spec.id == model_id:
                return spec
        return None

    def fallback_model(self) -> ModelSpec:
        return self.model_by_id(self.default_model_id) or self.models[0]


def _parse_models() -> list[ModelSpec]:
    raw = _env("MODELS")
    specs: list[ModelSpec] = []
    if raw:
        try:
            items = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"MODELS 不是合法 JSON：{exc}") from exc
        if not isinstance(items, list):
            raise ConfigError("MODELS 必须是 JSON 数组")
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                raise ConfigError(f"MODELS[{idx}] 必须是对象")
            model_name = str(item.get("model") or "").strip()
            if not model_name:
                raise ConfigError(f"MODELS[{idx}] 缺少 model 字段")
            key_env = str(item.get("api_key_env") or "").strip()
            api_key = _env(key_env) if key_env else str(item.get("api_key") or "").strip()
            specs.append(
                ModelSpec(
                    id=str(item.get("id") or f"m{idx}").strip(),
                    label=str(item.get("label") or model_name).strip(),
                    model=model_name,
                    base_url=str(item.get("base_url") or "https://api.openai.com/v1").strip(),
                    api_key=api_key,
                    vision=bool(item.get("vision", False)),
                )
            )
    if not specs:
        # 回退：单一模型，从 LLM_* 读取
        model_name = _env("LLM_MODEL")
        api_key = _env("LLM_API_KEY")
        if model_name and api_key:
            specs.append(
                ModelSpec(
                    id="default",
                    label=model_name,
                    model=model_name,
                    base_url=_env("LLM_BASE_URL", "https://api.openai.com/v1"),
                    api_key=api_key,
                    vision=_env_bool("LLM_VISION", False),
                )
            )
    if not specs:
        raise ConfigError("没有可用模型：请填写 MODELS 或 LLM_MODEL/LLM_API_KEY")
    usable = [s for s in specs if s.api_key]
    if not usable:
        names = ", ".join(sorted({s.id for s in specs}))
        raise ConfigError(f"模型 {names} 对应的 api_key_env 都没填上 key")
    return usable


def _parse_channel_links() -> list[LinkSpec]:
    raw = _env("CHANNEL_LINKS")
    links: list[LinkSpec] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if "|" in part:
            label, url = part.split("|", 1)
            links.append(LinkSpec(label=label.strip() or "打开频道", url=url.strip()))
        else:
            links.append(LinkSpec(label="打开频道", url=part))
    if not links:
        links.append(LinkSpec(label="打开频道", url="https://t.me/zaka"))
    return links


def load_config() -> Config:
    token = _env("BOT_TOKEN")
    if not token or ":" not in token:
        raise ConfigError("BOT_TOKEN 未填写或格式不对，去 @BotFather 拿")

    admins: set[int] = set()
    for chunk in _env("ADMIN_IDS").replace(";", ",").split(","):
        chunk = chunk.strip()
        if chunk.lstrip("-").isdigit():
            admins.add(int(chunk))

    models = _parse_models()

    channels = [c.strip() for c in _env("REQUIRE_CHANNELS").split(",") if c.strip()]

    db_path = Path(_env("DB_PATH", "data/zaka.db"))
    if not db_path.is_absolute():
        db_path = BASE_DIR / db_path
    db_path.parent.mkdir(parents=True, exist_ok=True)

    group_mode = _env("GROUP_MODE", "mention").lower()
    if group_mode not in {"mention", "reply", "all"}:
        group_mode = "mention"

    return Config(
        bot_token=token,
        admin_ids=admins,
        models=models,
        require_channels=channels,
        channel_links=_parse_channel_links(),
        system_prompt=_env(
            "SYSTEM_PROMPT",
            "你是一个叫 Zaka 的 AI 助手，中文回答，简洁直接。",
        ),
        context_messages=max(2, _env_int("CONTEXT_MESSAGES", 30)),
        context_chars=max(500, _env_int("CONTEXT_CHARS", 12000)),
        stream=_env_bool("STREAM", True),
        stream_interval=max(0.6, _env_float("STREAM_INTERVAL", 1.2)),
        rate_per_min=max(1, _env_int("RATE_PER_MIN", 15)),
        rate_cooldown=max(0.0, _env_float("RATE_COOLDOWN", 1.5)),
        group_mode=group_mode,
        db_path=db_path,
        log_level=_env("LOG_LEVEL", "INFO").upper(),
        default_model_id=models[0].id,
    )


CFG: Config = load_config()
