# 大小写不敏感的 Linux TAR 备份恢复台（Flask + Docker Compose）

把 Linux TAR 备份还原到一块“**不区分大小写的共享盘**”（用本地演示目录模拟，
判重由本应用完成，而不是依赖底层 Linux 文件系统）。核心目标：

- 同名文件（仅大小写不同，如 `Report.txt` / `report.txt` / `REPORT.TXT`）
  **互不覆盖、全部保留**；目标盘里的旧文件原样不动；
- **同名目录自动合用**，子项路径前缀跟随目录的实际落盘路径；
- 其余路径撞名时，给新条目在同目录下另找 `原名.restored-<n>扩展名` 的空闲位置；
- 支持目录、普通文件、以及**指向归档内普通文件的相对符号链接**；
  链接会按目标文件的**实际新路径**重写相对指向（目录合并 / 撞名改位后依然指对）；
- 网页表格列出每条归档路径与实际落盘路径（含链接的旧/新指向）；
- **链接目标不明或写入失败时整批不生效**：先零写入规划，再带日志写入、逐文件校验，
  失败即逆序回滚本批全部新建内容。

## 目录结构

```
app/
  config.py       环境变量配置（DATA_DIR / RESTORE_ROOT / SPOOL_DIR / 上传上限等）
  tararchive.py   流式安全读取 TAR：路径规范化、防逃逸、大小/数量上限、类型白名单；
                  正文分块落到私有暂存目录，绝不整体进内存
  engine.py       CI 判重索引、撞名让位、目录合用、链接重写、流式写盘+哈希校验、
                  事务回滚、临时文件清扫、提交阶段跨进程锁（读档在锁外并行）
  seed.py         演示旧文件种子 / 目录树浏览 / 重置
  web.py          Flask 路由（上传、结果页、报告回看、种子、重置、健康检查）
  cli.py          命令行 seed / reset / restore（--json）
  wsgi.py         gunicorn 入口（app.wsgi:application）
  templates/      base / index / result / error 四个中文页面
  static/styles.css
samples/
  make_samples.py            确定性生成样包
  packages/case-collision.tar   主样包：撞名 + 目录合用 + 跨目录链接
  packages/crossdir-links.tar   纯跨目录/深层相对链接
  packages/bad-link.tar         坏链接（目标缺失/绝对/逃逸），用于失败演示
scripts/selftest.py          153 项断言的端到端自测（引擎 + 并发 + HTTP + CLI）
scripts/memory_bench.py      不同解压体积下的正文峰值内存基准
data/                         运行期数据（demo_target 演示盘、uploads、spool、reports）
Dockerfile / docker-compose.yml / docker-entrypoint.sh
```

## 方式一：Docker Compose（推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

容器启动时入口脚本会幂等写入 4 个演示旧文件到 `/app/data/demo_target`
（即宿主机 `./data/demo_target`，bind mount），因此打开页面后直接上传
`samples/packages/case-collision.tar` 就能看到完整的撞名 / 合用 / 链接重写效果。

常用命令：

```bash
# 查看日志
docker compose logs -f web
# 跑完端到端自测（不随 up 启动的 test profile）
docker compose run --rm selftest
# 停止
docker compose down
```

Compose 服务：

| 服务 | 说明 |
| --- | --- |
| `web` | gunicorn 2 worker 运行 Flask，端口 `8000`，带 `/healthz` 健康检查 |
| `selftest` | `profiles: ["test"]`，一次性运行 `scripts/selftest.py` |

> 数据卷 `./data:/app/data`：还原产物、上传暂存、JSON 报告都落在宿主机 `data/` 下，
> 可直接用 `find data/demo_target` 或 `readlink` 核对。

## 方式二：本地直接运行

需要 Python 3.11+（引擎本身只用标准库；网页需要 Flask）。

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

# 1) 生成样包（仓库已附带生成好的 tar，这一步仅在想重新生成时需要）
python samples/make_samples.py

# 2) 写入演示旧文件（制造与目标旧文件的大小写撞名；幂等）
python -m app.cli seed --target data/demo_target

# 3) 启动网页
python -m app.wsgi
# 或：gunicorn -w 2 -b 0.0.0.0:8000 app.wsgi:application
# 打开 http://127.0.0.1:8000
```

也可以不启动网页，直接用 CLI 验证引擎：

```bash
python -m app.cli restore \
  --tar samples/packages/case-collision.tar \
  --target data/demo_target --tree
python -m app.cli restore --tar samples/packages/bad-link.tar \
  --target data/demo_target          # 退出码 2，且目标目录无本批残留
