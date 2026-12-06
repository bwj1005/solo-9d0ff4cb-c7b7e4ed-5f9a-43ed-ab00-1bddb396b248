# 完工报告：大小写不敏感共享盘的 Linux TAR 恢复台

> 对应需求：用 Flask 做恢复页，上传 TAR 还原到本地演示目录，由应用按不区分
> 大小写判重；支持目录 / 普通文件 / 指向归档内普通文件的相对符号链接；同名
> 目录合用，其他撞名另找位置；大小写不同的归档文件全部保留、目标旧文件照留；
> 链接跟随目标新路径；网页列出备份路径与实际落盘路径；链接目标不明或写入失败
> 整批不生效；Docker Compose 启动并附带撞名与跨目录链接样包；自测撞名恢复与
> 恢复失败。

## 一、实现内容

### 1. 核心引擎 `app/engine.py`（纯标准库，569 行）

- **CI 判重索引**：以相对 POSIX 路径的 `casefold()` 为判重键。规划前
  `scan_target()` 递归扫描演示目录现有内容（符号链接按链接本身登记、不跟随），
  建立 `CI键 -> 实际路径/类型/来源(target|batch)` 索引。
- **两阶段还原**：
  1. `build_plan()` 纯规划、零写入：补齐缺失祖先目录节点，按
     `(路径深度, 路径字典序)` 排序（祖先先行、结果与 TAR 成员顺序无关、可复现），
     逐条计算实际路径与处置；
  2. `apply_plan()` 带操作日志写入并 `_verify()` 逐文件比对字节、逐链接比对
     `readlink`；失败逆序回滚。
- **撞名规则**：
  - CI 未命中 → 按归档原路径（保留原大小写）直接落盘；
  - CI 命中且双方都是目录 → `merge-dir`，映射到已存在目录的实际路径，子项前缀
    用“父条目实际路径 + 自身原名”重拼（`docs/notes.txt` → `Docs/notes.txt`）；
  - 其余撞名（文件撞文件/目录、链接撞任意条目、目录撞非目录）→ `relocate`，
    在同一父目录找 `<主干>.restored-<n><扩展名>`，n 从 1 递增且 CI 键必须空闲；
    候选编号同时避开目标旧文件与本批已规划条目（同批大小写变体互相占位）。
- **链接重写**：规划第二遍对每个符号链接用
  `resolve_link_target(链接所在归档目录, linkname)` 词法解析（拒绝绝对路径、
  盘符、NUL、`..` 逃逸），目标必须是归档内 `kind=file` 条目；新链接串为
  `os.path.relpath(目标实际路径, 链接实际所在目录)`。例如
  `links/to_notes -> ../docs/notes.txt` 在 `docs` 合入已有 `Docs/` 后改写为
  `../Docs/notes.txt`；`bin/show_config -> ../data/config.json` 在 `data`
  合入已有大写 `DATA/` 后改写为 `../DATA/config.json`。
- **事务与回滚**：文件走“同目录临时文件 + fsync + `os.rename`”原子落盘并带
  防覆盖闸门；符号链接 `os.symlink`；日志记录 `dir/file/symlink` 与相对路径，
  失败时逆序删除链接/文件、对新建目录 `rmdir`（仅空目录）。回滚本身出错升级为
  `RollbackError`。`PlanError`（规划失败，未写盘）与 `ApplyError`（写入失败，
  已回滚）区分阶段；顶层 `restore_tar()` 统一抛出 `RestoreError` 子类。
- **并发**：同一目标目录用 `fcntl.flock` 锁文件
  （`<target父目录>/.<target名>.restore.lock`，在演示盘之外）串行化，
  gunicorn 多 worker / 并发上传不会交错。

### 2. TAR 安全读取 `app/tararchive.py`

- `tarfile.open(mode="r:*")` 支持 `.tar/.tar.gz/.tgz`；不使用 `extractall`，
  内容读入内存。
- 拒绝绝对路径、`..` 逃逸、NUL、Windows 盘符、超长组件；类型白名单仅
  目录 / 普通文件 / 符号链接；硬链接、字符/块设备、FIFO 直接报错；
  单文件 32 MiB、总量 128 MiB、成员 10000 上限；同路径重复成员以后者为准。

### 3. Flask 网页 `app/web.py` + 模板 + `app/static/styles.css`

- `GET /`：上传表单（点击/拖拽、文件名预览、提交禁用）、演示目标盘当前目录树、
  演示旧文件种子/清空按钮（POST + flash + PRG）、最近报告列表、规则说明。
