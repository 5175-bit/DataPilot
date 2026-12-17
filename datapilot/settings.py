"""从环境变量和项目根目录的 .env 加载配置。"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import secrets

ROOT = Path(__file__).resolve().parents[1]


def _load_dotenv(env_path: Path) -> None:
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _default_embedding_path() -> Path | None:
    path = ROOT / "data" / "models" / "embedding"
    return path if (path / "config.json").is_file() else None


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    database_url: str
    llm_mode: str
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    llm_timeout_sec: float
    sql_max_rows: int
    jwt_secret: str
    jwt_expire_hours: int
    embedding_model_path: Path | None

    @classmethod
    def load(cls, database_url: str | None = None) -> "Settings":
        _load_dotenv(ROOT / ".env")
        data_dir = Path(os.environ.get("DATAPILOT_DATA_DIR", ROOT / "data"))
        data_dir.mkdir(parents=True, exist_ok=True)

        db_url = database_url or os.environ.get(
            "DATAPILOT_DATABASE_URL",
            f"sqlite:///{(data_dir / 'datapilot.db').as_posix()}",
        )
        api_key = os.environ.get("DATAPILOT_LLM_API_KEY", "").strip()
        req_mode = os.environ.get("DATAPILOT_LLM_MODE", "mock").strip().lower()
        llm_mode = "api" if req_mode == "api" else "mock"

        secret = os.environ.get("DATAPILOT_JWT_SECRET", "").strip()
        if not secret:
            secret_file = data_dir / ".jwt_secret"
            if secret_file.is_file():
                secret = secret_file.read_text(encoding="utf-8").strip()
            else:
                secret = secrets.token_hex(32)
                secret_file.write_text(secret, encoding="utf-8")

        emb_env = os.environ.get("DATAPILOT_EMBEDDING_MODEL_PATH", "").strip()
        emb_path = Path(emb_env) if emb_env else _default_embedding_path()

        return cls(
            data_dir=data_dir,
            database_url=db_url,
            llm_mode=llm_mode,
            llm_base_url=os.environ.get("DATAPILOT_LLM_BASE_URL", "https://api.deepseek.com/v1").rstrip("/"),
            llm_api_key=api_key,
            llm_model=os.environ.get("DATAPILOT_LLM_MODEL", "deepseek-chat"),
            llm_timeout_sec=float(os.environ.get("DATAPILOT_LLM_TIMEOUT_SEC", "45")),
            sql_max_rows=int(os.environ.get("DATAPILOT_SQL_MAX_ROWS", "200")),
            jwt_secret=secret,
            jwt_expire_hours=int(os.environ.get("DATAPILOT_JWT_EXPIRE_HOURS", "24")),
            embedding_model_path=emb_path,
        )
