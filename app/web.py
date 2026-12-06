"""Flask 恢复页。

路由：
- GET  /                 上传页 + 当前演示目录内容
- POST /restore          上传 TAR 并执行整批还原，渲染结果/失败页
- GET  /reports/<rid>   回看已持久化的还原报告
- POST /demo/seed        写入演示用旧文件（幂等）
- POST /demo/reset       清空演示目录（本地演示用）
- GET  /healthz         健康检查
"""
from __future__ import annotations

import contextlib
import json
import uuid
from pathlib import Path

from flask import (
    Flask,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from werkzeug.exceptions import RequestEntityTooLarge

from .config import Settings
from .engine import (
    RestoreError,
    RestoreReport,
    failure_report,
    restore_tar,
)
from .seed import list_tree, reset_demo, seed_demo


def _safe_upload_name(original: str) -> str:
    """保留扩展名，主体用随机串，避免原始文件名带来的路径问题。"""
    suffix = ""
    lower = original.lower()
    for ext in (".tar.gz", ".tgz", ".tar"):
        if lower.endswith(ext):
            suffix = ext
            break
    return f"{uuid.uuid4().hex}{suffix}"


def _save_report(settings: Settings, report: RestoreReport) -> Path:
    path = settings.report_dir / f"{report.id}.json"
    path.write_text(
        json.dumps(report.to_json(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return path


def _load_report(settings: Settings, rid: str) -> RestoreReport:
    if not rid or not all(c.isalnum() for c in rid):
        abort(404)
    path = settings.report_dir / f"{rid}.json"
    if not path.is_file():
        abort(404)
    data = json.loads(path.read_text(encoding="utf-8"))
    return RestoreReport(**data)


def _recent_reports(settings: Settings, limit: int = 6) -> list[dict]:
    if not settings.report_dir.exists():
        return []
    items = []
    for p in sorted(settings.report_dir.glob("*.json"), key=lambda p: p.stat().st_mtime,
                    reverse=True)[:limit]:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            items.append(
                {
                    "id": data["id"],
                    "created_at": data["created_at"],
                    "tar_name": data["tar_name"],
                    "status": data["status"],
                    "total_entries": data.get("total_entries", 0),
                }
            )
        except (json.JSONDecodeError, KeyError, OSError):
            continue
    return items


def create_app(config_overrides: dict | None = None) -> Flask:
    settings = Settings(config_overrides)
    settings.ensure_dirs()

    app = Flask(__name__)
    app.config["SECRET_KEY"] = settings.secret_key
    app.config["MAX_CONTENT_LENGTH"] = settings.max_upload_bytes

    @app.errorhandler(RequestEntityTooLarge)
    def too_large(_err):
        return render_template(
            "error.html",
            report=None,
            message=f"上传文件超过大小上限 {settings.max_upload_bytes // 1024 // 1024} MB",
            settings=settings,
        ), 413

    @app.get("/healthz")
    def healthz():
        return jsonify(ok=True, target_root=str(settings.restore_root))

    @app.get("/")
    def index():
        tree = list_tree(settings.restore_root)
        seeded = any(e.rel == "REPORT.TXT" for e in tree)
        return render_template(
            "index.html",
            settings=settings,
            tree=tree,
            seeded=seeded,
            recent_reports=_recent_reports(settings),
        )

    @app.post("/demo/seed")
    def demo_seed():
        created = seed_demo(settings.restore_root)
        if created:
            flash(f"已写入 {len(created)} 个演示旧文件：{', '.join(created)}", "ok")
        else:
            flash("演示旧文件均已存在，未改动目标盘任何内容。", "ok")
        return redirect(url_for("index"))

    @app.post("/demo/reset")
    def demo_reset():
        removed = reset_demo(settings.restore_root)
        flash(f"演示目录已清空，删除顶层条目 {len(removed)} 个。", "warn")
        return redirect(url_for("index"))

    @app.get("/reports/<rid>")
    def report_view(rid: str):
        report = _load_report(settings, rid)
        if report.status != "committed":
            return render_template("error.html", report=report, settings=settings), 422
        return render_template("result.html", report=report, settings=settings,
                               tree=None)

    @app.post("/restore")
    def restore():
        upload = request.files.get("tar")
        if upload is None or not upload.filename:
            return render_template(
                "error.html",
                report=None,
                message="没有收到上传的 TAR 文件（表单字段名应为 tar）。",
                settings=settings,
            ), 422

        original_name = Path(upload.filename).name
        lower_name = original_name.lower()
        if not lower_name.endswith((".tar", ".tgz", ".tar.gz")):
            return render_template(
                "error.html",
                report=None,
                message=f"仅支持 .tar / .tar.gz / .tgz 归档，收到的文件名：{original_name}",
                settings=settings,
            ), 422

        spool_name = _safe_upload_name(original_name)
        spool_path = settings.upload_dir / spool_name
        upload.save(spool_path)

        try:
            report = restore_tar(
                spool_path,
                settings.restore_root,
                tar_name=original_name,
                spool_dir=settings.spool_dir,
            )
        except RestoreError as exc:
            report = failure_report(original_name, settings.restore_root, exc)
            with contextlib.suppress(OSError):
                _save_report(settings, report)
            app.logger.warning("restore failed: %s: %s", exc.stage, exc)
            return render_template("error.html", report=report, settings=settings), 422
        except Exception as exc:  # noqa: BLE001 - 页面需要展示失败而不是 500 白页
            app.logger.exception("unexpected restore error")
            return render_template(
                "error.html",
                report=None,
                message=f"还原过程发生未预期错误：{type(exc).__name__}: {exc}",
                settings=settings,
            ), 500
        finally:
            # 上传暂存文件无需保留；报告里已记录归档名与全部映射
            with contextlib.suppress(OSError):
                spool_path.unlink()

        _save_report(settings, report)
        return render_template("result.html", report=report, settings=settings,
                                tree=list_tree(settings.restore_root))

    return app
