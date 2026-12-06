"""TAR 归档读取与安全校验（流式暂存版）。

只接受本任务支持的三类条目：
- 目录 (directory)
- 普通文件 (regular file)
- 指向归档内普通文件的相对符号链接 (relative symlink)

内存模型（本次优化的核心）：
- 读取归档时**绝不把文件正文累积在进程内存里**。普通文件成员的内容按固定
  大小（``STREAM_CHUNK``）分块，从 tar 流直接写到一个进程私有临时暂存目录
  （默认位于系统临时目录，可用 ``SPOOL_DIR`` 环境变量 / ``spool_dir`` 参数
  指定），归档描述里只保留元数据（路径、类型、大小、链接串、暂存文件名）。
- 因此单次恢复处理正文的峰值内存只与分块大小有关，与单个文件大小、整包
  解压总大小都无关；限额（单文件 / 总量 / 成员数）在流式读取过程中累计
  校验，超限立即中止并清掉本次产生的全部暂存文件。
- 暂存文件由 :class:`ArchiveReader` 统一管理，``close()`` / 上下文退出时
  整体删除，调用方不需要逐个清理。

暂存目录与目标盘可以在不同文件系统上，因此引擎侧采用分块拷贝 + 同目录
原子改名，而不是跨设备 rename / link。
"""
from __future__ import annotations

import contextlib
import dataclasses
import os
import shutil
import tarfile
import tempfile
import uuid
from pathlib import Path
from typing import Optional

# 单个普通文件最大字节数（演示用，限额保持不变）
MAX_FILE_BYTES = 32 * 1024 * 1024
# 整个归档普通文件内容总量上限（限额保持不变；流式累计，不再要求内存装得下）
MAX_TOTAL_BYTES = 128 * 1024 * 1024
# 单个路径组件最大长度
MAX_COMPONENT_LEN = 255
# 归档成员数量上限
MAX_MEMBERS = 10000
# 流式读写分块：正文在任何时刻只保留这一小块在内存里
STREAM_CHUNK = 64 * 1024

# 测试钩子：每读完一个成员后调用（生产路径始终为 None）。
# 仅用于自测制造“大包仍在读档阶段”的并发窗口，不参与任何业务逻辑。
TEST_MEMBER_HOOK = None


class ArchiveError(ValueError):
    """归档本身不合法或包含不支持的内容。"""


@dataclasses.dataclass(frozen=True)
class ArchiveEntry:
    """归档中的一个条目（仅元数据，正文不进内存）。

    path 为规范化后的、以 / 分隔的相对路径；
    spool_name 为该条目正文在暂存目录里的文件名（仅普通文件非空）。
    """

    path: str
    kind: str  # 'dir' | 'file' | 'symlink'
    size: int
    spool_name: Optional[str] = None
    linkname: Optional[str] = None

    def __post_init__(self) -> None:
        if self.kind not in ("dir", "file", "symlink"):
            raise ArchiveError(f"未知条目类型: {self.kind}")


def normalize_archive_path(name: str) -> str:
    """把 tar 成员名规范化为安全的、相对归档根的 POSIX 路径。

    - 拒绝绝对路径（以 / 开头）；
    - 拒绝 NUL；
    - 拆分 '/'，丢弃空段与 '.'；
    - 遇到 '..' 直接拒绝（归档路径不得逃出归档根）；
    - 反斜杠在 Linux 上是合法文件名字符，按普通字符保留。
    """
    if not isinstance(name, str) or not name:
        raise ArchiveError("归档中存在空路径条目")
    if "\x00" in name:
        raise ArchiveError("归档路径包含 NUL 字符")
    if name.startswith("/"):
        raise ArchiveError(f"拒绝绝对路径成员: {name!r}")
    # Windows 盘符形式（C:/...）在本演示的 Linux 目标上没有意义，直接拒绝
    if len(name) >= 2 and name[1] == ":" and name[0].isalpha():
        raise ArchiveError(f"拒绝带盘符的路径成员: {name!r}")

    parts: list[str] = []
    for raw_part in name.split("/"):
        if raw_part == "" or raw_part == ".":
            continue
        if raw_part == "..":
            raise ArchiveError(f"归档路径包含 '..' 逃逸段: {name!r}")
        if len(raw_part) > MAX_COMPONENT_LEN:
            raise ArchiveError(f"路径组件过长（>{MAX_COMPONENT_LEN}）: {raw_part[:32]}...")
        parts.append(raw_part)

    if not parts:
        raise ArchiveError(f"归档路径规范化后为空: {name!r}")
    return "/".join(parts)


