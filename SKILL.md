---
name: playlist-collector
description: 采集并严格脱敏导出网易云音乐与 QQ 音乐的「我喜欢的音乐 / 我喜欢」收藏歌单及任意指定歌单，打上测试用户标识，输出单个标准化 JSON 文件（flowset.collected-playlist/v1）。零第三方依赖（仅需 Python 3.8+ 标准库），支持 Claude Code、Cursor、Codex、Antigravity 等 Agent 直接加载运行。
---

# 收藏歌单采集与脱敏导出（Playlist Collector）

本目录**完全独立自包含**（零第三方依赖，**不需要 `pip install` 任何包**，仅需系统自带的 Python 3.8+ 标准库），适配 **Claude Code、Cursor、Codex、Antigravity** 等常见 AI Agent 直接加载或解压运行。

## 目录结构

- `SKILL.md`：AI Agent 自动执行规范（本文件）
- `scripts/collect_playlist.py`：零依赖 Python 抓取、自动分页、用户标识打标与严格隐私脱敏脚本
- `FRIEND_GUIDE.md`：面向测试用户的 30 秒极简操作说明
- `一键采集歌单.cmd` / `一键采集歌单.command`：Windows / macOS 免命令行双击启动器

---

## Agent 自动采集标准流程（SOP）

当用户要求导出收藏歌单或将本目录交给 Agent 执行时，请严格按以下 **4 步** 自动完成：

### 第 1 步：确认「测试用户标识」与「歌单来源」

检查用户消息是否已包含以下两项信息；若缺少，用**一句话**向用户确认（不要连环追问）：
1. **测试用户标识（`--user-tag`）**：用户的简短称呼、昵称或英文代号（例如 `alex`、`小王`），仅用于给生成的 JSON 文件打上区分标识（**严禁索要或填入手机号、邮箱、QQ 号或真实平台账号 ID**）。
2. **音乐软件与收藏歌单链接**：用户想导出的 **网易云音乐**（「我喜欢的音乐」）或 **QQ 音乐**（「我喜欢」）歌单分享链接、带链接的整段手机分享文案、或公开个人主页链接。
   - 若用户还没复制链接，简短提示其在网易云音乐或 QQ 音乐打开「我喜欢的音乐 / 我喜欢」→ 点右上角「分享 → 复制链接」发给你即可。
   - 若用户同时使用网易云和 QQ 音乐，可依次运行两次脚本，生成对应的 JSON 文件。

### 第 2 步：基于本 `SKILL.md` 所在目录调用零依赖脚本

**路径纪律**：始终以本 `SKILL.md` 所在的文件夹路径（记为 `<SKILL_DIR>`）定位 `<SKILL_DIR>/scripts/collect_playlist.py`，不要假设当前工作目录。
- macOS / Linux 优先使用 `python3`；Windows 使用 `python`（或 `py -3`）。
- 默认**不要**加 `--csv` 或 `--txt`，保持只生成**单个标准 JSON 文件**，避免用户混淆要发回哪个文件。

```bash
# macOS / Linux
python3 "<SKILL_DIR>/scripts/collect_playlist.py" "<歌单分享链接或整段分享文案>" --user-tag "<用户标识>"

# Windows (PowerShell / CMD)
python "<SKILL_DIR>/scripts/collect_playlist.py" "<歌单分享链接或整段分享文案>" --user-tag "<用户标识>"
```

脚本内置能力（自动处理，无需额外参数）：
- **突破网易云未登录 10/20 首截断**：自动读取全量 `playlist.trackIds` 并按 400 首/批调用详情接口拉满（支持上万首红心歌单），且默认把 `<个人昵称>喜欢的音乐` 自动脱敏为 `"我喜欢的音乐"`。
- **突破 QQ 音乐 500 首分页上限与旧接口报错**：自动按 500 首/页翻页拉满全量曲目，并精确标记无版权灰歌。
- **短链无凭据隔离解析**：自动安全展开 `163cn.tv`、`c6.y.qq.com` 等手机分享短链。

### 第 3 步：遇到私密歌单时的安全处理（隐私红线）

如果歌单被设为「仅自己可见」导致脚本提示私密/无权限（退出码 `2`）：
1. **首选方案（零凭据，最省心）**：引导用户在手机 App 隐私设置里把「我喜欢的音乐 / 我喜欢」**临时改为公开 1 分钟**，你立即重跑第 2 步命令（几秒即完），导完提醒用户改回私密。
2. **备选方案（用户本人在本地终端临时授权）**：若用户不愿临时改公开，请把下面命令发给用户在**他自己的本地终端窗口**执行（或提示双击本目录的 `一键采集歌单.cmd` / `一键采集歌单.command`）：
   ```bash
   python3 "<SKILL_DIR>/scripts/collect_playlist.py" "<歌单链接>" --user-tag "<用户标识>" --prompt-cookie
   ```
   - **绝对红线**：**严禁让用户把浏览器 Cookie / cURL 凭据直接粘贴到 AI 聊天对话框里**，也严禁把任何 Cookie 写入脚本、日志或回复文本！

### 第 4 步：核验脱敏结果并清晰提示回传单个 JSON 文件

脚本运行成功（退出码 `0`）后：
1. 确认文件已生成于 `<SKILL_DIR>/exports/<用户标识>_<平台>_<歌单名>_<歌单ID>.json`（脚本落盘前已自动通过 `assert_sanitized_payload` 递归白名单与凭据零残留核验）。
2. 向用户简明汇报：
   - 已采集的音乐平台、歌单名称、总曲目数（含可播曲目与历史灰歌数）及打上的用户标识；
   - **清晰高亮该单个 `.json` 文件的完整本地路径**；
   - 明确提示用户：**「只需把上面这 1 个 `.json` 文件通过微信/飞书直接发回给邀请你的朋友即可！」**

---

## 输出数据契约（`flowset.collected-playlist/v1`）

- 顶层字段：`schemaVersion` (`"flowset.collected-playlist/v1"`), `collectedAt`, `userTag` (测试用户标识), `platform` (`"netease"` | `"qq"`), `playlist`, `privacy` (`sanitized: true`, `containsCredentials: false`), `summary`, `extensions`, `tracks`。
- 脱敏保障：递归白名单构造并拦截任何 `cookie`、`MUSIC_U`、`qm_keyst`、`qqmusic_key`、`p_skey`、`uin`、`encrypt_uin`、`creator`、`headurl` 等账号与凭据字段；灰歌元数据（`playable: false`）完整保留以反映真实历史听歌品味。