- `POST /restore`：校验字段与扩展名 → 随机名暂存 `data/uploads/` → 调用引擎 →
  成功渲染 `result.html`（8 张统计卡 + **备份路径/类型/处置/实际落盘路径/
  链接新旧指向/撞名对象/说明** 主表 + 还原后目录树），失败渲染 `error.html`
  （422，标明 plan/apply/rollback 阶段与原因）；报告以 JSON 持久化到
  `data/reports/<id>.json`。
- `GET /reports/<id>` 回看报告（失败报告渲染错误页，422）；`GET /healthz`
  返回目标路径；上传超 256 MiB 返回 413 页面。
- 配置全部走环境变量（`app/config.py`），默认目标 `<仓库>/data/demo_target`。
- 另有 `app/cli.py`（`seed/reset/restore [--json] [--tree]`）与
  `app/wsgi.py`（gunicorn 入口 `app.wsgi:application`）。

### 4. 部署与样包

- `Dockerfile`（`python:3.11-slim` + 固定 `Flask==3.0.3`/`gunicorn==23.0.0`，
  构建时生成样包，EXPOSE 8000）、`docker-compose.yml`（`web` 服务带端口映射、
  环境变量、`./data:/app/data` bind mount、healthcheck；`selftest` 一次性
  profile 服务 `docker compose run --rm selftest`）、`docker-entrypoint.sh`
  （启动前幂等种子 4 个旧文件再 `exec gunicorn`）、`.dockerignore`、
  `.gitignore`、`requirements.txt`、`Makefile`、中文 `README.md`。
- `samples/make_samples.py` 确定性生成（固定 mtime/uid）三个样包，已随仓库
  附带生成好的 `.tar`：
  - `case-collision.tar`（14 条）：`Report.txt`/`report.txt` 两个大小写变体 +
    目标种子 `REPORT.TXT` 三方撞名；归档内 `Docs/` 与 `docs/` 大小写同名目录，
    且目标已有 `Docs/` 与大写 `DATA/`；3 条跨目录相对链接
    （`links/to_guide -> ../Docs/guide.txt`、
    `links/to_notes -> ../docs/notes.txt`、
    `bin/show_config -> ../data/config.json`）。
  - `crossdir-links.tar`（13 条）：`pages/`、`deep/links/`、根链接指向
    `assets/`、`deep/nested/` 普通文件的 4 条跨目录链接（含二进制内容校验）。
  - `bad-link.tar`：`links/broken_missing -> ../does-not-exist.txt`（目标
    缺失）、`/etc/passwd` 绝对链接、`../../../../etc/hostname` 逃逸链接，
    用于验证规划失败、整批不生效。
- 种子旧文件 `app/seed.py:LEGACY_FILES`：`REPORT.TXT`、`Docs/old-note.txt`、
  `DATA/legacy.txt`、`OLD-README.md`，内容带 `LEGACY-MARKER` 便于断言。

### 5. 自测 `scripts/selftest.py`（498 行，116 项断言）

8 个测试组：路径安全单元；撞名恢复+目录合用+链接重写（引擎，含内容/旧文件/
链接跟随/CI 唯一性/二次重复还原）；跨目录链接包；坏链接原子失败（前后目录
快照比对）；注入写入故障的回滚（在 `dir/c.txt` 前抛错，断言零残留）；
非 root 下对只读目录的真实 `EACCES` 失败；Flask test-client 全路由
（healthz/首页/种子/上传成功/结果关键映射/报告回看/坏链接 422 且目标不变/
失败报告持久化/非 TAR/缺字段/重置）；CLI `--json` 与 seed。

## 二、实测结果（本环境真实执行）

> 本沙箱**没有 docker / docker-compose / podman 二进制，也没有
> `/var/run/docker.sock`，进程 `CapEff=0`**，因此无法在此实际 `docker compose
> up`。为验证应用本身，我用 PyPI 引导的隔离虚拟环境
> `/tmp/ci-venv`（Python 3.11.2 + Flask 3.0.3 + gunicorn 23.0.0，与
> `requirements.txt` / Dockerfile 同版本）完成了以下全部实测；Docker 侧仅做
> 了 YAML 解析、脚本语法与入口逻辑的等价验证（见“未完成项”）。

### 1. 自动化自测

命令：`/tmp/ci-venv/bin/python -I scripts/selftest.py`（退出码 0，最终一次
完整日志 `/tmp/final-selftest.log`）：

```
--- 路径安全单元 ---
--- 撞名恢复+目录合用+链接重写（引擎） ---
--- 跨目录链接包（引擎） ---
--- 坏链接整批失败（引擎） ---
--- 写入失败注入回滚（引擎） ---
--- 只读目录真实权限失败 ---
--- Flask 网页端到端 ---
--- CLI 入口 ---
================================================================
自测结果：通过 116 项，失败 0 项
🎉 全部自测通过
```

