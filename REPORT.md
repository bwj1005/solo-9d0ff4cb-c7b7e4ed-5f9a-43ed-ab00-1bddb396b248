# 完工报告（第二轮：流式低内存 + 并发不阻塞 + 失败清理）

> 对应本轮需求：恢复大备份时不再把解压正文整体留在内存；单次恢复处理正文的
> 峰值内存与单文件大小、整包解压大小无关；大包还在校验归档时，另一页上传的
> 小包能先恢复完；写盘按当时盘上路径做不区分大小写判重；归档内大小写不同的
> 文件全部保留；规范化后相同归档路径取最后一条；相对链接指向原目标文件的实际
> 落点；读归档 / 写目标盘 / 校验落盘内容出错时撤销本批新增、清掉临时文件、
> 盘上旧文件照留；保留现有归档格式与全部限额；Docker Compose 启动并从上传页
> 验证、在报告中查看落点；交付前核对改动并实测内存、并发交错、失败清理。

## 一、问题与方案概述

上一版在 `read_tar()` 里把每个普通文件的正文 `read()` 进内存（`ArchiveEntry.data:
bytes`），并用一把 `flock` 把“读归档 + 规划 + 写盘”整段串行化。后果：

- 大包正文按总量常驻进程内存（受 128 MiB 上限保护，但内存随体积线性增长）；
- 一个大包持锁期间，其他所有上传（哪怕是小包）都得排队等它读完、写完。

本轮把数据通路整体改为**流式**，并把锁的粒度收敛到“提交阶段”：

| 维度 | 上一版 | 本版 |
| --- | --- | --- |
| 归档正文 | 全部 `read()` 进 `bytes` 常驻内存 | 64 KiB 分块从 tar 流写入**每任务私有暂存目录**，内存只留一个分块 |
| 写盘 | 内存 bytes 一次写临时文件 | 从暂存文件分块拷贝到目标盘临时文件 + fsync + 同盘原子改名 |
| 落盘校验 | `read_bytes()` 整体比对 | 两侧分块 **sha256** 流式比对（落盘文件 vs 暂存原文），不读进内存 |
| 锁范围 | 读档 + 规划 + 写盘整段持锁 | **读档/暂存在锁外并行**；仅扫描+规划+写盘+校验的提交阶段持 `flock` |
| 判重时机 | 持锁后扫描（不变） | 持锁瞬间**重新扫描盘上现状**再规划，按“当时盘上的路径”判重 |
| 失败清理 | 逆序回滚本批 | 逆序回滚本批 + **清扫本应用前缀临时文件** + 暂存目录整体删除；旧文件不动 |

归档格式（普通文件 / 目录 / 相对符号链接三类）与限额（单文件 32 MiB、
总量 128 MiB、成员 10000、路径组件 255）**完全不变**。

## 二、实现内容

### 1. `app/tararchive.py`：流式安全读取（重写）

- 新增 `ArchiveReader`（上下文管理器）。构造时 `tempfile.mkdtemp` 建一个
  权限 0700 的**全新空私有暂存目录**（根目录由 `SPOOL_DIR` 指定，默认
  `data/spool`），逐成员流式读取：
  - 普通文件：`extractfile()` 后按 `STREAM_CHUNK=64 KiB` 分块写到暂存目录里
    的不透明随机名文件（`<uuid>.spool`），归档描述 `ArchiveEntry` 只保留
    元数据（规范化路径、类型、大小、`spool_name`、链接串），**不再持有正文**；
  - 单文件 / 总量 / 成员数限额在分块循环里**累计校验**，超限立即中止；
  - 目录、符号链接仅记录元数据；硬链接 / 设备 / FIFO / 未知类型照旧拒绝；
  - 路径规范化、防逃逸、NUL/盘符拒绝、`resolve_link_target` 等安全规则原样保留。
- **规范化后相同路径取最后一条**：后出现的成员覆盖索引项，前一条普通文件的
  暂存正文立即 `unlink` 回收并从 `total_bytes` 扣除。
- `ArchiveReader.close()` / 上下文退出用 `shutil.rmtree` 整体删除暂存目录；
  构造阶段（读档）即失败时，构造器内部先自清再抛错，调用方拿不到对象也不泄漏。
- 对外暴露 `stream_tar(path, spool_dir=...)`、`reader.entries`、
  `reader.get(path)`、`reader.open(entry)`（返回暂存正文的二进制只读流）、
  `reader.spool_path(entry)`。`read_tar()` 旧接口已移除。
- 保留一个默认 `None` 的模块级 `TEST_MEMBER_HOOK`，仅供自测制造“仍在读档
  阶段”的并发窗口，不参与任何业务逻辑。

### 2. `app/engine.py`：流式写盘、哈希校验、锁粒度收敛、失败清扫

