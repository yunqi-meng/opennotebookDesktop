# Open Notebook Desktop（便携桌面版）

基于 [lfnovo/open-notebook](https://github.com/lfnovo/open-notebook)（开源版 NotebookLM 替代品）改造的 **Windows 便携桌面应用**：双击一个 exe 即打开独立原生窗口，不依赖浏览器、无需安装、不写注册表，所有数据保存在程序目录内，可放 U 盘随身携带。

- 应用版本：[`1.16.0+git.214788ab6673`](https://github.com/lfnovo/open-notebook/commit/214788ab66734d9e17d30a3a6c851472eaf0b382)（2026-12-16 同步上游 main，包含正式版之后的修复）
- 技术栈：FastAPI + Next.js（standalone）+ SurrealDB，桌面壳使用 pywebview + 系统 WebView2
- 许可证：MIT（继承上游，见 [LICENSE](open-notebook-main/open-notebook-main/LICENSE)）

---

## 功能特性

- **原生桌面窗口**：pywebview 承载系统 WebView2，无地址栏/标签页，独立任务栏图标，可固定任务栏
- **真正绿色便携**：embeddable Python + SurrealDB + Node.js + ffmpeg 全部内置；解压即用、删目录即卸载
- **单 exe 入口**：`OpenNotebook.exe` 启动，无控制台黑框；单实例运行（再次启动只激活已有窗口）
- **一键编排**：自动拉起 SurrealDB → API（含数据库迁移）→ 后台任务 worker → Next.js，关窗即全部退出，端口自动释放
- **全功能可用**：来源采集（文件上传/URL/YouTube 等）、笔记本、RAG 问答与搜索、播客生成、内容转换
- **应用内更新**：内置更新器（`app/updater.py`），可直接拉取官方仓库升级，数据目录不被触碰，支持回滚
- **数据本地化**：数据库、上传文件、播客、登录态（WebView2 profile）全部在 `data\` 目录

## 仓库结构

```
.
├── open-notebook-main/
│   └── open-notebook-main/        # 官方源码（含桌面化改造）
│       ├── api/                   # 后端：FastAPI 后端
│       ├── frontend/              # 前端（Next.js 独立服务）
│       ├── open_notebook/         # 核心库
│       ├── commands/ prompts/     # 后台命令与提示词
│       └── ...
└── OpenNotebook/                  # 便携包骨架（运行时组件不入库，需本地组装）
    ├── OpenNotebook.exe           # 15 KB 原生启动器（.NET 编译，内嵌图标）
    ├── app/
    │   ├── desktop_app.py         # 桌面主进程：服务编排 + 原生窗口 + 单实例 + 关闭清理
    │   ├── updater.py             # 应用内更新器
    │   ├── portable_worker.py     # surreal-commands worker 便携入口
    │   ├── api/ open_notebook/ …  # 应用代码（与源码树保持同步）
    │   └── version.txt
    ├── models/                    # 内置中文嵌入模型和分词器，分发时请保留
    ├── web/                       # 历史静态资源，当前版本不加载
    ├── .env.example
    ├── Stop OpenNotebook.bat      # 兜底：强制结束全部进程
    ├── 创建桌面快捷方式.bat / .ps1
    └── README.txt                 # 终端用户使用说明
    # 以下目录本地组装，已被 .gitignore 排除：
    # runtime/   Python、SurrealDB、ffmpeg、Node.js、npm、前端和图标
    # data/      数据库、上传、播客、日志、WebView2 登录态（运行时生成）
```

## 快速使用（终端用户）

下载 Release 中的完整便携包（含 runtime），解压后：

1. 双击 **`OpenNotebook.exe`**，等待数秒服务启动后窗口自动打开
2. 在「管理 → 模型」中配置 AI 服务商的 API Key
3. 关闭窗口即完全退出；所有数据在 `data\` 目录，备份该目录即可

要求：Windows 10/11（自带 WebView2 Runtime；Windows 11 默认预装）。

## 内置中文嵌入模型

桌面版自带 [BGE-small-zh-v1.5](OpenNotebook/models/bge-small-zh-v1.5/README.md) 量化模型（约 24 MB）。模型和分词器随项目一起分发，CPU 在本地生成 512 维向量，无需 Ollama、API Key 或单独下载。首次启动时，若没有设置默认嵌入模型且数据库中没有旧向量，应用会自动选用它。新笔记可直接使用语义搜索，文档导入时请开启向量化。

在「管理 → 模型」中可以查看或更换默认嵌入模型。已有默认设置会保留。如果已有向量却没有默认模型，请确认原模型，切换后重建索引。聊天、摘要和问答仍需单独设置语言模型。离线嵌入不影响其他已配置的云服务。

开发者可在根目录运行 `OpenNotebook\runtime\python\python.exe -X utf8 tests\desktop_embeddings.py`，使用临时内存数据库验证自动配置、后台向量化和语义搜索。

## 自行组装便携包（开发者）

在 Windows x64 上安装 Python 3.12、uv 和带 npm 的 Node.js（建议 24 LTS）。在仓库根目录运行以下命令。

```powershell
py -3.12 build_portable.py
.\OpenNotebook\OpenNotebook.exe
```

脚本校验 Python 和 SurrealDB 下载文件的 SHA-256，按 uv.lock 安装依赖，执行 npm ci 和生产构建，成功后将运行时放入 `OpenNotebook/runtime`。已有 runtime 时脚本会停止。重新组装前请退出应用并将原 runtime 移到备份位置。运行时和个人数据均不提交到 Git。

## 桌面版与上游的差异

- `OpenNotebook/app` 保留启动器、后台任务入口、更新器和便携数据目录设置。Windows 播客音频路径兼容盘符和本地文件 URI。
- 前端由 Node.js 提供（127.0.0.1:8502），API 使用 5055，SurrealDB 使用 8000。关闭窗口后启动器负责清理进程。
- 默认更新通道是 release。若需要继续跟进开发分支，请在 `OpenNotebook/.env` 设置 `OPEN_NOTEBOOK_UPDATE_CHANNEL=main`。应用内更新只替换便携包内的运行代码和依赖，不修改开发源码。
- **升级已有安装前**，请关闭应用，备份整个 `OpenNotebook/data` 和 `.env`。启动时会自动迁移数据库，代码回滚不会还原数据库。已有安装须保留原加密密钥。

## 配置

- 复制 `.env.example` 为 `.env`：可设置 `OPEN_NOTEBOOK_ENCRYPTION_KEY`、`OPEN_NOTEBOOK_PASSWORD`
- AI 模型的 API Key 在应用界面内「管理 → 模型」配置

## 致谢

基于 Luis Novo 的 [open-notebook](https://github.com/lfnovo/open-notebook)，感谢原作者及开源社区。
