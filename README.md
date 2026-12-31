# nas-dual-ai-autoheal

> **把多个命令行 AI（Codex / Antigravity / CodeBuddy）装进家用群晖 NAS Docker**：实现 24 小时定时任务调度、**双 AI 互审自愈（Maker-Checker + 2 轮返工 + 对抗式审查）**、飞书卡片软故障质检，以及手机飞书长连接直控 NAS 干活。

---

## 核心架构

```mermaid
flowchart LR
    A["群晖宿主机<br/>scheduler.py 定时调度"] -->|"失败重试 2 次仍报错"| B["heal-queue/pending<br/>写入自愈工单"]
    B --> C["Docker 容器 (codex-agent)<br/>auto_heal_worker.py"]
    C --> D["Maker 修复方<br/>agy 优先 / 受阻切 codex"]
    D -->|"改前自动 .bak 备份<br/>单文件作用域 + py_compile"| E["Checker 对抗式审查方<br/>codex 审 agy / codebuddy 审 codex"]
    E -->|"REJECT (第 1 轮)"| D
    E -->|"APPROVE"| F["放行补跑 1 次<br/>飞书推送绿色修复日志卡片"]
    E -->|"REJECT (第 2 轮) / 异常"| G["自动从 .bak 回滚<br/>飞书推送红色告警卡片"]
```

## 五道安全防线（绝不让 AI 无人值守把生产脚本改坏）

1. **改前不可变备份**：任何修改前自动备份到 `backups/<script>.<timestamp>.bak`。
2. **每日熔断上限**：同一任务每天最多触发 1 次自动修复，绝不死循环。
3. **单文件作用域锁**：快照比对目录内所有 `.py` 文件哈希，一旦 Maker 碰了非目标文件立刻拦截回滚。
4. **异构双 AI 对抗式审查 + 2 轮返工闭环**：
   - 修复方（Maker）与审查方（Checker）强制使用**不同体系的模型**（`agy` 修 → `codex` 只读审；`codex` 修 → `codebuddy` 只读审）；
   - Checker 按对抗式清单只挑真 Bug（`None` 空值边界、飞书 Schema 2.0 非法属性、吞错、死循环刷屏），不因代码风格打回；
   - 第 1 轮语法失败或被 `REJECT` 时，先从备份还原基线，把具体打回意见喂回 Maker 返工第 2 轮；超过 2 轮仍不通过则彻底回滚。
5. **飞书卡片软故障质检（`card_guard.py`）**：
   - 飞书接口返回 `code != 0` 直接抛异常触发自愈（不再静默吞错）；
   - 推送前拦截原始 JSON 泄露、空内容、Traceback 泄露以及数据矛盾；
   - 区分“代码 Bug”与“外部数据源未同步”（外部未同步只附提醒，绝不乱改代码）。

---

## 目录结构

```text
nas-dual-ai-autoheal/
├── src/
│   ├── auto_heal_worker.py      # 容器内双 AI 自愈引擎（2 轮修审 + 对抗式清单 + 代理看门狗 + 热重载）
│   ├── chat_context_exporter.py # 可选辅助模块：导出脱敏的近期 CLI 提问与学习主题
│   ├── scheduler.py             # 宿主机轻量定时调度器（重试 + 原子写工单 + 自愈派单 + 飞书日志卡片）
│   ├── drive_docker_sync_bridge.py # 宿主机 Synology Drive 同步补偿守护（解决 Docker bind mount 写入不同步）
│   ├── card_guard.py            # 飞书卡片推送强校验 & 推送前内容质检模块
│   ├── bid_verifier.py          # 商机/中标公告前置核验与确定性渲染（URL/HTML 真实发布日 + 防跳转 SSRF）
│   ├── daily_output_audit.py    # 每日 08:45 成品自动巡检（代码缺陷幂等派单自愈 / 外部滞后仅提醒）
│   ├── feishu_ai_bot.py         # 飞书 WebSocket 长连接多 AI 机器人（免公网 IP，支持 /codex /agy /codebuddy）
│   └── boot-services.sh         # 群晖开机自启守护脚本
├── tests/                       # 纯标准库 unittest 自动化测试（配合 GitHub Actions CI）
├── docker/
│   ├── Dockerfile            # 群晖兼容镜像（Node 22 + Python 3 + tmux + Codex CLI）
│   ├── compose.yaml          # 兼容群晖 4.4 老内核（去 cpus 限制、挂载持久登录卷与隔离工作区）
│   └── entrypoint.sh         # 容器入口（tmux 触屏滚动 + 可选 SSH 加密隧道 + 自愈守护）
├── examples/
│   ├── feishu_ai_config.example.json
│   ├── agy_settings.example.json        # Antigravity CLI 移动端免反复审批模板（仅删除类命令确认）
│   └── codex_nas_auto_allow.rules       # Codex CLI 权限规则模板（常规读写自动放行，删除必弹窗）
├── .env.example
└── LICENSE
```