其中关键断言实测通过，例如：

- 种子 4 个旧文件后还原 `case-collision.tar`：
  `条目 14（文件 6 / 目录 5 / 符号链接 3）；直接落盘 9，目录合用 3，
  撞名改位 2，链接重写 3；耗时 16 ms`。
- 实际映射（CLI 表格原文）：

  | 备份路径 | 处置 | 实际落盘 / 新链接 |
  | --- | --- | --- |
  | `Docs` | 同名目录合用 | `Docs`（命中目标已有目录） |
  | `data` | 同名目录合用 | `DATA`（目标已有大写目录） |
  | `docs` | 同名目录合用 | `Docs` |
  | `Report.txt` | 撞名改位 | `Report.restored-1.txt` |
  | `report.txt` | 撞名改位 | `report.restored-2.txt` |
  | `Docs/guide.txt` | 直接落盘 | `Docs/guide.txt` |
  | `docs/notes.txt` | 直接落盘 | `Docs/notes.txt` |
  | `data/config.json` | 直接落盘 | `DATA/config.json` |
  | `links/to_guide` | 链接已重指 | `links/to_guide -> ../Docs/guide.txt` |
  | `links/to_notes` | 链接已重指 | `links/to_notes -> ../Docs/notes.txt` |
  | `bin/show_config` | 链接已重指 | `bin/show_config -> ../DATA/config.json` |

- 落盘后 `readlink` 与跟随验证：三条链接 `os.path.exists` 均为 True，
  `realpath` 分别解析到 `Docs/notes.txt`、`Docs/guide.txt`、
  `DATA/config.json`；经链接读到的内容与归档字节一致（含 JSON 中
  `expect_actual=DATA/config.json`）。
- 目标旧文件 `REPORT.TXT` / `Docs/old-note.txt` / `DATA/legacy.txt` /
  `OLD-README.md` 内容中的 `LEGACY-MARKER` 全部仍在；磁盘上三方大小写变体
  同时存在：`REPORT.TXT`、`Report.restored-1.txt`、`report.restored-2.txt`。
- 对同一目标第二次上传同一包：第一批产物进入 CI 索引，第二次的两个文件
  分别改位到 `Report.restored-3.txt`、`report.restored-4.txt`，第一次产物
  与种子文件内容不变（自测与 HTTP 各复现一次）。
- `bad-link.tar` CLI：退出码 2，输出
  `还原失败（阶段=plan，整批未生效）：符号链接 'links/broken_missing' 的目标
  '../does-not-exist.txt' 解析为归档内路径 'does-not-exist.txt'，但它不是归档
  中的普通文件`；失败后目标目录 `find` 只剩 4 个种子条目，`ok.txt`、`links/`
  均不存在。
- 注入故障（在 `dir/c.txt` 写入前抛 `RuntimeError`）：抛出 `ApplyError`
  （stage=apply），回滚后 `root.rglob("*") == []`，先写的 `a.txt` 与
  `dir/b.txt`、新建 `dir/` 全部清除。
- 只读目录（`chmod 0555`，非 root）：真实 `PermissionError` 被包装为
  `ApplyError: 创建目录失败 .../assets: [Errno 13] ...`，无残留；root 下该用例
  自动跳过。
- Flask test-client：`/healthz` 200；`GET /` 200 含上传表单；种子后首页含
  `REPORT.TXT`；上传主样包 200 且 HTML 含全部关键映射/处置文案；报告 JSON
  落盘并可经 `/reports/<id>` 回看；坏链接上传 422 且前后目标文件快照一致；
  失败报告也持久化、回看渲染错误页；非 TAR 与缺字段均 422；重置后目录为空。

### 2. 真实 HTTP + gunicorn（与 Docker CMD 同款命令）

在 `/workspace` 下用 `/tmp/ci-venv/bin/gunicorn -w 2 -b 127.0.0.1:8000
app.wsgi:application` 启动（日志 `/tmp/gunicorn-error.log` 显示 2 worker
正常 Booting），`curl` 实测：

```
GET  /healthz                              -> 200
GET  /                                      -> 200, 8077 bytes（含样包名与两个面板）
POST /restore (case-collision.tar, multipart) -> 200, 17674 bytes
       结果页含：Docs/notes.txt、DATA/config.json、Report.restored-1.txt、
       report.restored-2.txt、../Docs/notes.txt、../DATA/config.json、
       “撞名改位”“同名目录合用”“链接已重指”“还原完成，整批已提交”
POST /restore (bad-link.tar)                 -> 422, 2839 bytes
       页面含“还原失败，整批未生效”及 broken_missing 的完整原因（HTML 转义正确）
GET  /static/styles.css                     -> 200, 11842 bytes
GET  /reports/<committed-id>                -> 200
第二次 POST 同一主样包                       -> 200，新映射 Report.restored-3 /
       report.restored-4（跨 worker flock + 磁盘扫描索引生效）
```

