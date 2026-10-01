# Open Notebook Desktop（便携桌面版）

基于 [lfnovo/open-notebook](https://github.com/lfnovo/open-notebook)（开源版 NotebookLM 替代品）改造的 **Windows 便携桌面应用**：双击一个 exe 即打开独立原生窗口，不依赖浏览器、无需安装、不写注册表，所有数据保存在程序目录内，可放 U 盘随身携带。

- 应用版本：`1.14.0`（与官方仓库同步，支持应用内更新）
- 技术栈：FastAPI + Next.js（静态导出）+ SurrealDB，桌面壳使用 pywebview + 系统 WebView2
- 许可证：MIT（继承上游，见 [LICENSE](open-notebook-main/open-notebook-main/LICENSE)）

---

## 功能特性

- **原生桌面窗口**：pywebview 承载系统 WebView2，无地址栏/标签页，独立任务栏图标，可固定任务栏
- **真正绿色便携**：embeddable Python + SurrealDB + ffmpeg 全部内置；解压即用、删目录即卸载
- **单 exe 入口**：`OpenNotebook.exe` 启动，无控制台黑框；单实例运行（再次启动只激活已有窗口）
- **一键编排**：自动拉起 SurrealDB → API（含数据库迁移）→ 后台任务 worker，关窗即全部退出，端口自动释放
- **全功能可用**：来源采集（文件上传/URL/YouTube 等）、笔记本、RAG 问答与搜索、播客生成、内容转换
- **应用内更新**：内置更新器（`app/updater.py`），可直接拉取官方仓库升级，数据目录不被触碰，支持回滚
- **数据本地化**：数据库、上传文件、播客、登录态（WebView2 profile）全部在 `data\` 目录

## 仓库结构

```
.
├── open-notebook-main/
│   └── open-notebook-main/        # 官方源码（含桌面化改造）
│       ├── api/                   # 后端：静态前端托管、/config、RSC 路径 rewrite
│       ├── frontend/              # 前端（output: "export" 静态导出；产物在 out/）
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
    ├── web/                       # 前端静态导出产物（npm run build 后复制）
    ├── .env.example
    ├── Stop OpenNotebook.bat      # 兜底：强制结束全部进程
    ├── 创建桌面快捷方式.bat / .ps1
    └── README.txt                 # 终端用户使用说明
    # 以下目录本地组装，已被 .gitignore 排除：
    # runtime/   embeddable Python、surreal.exe、ffmpeg.exe、图标（约 1.2 GB）
    # data/      数据库、上传、播客、日志、WebView2 登录态（运行时生成）
```

## 快速使用（终端用户）

下载 Release 中的完整便携包（含 runtime），解压后：

1. 双击 **`OpenNotebook.exe`**，等待数秒服务启动后窗口自动打开
2. 在「管理 → 模型」中配置 AI 服务商的 API Key
3. 关闭窗口即完全退出；所有数据在 `data\` 目录，备份该目录即可

要求：Windows 10/11（自带 WebView2 Runtime；Windows 11 默认预装）。

## 自行组装便携包（开发者）

仓库不含 1 GB+ 的二进制运行时，按下列步骤组装：

1. **运行时组件**，放入 `OpenNotebook\runtime\`：
   - [embeddable Python 3.12](https://www.python.org/downloads/windows/)（解压到 `runtime\python\`，编辑 `python312._pth` 加入 `Lib\site-packages` 与 `..\..\app`）
   - 依赖：`pip install` 项目依赖 + `pywebview pythonnet`，装入 `runtime\python\Lib\site-packages`
   - [SurrealDB](https://surrealdb.com/install) 的 `surreal.exe`
   - [ffmpeg](https://ffmpeg.org/download.html) 的 `ffmpeg.exe` / `ffprobe.exe`（也可仅放 ffmpeg）
   - `pythonw.exe` 复制一份命名为 `OpenNotebook.exe`（使任务管理器进程名统一）
2. **前端**：在 `open-notebook-main/open-notebook-main/frontend/` 执行
   `npm ci && npm run build`，将 `out\` 内容复制到 `OpenNotebook\web\`
3. **启动器**：用系统自带 .NET Framework 的 csc 编译一个 winexe 启动器
   （启动 `runtime\python\OpenNotebook.exe app\desktop_app.py`，内嵌 `runtime\opennotebook.ico`），
   输出为 `OpenNotebook\OpenNotebook.exe`
4. 首次运行会自动创建 `data\` 并完成数据库迁移

## 桌面化改造要点（相对官方源码）

- 前端：`next.config.ts` 改为 `output: "export"` 纯静态导出，删除 SSE 代理等仅 Node 可用的 route，动态路由改为查询参数形式
- 后端：FastAPI 单端口（5055）托管静态前端并兼容 Next 16 的 RSC 预取路径；同端口提供 `/config`
- 桌面：`desktop_app.py` 负责进程生命周期、日志轮转、单实例 Mutex、关窗清理（taskkill 进程树）、WebView2 下载授权与持久化登录态

## 配置

- 复制 `.env.example` 为 `.env`：可设置 `OPEN_NOTEBOOK_ENCRYPTION_KEY`、`OPEN_NOTEBOOK_PASSWORD`
- AI 模型的 API Key 在应用界面内「管理 → 模型」配置

## 致谢

基于 Luis Novo 的 [open-notebook](https://github.com/lfnovo/open-notebook)，感谢原作者及开源社区。
