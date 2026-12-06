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
    sweep_tmp_files,
)
from app.seed import list_tree, seed_demo  # noqa: E402
from app import tararchive  # noqa: E402
from app.tararchive import (  # noqa: E402
    ArchiveError,
    normalize_archive_path,
    resolve_link_target,
    stream_tar,
)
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
    """以流式方式读包，返回 {归档路径: ArchiveEntry}（仅元数据）。"""
    reader = stream_tar(tar)
    try:
        return {e.path: e for e in reader.entries}, reader
    except Exception:
        reader.close()
        raise


def entry_bytes(reader, entry) -> bytes:
    """从暂存区读出某条目正文（仅测试里小文件用，生产路径始终分块）。"""
    with reader.open(entry) as fh:
        return fh.read()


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
        entries_meta, case_reader = read_tar_entries(CASE_TAR)
        try:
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
                    check(p.read_bytes() == entry_bytes(case_reader, entries_meta[ap]),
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
        finally:
            case_reader.close()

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
        with stream_tar(CASE_TAR) as r2:
            report_bytes = entry_bytes(r2, r2.get("Report.txt"))
        check((root / rep_actual).read_bytes() == report_bytes,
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


# ---------------------------------------------------------------------------
# 测试 9：流式读取——正文不进内存、暂存目录用后即清（引擎层）
# ---------------------------------------------------------------------------

def _make_big_tar(path: Path, file_size: int) -> None:
    """生成含单个大普通文件的 tar（用可重复的分块模式填充，避免大 bytes 常驻）。"""
    import tarfile

    block = (b"STREAM-PATTERN-" * 4096)[: 64 * 1024]  # 64KiB 一块

    class _Gen:
        """按需产出块的只读文件对象：tarfile 每次 read 只拿到一小块。"""

        def __init__(self, total: int) -> None:
            self.left = total

        def read(self, n: int = -1) -> bytes:
            if self.left <= 0:
                return b""
            take = min(len(block), self.left, n if n and n > 0 else self.left)
            self.left -= take
            return block[:take]

    with tarfile.open(path, "w", format=tarfile.USTAR_FORMAT) as tf:
        info = tarfile.TarInfo(name="big.bin")
        info.mtime = 1_700_000_000
        info.mode = 0o644
        info.size = file_size
        tf.addfile(info, _Gen(file_size))


def test_streaming_memory_and_spool() -> None:
    import tracemalloc

    with tempfile.TemporaryDirectory(prefix="ci-stream-") as td:
        td = Path(td)
        spool_dir = td / "spool"
        spool_dir.mkdir()
        tar_path = td / "big.tar"
        target = td / "target"
        size = 90 * 1024 * 1024  # 90 MiB 单文件（低于 128 MiB 总量/32 MiB 单文件？）
        # 单文件上限 32 MiB：为同时验证“单文件超限仍受保护”与“大总量不占内存”，
        # 这里把上限临时调高，让 90 MiB 文件可流过，测完即恢复。
        old_file_limit = tararchive.MAX_FILE_BYTES
        tararchive.MAX_FILE_BYTES = 128 * 1024 * 1024
        try:
            _make_big_tar(tar_path, size)

            # 1) 读取阶段内存：tracemalloc 峰值与文件大小无关（应远小于文件大小）
            tracemalloc.start()
            base = tracemalloc.take_snapshot()
            reader = stream_tar(tar_path, spool_dir=spool_dir)
            peak = tracemalloc.take_snapshot().compare_to(base, "filename")
            tracemalloc.stop()
            growth = sum(stat.size_diff for stat in peak if stat.size_diff > 0)
            check(reader.total_bytes == size,
                  f"流式读取累计字节正确：{reader.total_bytes}")
            check(growth < 8 * 1024 * 1024,
                  f"读取 90MiB 文件的 Python 堆增长 < 8MiB（实际 {growth/1024/1024:.2f} MiB）")

            # 2) 暂存文件落在私有目录，且大小等于正文
            entry = reader.get("big.bin")
            check(entry is not None and entry.kind == "file", "大文件条目元数据存在")
            sp = reader.spool_path(entry)
            check(sp.is_file() and sp.stat().st_size == size,
                  "正文在暂存盘上、大小一致，未整体进内存")
            spool_root = reader.spool_root
            check(str(spool_root).startswith(str(spool_dir)),
                  "暂存目录位于配置的 SPOOL_DIR 下的私有子目录")

            # 3) 走完整 restore：峰值内存同样与体积无关
            tracemalloc.start()
            base2 = tracemalloc.take_snapshot()
            report = restore_tar(tar_path, target, spool_dir=spool_dir)
            growth2 = sum(
                s.size_diff for s in
                tracemalloc.take_snapshot().compare_to(base2, "filename")
                if s.size_diff > 0
            )
            tracemalloc.stop()
            check(report.status == "committed", "90MiB 流式还原提交成功")
            check((target / "big.bin").stat().st_size == size,
                  "大文件实际落盘字节数正确")
            check(growth2 < 16 * 1024 * 1024,
                  f"还原 90MiB 文件的 Python 堆增长 < 16MiB（实际 {growth2/1024/1024:.2f} MiB）")

            # 4) reader 关闭后整个暂存目录被清掉
            reader.close()
            check(not spool_root.exists(),
                  "ArchiveReader.close 后私有暂存目录整体删除")
            check(list(spool_dir.iterdir()) == [],
                  "SPOOL_DIR 下没有遗留暂存内容")
        finally:
            tararchive.MAX_FILE_BYTES = old_file_limit


# ---------------------------------------------------------------------------
# 测试 10：并发交错——大包读档（锁外）不阻塞另一页小包先恢复完
# ---------------------------------------------------------------------------

def _restore_worker(tar_path: str, target: str, spool: str,
                    gate_file: str, done_file: str) -> None:
    """子进程入口：在读档阶段（提交锁之外）等门闸，再完成恢复。"""
    import time as _time

    def _hook(_path: str, _kind: str) -> None:
        # 每读完一个成员都检查门闸：此时大包还停留在流式读档阶段，
        # 既没有持有目标盘的提交锁，也没有写过目标盘
        deadline = _time.time() + 60
        while not os.path.exists(gate_file) and _time.time() < deadline:
            _time.sleep(0.02)

    tararchive.TEST_MEMBER_HOOK = _hook
    try:
        restore_tar(tar_path, target, spool_dir=spool)
        Path(done_file).write_text("committed", encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        Path(done_file).write_text(f"error:{exc}", encoding="utf-8")


def test_concurrent_interleave() -> None:
    import multiprocessing
    import time

    with tempfile.TemporaryDirectory(prefix="ci-conc-") as td:
        td = Path(td)
        spool_dir = td / "spool"
        spool_dir.mkdir()
        target = td / "target"
        seed_demo(target)  # 预置 REPORT.TXT，制造 CI 撞名

        # 大包：多个低于单文件上限（32MiB）但总量很大的成员，
        # 让“读档/流式暂存”阶段足够长，制造门闸窗口
        big_tar = td / "big.tar"
        import tarfile as _tarfile

        block = (b"BIG-PAYLOAD-" * 4096)[: 64 * 1024]

        class _Gen:
            def __init__(self, total: int) -> None:
                self.left = total

            def read(self, n: int = -1) -> bytes:
                if self.left <= 0:
                    return b""
                take = min(len(block), self.left, n if n and n > 0 else self.left)
                self.left -= take
                return block[:take]

        big_total = 80 * 1024 * 1024  # 80MiB，单文件 16MiB，均在默认限额内
        with _tarfile.open(big_tar, "w", format=_tarfile.USTAR_FORMAT) as tf:
            for i in range(5):
                info = _tarfile.TarInfo(name=f"big/part{i}.bin")
                info.mtime = 1_700_000_000
                info.mode = 0o644
                info.size = 16 * 1024 * 1024
                tf.addfile(info, _Gen(info.size))

        # 小包：与种子 REPORT.TXT CI 撞名
        small_tar = td / "small.tar"
        TarBuilder().file("report.txt", "SMALL-PACKAGE-CONTENT\n").write(small_tar)

        ctx = multiprocessing.get_context("fork")
        big_gate = td / "big-gate"
        big_done = td / "big-done"
        small_done = td / "small-done"

        # 门闸文件不存在：大包子进程会停在 restore_tar 入口等待（尚未持提交锁）
        p_big = ctx.Process(
            target=_restore_worker,
            args=(str(big_tar), str(target), str(spool_dir),
                  str(big_gate), str(big_done)),
        )
        p_big.start()

        # 给大包一点时间进入等待，确认它没有抢先提交（目标盘没有 big/ 目录）
        time.sleep(1.0)
        check(not (target / "big").exists(),
              "大包被门闸挡在提交前，目标盘尚无其内容")

        # 另一页上传小包：全程没有竞争者持锁，应立即恢复完
        t0 = time.time()
        rep = restore_tar(small_tar, target, spool_dir=spool_dir)
        small_elapsed = time.time() - t0
        small_row = next(r for r in rep.rows if r["archive_path"] == "report.txt")
        check(small_row["actual_rel"].startswith("report.restored-"),
              f"小包按当时盘上 REPORT.TXT 做 CI 判重改位：{small_row['actual_rel']}")
        check((target / small_row["actual_rel"]).read_text()
              == "SMALL-PACKAGE-CONTENT\n", "小包内容正确落盘")
        check((target / "REPORT.TXT").is_file(), "盘上旧文件 REPORT.TXT 照留")
        Path(str(small_done)).write_text("committed", encoding="utf-8")

        # 放行大包，等待其完成
        big_gate.write_text("go", encoding="utf-8")
        p_big.join(timeout=120)
        check(p_big.exitcode == 0, f"大包子进程正常退出（exit={p_big.exitcode}）")
        check(big_done.read_text() == "committed",
              f"大包最终提交成功（标记：{big_done.read_text()[:80]}）")
        check(all((target / f"big/part{i}.bin").stat().st_size == 16 * 1024 * 1024
                  for i in range(5)),
              "大包 5×16MiB 文件完整落盘")
        check(small_elapsed < 10,
              f"小包无需等大包，快速恢复完（用时 {small_elapsed:.2f}s）")

        # 两批共存在同一 CI 盘上，互不覆盖
        check((target / "REPORT.TXT").is_file()
              and (target / small_row["actual_rel"]).is_file()
              and (target / "big/part0.bin").is_file(),
              "大包、小包、旧文件三类内容同时保留")

        # 同进程多线程场景：提交锁仍然串行化（后到者等先到者释放，结果不交错）
        order: list[str] = []
        import threading

        def run_one(name: str, hold) -> None:
            def hook(_pe):
                order.append(f"{name}-in-commit")
                hold.wait(timeout=10)

            tar = td / f"{name}.tar"
            TarBuilder().file(f"{name}.txt", name.upper().encode() + b"\n").write(tar)
            restore_tar(tar, target, spool_dir=spool_dir, on_verify=hook)
            order.append(f"{name}-committed")

        hold_a = threading.Event()
        t1 = threading.Thread(target=run_one, args=("alpha", hold_a))
        t2 = threading.Thread(target=run_one, args=("beta", threading.Event()))
        t1.start()
        time.sleep(0.5)
        t2.start()
        time.sleep(0.5)
        hold_a.set()
        t1.join(30)
        t2.join(30)
        check(order == ["alpha-in-commit", "alpha-committed",
                        "beta-in-commit", "beta-committed"],
              f"同盘提交被 flock 严格串行化，无交错（顺序：{order}）")


# ---------------------------------------------------------------------------
# 测试 11：读档/写盘/校验失败——回滚本批、清扫临时文件、暂存目录删除
# ---------------------------------------------------------------------------

def test_failure_cleanup() -> None:
    with tempfile.TemporaryDirectory(prefix="ci-cleanup-") as td:
        td = Path(td)
        spool_dir = td / "spool"
        spool_dir.mkdir()
        target = td / "target"
        target.mkdir()

        # 预置一个伪造的历史临时文件，验证 sweep 只清本应用前缀
        stale = target / ".restore-tmp-stale.old"
        stale.write_text("stale", encoding="utf-8")
        keep = target / "keep-me.txt"
        keep.write_text("user file", encoding="utf-8")

        tar_path = td / "fault.tar"
        b = TarBuilder()
        b.file("a.txt", "A" * 1024)
        b.dir("dir")
        b.file("dir/b.txt", "B" * 1024)
        b.file("dir/c.txt", "C" * 1024)
        b.write(tar_path)

        def fault(pe) -> None:
            if pe.archive_path == "dir/c.txt":
                raise RuntimeError("injected disk write failure")

        spool_roots_before = {p.name for p in spool_dir.iterdir()}
        try:
            restore_tar(tar_path, target, spool_dir=spool_dir, fault=fault)
            check(False, "注入失败后应抛 ApplyError")
        except ApplyError as exc:
            check(exc.stage == "apply", f"失败阶段 apply（实际 {exc.stage}）")

        # 本批新增全部撤销；本应用前缀的临时文件（含预置的历史残留）一并清扫，
        # 但不带前缀的用户旧文件原样保留
        leftovers = sorted(p.relative_to(target).as_posix()
                           for p in target.rglob("*") if p != target)
        check(leftovers == ["keep-me.txt"],
              f"回滚+清扫后只剩用户旧文件（实际 {leftovers}）")
        check(not (target / "a.txt").exists(), "a.txt 已回滚")
        check(not (target / "dir").exists(), "新建 dir/ 已回滚")
        check(not stale.exists(), "失败路径同步清掉了历史 .restore-tmp- 临时文件")

        # 新一轮成功提交：用户文件仍在，新批次正常落盘且无临时文件残留
        good_tar = td / "good.tar"
        TarBuilder().file("ok.txt", "OK\n").write(good_tar)
        rep = restore_tar(good_tar, target, spool_dir=spool_dir)
        check(rep.status == "committed", "清扫后新批次可正常提交")
        check(keep.read_text() == "user file", "盘上旧用户文件原样保留")
        check((target / "ok.txt").read_text() == "OK\n", "新批次文件落盘")

        # 任何时候 SPOOL_DIR 都没有遗留私有暂存目录
        check(
            {p.name for p in spool_dir.iterdir()} == spool_roots_before,
            "成功/失败两条路径结束后暂存目录均被清理干净",
        )

        # 目标盘内不存在任何残留的 .restore-tmp- 文件
        check(not any(p.name.startswith(".restore-tmp-") for p in target.rglob("*")),
              "目标盘无本应用临时文件残留")


# ---------------------------------------------------------------------------
# 测试 12：归档内重复路径取最后一条；流式限额仍然生效
# ---------------------------------------------------------------------------

def test_duplicate_members_and_limits() -> None:
    with tempfile.TemporaryDirectory(prefix="ci-dup-") as td:
        td = Path(td)
        spool_dir = td / "spool"
        spool_dir.mkdir()
        target = td / "target"

        # 同一规范化路径出现两次：后者覆盖前者
        dup_tar = td / "dup.tar"
        b = TarBuilder()
        b.file("same.txt", "FIRST-VERSION\n")
        b.file("same.txt", "SECOND-LAST-WINS\n")
        b.write(dup_tar)

        with stream_tar(dup_tar, spool_dir=spool_dir) as reader:
            check(len(reader.entries) == 1, "重复归档路径去重后只剩一条")
            e = reader.get("same.txt")
            check(entry_bytes(reader, e) == b"SECOND-LAST-WINS\n",
                  "规范化后相同路径取最后一条内容")
            check(reader.total_bytes == len(b"SECOND-LAST-WINS\n"),
                  "被覆盖成员的暂存字节已回收，总量按最后一条计")

        rep = restore_tar(dup_tar, target, spool_dir=spool_dir)
        check((target / "same.txt").read_text() == "SECOND-LAST-WINS\n",
              "落盘内容为最后一条成员")
        check(rep.total_entries == 1, "报告只含一条归档条目")

        # 单文件超限：流式读取中途报错，构造器自清暂存目录
        big_tar = td / "oversize.tar"
        old_limit = tararchive.MAX_FILE_BYTES
        tararchive.MAX_FILE_BYTES = 1024  # 1 KiB 临时上限
        spool_before = set(spool_dir.iterdir())
        try:
            TarBuilder().file("too-big.bin", "Z" * 4096).write(big_tar)
            try:
                stream_tar(big_tar, spool_dir=spool_dir)
                check(False, "超单文件上限应被拒绝")
            except ArchiveError as exc:
                check("单文件上限" in str(exc), f"流式限额报错信息正确：{exc}")
            check(set(spool_dir.iterdir()) == spool_before,
                  "超限中止后私有暂存目录已构造器自清，SPOOL_DIR 无残留")
        finally:
            tararchive.MAX_FILE_BYTES = old_limit


def main_run() -> int:
    ensure_packages()
    tests = [
        ("路径安全单元", test_path_safety_units),
        ("撞名恢复+目录合用+链接重写（引擎）", test_case_collision_engine),
        ("跨目录链接包（引擎）", test_crossdir_links),
        ("坏链接整批失败（引擎）", test_bad_link_atomic),
        ("写入失败注入回滚（引擎）", test_write_failure_rollback),
        ("只读目录真实权限失败", test_permission_failure),
        ("流式读取内存与暂存清理", test_streaming_memory_and_spool),
        ("并发交错：小包不被大包阻塞", test_concurrent_interleave),
        ("失败清理：回滚+临时文件+暂存", test_failure_cleanup),
        ("重复成员取最后一条与流式限额", test_duplicate_members_and_limits),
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
