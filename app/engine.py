"""大小写不敏感共享盘模拟还原引擎。

核心规则（由应用而不是底层文件系统执行判重）：

1. 目标目录被视作一块“不区分大小写的共享盘”：用 ``casefold()`` 后的
   相对路径作为判重键。Linux 本机文件系统本身区分大小写，因此撞名时
   新条目不会覆盖旧条目，而是被安置到 ``<原名>.restored-<n><ext>`` 之类
   的空闲位置，并在报告中同时给出备份路径与实际落盘路径。
2. 同名（CI 相同）目录可以合用：归档目录映射到目标中已存在（或本批先
   落地）的目录，其子路径前缀随之改写。
3. 其他类型的路径撞名（文件撞文件、文件撞目录、符号链接撞任意条目）
   一律给新条目另找位置。
4. 归档内仅支持指向“归档内普通文件”的相对符号链接；规划阶段把链接
   目标解析到该普通文件的*实际落盘路径*，再按符号链接新位置重新计算
   相对链接串。目标不明（不存在 / 非普通文件 / 绝对 / 逃逸）时整批失败。
5. 规划阶段不写任何文件；应用阶段逐条写入并记录日志，任何写入/校验
   失败都按日志反向删除本批新建内容，保证整批不生效。目标中原有的
   文件与目录从不被覆盖或删除。
"""
from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import hashlib
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, Optional

from .tararchive import (
    ArchiveEntry,
    ArchiveError,
    ArchiveReader,
    resolve_link_target,
    stream_tar,
)

# 处置方式常量
DISP_CREATE = "create"            # 新落地
DISP_MERGE_DIR = "merge-dir"      # 与同名目录合用
DISP_RELOCATE = "relocate"        # 撞名后另找位置
DISP_LINK_REWRITTEN = "link-rewritten"  # 符号链接（同时可能伴随上述处置）

KIND_LABEL = {"dir": "目录", "file": "普通文件", "symlink": "符号链接"}


class RestoreError(Exception):
    """还原失败基类。stage 标识失败阶段。"""

    stage = "unknown"


class PlanError(RestoreError):
    """规划失败：尚未写入任何内容。"""

    stage = "plan"


class ApplyError(RestoreError):
    """写入/校验失败：已执行回滚，本批内容不生效。"""

    stage = "apply"


class RollbackError(ApplyError):
    """回滚本身也出错（极少见），需要人工检查目标目录。"""

    stage = "rollback"


def ci_key(rel_posix: str) -> str:
    """大小写不敏感判重键。路径分隔符 '/' 不受 casefold 影响。"""
    return rel_posix.casefold()


def split_name(name: str) -> tuple[str, str]:
    """拆分文件名主干与扩展名。

    与 os.path.splitext 行为一致：``.bashrc`` 的扩展名是空串，
    ``archive.tar.gz`` 只拆出 ``.gz``。
    """
    idx = name.rfind(".")
    if idx <= 0:  # 没有点，或点在首位（隐藏文件）
        return name, ""
    return name[:idx], name[idx:]


@dataclasses.dataclass
class Occupant:
    actual_rel: str          # 目标盘上的真实相对路径（保留实际大小写）
    kind: str                # dir / file / symlink
    origin: str              # 'target'（目标原有）| 'batch'（本批规划）


@dataclasses.dataclass
class PlannedEntry:
    archive_path: str
    kind: str
    actual_rel: str
    disposition: str
    source: ArchiveEntry
    in_archive: bool = True          # False 表示为补齐父链而合成的目录节点
    collision_with: Optional[str] = None
    old_link_target: Optional[str] = None
    new_link_target: Optional[str] = None
    note: str = ""

    def to_row(self) -> dict:
        return {
            "archive_path": self.archive_path,
            "kind": self.kind,
            "kind_label": KIND_LABEL.get(self.kind, self.kind),
            "actual_rel": self.actual_rel,
            "disposition": self.disposition,
            "disposition_label": DISPOSITION_LABEL.get(self.disposition, self.disposition),
            "collision_with": self.collision_with or "",
            "old_link_target": self.old_link_target or "",
            "new_link_target": self.new_link_target or "",
            "note": self.note,
        }