- `PlannedEntry.source` 改为引用无正文的 `ArchiveEntry`；`build_plan()` 的
  CI 判重、目录合用、撞名改位（`.restored-<n>`）、链接重写逻辑与排序规则
  （深度 + 字典序，祖先先行）**保持不变**，因此归档语义、报告落点与上一版
  完全一致。
- `_write_file()`：从 `reader.open(entry)` 分块（`COPY_CHUNK=64 KiB`）拷贝到
  目标盘同目录临时文件 `.restore-tmp-<name>.<pid>-<uuid>`，边写边算 sha256、
  `flush + fsync`，再 `os.rename` 同盘原子落盘。暂存目录与目标盘可能跨文件
  系统，故不使用跨设备 rename/link。内存任一刻只驻留一个分块。
- `_verify()`：提交前对每个落盘普通文件分块算 sha256，先与写入时算出的
  暂存原文哈希比、再直接对暂存原文分块算哈希复比，同时校验大小；符号链接
  比对 `readlink`，目录校验类型。全程不把文件读进内存。
- `sweep_tmp_files(root)`：只删除文件名以固定前缀 `.restore-tmp-` 开头的
  普通文件/符号链接，目录与其他任何文件一律不碰；提交前调用一次清历史残留，
  失败回滚后再调一次。
- **锁粒度**：`restore_tar()` 先在锁外 `stream_tar()`（解压/校验/暂存），
  进入 `restore_lock()` 后才 `build_plan()`（内部 `scan_target()` 重扫盘上
  现状）+ `apply_plan()`。因此多个恢复可同时读各自的包；同一目标盘的提交仍由
  `fcntl.flock` 严格串行，CI 索引基于持锁瞬间的盘上现状，不会交错误判。
- 失败路径：`PlanError`（读档/规划，未写盘）、`ApplyError`（写盘/校验，已
  逆序回滚 + 清扫临时文件）、`RollbackError`（回滚本身也出错）三阶段区分；
  `finally` 里 `reader.close()` 保证暂存目录无论成败都删除；兜底再扫一次
  临时文件。目标盘旧文件从不被覆盖或删除（防覆盖闸门 + 回滚只删本批日志项）。

### 3. 配置 / 网页 / 部署

- `app/config.py` 新增 `SPOOL_DIR`（默认 `$DATA_DIR/spool`），`ensure_dirs()`
  一并创建；`app/web.py` 把 `settings.spool_dir` 透传给 `restore_tar()`，
  上传暂存文件处理后即删的逻辑不变。
- 报告 `counts` 额外记录 `spool_total_bytes`（本批流式暂存的正文总量），
  报告 JSON 结构、结果页/错误页/报告回看路由与中文文案保持兼容。
- Docker：`Dockerfile`、`docker-compose.yml`、`docker-entrypoint.sh` 无需改动
  ——`SPOOL_DIR` 默认落在已 bind mount 的 `./data` 下；`.gitignore` /
  `.dockerignore` 增加 `data/spool/*`，并新增 `data/spool/.gitkeep`。
- 归档格式与限额常量保持原值；`samples/` 三个样包与生成器不变。

### 4. 自测与基准

- `scripts/selftest.py` 适配流式 API，断言数由 116 增至 **153**，新增 4 组：
  流式读取内存与暂存清理、跨进程并发交错、失败清理（回滚+临时文件+暂存）、
  重复成员取最后一条与流式限额。
- 新增 `scripts/memory_bench.py`：对 1 MiB / 16 MiB / 64 MiB / 120 MiB 单文件
  及 120 MiB/8 文件五档，用 tracemalloc 与进程 RSS 双指标量化正文内存，并
  断言最大档与最小档的 Python 堆增量极差 < 4 MiB、暂存零残留。

## 三、实测结果（本环境真实执行）

> 本沙箱**无 docker / docker-compose / podman，也无 docker.sock**
> （`CapEff=0`），无法实际 `docker compose up`。与上一轮相同，用 PyPI 引导的
> 隔离依赖目录（Flask 3.0.3 + gunicorn 23.0.0，与 `requirements.txt` /
> Dockerfile 同版本）+ 与 Docker CMD 完全相同的 gunicorn 命令完成等价实测；
> compose YAML 经 PyYAML 解析、入口脚本经 `bash -n` 校验。

### 1. 自动化自测：153 项全部通过

命令 `PYTHONPATH=/tmp/pylibs python3 scripts/selftest.py`（退出码 0），12 个组：

