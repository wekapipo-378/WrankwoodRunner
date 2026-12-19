# Wrankwood Runner（WWR）

<p align="center"><img src="packaging/logo.png" width="158" alt="logo"></p>

明日方舟 PC 端帧级轴编辑、实时观测与自动执行器（纯视觉与输入，不读内存、不改游戏文件）。

v2 完成「存核脱壳」重构：**彻底剥离 Excel COM 运行时**，改为 **JSON 唯一数据源 + 两级抓屏总线 + 可切换双时钟内核 + 本地 WebUI（Vue 3 + FastAPI）**。

## 核心特性

- **JSON 单一数据源 + 本地 WebUI**：四个页面——执行（帧计数、时间线、动作表、地图、运行日志）、轴库（本地轴文件、新建空白轴、AI 转轴助手）、轴设置（当前轴设置、自动重开）、系统（校准与绑卡、游戏不在前台时、帧数浮窗、地图与头像资源、运行环境）。
- **零 Office 依赖 + AI 转轴**：运行时无需安装 Microsoft Excel，轴文件为纯文本 `.json`；内置「AI 转轴助手」，可查看 / 一键复制提示词，并粘贴 JSON 做字段级校验导入。
- **两级通道唯一抓屏总线（`CaptureBus`）**：进程内唯一 WGC 实例，通道 A 仅切 `<40KB` 极小 ROI 队列喂时钟，通道 B 发布强制只读 `latest()` 全帧。
- **可切换帧时钟**：支持「费用条」「按键记帧（1X 等效逻辑秒积分）」「混合主备（默认，费用条为主持续校准、失明/0 回费时秒表补盲）」。出战斗或重新开局时回费速度恢复为轴里填的基准值（默认 100%）。
- **自动录轴**：在画面上判定部署、技能、撤退是否生效并记帧；选中干员时在后台读面板名字，按 E / Q 时不再临时认字。
- **自动重开**：在「轴设置」页开关，按扣血阈值与连续失败次数自动重开；标题右侧显示当前第几把（TAKE）。
- **校准与临时绑卡**：「系统」页支持帧号校准、中途起跑、抓取游戏画面后点待部署卡临时绑定新皮肤 / 召唤物，缓存改用 SHA-256 内容指纹。
- **帧数浮窗**：`wwr/ui/frame_overlay.py`（F7 开关，可显示当前帧、时间、运行日志；字号 10~64、透明度、位置贴游戏窗口四角之一；点击穿透，不挡游戏，也不抢前台）。
- **随包资源**：发布包默认带头像、地图、干员表；支持「导入资源包」或按镜像源「检查更新」，没装 Git 也能用。

## 环境与快速启动

- Windows 10 / 11，Python 3.12+，Node.js 20+（仅前端构建需要；打包成 `WrankwoodRunner.exe` 后终端用户零 Node.js 依赖）
- 游戏窗口：打轴 16:9 或 16:10（UI 缩放 100%）；自动重开要 1920×1080 无边框全屏

### 1. 安装后端依赖

```powershell
uv venv --python 3.12 .venv
uv pip install --python .venv\Scripts\python.exe -e ".[dev]"
```

### 2. 构建前端静态资源

```powershell
cd web
npm install
npm run build
cd ..
```

### 3. 启动 WWR

```powershell
# 启动（自动提权、降权拉起浏览器访问 http://127.0.0.1:8765）
.\start_wwr.bat

# 开发/离线编辑模式（不提权、不开悬浮窗）
.venv\Scripts\python.exe -m wwr.cli --no-admin --no-frame-window

# 环境自检
.venv\Scripts\python.exe -m wwr.cli --selftest
```

前端开发热更新：

```powershell
cd web
npm run dev
```

## 使用要点

- **执行页**：帧计数卡显示当前帧、时间（`mm:ss:ff`）、倍速、回费、负费、费用条进度；右侧按钮为开始运行、暂停/继续、停止、记当前帧、中途起跑…、开始录轴；下方是时间线、动作表与地图、运行日志。
- **轴库页**：本地轴文件点一行打开，「新建空白轴」创建新轴并立即生成 `axes/<轴名>.json`（重名自动加 `_2` 等后缀），「AI 转轴助手」查看 / 复制提示词并粘贴 JSON 校验导入（导入即生成文件）。编辑轴时自动实时写回当前 JSON 文件，不需要手动保存。
- **轴设置页**：当前轴设置（轴名称、关卡代号与加载地图、回费档位 %、默认时钟模式、开局抢暂停及各项开关），下面是自动重开。
- **系统页**：最上面是校准与绑卡（帧号校准、中途起跑、临时截图绑卡），下面依次是游戏不在前台时（暂停等我 / 提到前台）、帧数浮窗、地图与头像资源（检查更新 / 导入资源包 / 镜像源）与运行环境（重新自检 / 查看明细）。
- **热键**：F5 记当前帧，F7 开关帧数浮窗，F8 急停关闭 WWR。

## 质量门禁与打包

```powershell
# 后端单元测试与静态检查
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\python.exe -m ruff check wwr tests tools

# 前端类型检查与构建
cd web
npm run typecheck
npm run build

# 打包发布（产物在 release/WrankwoodRunner-v<version>/，默认随包带游戏资源）
.\build_exe.bat --build-web
```

## 目录结构

```text
wwr/
├── domain/       纯数据模型、ViewportGeometry、AST 安全条件求值（零 Win32/CV 依赖）
├── io/           JSON 原子存储、JSONL/CSV 复盘日志
├── platform/     唯一 DPI、窗口/单实例锁、降权拉浏览器、两级 CaptureBus、触控/Win32输入、热键
├── perception/   统一 HUD 识别、轴内收窄找卡、常驻零PNG WinRT OCR、编队检测、16:9 地图投影
├── clock/        FrameClock 协议、生命周期哨兵、费用条/暂停键/主备混合时钟、开局抢暂停
├── engine/       BattleStateStore、EventBus、ActionPrimitives、ActionVerifier、AxisScheduler、WwrRuntime
├── resources/    ArknightsGameResource 首次 git clone / 更新、资源包导入与 SHA-256 指纹
├── server/       FastAPI REST + 20Hz WebSocket 广播 + 静态前端托管
└── cli.py        统一启动入口
web/              Vue 3 + Vite + TypeScript + Tailwind 前端工程
tools/            PyInstaller 发布脚本（build_release.py）
tests/            统一 pytest 单元测试与端到端集成测试
```

## 声明与许可证

本工具为非官方项目，与鹰角网络无关；界面风格参考明日方舟；游戏头像、地图等素材版权归鹰角网络。字体许可见随附的 LICENSE 文件。

作者只在 1920×1080、60Hz、100% 缩放、官方键位、隐藏鼠标的环境下测试过，其他分辨率、帧率、缩放比例与键位均未验证。

仅供学习交流与时序复盘研究，请勿用于商业用途。本工具不读内存、不改游戏文件，使用自动化操作可能存在账号风险，后果自负。

开发者不提倡以脚本完全代替手操。本项目希望替攻略者分担反复、繁琐的执行操作，把时间留给更有创造性的思考与体验。请尊重攻略者的成果，也请尊重每一位玩家选择游玩方式的权利。

基于 [MIT](LICENSE) 开源。第三方来源、参考项目与相应许可原文见 [THIRD_PARTY_NOTICES.txt](THIRD_PARTY_NOTICES.txt)。