DISPOSITION_LABEL = {
    DISP_CREATE: "直接落盘",
    DISP_MERGE_DIR: "同名目录合用",
    DISP_RELOCATE: "撞名改位",
    DISP_LINK_REWRITTEN: "链接已重指",
}


@dataclasses.dataclass
class RestoreReport:
    id: str
    created_at: str
    tar_name: str
    target_root: str
    status: str                      # 'committed' | 'failed'
    total_entries: int
    counts: dict[str, int]
    rows: list[dict]
    error: Optional[dict] = None
    rollback_detail: Optional[str] = None

    def to_json(self) -> dict:
        return dataclasses.asdict(self)


# ---------------------------------------------------------------------------
# 目标盘扫描
# ---------------------------------------------------------------------------

def scan_target(root: Path) -> dict[str, Occupant]:
    """扫描目标目录现有内容，建立 CI 键 -> 实际路径 的索引。

    符号链接按链接本身登记，不跟随。root 不存在时返回空索引。
    """
    occupied: dict[str, Occupant] = {}
    if not root.exists() and not root.is_symlink():
        return occupied

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        # 目录本身（root 除外）
        if dp != root:
            rel = dp.relative_to(root).as_posix()
            occupied[ci_key(rel)] = Occupant(rel, "dir", "target")
        # os.walk 把符号链接目录放进 dirnames；需要单独识别，避免当目录遍历
        kept_dirs: list[str] = []
        for d in dirnames:
            p = dp / d
            rel = (p.relative_to(root)).as_posix()
            if p.is_symlink():
                occupied[ci_key(rel)] = Occupant(rel, "symlink", "target")
            else:
                kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for f in filenames:
            p = dp / f
            rel = (p.relative_to(root)).as_posix()
            if p.is_symlink():
                kind = "symlink"
            elif p.is_file():
                kind = "file"
            else:
                # 设备/FIFO 等：登记为 file 之外的占位，避免被覆盖逻辑误判
                kind = "other"
            occupied[ci_key(rel)] = Occupant(rel, kind, "target")
    return occupied


# ---------------------------------------------------------------------------
# 规划
# ---------------------------------------------------------------------------

def _alternative_rel(parent_actual: str, name: str, occupied: dict[str, Occupant]) -> str:
    """为撞名条目在同一父目录下寻找 CI 空闲的替代路径。"""
    stem, ext = split_name(name)
    for n in range(1, 100_000):
        cand_name = f"{stem}.restored-{n}{ext}"
        cand_rel = f"{parent_actual}/{cand_name}" if parent_actual else cand_name
        if ci_key(cand_rel) not in occupied:
            return cand_rel
    raise PlanError(f"无法为撞名条目 {name!r} 找到空闲替代位置")


