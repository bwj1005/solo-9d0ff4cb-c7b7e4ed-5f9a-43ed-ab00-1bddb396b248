"""TAR 归档读取与安全校验。

只接受本任务支持的三类条目：
- 目录 (directory)
- 普通文件 (regular file)
- 指向归档内普通文件的相对符号链接 (relative symlink)

读取过程不做任何解压落盘，所有文件内容读入内存并设置总量上限，
避免归档里的异常路径 / 超大文件影响演示主机。
"""
from __future__ import annotations

import dataclasses
import os
import tarfile
from pathlib import Path
from typing import Optional

# 单个普通文件最大字节数（演示用）
MAX_FILE_BYTES = 32 * 1024 * 1024
# 整个归档普通文件内容总量上限
MAX_TOTAL_BYTES = 128 * 1024 * 1024
# 单个路径组件最大长度
MAX_COMPONENT_LEN = 255
# 归档成员数量上限
MAX_MEMBERS = 10000


class ArchiveError(ValueError):
    """归档本身不合法或包含不支持的内容。"""


@dataclasses.dataclass(frozen=True)
class ArchiveEntry:
    """归档中的一个条目，path 为规范化后的、以 / 分隔的相对路径。"""

    path: str
    kind: str  # 'dir' | 'file' | 'symlink'
    size: int
    data: bytes = b""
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


def _read_member_file(tf: tarfile.TarFile, member: tarfile.TarInfo) -> bytes:
    if member.size > MAX_FILE_BYTES:
        raise ArchiveError(
            f"普通文件 {member.name!r} 大小 {member.size} 超过单文件上限 {MAX_FILE_BYTES} 字节"
        )
    extracted = tf.extractfile(member)
    if extracted is None:
        raise ArchiveError(f"无法读取普通文件内容: {member.name!r}")
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = extracted.read(64 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_FILE_BYTES:
            raise ArchiveError(
                f"普通文件 {member.name!r} 实际内容超过单文件上限 {MAX_FILE_BYTES} 字节"
            )
        chunks.append(chunk)
    return b"".join(chunks)


def read_tar(path: str | os.PathLike[str]) -> list[ArchiveEntry]:
    """读取 TAR/TAR.GZ 等 tarfile 支持的归档，返回去重后的条目列表。

    同一规范化路径出现多次时，以最后一次出现为准（接近 tar 后写覆盖语义），
    但本函数不接触还原目标目录。
    """
    path = Path(path)
    if not path.is_file():
        raise ArchiveError(f"归档文件不存在: {path}")

    entries_by_path: dict[str, ArchiveEntry] = {}
    total_bytes = 0
    member_count = 0

    try:
        # r:* 自动识别 plain tar / gzip / bz2 / xz；演示样包均为未压缩 tar
        with tarfile.open(path, mode="r:*") as tf:
            for member in tf:
                member_count += 1
                if member_count > MAX_MEMBERS:
                    raise ArchiveError(f"归档成员数超过上限 {MAX_MEMBERS}")

                norm_path = normalize_archive_path(member.name)

                if member.isdir():
                    entry = ArchiveEntry(path=norm_path, kind="dir", size=0)
                elif member.isfile():
                    data = _read_member_file(tf, member)
                    total_bytes += len(data)
                    if total_bytes > MAX_TOTAL_BYTES:
                        raise ArchiveError(
                            f"归档文件内容总量超过上限 {MAX_TOTAL_BYTES} 字节"
                        )
                    entry = ArchiveEntry(
                        path=norm_path, kind="file", size=len(data), data=data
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
                    raise ArchiveError(f"归档包含不支持的成员类型: {member.name!r}")

                entries_by_path[norm_path] = entry
    except tarfile.TarError as exc:
        raise ArchiveError(f"TAR 解析失败: {exc}") from exc

    if not entries_by_path:
        raise ArchiveError("归档中没有任何可还原的条目")

    return list(entries_by_path.values())