---

## 快速部署（以群晖 DS220+ / DSM 7.x 为例）

### 1. 准备配置文件
1. 复制 `.env.example` 为 `docker/.env`，填入你的 NAS 挂载目录与代理信息；
2. 将 `src/` 下的脚本放入 NAS 的 `ai-briefing/` 目录，按需修改 `scheduler.py` 里的 `JOBS` 任务清单；
3. 在 NAS `~/.config/ai-briefing/` 下放入 `feishu_webhook.txt`（可选 `feishu_secret.txt`）用于接收自愈日志卡片；
4. 如需启用飞书 AI 机器人，复制 `examples/feishu_ai_config.example.json` 为 `ai-briefing/feishu_ai_config.json`，填入飞书自建应用的 `app_id`、`app_secret` 与白名单 `allowed_open_ids`。

### 2. 启动容器
```bash
cd docker
docker compose up -d --build
```

> **群晖 4.4 老内核 & Synology Drive 避坑提示**：
> - `compose.yaml` 中不要添加 `cpus` 配额参数（老内核不支持，会导致容器启动失败）；
> - 在容器内运行 Codex CLI 时，若遇到内核不支持嵌套 `bwrap` 沙箱，依靠 Docker 容器本身做隔离边界即可；
> - **Docker bind mount 写入不触发 Synology Drive 同步**：在 DS220+ / DSM 7.x / Synology Drive Server 4.x 上，容器内通过 bind mount 写入的新文件可能不被宿主机 Drive 实时感知（属于挂载点事件监听盲区，改权限或 `synoindex` 均无效）。本仓库已内置宿主机补偿模块 `src/drive_docker_sync_bridge.py`（由 `scheduler.py` 自动拉起后台线程，每 45 秒扫描近期新写入文件并执行保时间戳的 `touch -c -m -r`，不改内容、不换 inode、不产生冲突副本），配置 `DRIVE_WATCH_ROOT` 即可自动生效。

### 3. 启动宿主机调度器（含开机自启）
```bash
APP_DIR=/volume1/homes/YOUR_NAS_USER/ai-briefing bash src/boot-services.sh
```

### 4. 配置移动端免反复审批（常规读写自动放行，仅删除确认）
在手机 SSH/Termius 里操作 CLI 时，为避免每步读写都反复弹窗点同意，可直接复用 `examples/` 下的安全权限模板：
- **Antigravity CLI (`agy`)**：将 `examples/agy_settings.example.json` 复制到持久化挂载卷 `gemini-home/antigravity-cli/settings.json`（开启 `always-proceed` 常规命令白名单，并对 `rm / rmdir / unlink / shred / trash` 保持 `ask` 弹窗确认）；
- **Codex CLI (`codex`)**：将 `examples/codex_nas_auto_allow.rules` 复制到 `codex-home/rules/nas-auto-allow.rules`（常规查询/脚本自动 `allow`，删除命令强制 `prompt`）。

---

## 飞书机器人指令示例

在飞书私聊机器人框里直接发消息即可操作群晖 `/workspace`：
- 直接打字/语音：默认由 `codex` 处理
- `/agy <任务>`：切换 Antigravity CLI
- `/codebuddy <任务>`：切换 CodeBuddy（国内直连）
- `/new`：清空当前会话上下文
- `/status`：查看当前默认模型与容器状态

---

## 致谢与灵感

本项目的双 AI 分权制衡、只读对抗式审查与多 CLI 协同思路，受到 [xiaolai](https://github.com/xiaolai) 开源生态（`codex-octopus`、`cc-suite`、`tdd-guardian`）的诸多启发，并在家用群晖 NAS 场景下做了极简轻量化落地。

## License

MIT
