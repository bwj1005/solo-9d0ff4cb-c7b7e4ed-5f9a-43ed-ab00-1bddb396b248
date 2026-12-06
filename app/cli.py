"""命令行工具：seed / reset / restore。

示例：
    python -m app.cli seed   --target data/demo_target
    python -m app.cli restore --tar samples/packages/case-collision.tar \
        --target data/demo_target [--json]
    python -m app.cli reset  --target data/demo_target
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .engine import RestoreError, restore_tar
from .seed import list_tree, reset_demo, seed_demo


def _cmd_seed(args: argparse.Namespace) -> int:
    created = seed_demo(args.target)
    if created:
        print("已写入演示旧文件:")
        for rel in created:
            print(f"  + {rel}")
    else:
        print("演示旧文件均已存在，未改动。")
    return 0


def _cmd_reset(args: argparse.Namespace) -> int:
    removed = reset_demo(args.target)
    print(f"已清空 {args.target}，删除顶层条目 {len(removed)} 个。")
    return 0


def _cmd_restore(args: argparse.Namespace) -> int:
    try:
        report = restore_tar(args.tar, args.target, tar_name=Path(args.tar).name)
    except RestoreError as exc:
        print(f"还原失败（阶段={exc.stage}，整批未生效）：{exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report.to_json(), ensure_ascii=False, indent=2))
        return 0

    print(f"还原成功并已提交：{report.tar_name} -> {report.target_root}")
    c = report.counts
    print(
        f"条目 {c['entries']}（文件 {c['files']} / 目录 {c['dirs']} / "
        f"符号链接 {c['symlinks']}）；直接落盘 {c['created']}，"
        f"目录合用 {c['merged']}，撞名改位 {c['relocated']}，"
        f"链接重写 {c['links_rewritten']}；耗时 {c.get('elapsed_ms')} ms"
    )
    print(f"{'备份路径':<34} {'类型':<8} {'处置':<14} 实际落盘路径 / 链接")
    print("-" * 110)
    for row in report.rows:
        tail = row["actual_rel"]
        if row["kind"] == "symlink":
            tail += f"  ->  {row['new_link_target']}"
        print(
            f"{row['archive_path']:<34} {row['kind_label']:<8} "
            f"{row['disposition_label']:<14} {tail}"
        )
    if args.tree:
        print("\n目标盘当前内容：")
        for e in list_tree(args.target):
            print(f"  {'  ' * (e.depth - 1)}{e.rel}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="大小写不敏感 TAR 还原演示工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_seed = sub.add_parser("seed", help="写入演示用旧文件")
    p_seed.add_argument("--target", default="data/demo_target")
    p_seed.set_defaults(func=_cmd_seed)

    p_reset = sub.add_parser("reset", help="清空演示目录")
    p_reset.add_argument("--target", default="data/demo_target")
    p_reset.set_defaults(func=_cmd_reset)

    p_restore = sub.add_parser("restore", help="还原 TAR 到目标目录")
    p_restore.add_argument("--tar", required=True)
    p_restore.add_argument("--target", default="data/demo_target")
    p_restore.add_argument("--json", action="store_true", help="输出 JSON 报告")
    p_restore.add_argument("--tree", action="store_true", help="还原后列出目标树")
    p_restore.set_defaults(func=_cmd_restore)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
