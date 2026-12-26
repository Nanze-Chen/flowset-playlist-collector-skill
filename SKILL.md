---
name: playlist-collector
description: 通过浏览器扫码登录固定入口（无需复制分享链接、无需把私密歌单改公开，保留链接模式兜底）采集并严格脱敏导出网易云音乐与 QQ 音乐的「我喜欢的音乐 / 我喜欢」收藏歌单，内置曲目完整性校验、歌曲直达链接可用性抽检与只写接口自动回传（失败自动降级本地 JSON）。零第三方依赖（仅需 Python 3.8+ 标准库）。
---

# 收藏歌单扫码直采、脱敏校验与自动回传（Playlist Collector）

本目录**完全独立自包含**（零第三方依赖，**不需要 `pip install` 任何包**，仅需系统自带的 Python 3.8+ 标准库），适配 **Claude Code、Cursor、Codex、Antigravity** 等 AI Agent 直接克隆或解压运行。

## 目录结构

- `SKILL.md`：AI Agent 自动执行规范（本文件）
- `scripts/collect_playlist.py`：零依赖 Python 网页扫码直采、全量分页、完整性与直达链接抽检、严格隐私脱敏及自动回传脚本
- `FRIEND_GUIDE.md`：面向测试用户的 30 秒极简操作说明
- `一键采集歌单.cmd` / `一键采集歌单.command`：Windows / macOS 免命令行双击启动器

---

## Agent 自动采集标准流程（SOP）

当用户要求导出收藏歌单或将本仓库/目录交给 Agent 执行时，请严格按以下 **4 步** 自动完成：

### 第 1 步：先问昵称，再确认音乐平台

**无需让用户复制歌单分享链接，也无需把私密歌单改成公开。** 用户可以直接发送邀请 Prompt，不必预先修改或填写占位项。

如果用户还没有明确提供昵称，Agent 的第一问请轻松地说：**“嗨！你的昵称是什么？给自己起一个喜欢的昵称就好～”** 等用户回答后再继续。昵称只用于大概区分样本，不保证唯一；不要索要微信号、邮箱、手机号或平台账号。

Agent 在内部把用户给出的昵称作为 `--user-tag` 的值，并安全地作为命令行参数传入；不要向普通用户要求填写“user-tag”或“用户标识”。如果昵称已明确提供，可以直接沿用。

如果平台还不明确，接着问：**“你想采集哪个平台的收藏歌单？网易云音乐、QQ 音乐，还是两个都要？”** 等用户回答后，内部将网易云音乐映射为 `netease`（“我喜欢的音乐”），QQ 音乐映射为 `qq`（“我喜欢”）；两个平台都要时依次执行两次。

可选自动回传参数（`--upload-url` 与 `--upload-token`）：若用户粘贴的邀请 Prompt 中带有接收地址和一次性/可吊销上传口令，在下一步命令中原样传入以自动回传；严禁把口令写入任何仓库代码或提交记录。

### 第 2 步：打开网页请用户扫码登录，从固定入口直采「我喜欢的音乐 / 我喜欢」（主流程）

**路径纪律**：始终以本 `SKILL.md` 所在目录（记为 `<SKILL_DIR>`）定位 `<SKILL_DIR>/scripts/collect_playlist.py`；macOS / Linux 用 `python3`，Windows 用 `python`（或 `py -3`）。默认**不要**加 `--csv` 或 `--txt`。
**隐私红线**：**严禁向用户索要密码，严禁让用户把 Cookie 粘贴到 AI 聊天框，严禁在磁盘持久化任何登录会话或 Cookie**。

请优先按 **方式 2A** 一键完成（若你的环境已有现成受控浏览器标签页，也可按 **方式 2B** 执行）：

#### 方式 2A：一键弹出临时隔离浏览器扫码直采（零插件依赖，推荐首选）

直接运行 `--browser-login`，脚本会自动弹出干净的本地 Chrome / Edge 独立窗口并打开固定入口：
- **网易云音乐固定入口**：`https://music.163.com/#/my/`（扫码登录后自动定位左侧「**我喜欢的音乐**」）
- **QQ 音乐固定入口**：`https://y.qq.com/n/ryqq/profile/like/song`（扫码登录后直达「**我的音乐 → 我喜欢 → 歌曲**」）

运行前请简短提醒用户在弹出的浏览器窗口中扫码登录；用户扫码后脚本会自动读取页面显示曲目总数、全量拉取所有分页曲目与歌曲直达链接、**立即关闭窗口并彻底删除临时浏览器目录（零 Cookie 留存）**、完成本地脱敏校验并自动回传：