def build_plan(target_root: Path, entries: list[ArchiveEntry]) -> list[PlannedEntry]:
    """纯规划：不写目标盘，返回有序的 PlannedEntry 列表。"""
    target_root.mkdir(parents=True, exist_ok=True)
    occupied = scan_target(target_root)

    # 以归档路径索引全部条目，并补齐缺失的祖先目录节点
    nodes: dict[str, ArchiveEntry] = {}
    for e in entries:
        nodes[e.path] = e

    for path in list(nodes.keys()):
        parts = path.split("/")
        for i in range(1, len(parts)):
            ancestor = "/".join(parts[:i])
            if ancestor not in nodes:
                nodes[ancestor] = ArchiveEntry(path=ancestor, kind="dir", size=0)

    # 祖先优先（深度升序），同深度按路径字典序，保证结果与 tar 内顺序无关、可复现
    ordered = sorted(nodes.values(), key=lambda e: (e.path.count("/"), e.path))

    path_to_actual: dict[str, str] = {}
    planned: list[PlannedEntry] = []

    for node in ordered:
        path = node.path
        parent_ap = path.rsplit("/", 1)[0] if "/" in path else ""
        name = path.rsplit("/", 1)[-1]
        parent_actual = path_to_actual.get(parent_ap, "")
        desired_rel = f"{parent_actual}/{name}" if parent_actual else name
        key = ci_key(desired_rel)
        occupant = occupied.get(key)

        collision_with: Optional[str] = None
        note_parts: list[str] = []

        if occupant is None:
            actual_rel = desired_rel
            disposition = DISP_CREATE
        elif node.kind == "dir" and occupant.kind == "dir":
            # 同名目录合用：映射到已存在（目标旧目录或本批先落地的目录）
            actual_rel = occupant.actual_rel
            disposition = DISP_MERGE_DIR
            collision_with = occupant.actual_rel
            if occupant.origin == "target":
                note_parts.append("与目标已有同名目录合用，目录内旧内容保留")
            else:
                note_parts.append("与本批大小写同名目录合用")
        else:
            actual_rel = _alternative_rel(parent_actual, name, occupied)
            disposition = DISP_RELOCATE
            collision_with = occupant.actual_rel
            note_parts.append(
                f"不区分大小写判重命中已占用路径 {occupant.actual_rel!r}"
                f"（{KIND_LABEL.get(occupant.kind, occupant.kind)}），新条目改置 {actual_rel!r}"
            )

        # 登记本批规划结果，后续条目（以及替代名编号）据此判重
        occupied[ci_key(actual_rel)] = Occupant(
            actual_rel=actual_rel, kind=node.kind, origin="batch"
        )
        path_to_actual[path] = actual_rel

        is_archive_entry = any(e.path == path for e in entries)
        planned.append(
            PlannedEntry(
                archive_path=path,
                kind=node.kind,
                actual_rel=actual_rel,
                disposition=disposition,
                source=node,
                in_archive=is_archive_entry,
                collision_with=collision_with,
                note="；".join(note_parts),
            )
        )

    # 第二遍：校验并重写符号链接目标（此时所有普通文件的实际路径都已确定）
    by_archive_path = {p.archive_path: p for p in planned}
    for pe in planned:
        if pe.kind != "symlink" or not pe.in_archive:
            continue
        linkname = pe.source.linkname or ""
        sym_dir_ap = pe.archive_path.rsplit("/", 1)[0] if "/" in pe.archive_path else ""
        try:
            target_ap = resolve_link_target(sym_dir_ap, linkname)
        except ArchiveError as exc:
            raise PlanError(f"符号链接 {pe.archive_path!r} 目标不明：{exc}") from exc

        target_pe = by_archive_path.get(target_ap)
        if target_pe is None or not target_pe.in_archive or target_pe.kind != "file":
            raise PlanError(
                f"符号链接 {pe.archive_path!r} 的目标 {linkname!r} 解析为归档内路径 "
                f"{target_ap!r}，但它不是归档中的普通文件；按要求整批不生效"
            )

        target_actual = target_pe.actual_rel
        sym_actual_dir = (
            pe.actual_rel.rsplit("/", 1)[0] if "/" in pe.actual_rel else ""
        )
        new_link = os.path.relpath(target_actual, start=sym_actual_dir)
        # os.path.relpath 在 Linux 上使用 '/'；规范一下
        new_link = new_link.replace(os.sep, "/")
        pe.old_link_target = linkname
        pe.new_link_target = new_link
        if pe.disposition == DISP_CREATE:
            pe.disposition = DISP_LINK_REWRITTEN
        pe.note = (
            (pe.note + "；" if pe.note else "")
            + f"相对链接已按目标新路径重写：{linkname} -> {new_link}"
        )

    return planned


# ---------------------------------------------------------------------------
# 应用 + 回滚
# ---------------------------------------------------------------------------

