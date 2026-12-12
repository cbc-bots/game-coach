# GameCoach — 实时游戏战术助手、战绩分析与个人训练规划客户端

GameCoach 是一款本地优先、轻量零重型依赖的 PC 游戏 AI 战术与训练工作台。它通过**实时画面采集 + 官方本地对局遥测 + 战绩数据量化诊断 + 个性化技巧训练规划**，帮助玩家在局内获得简洁可执行的语音/视觉战术提醒，在局外基于真实历史数据制定针对性提分训练计划。

## 项目用途

- **局内实时辅助**：捕捉游戏画面，结合多模态视觉大模型（本地 Ollama 或云端 OpenAI 兼容 API）输出简短战术建议、HUD 区域高亮框、独立悬浮提示窗与中文语音播报。
- **局内官方遥测接入（零反作弊风险）**：
  - **WeGame / 英雄联盟**：直连拳头官方本地只读接口 `https://127.0.0.1:2999/liveclientdata/allgamedata`，实时读取英雄、等级、KDA、补刀与装备。
  - **5E 对战平台 / CS2**：内置 Valve 官方 Game State Integration（GSI）接收端 `POST /api/gsi/cs2` 与一键 `.cfg` 配置文件生成，对局中由游戏官方推送地图、比分、血甲、经济、武器与 KDA。
- **战绩复盘与 AI 联动**：支持手动录入、WeGame / 5E 战绩页截图视觉识别导入、JSON 批量导入，自动计算综合胜率、场均 KDA、场均死亡、平均 Rating 并绘制交互式 KDA 趋势曲线；支持一键发起单场 **AI 复盘**，并将近期战绩自动注入 AI 系统提示词。
- **数据驱动的技巧训练规划**：综合历史战绩（分游戏校准生存分、识别薄弱英雄/地图）、复盘备注关键词挖掘与长期对局记忆，输出四维能力量化诊断与可勾选的 5/7/14 天每日训练清单（支持离线规则引擎 + 大模型深度定制双模式）。

## 目录结构

```text
game-coach/
├── server.py          # 本地 Python 后端（HTTP 服务、Windows 窗口抓屏、LOL/CS2 官方遥测、VLM 代理、训练规划引擎、SQLite 持久化）
├── index.html         # 单文件电竞桌面风格前端（实时战术台、战绩与平台、训练计划、AI 语音复盘、对局记忆库、模型与设置）
├── start.bat          # Windows 一键启动脚本
├── test_server.py     # 自动化单元测试（覆盖全部核心 API、GSI 推送、战绩统计与训练规划闭环）
├── requirements.txt   # Python 依赖（Pillow、requests）
└── LICENSE            # MIT 开源许可
```

## 快速开始

### 环境要求
- Windows 10 / 11（推荐使用 Edge 或 Chrome 浏览器）
- Python 3.10+

### 安装与启动

```bash
pip install -r requirements.txt
python server.py
```

或在 Windows 下直接双击 `start.bat`，随后在浏览器打开：

```text
http://127.0.0.1:8765
```

> 也可直接双击打开 `index.html` 体验纯浏览器独立模式（使用浏览器屏幕共享与 `localStorage`，不含本地后端抓屏与官方遥测代理）。

## 核心功能使用指南

### 1. 实时战术台
- 点击 **选择游戏窗口**（浏览器 `getDisplayMedia`）或 **后端截屏**（Windows GDI 窗口抓屏）绑定画面。
- 按 `Alt + S` 或点击 **立即分析一帧** 触发分析；也可点击 **开启定时监控** 按 3/5/10/15 秒自动分析。
- 点击左侧 **弹出悬浮提示窗** 可在副屏或窗口化游戏旁常驻显示最新战术提示。

### 2. 接入 WeGame (LOL) 与 5E (CS2)
- **WeGame · 英雄联盟**：正常通过 WeGame 启动游戏并进入对局后，在“战绩与平台”页点击 **检测对局**，系统会自动连接本机 `127.0.0.1:2999` 读取实时对局数据并支持一键存入战绩库。
- **5E · CS2**：在“战绩与平台”页点击 **下载 .cfg**，将 `gamestate_integration_gamecoach.cfg` 放入：
  `...\Steam\steamapps\common\Counter-Strike Global Offensive\game\csgo\cfg\`
  重启 CS2 进入 5E 对局后即自动推送实时数据（也可先点击 **模拟推送** 预览效果）。
- **历史战绩导入**：支持手动录入、上传 WeGame/5E 战绩页截图（配置视觉模型后自动识别入库）以及 JSON 批量导入。

### 3. 基于已有数据规划游戏技巧训练
1. 先在“战绩与平台”页录入/导入历史战绩（或点击 **载入示例战绩** 体验），并可在“对局记忆库”补充个人习惯与失误点。
2. 切到 **训练计划** 页，选择分析范围（综合 / WeGame LOL / 5E CS2）与训练周期（5 / 7 / 14 天）。
3. 点击 **根据已有数据生成训练计划**：
   - 自动计算四维能力分（生存与防失误、击杀与参团效率、胜率稳定性、英雄/地图专精）；
   - 自动定位胜率/KDA 最低的薄弱英雄或地图，并提取复盘备注与记忆中的高频失误词（如视野、干拉、道具、控龙、补刀、站位、残局、保枪）；
   - 生成带明确**验收指标**与**数据依据**的每日训练清单，支持勾选打卡与添加自定义训练项。

### 4. 配置本地或云端视觉模型
在 **模型与设置** 页默认提供 **离线演示模式**（免 API Key 即可体验完整交互流程）。接入真实多模态模型支持一键填入模板：
- **本地 Ollama**：`http://127.0.0.1:11434/v1`（推荐 `qwen2.5vl:7b`）
- **阿里云百炼 / 硅基流动 / OpenAI**：填入对应 OpenAI 兼容 Base URL、API Key 与视觉模型名即可。

## 主要后端接口

| 方法与路径 | 说明 |
| :--- | :--- |
| `GET /api/health` | 健康检查与运行环境信息 |
| `GET /api/windows` & `GET /api/capture` | 枚举 Windows 可见窗口 / 抓取屏幕或指定窗口帧 |
| `POST /api/analyze` | 实时画面战术分析或图文对话（自动注入记忆、战绩与实时遥测） |
| `GET /api/platforms/lol/live` | 读取 LOL 官方本地 Live Client Data API |
| `POST /api/gsi/cs2` & `GET /api/platforms/cs2/cfg` | 接收 CS2 官方 GSI 推送 / 下载官方 `.cfg` 配置 |
| `GET/POST/DELETE /api/matches` | WeGame / 5E 战绩查询、统计、导入与删除 |
| `POST /api/matches/parse-screenshot` | 视觉模型解析 WeGame / 5E 战绩截图 |
| `GET /api/training` & `POST /api/training/generate` | 四维能力量化诊断 & 生成数据驱动训练计划 |
| `POST/PATCH/DELETE /api/training/tasks` | 训练项增删与打卡状态更新 |
| `GET/POST/PATCH/DELETE /api/memories` | 对局长期记忆库管理 |

## 运行测试

```bash
python -m unittest test_server.py -v
```

## 合规与安全说明

- 本项目**不注入游戏进程、不读写游戏内存、不绕过平台认证或反作弊机制**，所有实时数据均通过游戏官方公开的只读本地接口（Riot Live Client Data API / Valve CS2 GSI）或用户主动导入获取。
- 所有 API Key、战绩、对话与记忆均仅保存在本机 `127.0.0.1` 的 SQLite 数据库（`game_coach.db`）中，不会上传至任何第三方统计服务器。

## License

MIT License