```
--- 路径安全单元 ---
--- 撞名恢复+目录合用+链接重写（引擎） ---
--- 跨目录链接包（引擎） ---
--- 坏链接整批失败（引擎） ---
--- 写入失败注入回滚（引擎） ---
--- 只读目录真实权限失败 ---
--- 流式读取内存与暂存清理 ---
--- 并发交错：小包不被大包阻塞 ---
--- 失败清理：回滚+临时文件+暂存 ---
--- 重复成员取最后一条与流式限额 ---
--- Flask 网页端到端 ---
--- CLI 入口 ---
自测结果：通过 153 项，失败 0 项
```

原有撞名 / 目录合用 / 链接重写 / 坏链接原子失败 / 注入故障回滚 / 只读目录
EACCES / Flask 全路由 / CLI 等断言在流式重构后**全部仍然通过**，证明归档
语义与落点零回归。

### 2. 不同解压体积的正文内存占用（核心指标）

`scripts/memory_bench.py` 实测（tracemalloc Python 堆增量 + ru_maxrss）：

| 档位 | 解压体积 | 文件数 | Python 堆增量 | RSS 增量 | 耗时 | 暂存残留 |
| --- | --- | --- | --- | --- | --- | --- |
| 单文件 | 1 MiB | 1 | 75.2 KiB | 640 KiB | 0.03s | 0 |
| 单文件 | 16 MiB | 1 | 4.1 KiB | 128 KiB | 0.29s | 0 |
| 单文件 | 64 MiB | 1 | 4.1 KiB | 0 KiB | 1.17s | 0 |
| 单文件 | 120 MiB | 1 | 4.0 KiB | 0 KiB | 2.14s | 0 |
| 多文件 | 120 MiB | 8 | 7.3 KiB | 0 KiB | 2.25s | 0 |

**Python 堆增量区间 4.0–75.2 KiB，极差仅约 0.07 MiB，与解压体积（1→120 MiB，
120 倍差距）完全无关**；峰值正文驻留就是一个 64 KiB 分块。处理完 80 MiB 真实
HTTP 上传后，gunicorn worker 进程 RSS 仍只有约 31 MiB（`ps` 实测
31600/31892 KiB），没有随正文膨胀。每档结束暂存目录均零残留。

### 3. 真实 HTTP + gunicorn（2 worker，与 Docker CMD 同款）

`python3 -m gunicorn -w 2 -b 127.0.0.1:8000 ... app.wsgi:application` 启动，
两个 worker 正常 Booting，`/healthz` 200。curl 实测：

- 种子 → 上传 `case-collision.tar`：200，结果页含全部关键映射
  （`Docs/notes.txt`、`DATA/config.json`、`Report.restored-1.txt`、
  `report.restored-2.txt`、`../Docs/notes.txt`、`../DATA/config.json`、
  “撞名改位/同名目录合用/链接已重指/还原完成，整批已提交”）。
- 落盘树核对：`REPORT.TXT`（旧）、`Report.restored-1.txt`、
  `report.restored-2.txt` 三类大小写变体共存；三条链接 `readlink` 分别为
  `../Docs/guide.txt`、`../Docs/notes.txt`、`../DATA/config.json`，经链接
  `read_text` / JSON 解析读到的内容与归档字节一致；旧文件 `LEGACY-MARKER` 全在。
- 报告固定链接 `/reports/<id>` 200 且含落点表；`bad-link.tar` 返回 422，
  页面含“整批未生效”与 broken_missing 原因，**失败前后 `find` 目标盘完全一致**，
  spool/uploads 无残留。
- 非 tar、缺字段均 422；静态 CSS 200；截断损坏 tar 返回 422（TAR 解析失败），
  目标盘与暂存目录均无残留。

### 4. 同名上传交错（并发，核心需求）

构造 80 MiB 大包（5×16 MiB，均在限额内）与一个和种子 `REPORT.TXT` CI 撞名的
小包，对 2-worker 服务**同时 POST**，curl 计时：

```
BIG   status=200 time=2.478s
SMALL status=200 time=0.012s      # 小包在大包处理期间率先恢复完
```

- 小包 0.012s 完成、大包 2.48s 完成——大包读档/暂存发生在锁外，不阻塞另一页
  小包先拿到提交锁恢复完。
- 自测里的跨进程版进一步用门闸把大包子进程**精确停在读档阶段（尚未持提交锁、
  未写目标盘）**，此时主进程小包 0.01s 内提交，落点 `report.restored-1.txt`
  （按当时盘上 `REPORT.TXT` 做 CI 判重改位），放行后大包 5 个 16 MiB 文件完整
  落盘；同进程多线程场景另验证提交仍被 `flock` 严格串行、无交错
  （顺序 `alpha-in-commit → alpha-committed → beta-in-commit → beta-committed`）。
- 并发结束后旧文件、小包、大包三类内容同时保留，spool/uploads/目标盘均无
  `.restore-tmp-*` 残留。

