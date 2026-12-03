"""全局配置加载模块（从 .env 读取，支持本地 SQLite WAL 与生产 PostgreSQL/MySQL 无缝切换）。"""

from functools import lru_cache
from pathlib import Path
from typing import Optional

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # LLM 配置（默认硅基流动，支持无缝切换百炼/内网 OpenAI 兼容接口）
    llm_base_url: str = Field(
        default="https://api.siliconflow.cn/v1",
        alias="LLM_BASE_URL",
    )
    llm_api_key: str = Field(default="", alias="LLM_API_KEY")
    llm_model: str = Field(default="Qwen/Qwen3-8B", alias="LLM_MODEL")
    llm_enable_thinking: bool = Field(default=False, alias="LLM_ENABLE_THINKING")
    llm_temperature: float = Field(default=0.0, alias="LLM_TEMPERATURE")
    llm_timeout_sec: int = Field(default=60, alias="LLM_TIMEOUT_SEC")
    llm_max_retries: int = Field(default=3, alias="LLM_MAX_RETRIES")

    # 存储配置：优先读取 DB_URL（如 postgresql+psycopg://...），未配置时自动使用本地 SQLite
    db_url: Optional[str] = Field(default=None, alias="DB_URL")
    db_path: str = Field(default="db/admin_monitor.db", alias="DB_PATH")
    data_dir: str = Field(default="data", alias="DATA_DIR")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    # 群通知 Webhook（可选）
    notify_webhook_url: str = Field(default="", alias="NOTIFY_WEBHOOK_URL")

    # 磁盘快照治理：过滤为无关的文章是否自动清理磁盘 .html/.txt 临时快照（数据库仍保留哈希去重）
    clean_filtered_snapshots: bool = Field(default=True, alias="CLEAN_FILTERED_SNAPSHOTS")

    @property
    def db_abs_path(self) -> Path:
        return (PROJECT_ROOT / self.db_path).resolve()

    @property
    def effective_db_url(self) -> str:
        if self.db_url and self.db_url.strip():
            return self.db_url.strip()
        db_file = self.db_abs_path
        db_file.parent.mkdir(parents=True, exist_ok=True)
        return f"sqlite:///{db_file.as_posix()}"

    @property
    def is_sqlite(self) -> bool:
        return self.effective_db_url.startswith("sqlite:")

    @property
    def data_abs_dir(self) -> Path:
        return (PROJECT_ROOT / self.data_dir).resolve()

    @property
    def snapshots_abs_dir(self) -> Path:
        p = self.data_abs_dir / "snapshots"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def reference_abs_dir(self) -> Path:
        p = self.data_abs_dir / "reference"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def exports_abs_dir(self) -> Path:
        p = self.data_abs_dir / "exports"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def contracts_abs_dir(self) -> Path:
        p = self.exports_abs_dir / "contracts"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def config_abs_dir(self) -> Path:
        return (PROJECT_ROOT / "config").resolve()

    @property
    def logs_abs_dir(self) -> Path:
        p = (PROJECT_ROOT / "logs").resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def update_env_file(updates: dict[str, str]) -> Path:
    """热更新项目根目录 .env 中的指定键值，并立即清除 Settings 缓存（无需重启服务）。"""
    env_path = PROJECT_ROOT / ".env"
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    remaining = {k: str(v) for k, v in updates.items()}
    new_lines: list[str] = []

    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in remaining:
                new_lines.append(f"{key}={remaining.pop(key)}")
                continue
        new_lines.append(line)

    for k, v in remaining.items():
        new_lines.append(f"{k}={v}")

    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    get_settings.cache_clear()
    return env_path