def resolve_link_target(symlink_archive_dir: str, linkname: str) -> str:
    """按符号链接所在归档目录，词法解析相对链接目标。

    返回规范化后的归档内目标路径；若链接为绝对路径或解析后逃出归档根，
    抛出 ArchiveError。
    """
    if not isinstance(linkname, str) or not linkname:
        raise ArchiveError("符号链接缺少 link target")
    if "\x00" in linkname:
        raise ArchiveError("符号链接目标包含 NUL 字符")
    if linkname.startswith("/"):
        raise ArchiveError(f"拒绝绝对符号链接: {linkname!r}")
    if len(linkname) >= 2 and linkname[1] == ":" and linkname[0].isalpha():
        raise ArchiveError(f"拒绝带盘符的符号链接: {linkname!r}")

    base_parts = symlink_archive_dir.split("/") if symlink_archive_dir else []
    out: list[str] = []
    for part in base_parts + linkname.split("/"):
        if part == "" or part == ".":
            continue
        if part == "..":
            if not out:
                raise ArchiveError(
                    f"符号链接目标 {linkname!r} 逃出归档根（位于 {symlink_archive_dir!r}）"
                )
            out.pop()
        else:
            out.append(part)
    if not out:
        raise ArchiveError(f"符号链接目标 {linkname!r} 规范化后为空")
    return "/".join(out)