### 5. 失败清理（读档 / 写盘 / 校验落盘内容三类错误）

- **读归档出错**（截断 tar、超单文件上限、坏链接）：422/PlanError，目标盘
  前后快照一致，构造器自清暂存目录，SPOOL_DIR 无残留。
- **写盘出错**（在 `dir/c.txt` 前注入 RuntimeError；只读目录真实 EACCES）：
  包装为 ApplyError（stage=apply），逆序回滚后 `rglob("*")==[]`，先写的
  `a.txt`、`dir/b.txt` 与新建 `dir/` 全部清除。
- **校验落盘内容出错**（落盘后、提交校验前把 `a.txt` 内容改坏）：
  `ApplyError: 校验失败：文件大小不一致 a.txt：落盘 8 / 归档 100`，回滚后
  目标盘残留 `[]`、临时文件 `[]`、暂存 `[]`。
- 预置的历史 `.restore-tmp-*` 文件在失败路径与下一次成功提交时被清扫，
  不带该前缀的用户旧文件（`keep-me.txt` 等）原样保留。

### 6. 大小写保留与重复成员（语义复核）

- 干净目标上还原含 `Data.txt` / `data.txt` / `DATA.TXT` 的包：三个文件全部
  保留为 `DATA.TXT`、`Data.restored-1.txt`、`data.restored-2.txt`，内容各自
  正确、物理互不覆盖。
- 同一规范化路径 `x/y.txt` 出现两次：落盘内容为最后一条（`LAST\n`），报告
  仅 1 条，被覆盖成员的暂存字节已回收（`total_bytes` 按最后一条计）。

### 7. 部署侧静态校验

- `docker-compose.yml` 经 PyYAML 解析：服务 `web`（端口 `8000:8000`）、
  `selftest`（profiles `['test']`）、healthcheck 结构正确；
- `docker-entrypoint.sh` 通过 `bash -n`；全部 Python 模块 `compileall` 通过、
  `import app.web/app.cli/app.engine/app.seed/app.tararchive/app.wsgi` 成功。
- 实测结束后已停止 gunicorn，宿主机 `data/` 仅保留 `demo_target/.gitkeep`、
  `spool/.gitkeep` 与根 `.gitkeep`，运行期产物清理干净。

## 四、复现方式

```bash
# Docker Compose（有 Docker 的环境；配置无需改动，SPOOL_DIR 默认在 ./data/spool）
docker compose up --build            # http://localhost:8000 上传样包
docker compose run --rm selftest     # 容器内跑 153 项自测

# 本地（本环境实测方式）
python3 -m pip install -r requirements.txt
python samples/make_samples.py
python -m app.cli seed --target data/demo_target
python -m gunicorn -w 2 -b 127.0.0.1:8000 app.wsgi:application
PYTHONPATH=<依赖目录> python3 scripts/selftest.py      # 153 项
PYTHONPATH=<依赖目录> python3 scripts/memory_bench.py  # 内存基准
```

## 五、未完成项 / 已知局限（如实说明）

1. **Docker Compose 未在本沙箱实跑**：环境无 docker 客户端/守护进程与容器
   能力，已用同版本依赖 + 同款 gunicorn 命令完成真实 HTTP/并发/内存实测，
   并校验 compose YAML、Dockerfile、入口脚本；有 Docker 的环境可直接
   `docker compose up --build`（首次会从 Docker Hub 拉 `python:3.11-slim`）。
2. **未做无头浏览器视觉回归**：页面以 Flask test-client、真实 gunicorn +
   curl 验证状态码与全部关键文案/落点数据，CSS 可正常加载，无像素级截图。
3. **内存换磁盘**：正文峰值内存与体积无关，但归档会在 `SPOOL_DIR` 暂存一份
   与解压总量等大的临时文件（受 128 MiB 总量上限约束），任务结束自动释放；
   磁盘写满会在写盘阶段报错并整批回滚。暂存根可经 `SPOOL_DIR` 指到独立卷。
4. **CI 语义仍是应用层 `casefold()`**：未模拟 Windows/macOS 的 NFC/NFD、
   保留设备名、尾部点/空格裁剪；替代命名统一 `.restored-<n>`。
5. **归档类型范围不变**：仅目录 / 普通文件 / 指向归档内普通文件的相对符号
   链接；硬链接、设备、FIFO、绝对/逃逸链接仍令整批失败。
6. **无认证与 CSRF**：本地/可信网络演示定位，compose 默认发布到宿主机所有
   接口，公网部署前需加反向代理、鉴权并覆盖 `SECRET_KEY`。
7. 工作区改动按要求**未提交 git**（遵循“仅在用户要求时提交”）；所有改动在
   `/workspace` 工作树，运行期数据已清理。