实测后宿主机 `data/demo_target` 的落盘树与上文映射表完全一致
（`DATA/{config.json,legacy.txt}`、`Docs/{guide,notes,old-note}.txt`、
`Report.restored-1.txt`、`report.restored-2.txt`、`bin/show_config`、
`links/{to_guide,to_notes}` 等），`data/reports/` 留下成功/失败两份 JSON。
**交付前已停止该服务器并清空 `data/demo_target`、`data/reports`、
`data/uploads` 运行期内容（保留 `.gitkeep`），恢复到干净交付状态。**

### 3. 部署相关静态/等价验证

- `docker-compose.yml` 经 PyYAML 解析成功：服务 `web`（端口 `8000:8000`）、
  `selftest`（profiles `['test']`），healthcheck 命令结构正确。
- `docker-entrypoint.sh` 通过 `bash -n` 语法检查；用临时 `python` 软链模拟
  镜像内 `python` 环境执行 `RESTORE_ROOT=/tmp/ep-demo docker-entrypoint.sh
  python -c ...`：入口先写入 4 个种子文件，再 `exec` 业务命令并输出
  `ENTRYPOINT_EXEC_OK True True`，退出码 0。
- 全部 Python 模块在 venv 与系统 Python 下 `compileall` 通过；
  `import app.web/app.cli/app.engine/app.seed/app.tararchive/app.wsgi` 成功。
- 样包由 `samples/make_samples.py` 重新生成成功（三个 tar，大小
  20480/10240/10240 字节），`tar -tvf` 核对成员类型与链接串无误。

## 三、复现方式

```bash
# 方式 A：Docker Compose（在有 Docker 的环境）
docker compose up --build          # 打开 http://localhost:8000
# 页面上先点“写入演示旧文件”（容器入口已自动执行），再上传
# samples/packages/case-collision.tar；再上传 bad-link.tar 看失败页
docker compose run --rm selftest   # 容器内跑 116 项自测

# 方式 B：本地 venv
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python samples/make_samples.py
python -m app.cli seed --target data/demo_target
python -m app.wsgi                  # http://127.0.0.1:8000
python scripts/selftest.py          # 116 项断言
```

## 四、未完成项 / 已知局限（如实说明）

1. **Docker Compose 未在本沙箱实跑**：环境无 docker 客户端/守护进程且无
   容器能力（`CapEff=0`、无 socket），无法执行 `docker compose build/up`。
   已用与 Dockerfile 完全相同的依赖版本和同款 gunicorn 命令在本机完成
   HTTP 实测，并校验了 compose YAML、Dockerfile 指令与入口脚本逻辑；
   在具备 Docker 的环境中首次构建会从 Docker Hub 拉 `python:3.11-slim`
   并安装固定版本依赖（本环境已验证这些包可从 PyPI 安装）。
2. **未做真实浏览器视觉回归 / 截图**：页面通过 Flask test-client、真实
   gunicorn + curl 验证状态码与全部关键文案/数据，CSS 可正常加载；
   没有无头浏览器做像素级检查。
3. **CI 语义是应用层 `casefold()`**：未模拟 Windows/macOS 共享盘的 Unicode
   NFC/NFD 规范化、保留设备名（`CON`、`NUL`）、尾部点/空格裁剪等规则；
   替代命名统一用 `.restored-<n>` 后缀（而非 `(1)` 风格），保证唯一与可追溯。
4. **归档类型范围按需求收敛**：只支持目录、普通文件、相对符号链接（且链接
   目标必须是归档内普通文件）；硬链接、设备、FIFO、绝对/逃逸链接会令整批
   失败（这是刻意的安全/语义约束，`bad-link.tar` 即演示此路径）。
5. **无认证与 CSRF 防护**：定位为本地/可信网络演示工具；compose 默认把
   8000 端口发布到宿主机所有接口，公网环境使用前应加反向代理与鉴权、
   覆盖 `SECRET_KEY`。
6. **大归档为内存读取**：设了 128 MiB 总量上限以适配演示；超大备份应改为
   流式暂存 + 流式规划，当前未实现。
7. 工作区改动按要求**未提交 git**（遵循“仅在用户要求时提交”）；所有新增
   文件均在 `/workspace` 工作树中，运行期数据已清理。
