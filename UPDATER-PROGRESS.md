> 历史记录（1.14.0）。当前桌面版已同步到 1.16.0+git.214788ab6673，组装与升级说明见 [README](README.md)。

# OpenNotebook 便携版应用内更新器 — 交付文档

> 最终状态:2026-10-01 **功能已完成、全流程验证通过,正式安装已真实升级到 `1.14.0+git.e5e6313059f9`(standalone 新架构)**。
> 本文档记录实现要点、踩坑与日常使用方式。
> **数据目录 `data\` 全程未被更新触碰;回滚备份在 `data\update\backup-*\`。**

---

## 一、任务目标与最终架构

用户需求:打包的 OpenNotebook 便携版(目录 `OpenNotebook\`)能够**在应用内直接拉取 opennotebook 官方仓库(lfnovo/open-notebook)的更新**,无需手动重新打包。

### 最终架构(经过一次重要转向)

**原方案 B"从官方 GHCR Docker 镜像抽取预构建前端"被证伪并放弃**,原因:
- 上游 Docker 镜像里的前端是 **Node.js standalone 服务**(`.next/standalone` + start-server.js),不是静态导出;
- 而本便携版为了"静态导出 + FastAPI 同源托管"对上游做了一套**结构性前端分叉**(详见下节),镜像里的产物根本对不上。

**新架构 = 上游自己的 Docker 架构**(零前端补丁):

```
桌面壳 desktop_app.py 编排 4 个服务:
  SurrealDB(8000) → FastAPI API(5055) → 后台 worker → Next.js standalone 前端(8502)