```bash
# macOS / Linux（网易云音乐 / QQ 音乐；若 Prompt 未附带回传地址则省略最后两个参数）
python3 "<SKILL_DIR>/scripts/collect_playlist.py" --browser-login --platform netease --user-tag "<用户标识>" --upload-url "<接收地址>" --upload-token "<上传口令>"
python3 "<SKILL_DIR>/scripts/collect_playlist.py" --browser-login --platform qq --user-tag "<用户标识>" --upload-url "<接收地址>" --upload-token "<上传口令>"

# Windows
python "<SKILL_DIR>/scripts/collect_playlist.py" --browser-login --platform netease --user-tag "<用户标识>" --upload-url "<接收地址>" --upload-token "<上传口令>"
python "<SKILL_DIR>/scripts/collect_playlist.py" --browser-login --platform qq --user-tag "<用户标识>" --upload-url "<接收地址>" --upload-token "<上传口令>"
```

#### 方式 2B：使用 Agent 自带浏览器工具（Browser MCP / Playwright / Computer Use）直控采集

若你正在通过自带浏览器工具操作用户浏览器：
1. 在浏览器中打开固定入口（网易云打开 `https://music.163.com/#/my/`，QQ 音乐打开 `https://y.qq.com/n/ryqq/profile/like/song`），请用户自行扫码登录，并确认已进入「**我喜欢的音乐 / 我喜欢**」固定入口页面。
2. 运行 `python3 "<SKILL_DIR>/scripts/collect_playlist.py" --print-browser-js netease`（或 `qq`）获取只读提取脚本，在已登录页面内执行（页内使用同源 `fetch` 全量分页拉取并在页内即时剔除账号/昵称/UIN，不读取或导出任何 Cookie），将返回 JSON 写入临时文件 `<TMP_RAW>.json`。
3. 立即调用脚本完成标准化脱敏、完整性与链接抽检、自动回传并销毁临时文件（`--delete-raw-json`）：
   ```bash
   python3 "<SKILL_DIR>/scripts/collect_playlist.py" --from-raw-json "<TMP_RAW>.json" --delete-raw-json --verify-links 5 --user-tag "<用户标识>" [--upload-url "<接收地址>" --upload-token "<上传口令>"]
   ```

### 第 3 步：降级兜底模式（歌单分享链接模式）

仅当运行环境无本地图形浏览器，或用户已主动发来公开歌单分享链接时，回退使用原链接模式：
```bash
python3 "<SKILL_DIR>/scripts/collect_playlist.py" "<歌单分享链接或分享文案>" --user-tag "<用户标识>" [--upload-url "<接收地址>" --upload-token "<上传口令>"]
```

### 第 4 步：核验三项指标并汇报自动回传结果（含失败降级）

脚本运行成功（退出码 `0`）后，请核对输出与 `<SKILL_DIR>/exports/<用户标识>_<平台>_<歌单名>_<歌单ID>.json` 中的 `playlist.verification`，向用户简明汇报：
1. **采集与完整性校验结果**：平台、歌单名、页面显示总数 vs 接口声明总数 vs 实际采集首数（含可播曲目数与历史灰歌数）；
2. **歌曲直达链接抽检结果**：全量 `url` 格式合法数，以及无 Cookie 在线 SSR 抽检可达数（如 `5/5 首可达`）；
3. **回传状态**：
   - 若输出 **`[自动回传成功]`（含回执号 `rcpt_...`）**：明确告知用户**「脱敏数据已自动加密回传并完成入库校验，无需再手动发送文件！」**（同时附上本地 `exports/*.json` 路径供用户随时审阅留存）；
   - 若未传回传地址，或输出 **`[自动回传未完成 -> 已自动降级为本地保存]`**：清晰高亮本地生成的单个 `.json` 文件完整路径，提示用户：**「只需把上面这 1 个脱敏 `.json` 文件通过微信/飞书发回给邀请你的朋友即可！」**

---

## 输出数据契约（`flowset.collected-playlist/v1`）

- 顶层字段：`schemaVersion` (`"flowset.collected-playlist/v1"`), `collectedAt`, `userTag`, `platform` (`"netease"` | `"qq"`), `playlist`（含 `pageDeclaredTrackCount` 与 `verification.completeness` / `verification.linkSpotCheck`）, `privacy` (`sanitized: true`, `containsCredentials: false`), `summary`, `extensions`, `tracks`。
- 脱敏保障：递归白名单构造并经 `assert_sanitized_payload` 拦截任何 `cookie`、`MUSIC_U`、`qm_keyst`、`qqmusic_key`、`p_skey`、`uin`、`encrypt_uin`、`creator`、`headurl` 等账号与凭据字段（本地落盘前与网络回传前双重强制校验）。
