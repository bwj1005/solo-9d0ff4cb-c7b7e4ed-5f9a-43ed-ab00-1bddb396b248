#!/usr/bin/env python3
"""端到端自测：撞名恢复 + 恢复失败整批回滚 + Flask 网页/HTTP + CLI。

用法（仓库根目录）：
    python scripts/selftest.py
    # 或使用项目虚拟环境：
    /tmp/ci-venv/bin/python -I scripts/selftest.py

退出码 0 表示全部通过。脚本只在系统临时目录和 samples/packages 下操作，
不触碰 data/demo_target 演示目录。
"""
from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import traceback
from contextlib import redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from app.engine import (  # noqa: E402
    ApplyError,
    PlanError,
    RestoreError,
    ci_key,
    restore_tar,
)
from app.seed import list_tree, seed_demo  # noqa: E402
from app.tararchive import ArchiveError, normalize_archive_path, resolve_link_target  # noqa: E402
from samples.make_samples import TarBuilder, build_all  # noqa: E402

PACKAGES = REPO / "samples" / "packages"
CASE_TAR = PACKAGES / "case-collision.tar"
CROSS_TAR = PACKAGES / "crossdir-links.tar"
BAD_TAR = PACKAGES / "bad-link.tar"

PASS = 0
FAIL = 0
FAILURES: list[str] = []