```

## 网页操作流程

1. 打开首页，右侧“演示目标盘”会显示当前 `data/demo_target` 的内容；
   首次使用点 **“写入演示旧文件”**（Docker 启动时已自动执行）。
2. 在左侧上传 `samples/packages/case-collision.tar`（支持点击或拖拽），点 **开始还原**。
3. 结果页顶部是统计卡片；主表逐行列出：
   - **备份中的路径**（TAR 内原始路径与类型）；
   - **处置**：直接落盘 / 同名目录合用 / 撞名改位 / 链接已重指；
   - **实际落盘路径**，符号链接还显示 `原目标 → 新指向`；
   - 撞名对象与说明。
4. 页面下方是还原后的目标盘目录树；报告同时持久化到 `data/reports/<id>.json`，
   可通过“报告固定链接”或首页“最近还原报告”回看。
5. 上传 `bad-link.tar` 会得到 422 错误页，说明失败阶段与原因，并保证整批未生效；
   首页目标树可核对旧文件仍在、包内条目一个都没落地。
6. “清空演示目录”仅清空 `data/demo_target`（带确认与危险路径护栏），便于反复演示。

## 判重与落盘规则（实现要点）

- **CI 键**：相对 POSIX 路径 `.casefold()`。判重索引在规划前扫描目标盘现有全部
  条目（含已有符号链接，不跟随），规划中每放置一个条目立即登记。
- **规划与写入分离**：`build_plan()` 只计算映射，不触碰磁盘；所有条目按
  `(路径深度, 路径字典序)` 排序，祖先目录先于子项，结果与 TAR 内成员顺序无关、可复现。
- **目录合用**：CI 命中双方均为目录时，归档目录映射到已存在目录的实际路径，
  其子项用“已映射父目录实际路径 + 自身原名”重新拼接，因此 `docs/notes.txt`
  在目标已有 `Docs/` 时落到 `Docs/notes.txt`。
- **撞名改位**：候选名 `<主干>.restored-<n><扩展名>`，从 1 递增到 CI 命名空间空闲；
  候选编号同时考虑目标旧文件与本批已规划条目（含同批大小写变体互相占位）。
- **链接重写**：`resolve_link_target(链接所在归档目录, linkname)` 做词法规范化，
  拒绝绝对路径、盘符与 `..` 逃逸；解析目标必须是归档内 `kind=file` 的条目；
  新链接串为 `os.path.relpath(目标实际路径, 链接实际所在目录)`。
- **事务**：应用阶段按规划顺序创建目录 / 临时文件 `fsync` + 同盘 `rename` 落盘 /
  `os.symlink`，每步记入日志；成功后逐文件做**流式 sha256 校验**（与暂存原文
  哈希比对，不把文件读进内存）、逐链接比对 `readlink`。任何失败执行逆序回滚
  （删链接/文件、空目录 `rmdir`），并清扫本应用前缀的全部临时文件，回滚错误会
  升级为 `RollbackError`。**同一目标目录的提交阶段**用 `fcntl.flock` 跨进程
  串行化；读归档/流式暂存发生在锁外，因此一个大包还在校验归档时，另一页上传的
  小包无需等待、可以先恢复完。
- **流式内存模型**：归档正文从不整体进内存。读取时按 64 KiB 分块从 tar 流写入
  每个任务私有的暂存目录（`SPOOL_DIR`，默认 `data/spool`），写盘时再分块拷贝
  到目标盘临时文件并原子改名；单次恢复处理正文的峰值内存只与分块大小有关，与
  单个文件大小、整包解压总量都无关。任务结束（含失败）暂存目录整体删除。
- **TAR 安全**：拒绝绝对路径、`..` 逃逸、NUL、盘符、硬链接、设备/FIFO；
  单文件 32 MiB、总量 128 MiB、成员 10000 上限（限额保持不变，流式累计校验）；
  全程不使用 `extractall`；规范化后相同的归档路径取最后一条（前一条暂存正文
  立即回收）。

## 自测

```bash
# 纯标准库 + Flask（HTTP 用例需要 Flask；未装 Flask 时自动跳过 HTTP 段）
pip install -r requirements.txt
python scripts/selftest.py
# 推荐用隔离环境并以 -I 运行（与 Docker selftest 服务一致）：
/tmp/ci-venv/bin/python -I scripts/selftest.py
# Docker：
docker compose run --rm selftest
```

当前版本：**153 项断言全部通过**，覆盖撞名恢复（含三方大小写同名、重复还原）、
目录合用、跨目录链接重写与跟随、坏链接规划失败原子性、注入写入失败回滚、
只读目录真实权限失败、**流式读取内存与暂存清理、跨进程并发交错（小包不被
大包阻塞）、失败后临时文件/暂存清扫、重复成员取最后一条与流式限额**、
Flask test-client 全路由、CLI。另可用 `scripts/memory_bench.py` 复现不同
解压体积（1 MiB ~ 120 MiB）下正文峰值内存持平。实测记录与未完成项见
[`REPORT.md`](./REPORT.md)。

## 配置（环境变量）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DATA_DIR` | `<仓库>/data` | 数据根（报告/上传/暂存/演示盘的父目录） |
| `RESTORE_ROOT` | `$DATA_DIR/demo_target` | 本地演示还原目录（模拟共享盘） |
| `UPLOAD_DIR` | `$DATA_DIR/uploads` | 上传暂存（处理后即删） |
| `SPOOL_DIR` | `$DATA_DIR/spool` | 归档正文流式暂存根（每任务一个私有子目录，用后即删） |
| `REPORT_DIR` | `$DATA_DIR/reports` | JSON 报告 |
| `MAX_UPLOAD_BYTES` | `268435456` (256 MiB) | Flask 上传上限 |
| `SECRET_KEY` | 内置开发值 | Flask flash/session 密钥，部署请覆盖 |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | `python -m app.wsgi` 监听地址 |

## 局限与安全说明

- 本演示模拟的是“大小写不敏感 + 保留全部撞名”的语义，并没有真正挂载
  大小写不敏感文件系统；判重完全在应用层。替代命名采用 `.restored-<n>` 后缀，
  与某些真实共享盘（Windows/macOS）的 `(1)` 风格不同，但保证唯一、可追溯。
- 未做 Unicode 规范化（NFC/NFD）与更复杂的 CI 规则（如某些文件系统的
  保留字符/保留名）；判重键为 `casefold()`。
- 仅支持普通文件、目录、相对符号链接三类归档成员；硬链接、设备、FIFO 等会令整批失败。
- 页面无登录认证 / CSRF 防护，仅供本地或可信网络演示；不要直接暴露公网。
- 正文已改为流式暂存，峰值内存与单文件/整包解压大小无关；但归档会在
  `SPOOL_DIR` 占用一份与解压总量等大的临时磁盘空间（受 128 MiB 总量上限
  约束），任务结束（含失败）自动释放；磁盘写满会在写盘阶段报错并整批回滚。
