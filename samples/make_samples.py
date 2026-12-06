"""生成自测/演示用 TAR 样包到 samples/packages/。

运行：
    python samples/make_samples.py
或在仓库根目录：
    python -m samples.make_samples

生成三个包：
- case-collision.tar  大小写撞名、同名目录合用、跨目录相对链接（核心样包）
- crossdir-links.tar  干净目标上的跨目录/深层相对链接
- bad-link.tar        含目标不明的符号链接，用于验证整批失败
"""
from __future__ import annotations

import io
import tarfile
from pathlib import Path

PACKAGES_DIR = Path(__file__).resolve().parent / "packages"
FIXED_MTIME = 1_700_000_000  # 固定时间戳，保证可复现


class TarBuilder:
    def __init__(self) -> None:
        self.buf = io.BytesIO()
        self.tf = tarfile.open(fileobj=self.buf, mode="w", format=tarfile.USTAR_FORMAT)

    def _info(self, arcname: str, kind: str, size: int = 0,
              linkname: str | None = None) -> tarfile.TarInfo:
        info = tarfile.TarInfo(name=arcname)
        info.mtime = FIXED_MTIME
        info.uid = info.gid = 1000
        info.uname = info.gname = "demo"
        info.mode = 0o755 if kind == "dir" else 0o644
        if kind == "dir":
            info.type = tarfile.DIRTYPE
        elif kind == "symlink":
            info.type = tarfile.SYMTYPE
            info.linkname = linkname or ""
            info.mode = 0o777
        else:
            info.type = tarfile.REGTYPE
            info.size = size
        return info

    def dir(self, arcname: str) -> "TarBuilder":
        name = arcname.rstrip("/") + "/"
        self.tf.addfile(self._info(name, "dir"))
        return self

    def file(self, arcname: str, content: str | bytes) -> "TarBuilder":
        data = content.encode("utf-8") if isinstance(content, str) else content
        info = self._info(arcname, "file", size=len(data))
        self.tf.addfile(info, io.BytesIO(data))
        return self

    def symlink(self, arcname: str, target: str) -> "TarBuilder":
        self.tf.addfile(self._info(arcname, "symlink", linkname=target))
        return self

    def write(self, path: Path) -> Path:
        self.tf.close()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.buf.getvalue())
        return path


def build_case_collision() -> Path:
    """核心样包：与种子旧文件共同制造完整撞名/合并/重写场景。"""
    b = TarBuilder()
    b.file(
        "README.md",
        "# case-collision 样包\n\n"
        "本包演示：\n"
        "- Report.txt / report.txt 与目标旧文件 REPORT.TXT 三方大小写撞名；\n"
        "- Docs 与 docs 同名目录合用（目标已有 Docs/）；\n"
        "- data 目录与目标已有 DATA/ 大小写撞名后合用；\n"
        "- 符号链接跨越目录并跟随目标的实际新路径。\n",
    )
    # 两个仅大小写不同的顶层文件（再加上目标里的 REPORT.TXT）
    b.file(
        "Report.txt",
        "ARCHIVE-CONTENT: Report.txt（大写 R）\n"
        "我是备份中的 Report.txt。若与目标 REPORT.TXT 撞名，\n"
        "我应被改放到 Report.restored-N.txt，而不是覆盖旧文件。\n",
    )
    b.file(
        "report.txt",
        "ARCHIVE-CONTENT: report.txt（小写 r）\n"
        "我是备份中的 report.txt。我与 Report.txt / REPORT.TXT 在 CI 盘上同名，\n"
        "我也必须被保留，并拿到另一个空闲位置。\n",
    )

    # Docs 与 docs：归档内部的大小写同名目录
    b.dir("Docs")
    b.file(
        "Docs/guide.txt",
        "ARCHIVE-CONTENT: Docs/guide.txt\n"
        "位于大写 Docs 目录；links/to_guide 指向我。\n",
    )
    b.dir("docs")
    b.file(
        "docs/notes.txt",
        "ARCHIVE-CONTENT: docs/notes.txt\n"
        "位于小写 docs 目录；按 CI 规则应与已有 Docs/ 合用，\n"
        "实际落盘为 Docs/notes.txt，links/to_notes 的链接串要改成 ../Docs/notes.txt。\n",
    )

    # data 目录：目标种子里有大写 DATA/
    b.dir("data")
    b.file(
        "data/config.json",
        '{\n  "ARCHIVE-CONTENT": "data/config.json",\n'
        '  "restored_via": "case-insensitive engine",\n'
        '  "expect_actual": "DATA/config.json"\n}\n',
    )

    # 跨目录相对符号链接
    b.dir("links")
    b.symlink("links/to_guide", "../Docs/guide.txt")
    b.symlink("links/to_notes", "../docs/notes.txt")

    b.dir("bin")
    b.symlink("bin/show_config", "../data/config.json")

    return b.write(PACKAGES_DIR / "case-collision.tar")


def build_crossdir_links() -> Path:
    """干净目标即可验证的跨目录链接包。"""
    b = TarBuilder()
    b.dir("assets")
    b.file(
        "assets/logo.dat",
        bytes(
            b"\x89PNG\r\n\x1a\n"
            b"ARCHIVE-CONTENT: assets/logo.dat\n"
            b"fake image payload for link verification\n"
        ),
    )
    b.file(
        "assets/style.css",
        "/* ARCHIVE-CONTENT: assets/style.css */\n"
        "body { color: #2f54eb; }\n",
    )

    b.dir("pages")
    b.file(
        "pages/index.html",
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<link rel='stylesheet' href='link_style'></head>"
        "<body><img src='link_logo' alt='logo'></body></html>\n",
    )
    b.symlink("pages/link_logo", "../assets/logo.dat")
    b.symlink("pages/link_style", "../assets/style.css")

    b.dir("deep")
    b.dir("deep/nested")
    b.file(
        "deep/nested/doc.txt",
        "ARCHIVE-CONTENT: deep/nested/doc.txt\n"
        "深层普通文件，被 deep/links/doc_link 以相对路径指向。\n",
    )
    b.dir("deep/links")
    b.symlink("deep/links/doc_link", "../nested/doc.txt")

    # 根目录链接指向子目录文件
    b.symlink("root_logo_link", "assets/logo.dat")

    return b.write(PACKAGES_DIR / "crossdir-links.tar")


def build_bad_link() -> Path:
    """坏链接包：规划阶段必须失败且整批不生效。"""
    b = TarBuilder()
    b.file("ok.txt", "ARCHIVE-CONTENT: ok.txt —— 本文件不应在失败批次中落盘。\n")
    b.dir("links")
    # 目标在归档中不存在
    b.symlink("links/broken_missing", "../does-not-exist.txt")
    # 绝对路径 / 逃逸尝试
    b.symlink("links/escape_abs", "/etc/passwd")
    b.symlink("links/escape_dotdot", "../../../../etc/hostname")
    return b.write(PACKAGES_DIR / "bad-link.tar")


def build_all() -> list[Path]:
    PACKAGES_DIR.mkdir(parents=True, exist_ok=True)
    paths = [build_case_collision(), build_crossdir_links(), build_bad_link()]
    for p in paths:
        print(f"generated {p.relative_to(PACKAGES_DIR.parent.parent)} "
              f"({p.stat().st_size} bytes)")
    return paths


if __name__ == "__main__":
    build_all()
