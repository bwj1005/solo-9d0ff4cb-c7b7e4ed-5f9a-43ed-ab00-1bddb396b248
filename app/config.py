"""运行配置：全部可通过环境变量覆盖，便于 Docker Compose 与本地自测。"""
from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = REPO_ROOT / "data"


class Settings:
    def __init__(self, overrides: dict | None = None) -> None:
        overrides = overrides or {}

        def get(key: str, default: str) -> str:
            if key in overrides:
                return str(overrides[key])
            return os.environ.get(key, default)

        self.data_dir = Path(get("DATA_DIR", str(DEFAULT_DATA_DIR)))
        self.restore_root = Path(
            get("RESTORE_ROOT", str(self.data_dir / "demo_target"))
        )
        self.upload_dir = Path(get("UPLOAD_DIR", str(self.data_dir / "uploads")))
        self.report_dir = Path(get("REPORT_DIR", str(self.data_dir / "reports")))
        # 归档正文的流式暂存根目录：每个恢复任务在其下建一个私有空目录。
        # 默认放到 data/spool（与目标盘同卷时也只是分块落盘，仍走原子改名）。
        self.spool_dir = Path(get("SPOOL_DIR", str(self.data_dir / "spool")))
        self.secret_key = get("SECRET_KEY", "dev-only-ci-restore-secret-key")
        self.max_upload_bytes = int(get("MAX_UPLOAD_BYTES", str(256 * 1024 * 1024)))
        self.host = get("HOST", "0.0.0.0")
        self.port = int(get("PORT", "8000"))
        self.allowed_suffixes = (".tar", ".tgz", ".tar.gz")

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.restore_root, self.upload_dir,
                  self.report_dir, self.spool_dir):
            d.mkdir(parents=True, exist_ok=True)