JournalItem = tuple[str, str]  # (kind: dir|file|symlink, actual_rel)

# 与 tararchive.STREAM_CHUNK 保持同一量级：正文任一刻只驻留一个分块
COPY_CHUNK = 64 * 1024
# 本应用写入临时文件的固定前缀，失败清扫时只认这个前缀，绝不碰用户文件
TMP_PREFIX = ".restore-tmp-"


def _rel(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def sweep_tmp_files(root: Path) -> list[str]:
    """清掉本应用历史失败可能遗留在目标盘里的临时文件。

    只删除文件名以 ``TMP_PREFIX`` 开头的普通文件（含损坏的符号链接占位），
    目录与其他任何文件一律不动；返回被清理的相对路径，供报告/日志使用。
    """
    removed: list[str] = []
    if not root.exists():
        return removed
    for p in root.rglob(f"{TMP_PREFIX}*"):
        try:
            if p.is_symlink() or p.is_file():
                p.unlink()
                removed.append(_rel(p, root))
        except OSError:
            # 清扫是尽力而为：残留不影响判重（前缀名不会与规划路径冲突）
            continue
    return removed


def _ensure_dir(dest: Path, root: Path, journal: list[JournalItem]) -> None:
    if dest.is_symlink():
        raise ApplyError(f"目录路径被符号链接占用，拒绝写入: {_rel(dest, root)}")
    if dest.exists():
        if not dest.is_dir():
            raise ApplyError(f"目录路径被非目录文件占用，拒绝写入: {_rel(dest, root)}")
        return
    try:
        dest.mkdir(parents=False, exist_ok=False)
    except OSError as exc:
        raise ApplyError(f"创建目录失败 {_rel(dest, root)}: {exc}") from exc
    journal.append(("dir", _rel(dest, root)))


def _stream_file(
    src,
    tmp: Path,
    expected_size: int,
    label: str,
) -> tuple[int, "hashlib._Hash"]:
    """把一个二进制流分块写入临时文件并累计 sha256，全程不缓存全文。"""
    digest = hashlib.sha256()
    written = 0
    with open(tmp, "wb") as out:
        while True:
            chunk = src.read(COPY_CHUNK)
            if not chunk:
                break
            written += len(chunk)
            if expected_size is not None and written > expected_size:
                raise ApplyError(f"写入普通文件失败 {label}: 实际字节数超过归档声明大小")
            digest.update(chunk)
            out.write(chunk)
        out.flush()
        os.fsync(out.fileno())
    return written, digest


def _write_file(
    dest: Path,
    reader: ArchiveReader,
    entry: ArchiveEntry,
    root: Path,
    journal: list[JournalItem],
) -> None:
    """从暂存正文分块拷贝到目标盘临时文件，再同目录原子改名。

    暂存目录与目标盘可能不在同一文件系统，因此不使用跨设备 rename/link；
    整个过程内存里只保留一个分块，与文件大小无关。
    """
    rel = _rel(dest, root)
    if dest.is_symlink() or dest.exists():
        # 规划已保证空闲；这里是最后一道防覆盖闸门
        raise ApplyError(f"目标路径已存在，拒绝覆盖: {rel}")
    tmp = dest.parent / f"{TMP_PREFIX}{dest.name}.{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        with reader.open(entry) as src:
            written, digest = _stream_file(src, tmp, entry.size, rel)
        if written != entry.size:
            raise ApplyError(
                f"写入普通文件失败 {rel}: 暂存正文 {written} 字节与归档声明 "
                f"{entry.size} 字节不一致"
            )
        os.rename(tmp, dest)  # 同文件系统原子改名
    except OSError as exc:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise ApplyError(f"写入普通文件失败 {rel}: {exc}") from exc
    journal.append(("file", rel))
    return digest


def _make_symlink(dest: Path, target: str, root: Path, journal: list[JournalItem]) -> None:
    rel = _rel(dest, root)
    if dest.is_symlink() or dest.exists():
        raise ApplyError(f"符号链接路径已存在，拒绝覆盖: {rel}")
    try:
        os.symlink(target, dest)
    except OSError as exc:
        raise ApplyError(f"创建符号链接失败 {rel} -> {target}: {exc}") from exc
    journal.append(("symlink", rel))


def rollback(root: Path, journal: list[JournalItem]) -> list[str]:
    """按日志逆序删除本批新建内容。返回回滚中遇到的错误列表。"""
    errors: list[str] = []
    for kind, rel in reversed(journal):
        p = root / rel
        try:
            if kind == "dir":
                # 只删空目录；逆序处理保证本批子条目已先删除
                with contextlib.suppress(OSError):
                    p.rmdir()
            elif kind == "symlink":
                if p.is_symlink():
                    p.unlink()
            elif kind == "file":
                if p.is_symlink():
                    p.unlink()
                elif p.is_file():
                    p.unlink()
        except OSError as exc:  # pragma: no cover - 极端环境
            errors.append(f"回滚 {kind} {rel} 失败: {exc}")
    return errors


FaultHook = Callable[[PlannedEntry], None]


def apply_plan(
    root: Path,
    planned: list[PlannedEntry],
    reader: ArchiveReader,
    fault: Optional[FaultHook] = None,
    on_verify: Optional[FaultHook] = None,
) -> list[JournalItem]:
    """按规划写入目标盘；失败时回滚并抛出 ApplyError。

    正文从归档暂存区流式拷贝，单文件正文不进内存。提交前先清扫本应用
    遗留临时文件，再逐条做流式哈希校验。
    """
    journal: list[JournalItem] = []
    # 落盘内容校验需要暂存原文的哈希，边写边算、随规划条目带过去
    written_digest: dict[str, "hashlib._Hash"] = {}
    try:
        # 清掉历史失败残留的本应用临时文件（只认 TMP_PREFIX，不碰其他文件）
        sweep_tmp_files(root)
        for pe in planned:
            dest = root / pe.actual_rel
            if pe.kind == "dir":
                _ensure_dir(dest, root, journal)
            elif pe.kind == "file":
                if fault is not None:
                    fault(pe)
                # 确保父目录存在（正常情况下祖先节点已处理，这里双保险）
                _ensure_dir(dest.parent, root, journal)
                digest = _write_file(dest, reader, pe.source, root, journal)
                written_digest[pe.actual_rel] = digest
            elif pe.kind == "symlink":
                _ensure_dir(dest.parent, root, journal)
                assert pe.new_link_target is not None
                _make_symlink(dest, pe.new_link_target, root, journal)
            else:  # pragma: no cover
                raise ApplyError(f"不支持的条目类型: {pe.kind}")

        if on_verify is not None:
            # 并发测试钩子：在“写完但尚未提交校验”的窗口制造交错
            on_verify(planned[-1])
        _verify(root, planned, reader, written_digest)
    except ApplyError as exc:
        rb_errors = rollback(root, journal)
        sweep_tmp_files(root)
        if rb_errors:
            raise RollbackError(
                str(exc) + "；回滚亦有错误: " + " | ".join(rb_errors)
            ) from exc
        raise
    except Exception as exc:  # 防御：任何意外都触发回滚
        rb_errors = rollback(root, journal)
        sweep_tmp_files(root)
        if rb_errors:
            raise RollbackError(
                f"写入过程出现意外错误: {exc}；回滚错误: {' | '.join(rb_errors)}"
            ) from exc
        raise ApplyError(f"写入过程出现意外错误（已回滚）: {exc}") from exc
    return journal


def _stream_digest(path: Path, label: str) -> tuple[int, "hashlib._Hash"]:
    """对落盘文件做分块 sha256，不把文件读进内存。"""
    digest = hashlib.sha256()
    total = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(COPY_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            digest.update(chunk)
    return total, digest


def _verify(
    root: Path,
    planned: list[PlannedEntry],
    reader: ArchiveReader,
    written_digest: dict[str, "hashlib._Hash"],
) -> None:
    """提交前校验落地结果：类型、大小、流式内容哈希、链接串。

    普通文件的比对方式是“落盘文件分块 sha256 == 写入时对暂存原文算出的
    sha256”，两侧都不分块之外地占用内存，与文件大小无关。
    """
    for pe in planned:
        if not pe.in_archive:
            continue
        p = root / pe.actual_rel
        if pe.kind == "dir":
            if not p.is_dir() or p.is_symlink():
                raise ApplyError(f"校验失败：目录未落盘 {pe.actual_rel}")
        elif pe.kind == "file":
            if p.is_symlink() or not p.is_file():
                raise ApplyError(f"校验失败：普通文件未落盘 {pe.actual_rel}")
            try:
                actual_size, actual_digest = _stream_digest(p, pe.actual_rel)
            except OSError as exc:
                raise ApplyError(
                    f"校验失败：无法读取落盘文件 {pe.actual_rel}: {exc}"
                ) from exc
            if actual_size != pe.source.size:
                raise ApplyError(
                    f"校验失败：文件大小不一致 {pe.actual_rel}："
                    f"落盘 {actual_size} / 归档 {pe.source.size}"
                )
            expect_digest = written_digest.get(pe.actual_rel)
            if expect_digest is None or actual_digest.digest() != expect_digest.digest():
                raise ApplyError(f"校验失败：文件内容哈希不一致 {pe.actual_rel}")
            # 再与暂存原文直接比一次哈希，覆盖“写错源/暂存损坏”的情况
            try:
                with reader.open(pe.source) as fh:
                    src_digest = hashlib.sha256()
                    while True:
                        chunk = fh.read(COPY_CHUNK)
                        if not chunk:
                            break
                        src_digest.update(chunk)
            except OSError as exc:
                raise ApplyError(
                    f"校验失败：无法读取归档暂存正文 {pe.archive_path}: {exc}"
                ) from exc
            if src_digest.digest() != actual_digest.digest():
                raise ApplyError(
                    f"校验失败：落盘内容与归档原文不一致 {pe.actual_rel}"
                )
        elif pe.kind == "symlink":
            if not p.is_symlink():
                raise ApplyError(f"校验失败：符号链接未落盘 {pe.actual_rel}")
            actual_link = os.readlink(p)
            if actual_link != pe.new_link_target:
                raise ApplyError(
                    f"校验失败：链接 {pe.actual_rel} 指向 {actual_link!r}，"
                    f"期望 {pe.new_link_target!r}"
                )


# ---------------------------------------------------------------------------
# 进程内/跨进程互斥锁
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def restore_lock(target_root: str | os.PathLike[str]) -> Iterator[None]:
    """对同一演示目录的“提交阶段”加跨进程文件锁。

    读归档（解压/校验/暂存）发生在锁外，多个恢复任务可以并行读各自的包；
    只有真正扫描目标盘、规划与写盘的提交阶段串行化，因此一个大包正在
    解压校验时，另一个已经准备好的小包可以先拿到锁、先恢复完。
    """
    root = Path(target_root)
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root.parent / f".{root.name}.restore.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "w")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


# ---------------------------------------------------------------------------
# 顶层入口
# ---------------------------------------------------------------------------

def _counts(planned: list[PlannedEntry]) -> dict[str, int]:
    archive_rows = [p for p in planned if p.in_archive]
    counts = {
        "entries": len(archive_rows),
        "files": sum(1 for p in archive_rows if p.kind == "file"),
        "dirs": sum(1 for p in archive_rows if p.kind == "dir"),
        "symlinks": sum(1 for p in archive_rows if p.kind == "symlink"),
        "created": sum(
            1 for p in archive_rows if p.disposition in (DISP_CREATE, DISP_LINK_REWRITTEN)
        ),
        "merged": sum(1 for p in archive_rows if p.disposition == DISP_MERGE_DIR),
        "relocated": sum(1 for p in archive_rows if p.disposition == DISP_RELOCATE),
        "links_rewritten": sum(
            1 for p in archive_rows if p.kind == "symlink" and p.new_link_target is not None
        ),
    }
    return counts


def restore_tar(
    tar_path: str | os.PathLike[str],
    target_root: str | os.PathLike[str],
    tar_name: Optional[str] = None,
    fault: Optional[FaultHook] = None,
    on_verify: Optional[FaultHook] = None,
    spool_dir: str | os.PathLike[str] | None = None,
) -> RestoreReport:
    """还原一个 TAR 到目标演示目录，返回可序列化报告。

    阶段划分（决定并发与内存行为）：

    1. **读归档 / 安全校验 / 流式暂存**：在进程私有暂存目录完成，不持有
       目标盘锁，多个请求可同时进行；正文不落内存，内存占用与单文件大小、
       整包解压总量无关。
    2. **提交（持锁）**：``fcntl.flock`` 串行化同一目标盘的扫描 + 规划 +
       写盘 + 校验，判重索引在这个时刻按盘上现状重新扫描，因此看到的是
       “当时盘上的路径”。
    3. 任何阶段失败：本批新增内容按日志逆序回滚、临时文件全部清扫、暂存
       目录整体删除；目标盘旧文件从不被改动。
    """
    tar_path = Path(tar_path)
    root = Path(target_root)
    started = time.time()

    # 阶段 1：锁外流式读取。ArchiveError 时尚未触碰目标目录，
    # reader 退出时自动清掉全部暂存文件。
    try:
        reader = stream_tar(tar_path, spool_dir=spool_dir)
    except ArchiveError as exc:
        raise PlanError(f"归档读取/校验失败：{exc}") from exc

    try:
        # 阶段 2：只在提交期间持锁。大包若还停留在阶段 1，不会阻塞小包提交。
        with restore_lock(root):
            # 持锁瞬间重新扫描盘上现状再规划，保证按“当时盘上的路径”判重
            planned = build_plan(root, reader.entries)  # PlanError：未写入
            apply_plan(  # ApplyError：已回滚并清扫临时文件
                root, planned, reader, fault=fault, on_verify=on_verify
            )
    except RestoreError:
        # 失败时兜底清扫一次目标盘里的本应用临时文件（正常路径已在 apply 内清扫）
        with contextlib.suppress(OSError):
            sweep_tmp_files(root)
        raise
    finally:
        # 无论成功失败，暂存目录与其中正文文件整体删除
        reader.close()

    report = RestoreReport(
        id=uuid.uuid4().hex[:12],
        created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        tar_name=tar_name or tar_path.name,
        target_root=str(root.resolve()),
        status="committed",
        total_entries=len([p for p in planned if p.in_archive]),
        counts=_counts(planned),
        rows=[p.to_row() for p in planned if p.in_archive],
    )
    report.counts["elapsed_ms"] = int((time.time() - started) * 1000)
    report.counts["spool_total_bytes"] = reader.total_bytes
    return report


def failure_report(
    tar_name: str, target_root: str | os.PathLike[str], exc: RestoreError
) -> RestoreReport:
    """把失败异常整理成报告对象（供网页持久化/展示）。"""
    return RestoreReport(
        id=uuid.uuid4().hex[:12],
        created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        tar_name=tar_name,
        target_root=str(Path(target_root).resolve()),
        status="failed",
        total_entries=0,
        counts={},
        rows=[],
        error={"stage": exc.stage, "type": type(exc).__name__, "message": str(exc)},
        rollback_detail=getattr(exc, "rollback_detail", None),
    )


def _is_main() -> None:  # pragma: no cover
    print("engine module; use app.cli or app.web", file=sys.stderr)


if __name__ == "__main__":  # pragma: no cover
    _is_main()