class ArchiveReader:
    """流式读取后的归档句柄：持有条目元数据与一个私有暂存目录。

    用法::

        with stream_tar(path) as reader:
            for entry in reader.entries:
                if entry.kind == "file":
                    with reader.open(entry) as fh:  # 分块读取，不整体进内存
                        ...

    关闭时整目录删除，任何中途失败都不会留下暂存文件。
    """

    def __init__(self, tar_path: str | os.PathLike[str], spool_dir: str | os.PathLike[str] | None = None):
        self.tar_path = Path(tar_path)
        if not self.tar_path.is_file():
            raise ArchiveError(f"归档文件不存在: {self.tar_path}")

        # 每个恢复任务一个全新的、空的私有暂存目录（mode 0700）
        self.spool_root = Path(tempfile.mkdtemp(prefix="restore-spool-", dir=spool_dir and str(spool_dir)))
        self.entries: list[ArchiveEntry] = []
        self.total_bytes = 0
        self._entries_by_path: dict[str, ArchiveEntry] = {}
        self._closed = False
        try:
            self._read()
        except BaseException:
            # 读档即失败（含限额/非法成员/TAR 损坏）：调用方拿不到对象，
            # 这里必须自己把刚建的暂存目录连同半成品文件清掉，避免泄漏
            self.close()
            raise

    # -- 上下文管理 --------------------------------------------------------

    def __enter__(self) -> "ArchiveReader":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        """删除整个暂存目录及其下全部暂存文件。幂等。"""
        if self._closed:
            return
        self._closed = True

        def _on_error(func, p, exc_info):  # pragma: no cover - 极端环境
            # 尽力清理：先恢复权限再重试一次
            with contextlib.suppress(OSError):
                os.chmod(p, 0o700)
            func(p)

        shutil.rmtree(self.spool_root, ignore_errors=False, onerror=_on_error)

    # -- 条目访问 ----------------------------------------------------------

    def get(self, archive_path: str) -> Optional[ArchiveEntry]:
        return self._entries_by_path.get(archive_path)

    def spool_path(self, entry: ArchiveEntry) -> Path:
        if entry.kind != "file" or not entry.spool_name:
            raise ArchiveError(f"条目 {entry.path!r} 不是普通文件，没有暂存正文")
        return self.spool_root / entry.spool_name

    def open(self, entry: ArchiveEntry):
        """打开某普通文件条目的暂存正文（二进制只读流）。"""
        return open(self.spool_path(entry), "rb")

    # -- 实际读取 ----------------------------------------------------------

    def _new_spool_file(self) -> tuple[str, Path]:
        # 不透明随机名，避免与归档原始文件名产生任何路径耦合
        name = f"{uuid.uuid4().hex}.spool"
        return name, self.spool_root / name

    def _spool_member(self, tf: tarfile.TarFile, member: tarfile.TarInfo) -> ArchiveEntry:
        """把单个普通文件成员分块抽到暂存文件，全程只持有一个分块。"""
        if member.size > MAX_FILE_BYTES:
            raise ArchiveError(
                f"普通文件 {member.name!r} 大小 {member.size} 超过单文件上限 "
                f"{MAX_FILE_BYTES} 字节"
            )
        extracted = tf.extractfile(member)
        if extracted is None:
            raise ArchiveError(f"无法读取普通文件内容: {member.name!r}")

        spool_name, spool_path = self._new_spool_file()
        written = 0
        try:
            with open(spool_path, "wb") as out:
                while True:
                    chunk = extracted.read(STREAM_CHUNK)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > MAX_FILE_BYTES:
                        raise ArchiveError(
                            f"普通文件 {member.name!r} 实际内容超过单文件上限 "
                            f"{MAX_FILE_BYTES} 字节"
                        )
                    if self.total_bytes + written > MAX_TOTAL_BYTES:
                        raise ArchiveError(
                            f"归档文件内容总量超过上限 {MAX_TOTAL_BYTES} 字节"
                        )
                    out.write(chunk)
        except BaseException:
            # 读盘/写暂存出错：删掉这个半成品暂存文件后继续向上抛
            with contextlib.suppress(OSError):
                spool_path.unlink()
            raise

        self.total_bytes += written
        return ArchiveEntry(
            path="",  # 由调用方在去重后赋规范化路径（frozen dataclass 用 replace）
            kind="file",
            size=written,
            spool_name=spool_name,
        )

    def _read(self) -> None:
        member_count = 0
        try:
            # r:* 自动识别 plain tar / gzip / bz2 / xz；演示样包均为未压缩 tar
            with tarfile.open(self.tar_path, mode="r:*") as tf:
                for member in tf:
                    member_count += 1
                    if member_count > MAX_MEMBERS:
                        raise ArchiveError(f"归档成员数超过上限 {MAX_MEMBERS}")

                    norm_path = normalize_archive_path(member.name)

                    if member.isdir():
                        entry = ArchiveEntry(path=norm_path, kind="dir", size=0)
                    elif member.isfile():
                        entry = dataclasses.replace(
                            self._spool_member(tf, member), path=norm_path
                        )
                    elif member.issym():
                        entry = ArchiveEntry(
                            path=norm_path,
                            kind="symlink",
                            size=0,
                            linkname=member.linkname,
                        )
                    elif member.islnk():
                        raise ArchiveError(
                            f"归档包含硬链接成员 {member.name!r}，本演示仅支持相对符号链接"
                        )
                    elif member.ischr() or member.isblk() or member.isfifo():
                        raise ArchiveError(
                            f"归档包含设备/FIFO 特殊成员 {member.name!r}，不予还原"
                        )
                    else:
                        # 例如 GNU 长名/PAX 头一般已被 tarfile 消费，走到这里说明是未知类型
                        raise ArchiveError(
                            f"归档包含不支持的成员类型: {member.name!r}"
                        )

                    previous = self._entries_by_path.get(norm_path)
                    if previous is not None and previous.spool_name:
                        # 规范化后相同的归档路径取最后一条：回收前一条的暂存正文
                        with contextlib.suppress(OSError):
                            (self.spool_root / previous.spool_name).unlink()
                        self.total_bytes -= previous.size
                        self.entries.remove(previous)
                    self._entries_by_path[norm_path] = entry
                    self.entries.append(entry)
                    if TEST_MEMBER_HOOK is not None:
                        TEST_MEMBER_HOOK(norm_path, entry.kind)
        except ArchiveError:
            raise
        except tarfile.TarError as exc:
            raise ArchiveError(f"TAR 解析失败: {exc}") from exc
        except OSError as exc:
            raise ArchiveError(f"归档读取/暂存失败: {exc}") from exc

        if not self.entries:
            raise ArchiveError("归档中没有任何可还原的条目")


def stream_tar(
    path: str | os.PathLike[str],
    spool_dir: str | os.PathLike[str] | None = None,
) -> ArchiveReader:
    """打开归档并流式暂存，返回必须用 ``with`` 管理的 :class:`ArchiveReader`。"""
    return ArchiveReader(path, spool_dir=spool_dir)