def check(cond: bool, msg: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {msg}")
    else:
        FAIL += 1
        FAILURES.append(msg)
        print(f"  ❌ {msg}")


def section(name: str) -> None:
    print(f"\n=== {name} ===")


def run_test(name: str, fn) -> None:
    print(f"\n--- {name} ---")
    try:
        fn()
    except Exception:  # noqa: BLE001
        global FAIL
        FAIL += 1
        FAILURES.append(f"{name} 抛出异常")
        print(f"  💥 {name} 抛出异常：")
        traceback.print_exc()


def ensure_packages() -> None:
    if not all(p.exists() for p in (CASE_TAR, CROSS_TAR, BAD_TAR)):
        print("样包缺失，重新生成 ...")
        build_all()


def read_tar_entries(tar: Path):
    from app.tararchive import read_tar

    return {e.path: e for e in read_tar(tar)}


# ---------------------------------------------------------------------------
# 测试 1：核心撞名 + 目录合用 + 跨目录链接（引擎层）
# ---------------------------------------------------------------------------

def test_case_collision_engine() -> None:
    with tempfile.TemporaryDirectory(prefix="ci-selftest-") as td:
        root = Path(td) / "demo-target"
        created_seed = seed_demo(root)
        check(len(created_seed) == 4, f"种子写入 4 个旧文件（实际 {len(created_seed)}）")

        report = restore_tar(CASE_TAR, root, tar_name=CASE_TAR.name)
        check(report.status == "committed", "case-collision 还原提交成功")
        check(report.total_entries == 14, f"归档条目数 14（实际 {report.total_entries}）")
        check(report.counts["relocated"] == 2,
              f"两个大小写文件撞名改位（实际 {report.counts['relocated']}）")
        check(report.counts["merged"] == 3,
              f"三个目录合用（Docs/data/docs，实际 {report.counts['merged']}）")
        check(report.counts["links_rewritten"] == 3,
              f"三个符号链接全部重写（实际 {report.counts['links_rewritten']}）")

        rows = {r["archive_path"]: r for r in report.rows}

        # --- 关键映射 ---
        check(rows["docs/notes.txt"]["actual_rel"] == "Docs/notes.txt",
              "docs/notes.txt 跟随目录合用落到 Docs/notes.txt")
        check(rows["Docs/guide.txt"]["actual_rel"] == "Docs/guide.txt",
              "Docs/guide.txt 保持在 Docs/ 下")
        check(rows["data/config.json"]["actual_rel"] == "DATA/config.json",
              "data/config.json 合入目标已有大写 DATA/")
        check(rows["Report.txt"]["disposition"] == "relocate",
              "Report.txt 与旧 REPORT.TXT 撞名 → relocate")
        check(rows["report.txt"]["disposition"] == "relocate",
              "report.txt 同样撞名 → relocate")
        rep_actual = rows["Report.txt"]["actual_rel"]
        low_actual = rows["report.txt"]["actual_rel"]
        check(rep_actual.startswith("Report.restored-") and rep_actual.endswith(".txt"),
              f"Report.txt 改位路径形态正确：{rep_actual}")
        check(low_actual.startswith("report.restored-") and low_actual.endswith(".txt"),
              f"report.txt 改位路径形态正确：{low_actual}")
        check(ci_key(rep_actual) != ci_key(low_actual),
              "两个改位路径的 CI 键不同，不会互相覆盖")

        # --- 磁盘上三类大小写变体全部存在且内容正确 ---
        entries = read_tar_entries(CASE_TAR)
        legacy_markers = {
            "REPORT.TXT": "LEGACY-MARKER: REPORT.TXT",
            "Docs/old-note.txt": "LEGACY-MARKER: Docs/old-note.txt",
            "DATA/legacy.txt": "LEGACY-MARKER: DATA/legacy.txt",
            "OLD-README.md": "LEGACY-MARKER: OLD-README.md",
        }
        for rel, marker in legacy_markers.items():
            p = root / rel
            check(p.is_file() and marker in p.read_text(encoding="utf-8"),
                  f"目标旧文件原样保留：{rel}")

        for ap, row in rows.items():
            p = root / row["actual_rel"]
            if row["kind"] == "file":
                check(p.is_file() and not p.is_symlink(),
                      f"落盘普通文件存在：{row['actual_rel']}")
                check(p.read_bytes() == entries[ap].data,
                      f"内容与归档一致：{ap} -> {row['actual_rel']}")
            elif row["kind"] == "dir":
                check(p.is_dir() and not p.is_symlink(),
                      f"落盘目录存在：{row['actual_rel']}")
            elif row["kind"] == "symlink":
                check(p.is_symlink(), f"落盘符号链接存在：{row['actual_rel']}")
                check(os.readlink(p) == row["new_link_target"],
                      f"链接串已重写：{ap} -> {row['new_link_target']}")
                check(os.path.exists(p),
                      f"链接可跟随到真实目标：{row['actual_rel']}")

        # --- 三个跨目录链接的具体指向 ---
        check(os.readlink(root / "links/to_notes") == "../Docs/notes.txt",
              "links/to_notes 旧目标 ../docs/notes.txt 被改写为 ../Docs/notes.txt")
        check(os.readlink(root / "links/to_guide") == "../Docs/guide.txt",
              "links/to_guide 指向 Docs/guide.txt")
        check(os.readlink(root / "bin/show_config") == "../DATA/config.json",
              "bin/show_config 跟随 data→DATA 合并改写为 ../DATA/config.json")
        check((root / "links/to_notes").read_text(encoding="utf-8").startswith(
            "ARCHIVE-CONTENT: docs/notes.txt"),
            "通过重写后的链接能读到原归档文件内容")
        check(json.loads((root / "bin/show_config").read_text())["expect_actual"]
              == "DATA/config.json",
              "通过 show_config 链接读到 config.json 内容")

        # --- 所有文件/链接的实际路径在 CI 命名空间内互不相同（不互相盖） ---
        content_rows = [r for r in report.rows if r["kind"] in ("file", "symlink")]
        keys = [ci_key(r["actual_rel"]) for r in content_rows]
        check(len(keys) == len(set(keys)), "本批所有文件/链接实际落盘路径 CI 唯一")
        # 目录行允许重复指向同一实际目录，但仅限“同名目录合用”处置
        actual_to_rows: dict[str, list[dict]] = {}
        for r in report.rows:
            actual_to_rows.setdefault(r["actual_rel"], []).append(r)
        shared_ok = all(
            all(r["kind"] == "dir" and r["disposition"] == "merge-dir" for r in rs)
            for rs in actual_to_rows.values() if len(rs) > 1
        )
        check(shared_ok, "同一实际目录只可能由多个合用的目录条目共享")
        check(actual_to_rows["Docs"] and {r["archive_path"] for r in actual_to_rows["Docs"]}
              == {"Docs", "docs"}, "Docs/ 实际目录由归档 Docs 与 docs 合用")

        # --- 重复还原：已有结果也进入判重索引，旧产物不被覆盖 ---
        report2 = restore_tar(CASE_TAR, root, tar_name=CASE_TAR.name)
        rows2 = {r["archive_path"]: r for r in report2.rows}
        check(report2.status == "committed", "第二次还原同样成功（幂等追加）")
        check((root / rep_actual).read_bytes() == entries["Report.txt"].data,
              "第一次还原的改位文件在第二次还原后内容不变")
        check(rows2["Report.txt"]["actual_rel"] != rep_actual,
              "第二次的 Report.txt 因第一批产物占位而再次改位")
        check((root / "REPORT.TXT").read_text(encoding="utf-8").find(
            "LEGACY-MARKER: REPORT.TXT") >= 0,
              "重复还原后种子 REPORT.TXT 仍未被覆盖")
        print(f"  ℹ️ 第二次 Report.txt 实际落盘：{rows2['Report.txt']['actual_rel']}")


# ---------------------------------------------------------------------------
# 测试 2：干净目标上的跨目录链接包
# ---------------------------------------------------------------------------

def test_crossdir_links() -> None:
    with tempfile.TemporaryDirectory(prefix="ci-cross-") as td:
        root = Path(td) / "target"
        report = restore_tar(CROSS_TAR, root)
        check(report.status == "committed", "crossdir-links 还原成功")
        check(report.counts["links_rewritten"] == 4, "4 个链接全部重写")
        expected = {
            "pages/link_logo": "../assets/logo.dat",
            "pages/link_style": "../assets/style.css",
            "deep/links/doc_link": "../nested/doc.txt",
            "root_logo_link": "assets/logo.dat",
        }
        for link_rel, want in expected.items():
            p = root / link_rel
            check(p.is_symlink() and os.readlink(p) == want,
                  f"{link_rel} -> {want}（实际 {os.readlink(p) if p.is_symlink() else '非链接'}）")
            check(os.path.exists(p), f"{link_rel} 跟随成功")
        check((root / "pages/link_logo").read_bytes().startswith(b"\x89PNG"),
              "跨目录链接读到 logo 二进制内容")


# ---------------------------------------------------------------------------
# 测试 3：坏链接 → 规划失败，整批不生效
# ---------------------------------------------------------------------------

def test_bad_link_atomic() -> None:
    with tempfile.TemporaryDirectory(prefix="ci-bad-") as td:
        root = Path(td) / "target"
        seed_demo(root)
        before = sorted(p.relative_to(root).as_posix()
                        for p in root.rglob("*") if p != root)
        try:
            restore_tar(BAD_TAR, root)
            check(False, "bad-link 应当抛出 PlanError")
        except PlanError as exc:
            check(exc.stage == "plan", f"失败阶段为 plan（实际 {exc.stage}）")
            check("符号链接" in str(exc) and "普通文件" in str(exc),
                  f"错误信息指明链接目标不明：{str(exc)[:80]}")
        except RestoreError as exc:  # noqa: BLE001
            check(False, f"期望 PlanError，实际 {type(exc).__name__}: {exc}")

        after = sorted(p.relative_to(root).as_posix()
                      for p in root.rglob("*") if p != root)
        check(before == after, "失败后目标目录内容与还原前完全一致（整批未生效）")
        check(not (root / "ok.txt").exists(), "包内 ok.txt 没有落盘")
        check(not (root / "links").exists(), "包内 links/ 目录没有落盘")


# ---------------------------------------------------------------------------
# 测试 4：写入中途失败 → 日志回滚，本批内容全部清除
# ---------------------------------------------------------------------------

def test_write_failure_rollback() -> None:
    with tempfile.TemporaryDirectory(prefix="ci-writefail-") as td:
        tar_path = Path(td) / "fault.tar"
        b = TarBuilder()
        b.file("a.txt", "A" * 200)
        b.dir("dir")
        b.file("dir/b.txt", "B" * 200)
        b.file("dir/c.txt", "C" * 200)
        b.write(tar_path)

        root = Path(td) / "target"

        def fault(pe) -> None:
            if pe.archive_path == "dir/c.txt":
                raise RuntimeError("injected disk write failure")

        try:
            restore_tar(tar_path, root, fault=fault)
            check(False, "注入写入失败后应当抛出 ApplyError")
        except ApplyError as exc:
            check(exc.stage == "apply", f"失败阶段为 apply（实际 {exc.stage}）")
            check("injected disk write failure" in str(exc),
                  f"异常包含注入原因：{str(exc)[:100]}")
        except RestoreError as exc:  # noqa: BLE001
            check(False, f"期望 ApplyError，实际 {type(exc).__name__}: {exc}")

        leftovers = [p.relative_to(root).as_posix() for p in root.rglob("*")]
        check(leftovers == [], f"回滚后无任何本批残留（残留：{leftovers}）")
        check(not (root / "a.txt").exists(), "先写入的 a.txt 已被回滚删除")
        check(not (root / "dir").exists(), "新建的 dir/ 已在文件删除后空目录回滚")


# ---------------------------------------------------------------------------
# 测试 5：真实权限写入失败（非 root 时）
# ---------------------------------------------------------------------------

def test_permission_failure() -> None:
    if os.geteuid() == 0:
        print("  ⏭️  以 root 运行，chmod 只读无法阻止写入，跳过权限用例")
        return
    with tempfile.TemporaryDirectory(prefix="ci-perm-") as td:
        root = Path(td) / "ro-target"
        root.mkdir()
        os.chmod(root, 0o555)
        try:
            try:
                restore_tar(CROSS_TAR, root)
                check(False, "只读目标应当写入失败")
            except ApplyError as exc:
                check("Permission denied" in str(exc) or "权限" in str(exc) or
                      "拒绝写入" in str(exc),
                      f"只读目录写入被拒绝并回滚：{str(exc)[:100]}")
            except RestoreError as exc:  # noqa: BLE001
                check(False, f"期望 ApplyError，实际 {type(exc).__name__}: {exc}")
            leftovers = [p.relative_to(root).as_posix() for p in root.rglob("*")]
            check(leftovers == [], f"权限失败后无残留（{leftovers}）")
        finally:
            os.chmod(root, 0o755)


# ---------------------------------------------------------------------------
# 测试 6：路径安全单元检查
# ---------------------------------------------------------------------------

def test_path_safety_units() -> None:
    for bad in ("/etc/passwd", "../x", "a/../../b", "a/\x00b"):
        try:
            normalize_archive_path(bad)
            check(False, f"危险归档路径应被拒绝：{bad!r}")
        except ArchiveError:
            check(True, f"危险归档路径被拒绝：{bad!r}")
    check(normalize_archive_path("./a/./b/") == "a/b", "规范化 ./ 与空段")
    try:
        resolve_link_target("links", "../../etc/passwd")
        check(False, "逃逸链接目标应被拒绝")
    except ArchiveError:
        check(True, "resolve_link_target 拒绝 ../ 逃逸")
    check(resolve_link_target("links", "../docs/notes.txt") == "docs/notes.txt",
          "相对链接词法解析正确")


# ---------------------------------------------------------------------------
# 测试 7：Flask 网页端到端（test client）
# ---------------------------------------------------------------------------

def test_flask_http() -> None:
    try:
        from app.web import create_app
    except ImportError as exc:
        print(f"  ⏭️  未安装 Flask（{exc}），跳过 HTTP 用例")
        return

    with tempfile.TemporaryDirectory(prefix="ci-http-") as td:
        td = Path(td)
        root = td / "web-target"
        data_dir = td / "data"
        app = create_app({
            "DATA_DIR": str(data_dir),
            "RESTORE_ROOT": str(root),
            "SECRET_KEY": "selftest-secret",
        })
        app.testing = True
        client = app.test_client()

        resp = client.get("/healthz")
        check(resp.status_code == 200 and resp.get_json()["ok"] is True,
              "GET /healthz 200")

        resp = client.get("/")
        check(resp.status_code == 200 and "上传 TAR".encode() in resp.data,
              "GET / 渲染上传页")

        # 先种旧文件
        resp = client.post("/demo/seed")
        check(resp.status_code == 302, "POST /demo/seed 重定向")
        resp = client.get("/")
        check("REPORT.TXT".encode() in resp.data, "首页显示种子旧文件 REPORT.TXT")

        # 上传核心样包
        with open(CASE_TAR, "rb") as fh:
            resp = client.post(
                "/restore",
                data={"tar": (fh, "case-collision.tar")},
                content_type="multipart/form-data",
            )
        text = resp.get_data(as_text=True)
        check(resp.status_code == 200, f"POST /restore 成功返回结果页（状态 {resp.status_code}）")
        check("备份路径" in text and "实际落盘路径" in text,
              "结果页包含“备份路径 → 实际落盘路径”表")
        for needle in ("Docs/notes.txt", "DATA/config.json",
                       "Report.restored-1.txt", "report.restored-2.txt",
                       "../Docs/notes.txt", "../DATA/config.json",
                       "撞名改位", "同名目录合用", "链接已重指"):
            check(needle in text, f"结果页包含关键映射/处置：{needle}")

        # 报告持久化 + 回看
        report_files = list((data_dir / "reports").glob("*.json"))
        check(len(report_files) == 1, "成功报告已持久化为 JSON")
        rid = report_files[0].stem
        resp = client.get(f"/reports/{rid}")
        check(resp.status_code == 200 and "Docs/notes.txt" in resp.get_data(as_text=True),
              "GET /reports/<id> 可回看报告")

        # 坏链接上传 → 422 错误页，目标不变
        before = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
        with open(BAD_TAR, "rb") as fh:
            resp = client.post(
                "/restore",
                data={"tar": (fh, "bad-link.tar")},
                content_type="multipart/form-data",
            )
        text = resp.get_data(as_text=True)
        check(resp.status_code == 422, f"坏链接返回 422（实际 {resp.status_code}）")
        check("整批未生效" in text and "符号链接" in text,
              "错误页说明整批未生效与链接原因")
        after = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
        check(before == after, "HTTP 失败批次没有改动目标目录")
        bad_reports = list((data_dir / "reports").glob("*.json"))
        check(len(bad_reports) == 2, "失败报告也已持久化（共 2 份）")
        bad_rid = sorted(bad_reports, key=lambda p: p.stat().st_mtime)[-1].stem
        resp = client.get(f"/reports/{bad_rid}")
        check(resp.status_code == 422 and "整批未生效" in resp.get_data(as_text=True),
              "失败报告回看渲染错误页")

        # 非 TAR 文件
        bad_upload = td / "notes.txt"
        bad_upload.write_text("not a tar", encoding="utf-8")
        with open(bad_upload, "rb") as fh:
            resp = client.post(
                "/restore",
                data={"tar": (fh, "notes.txt")},
                content_type="multipart/form-data",
            )
        check(resp.status_code == 422 and "仅支持" in resp.get_data(as_text=True),
              "非 TAR 上传被拒绝（422）")

        # 缺少文件字段
        resp = client.post("/restore", data={}, content_type="multipart/form-data")
        check(resp.status_code == 422, "缺少上传字段返回 422")

        # 重置演示目录
        resp = client.post("/demo/reset")
        check(resp.status_code == 302, "POST /demo/reset 重定向")
        check(list(root.iterdir()) == [], "重置后目标目录为空")


# ---------------------------------------------------------------------------
# 测试 8：CLI 入口
# ---------------------------------------------------------------------------

def test_cli() -> None:
    from app.cli import main

    with tempfile.TemporaryDirectory(prefix="ci-cli-") as td:
        root = Path(td) / "target"
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(["restore", "--tar", str(CROSS_TAR),
                       "--target", str(root), "--json"])
        out = buf.getvalue()
        check(rc == 0, f"CLI restore 退出码 0（实际 {rc}）")
        data = json.loads(out)
        check(data["status"] == "committed" and data["total_entries"] == 13,
              "CLI --json 输出合法报告且条目数正确")
        check((root / "pages/link_logo").is_symlink(), "CLI 还原结果落盘")

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = main(["seed", "--target", str(root)])
        check(rc2 == 0 and "REPORT.TXT" in buf2.getvalue(), "CLI seed 可运行")


def main_run() -> int:
    ensure_packages()
    tests = [
        ("路径安全单元", test_path_safety_units),
        ("撞名恢复+目录合用+链接重写（引擎）", test_case_collision_engine),
        ("跨目录链接包（引擎）", test_crossdir_links),
        ("坏链接整批失败（引擎）", test_bad_link_atomic),
        ("写入失败注入回滚（引擎）", test_write_failure_rollback),
        ("只读目录真实权限失败", test_permission_failure),
        ("Flask 网页端到端", test_flask_http),
        ("CLI 入口", test_cli),
    ]
    for name, fn in tests:
        run_test(name, fn)

    print("\n" + "=" * 64)
    print(f"自测结果：通过 {PASS} 项，失败 {FAIL} 项")
    if FAILURES:
        print("失败项：")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print("🎉 全部自测通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main_run())
