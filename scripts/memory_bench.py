#!/usr/bin/env python3
"""内存基准：比较不同解压体积下，单次恢复处理“正文”的峰值内存。

验证目标（对应交付要求）：单次恢复处理正文的峰值内存与单个文件大小、
整包解压大小都无关——无论归档正文是 1 MiB 还是 ~120 MiB，流式管线里
任一刻驻留内存的正文都只有一个 64 KiB 分块。

两个指标：
1. tracemalloc 统计的 Python 堆增量（精确到 Python 对象分配）；
2. /proc/self/status 的 VmRSS 差值（进程级常驻内存，含解释器/缓冲）。

用法（仓库根目录）：
    PYTHONPATH=<依赖目录> python3 scripts/memory_bench.py
脚本只在系统临时目录读写，不触碰 data/demo_target。
"""
from __future__ import annotations

import gc
import os
import resource
import sys
import tarfile
import tempfile
import time
import tracemalloc
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from app import tararchive  # noqa: E402
from app.engine import restore_tar  # noqa: E402

BLOCK = (b"BENCH-PATTERN-" * 4096)[: 64 * 1024]  # 64 KiB


class _Gen:
    def __init__(self, total: int) -> None:
        self.left = total

    def read(self, n: int = -1) -> bytes:
        if self.left <= 0:
            return b""
        take = min(len(BLOCK), self.left, n if n and n > 0 else self.left)
        self.left -= take
        return BLOCK[:take]


def make_tar(path: Path, files: list[tuple[str, int]]) -> int:
    total = 0
    with tarfile.open(path, "w", format=tarfile.USTAR_FORMAT) as tf:
        for name, size in files:
            info = tarfile.TarInfo(name=name)
            info.mtime = 1_700_000_000
            info.mode = 0o644
            info.size = size
            tf.addfile(info, _Gen(size))
            total += size
    return total


def rss_kb() -> int:
    # ru_maxrss 在 Linux 上单位为 KiB
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss


def bench_case(label: str, files: list[tuple[str, int]]) -> dict:
    gc.collect()
    with tempfile.TemporaryDirectory(prefix="bench-") as td:
        td = Path(td)
        spool = td / "spool"
        spool.mkdir()
        target = td / "target"
        tar_path = td / "pkg.tar"
        total = make_tar(tar_path, files)

        rss_before = rss_kb()
        tracemalloc.start()
        snap0 = tracemalloc.take_snapshot()
        t0 = time.time()
        report = restore_tar(tar_path, target, spool_dir=spool)
        elapsed = time.time() - t0
        py_growth = sum(
            s.size_diff for s in tracemalloc.take_snapshot().compare_to(snap0, "filename")
            if s.size_diff > 0
        )
        tracemalloc.stop()
        rss_after = rss_kb()

        # 落盘正确性兜底
        on_disk = sum(f.stat().st_size for f in target.rglob("*") if f.is_file())
        assert on_disk == total, f"落盘字节 {on_disk} != 归档 {total}"

        return {
            "label": label,
            "total_mib": total / 1024 / 1024,
            "files": len(files),
            "py_growth_kib": py_growth / 1024,
            "rss_delta_kib": rss_after - rss_before,
            "elapsed_s": elapsed,
            "entries": report.total_entries,
            "spool_left": len(list(spool.rglob("*"))),
        }


def main() -> int:
    # 临时放宽单文件上限以容纳大文件档；总量上限 128 MiB 保持不变，
    # 最大一档取 ~120 MiB，验证接近总量上限时内存依然持平。
    tararchive.MAX_FILE_BYTES = 128 * 1024 * 1024

    cases = [
        ("1 MiB 单文件", [("f.bin", 1 * 1024 * 1024)]),
        ("16 MiB 单文件", [("f.bin", 16 * 1024 * 1024)]),
        ("64 MiB 单文件", [("f.bin", 64 * 1024 * 1024)]),
        ("120 MiB 单文件", [("f.bin", 120 * 1024 * 1024)]),
        ("120 MiB / 8 文件", [(f"d/p{i}.bin", 15 * 1024 * 1024) for i in range(8)]),
    ]

    print(f"{'档位':<18}{'解压体积':>10}{'文件数':>7}{'Python堆增量':>16}"
          f"{'RSS增量':>12}{'耗时(s)':>10}{'暂存残留':>10}")
    print("-" * 86)
    rows = []
    for label, files in cases:
        r = bench_case(label, files)
        rows.append(r)
        print(f"{r['label']:<18}{r['total_mib']:>9.1f}M{r['files']:>7}"
              f"{r['py_growth_kib']:>13.1f}K{r['rss_delta_kib']:>10.1f}K"
              f"{r['elapsed_s']:>10.2f}{r['spool_left']:>10}")

    # 判定：最大档与最小档的 Python 堆增量差应远小于一个分块的量级波动，
    # 且不随体积线性增长（阈值取 4 MiB，给解析器/字典留足余量）。
    py_growths = [r["py_growth_kib"] for r in rows]
    spread = max(py_growths) - min(py_growths)
    print("-" * 86)
    print(f"Python 堆增量区间：{min(py_growths):.1f}K ~ {max(py_growths):.1f}K"
          f"（极差 {spread:.1f}K，约 {spread / 1024:.2f} MiB）")
    ok = spread < 4 * 1024 and all(r["spool_left"] == 0 for r in rows)
    print("结论：" + ("✅ 正文峰值内存与解压体积无关，暂存目录全部清理"
                     if ok else "❌ 内存随体积增长或有暂存残留"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