webview 加载 http://127.0.0.1:8502/(浏览器只连 8502,/api/* 由 Next 服务端代理到 5055,
无 CORS 问题;API 密码认证只对 /api 路径生效——与官方 Docker 部署完全一致)
```

更新 = 三类产物的替换,全部可自动化:
1. **后端 Python 代码**:从 codeload.github.com 下载源码 zip,替换 `app\{open_notebook, api, commands, prompts, run_api.py, pyproject.toml, uv.lock}`,再打 1 个锚点补丁(见下);
2. **依赖**:解析上游 `uv.lock`,**按锁直装 wheel**(`pip install --no-deps -r`,绕过 pip 解析器,原因见"关键技术要点"第 3 条);
3. **前端**:用 `runtime\node\`(便携 Node v22.23.3)对上游前端源码执行 `npm ci` + `next build`(上游 next.config 本身就是 `output:"standalone"`),产物组装到 `runtime\frontend\`。

### 便携版补丁集分析结论(与上游基线 commit `ae7b96d37665` 2026-09-11 做过权威 diff)

- 前端补丁(全部是为了迁就静态导出,**standalone 架构下全部退役**):
  `next.config.ts`(output:export)、删除 `frontend/src/app/api/*`(SSE 代理等 4 个路由)、
  `[id]` 动态路由改 `detail/` 静态页、改写 ~12 个组件/hooks(直连 SSE、导航改造)。
- 后端补丁只剩 2 个:
  - `api/main.py`(静态托管 + runtime-config 端点)→ **standalone 模式下不再需要,直接用上游版**;
  - `api/auth.py`(非 /api 路径跳过认证)→ 同上,不再需要;
  - `open_notebook/config.py` 的 `DATA_FOLDER = "./data"` 一行 → **仍需要**(数据目录在安装根),已实现为锚点补丁(`PATCH_DATA_FOLDER`,锚点丢失会明确报错而非静默错位)。
- ⚠️ 之前对话中说过"`commands\` 是打包自加的"是**错的**:`commands\` 是上游目录(与上游一致)。

### 更新通道与版本策略

- `OPEN_NOTEBOOK_UPDATE_CHANNEL`(.env):`release`(默认,官方 release)| `main`(跟进开发分支)。
- **当前快照(v1.14.0 发布 7 周后的 main 分支,含整套 Quiet Green 界面重设计)比最新 release v1.14.0(2026-07-21 发布)还要新**,且 release 只带迁移 23(快照/当前 main 已到迁移 25)。
- 因此正式安装已种入 `app\version.txt` = `1.14.0+desktop.20260911`(semver 优先级等于 1.14.0),release 通道在 v1.15.0 发布前**不会**提示更新(避免界面/数据库倒退);main 通道可立即升级(快照之后有新提交)。
- main 通道用 `data\update\channel-state.json` 记录已应用的上游 commit sha(**成功 apply 后才写**,失败可重试)。

---

## 二、网络环境实测结论(这台机器,务必记住)

机器装有 **SteamTools(瓦特工具箱)**,对部分 GitHub 域名做 HTTPS MITM:

| 目标 | 状态 |
|---|---|
| `codeload.github.com`(源码 zip) | ✅ 直接可用(源码下载主通道) |
| `api.github.com` | ⚠️ curl(Git Bash 自带 CA)失败,但**内嵌 Python 用 Windows 证书库可正常验证**(updater 用它,没问题) |
| `github.com` / `raw.githubusercontent.com` / `nodejs.org` | ❌ 不通 |
| `pypi.org` / `files.pythonhosted.org` | ✅ 可达但**间歇性 TLS 抽风**(时通时断) |
| `pypi.tuna.tsinghua.edu.cn` | ⚠️ 索引可达但**下载 wheel 频繁 403**(限速),本机 pip 配置默认指向它 |
| `registry.npmmirror.com` | ✅ 可达(但 PyPI 镜像缺小众包,如 aiofile) |
| `registry.npmjs.org` | ✅ 可达 |
| `ghcr.io` | ⚠️ token 能拿,manifest 403(已放弃该通道) |

应对:源码走 codeload;pip/wheel 走 files.pythonhosted.org 直链(锁文件 URL,带哈希);npm 失败自动切 npmmirror。

---

## 三、已完成的文件(正式安装 `OpenNotebook\` 内)

| 文件 | 状态 | 说明 |
|---|---|---|
| `app\updater.py` | ✅ 新写,~950 行 | 更新器核心,含 CLI(status/check/stage/apply/rollback) |
| `app\desktop_app.py` | ✅ 重写 | 4 服务编排 + 启动加载窗(更新检查/进度/回滚)+ js_api 桥 |
| `app\version.txt` | ✅ 新增 | 内容 `1.14.0+desktop.20260911` |
| `runtime\node\` | ✅ 新增 | 便携 Node v22.23.3(nodejs.org 不通,从 npmmirror 下载) |
| `.env.example` | ✅ 追加 | 4 个新配置项说明(UPDATE_CHANNEL / UPDATE_CHECK / NPM_REGISTRY / PIP_INDEX_URL) |
| `README.txt` | ✅ 更新 | FOLDERS/UPDATES 章节重写 |
| `web\` | 保留 | 仅作 legacy 回退(runtime\frontend 缺失时用 5055 旧静态 UI) |
| `data\` | **未动** | 所有用户数据完好 |

`updater.py` 关键设计(都已实现):
- `stage_update()`:下载→解包→复制后端→打补丁→生成依赖清单→npm ci+build→组装 frontend→写 `update.json`→原子改名到 `data\update\pending\`。**全程不碰 live 环境**。
- `take_pending_update()`(启动前、服务未起时调用):pip freeze 快照 → 装锁 wheel → 改名换装代码/前端/版本号 → 冒烟导入自检(`import api.main`)。失败自动回滚(移动恢复 + freeze 恢复)。
- 中断安全:`data\update\pip-interrupted.json` 标记 + freeze 快照,启动时 best-effort 恢复,**恢复失败不阻塞启动**(下一次 apply 会把依赖重新对齐)。
- 失败计数:update.json 里 `apply_failures`,连续 3 次失败暂停自动应用(CLI `apply` 可 force)。
- 备份:`data\update\backup-<ts>\`(保留最近 2 份),服务健康检查失败时 `restore_last_backup()`。
- 单实例互斥防 CLI 与应用并发改 site-packages。
- 版本比较遵循 semver(忽略 +build 元数据;prerelease < 正式版)。

`desktop_app.py` 关键点:
- pywebview 6.2.1:**`js_api` 只能传给 `create_window`**(start() 不支持,已踩坑)。
- 启动流程:单实例互斥 → 加载窗(BOOT_HTML,内嵌 CSS/JS)→ `_bootstrap` 线程:应用 pending → 每日一次检查更新(GitHub API release 或 main HEAD)→ 窗口内询问(失败降级 MessageBox)→ stage+apply → 起 4 服务 → 健康检查(失败且更新过则回滚重启)→ `window.load_url(target_url())`。
- `target_url()`:有 `runtime\frontend\server.js` → 8502;否则 5055(legacy)。
- 服务进程记录在模块级 `_procs` dict,`closed` 事件统一 taskkill + `os._exit(0)`。
- "立即重启"按钮:cmd 延迟 2 秒 start OpenNotebook.exe → 窗口销毁 → 互斥释放。

---

## 四、关键技术要点(踩过的坑,别再踩)

1. **嵌入式 Python 的 `._pth` 会忽略 PYTHONPATH** → pip 的 build isolation(隔离环境里装 setuptools)失效,任何 sdist 构建都报 `BackendUnavailable: Cannot import 'setuptools.build_meta'`。
   → 解法:预装 `setuptools wheel` 进主环境,所有 pip 安装加 `--no-build-isolation`。
2. **`C:\Users\MECHREVO\package-lock.json`(用户主目录的杂散 lockfile)** 会让 Next 16 把 workspace 根推断到主目录,standalone 产物被镜像到 `standalone/AppData/Local/Temp/.../frontend/server.js` 深层路径。
   → 解法:updater 用 `_find_standalone_server()` 递归定位(要求同目录有 package.json + node_modules)。(顺手可建议用户删掉那个杂散文件,但 updater 已不依赖。)
3. **uv.lock 是全平台通用锁,不能拍平给 pip 装**:同一包多平台版本 + 上游 `[manifest] overrides`(如 pillow>=12 强压 moviepy 的 pillow<12)是 pip 解析器**无法表达**的,`ResolutionImpossible` 是必然。
   → 解法:从 uv.lock 提取**本平台兼容 wheel 直链**(带 `--hash`)→ `pip install --no-deps -r requirements-lock.txt`,零解析、只依赖 files.pythonhosted.org。当前快照:234 条,仅 langdetect 走 sdist。
4. **wheel 兼容过滤规则**(`_lock_requirements`):平台标签含 `win_amd64` 或 `any`;python 标签 ∈ {py3, py2.py3, cp312} **或 ABI 标签 == `abi3`**(注意 abi3 在第三段,不在 python 段;曾因此漏掉 cryptography/psutil/tornado 等全部 cpXY-abi3 wheel,已修复);优先 win_amd64 专用 wheel。
5. `cmd.exe /c "带空格路径\npm.cmd" args` 有引号剥离风险 → 统一用 `_npm_cmd()` = `node.exe node_modules\npm\bin\npm-cli.js` 直调。
6. pip 在 pip.ini 指向 TUNA 且 TUNA 403/npmmirror 缺包 → `_across_sources()` 四源候选链(用户配置→官方→清华→npmmirror);锁直装路径则完全不需要索引。
7. 本机 pip freeze 含 `open-notebook @ file:///X:/open-notebook-main/...` 本地路径条目(X: 盘已不存在)→ `_sanitize_freeze()` 只保留 `name==version` 行,否则 freeze 恢复必挂。
8. GitHub API 的 release/main 查询用内嵌 Python 即可(Windows 证书库能过 SteamTools 证书);PyPI JSON 可作 release 通道的备用版本源。

---

## 五、测试状态(2026-10-01 全部通过,含真实升级)

1. ✅ 沙盒 stage / apply / 服务启动 / /api 代理 全流程(版本 `1.14.0+git.3127f14ea9db`)。
2. ✅ 正式安装启动回归(升级前 legacy 模式):加载窗 → 无更新提示 → 服务启动 → 优雅关窗 0 残留。
3. ✅ **正式安装真实升级**(main 通道):stage(下载 2s + npm ci 60s + build 78s)→ apply(234 锁定 wheel + 换装 + 自检)→ 版本 `1.14.0+git.e5e6313059f9`。
4. ✅ 升级后启动验证:API /health 200、8502 standalone 前端 200、8502→5055 的 /api 代理 200、/notebooks 200、窗口正常。
5. ✅ 升级后优雅关闭:**0 残留进程、3 端口全释放**(Job Object 生效)。
6. ✅ 数据库迁移:升级前后都是 25,无 schema 变化;用户数据零触碰。

### 真实升级中发现并修复的新坑(重要!)

- **site-packages 旧安装副本影子化**:原始打包曾把项目以 `open-notebook @ file:///X:\...` 本地路径 pip 安装进 site-packages;`._pth` 的 sys.path 顺序里 site-packages 在 `..\..\app` **之前**,导致新代码 `from open_notebook.exceptions import IncompleteGenerationError` 解析到了 site-packages 的旧副本而失败。**修复:删除 site-packages 里的 `open_notebook\` + `open_notebook-*.dist-info`,app 目录成为唯一代码源;updater 固化了 `_remove_stale_installed_package()`(按 staged pyproject 的项目名自动清理)防止复发。**
- **smoke 导入显式置顶**:自检命令改为 `sys.path.insert(0, APP_DIR)` 后再 import,不依赖任何 sys.path 顺序假设。
- **freeze 快照保留 URL 行**:URL 直装的包在 `pip freeze` 里是 `name @ https://...`(带 direct_url.json 元数据),曾被过滤器丢弃导致快照只剩 85 行;现在保留 https 直引用行(可原样重装),仅丢弃 `file:///` 本地路径行。
- 教训:恢复(freeze)路径在"混合依赖态"下可能 ResolutionImpossible——它本来就是 best-effort,真正的收敛靠下一次 apply 的锁直装;这个语义已写进代码注释。

---

## 六、日常使用(以后怎么更新)

**默认无需任何操作**:每次启动应用,加载窗会自动检查更新(每天最多一次);发现新版会询问,点"更新并重启"即可(下载+构建约 3-10 分钟,期间窗口显示实时进度;完成后自动以新版启动)。当前 main 通道下的本次升级停留在 `e5e6313059f9`,下次 main 有新提交(或 release 通道下上游发新版)都会再提示。

- 通道切换:`.env` 里 `OPEN_NOTEBOOK_UPDATE_CHANNEL=release`(默认,稳)或 `main`(跟进开发)。
- 检查频率:`OPEN_NOTEBOOK_UPDATE_CHECK=daily`(默认)/ `always` / `off`。
- 手动 CLI(先关应用):`runtime\python\python.exe app\updater.py status|check|stage|apply|rollback`。
- 回滚:`data\update\backup-<ts>\` 保留最近 2 份旧版代码/前端;服务健康检查失败时启动器会自动回滚;也可 CLI `rollback`。
- 更新历史:`data\update\updater.log`。
- 注意:更新器运行的先决条件是这台机器能访问 codeload.github.com(源码)、files.pythonhosted.org(wheel)、npmjs/npmmirror(前端依赖)——本机当前均可达(GitHub 走 SteamTools 加速通道)。

CLI 参考(需先关应用,单实例互斥会拦截):
`app\updater.py status | check | stage | apply | rollback`;`--force` 语义在 `apply`(跳过 3 次失败熔断)。

---

## 七、遗留/可选优化

1. `Stop OpenNotebook.bat` 目前只杀 OpenNotebook.exe;崩溃遗留的 node.exe(占 8502)不会被清——可考虑在 bat 里按端口精确定位,或不管(正常关窗时 shell 自己会杀)。
2. 用户主目录的 `C:\Users\MECHREVO\package-lock.json` 建议手动删除(本次已让 updater 对其免疫)。
3. 更新检查的 GitHub API 若某天彻底不可达,可考虑给 release 通道加 jsdelivr/PyPI 双备用(代码里 release 已有 PyPI 兜底;main 通道暂依赖 api.github.com)。
4. 前端 npm ci 每次更新约 40-50 秒 + build 约 1-1.5 分钟,若想加速可缓存 node_modules(暂未做,保持简单)。
5. `desktop_app.py` 加载窗首行日志可能因 WebView2 初始化时序偶尔丢失(cosmetic,有 1.2 秒延迟兜底)。
6. 若上游未来把 `DATA_FOLDER = "./data"` 锚点行改掉,stage 会明确报"锚点丢失"——人工看一眼新版 config.py 改 `PATCH_DATA_FOLDER` 即可。

## 八、临时产物位置

- `/tmp/upd/`:已删除。
- `_update_sandbox\`:内容已全部删除;仅剩一个空目录骨架(`_update_sandbox\OpenNotebook\data\logs`),被某个系统句柄短暂锁定导致删不掉,**重启或稍后手动删除即可**,无任何功能影响。
