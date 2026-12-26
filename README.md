# Flowset Playlist Collector Skill

零第三方依赖的 **网易云音乐 & QQ 音乐「我喜欢的音乐 / 我喜欢」收藏歌单扫码直采、严格脱敏校验与自动回传 Skill**（仅需系统自带的 Python 3.8+ 标准库，无需 `pip install`）。

支持 **Claude Code、Cursor、Codex、Antigravity** 等常见 AI Agent 直接克隆加载执行，也支持 Windows / macOS 用户双击脚本一键运行。

## 核心特性与隐私安全保障

- **免复制链接、免改公开**：直接弹出干净的独立浏览器窗口打开官方网页界面请本人扫码登录，自动从固定入口进入「我喜欢的音乐 / 我喜欢」全量拉取；采完**立即关闭窗口并彻底销毁临时浏览器目录，绝不留存或回传任何登录 Cookie**（同时保留歌单分享链接模式作为无浏览器环境兜底）。
- **严格白名单脱敏**：落盘前与回传前双重执行字段白名单与凭据零残留核验（`assert_sanitized_payload`），只保留曲目元数据、歌曲直达链接与测试代号（`userTag`），**绝不包含**平台账号 ID（UIN/UID）、头像、真实昵称或任何 Cookie。
- **完整性校验 + 歌曲直达链接抽检**：自动比对网页可见曲目总数（`pageDeclaredCount`）、接口声明总数（`apiDeclaredCount`）与实抓曲目数（`exportedTrackCount`）；自动突破网易云 10/20 首截断（400 首/批）与 QQ 音乐 500 首分页上限，并以无 Cookie 匿名请求分层抽检歌曲直达链接 SSR 可用性（精准识别 HTTP 200 软 404 空壳页）。
- **可选只写通道自动回传 + 失败无损降级**：本公开仓库不含任何硬编码地址或密钥；当邀请方在 Prompt 中传入 `--upload-url` 与可吊销只写口令 `--upload-token` 时，脚本在本地脱敏校验后自动加密回传，若网络异常或未传地址则自动降级保留本地 `exports/*.json` 单文件。

## 文件说明

| 文件 | 用途 |
| --- | --- |
| [`SKILL.md`](SKILL.md) | 面向 AI Agent 的 4 步自动扫码直采、校验与自动回传执行规范 |
| [`scripts/collect_playlist.py`](scripts/collect_playlist.py) | 零依赖 Python 网页扫码直采、全量分页、完整性/链接校验、脱敏导出与自动回传脚本 |
| [`FRIEND_GUIDE.md`](FRIEND_GUIDE.md) | 面向测试用户的 30 秒极简操作说明 |
| `一键采集歌单.cmd` / `一键采集歌单.command` | Windows / macOS 免命令行双击启动器 |

## 快速使用

### 方式一：交给你的 AI Agent 全自动完成（推荐）

无需先找歌单复制分享链接，也无需把私密歌单改成公开，直接把下面这段话发给你的 AI Agent（若朋友发来的邀请消息带有 `--upload-url` 和 `--upload-token`，一并附上即可自动回传）：

> 请访问 https://github.com/Nanze-Chen/flowset-playlist-collector-skill ，克隆或下载到本地并按里面的 `SKILL.md` 帮我采集收藏歌单：我的测试用户标识填 `【换成你的昵称或代号，如 alex】`，我想采集 `【网易云音乐 / QQ音乐 / 两个都采】`。请直接打开对应音乐网页界面让我扫码登录，从固定入口进入「我喜欢的音乐 / 我喜欢」全量采集并在本地完成隐私脱敏、曲目完整性校验与歌曲直达链接抽检。

### 方式二：手动下载双击运行

1. 点击本页右上角 **Code → Download ZIP** 并解压（或 `git clone https://github.com/Nanze-Chen/flowset-playlist-collector-skill.git`）。
2. Windows 双击 `一键采集歌单.cmd`；macOS 双击 `一键采集歌单.command`（或终端运行 `python3 scripts/collect_playlist.py`）。
3. 输入测试代号，选择打开网易云音乐或 QQ 音乐网页扫码登录即可（也支持粘贴公开歌单分享链接兜底）。

### 命令行直接调用

```bash
# 首选：弹出独立临时浏览器扫码登录并自动进入「我喜欢的音乐 / 我喜欢」直采（采完即焚临时会话）
python3 scripts/collect_playlist.py --browser-login --platform netease --user-tag "<你的代号>" [--upload-url "<接收地址>" --upload-token "<上传口令>"]
python3 scripts/collect_playlist.py --browser-login --platform qq --user-tag "<你的代号>" [--upload-url "<接收地址>" --upload-token "<上传口令>"]

# 降级兜底：使用歌单分享链接免登录拉取
python3 scripts/collect_playlist.py "<歌单分享链接或整段分享文案>" --user-tag "<你的代号>"
```

## 输出格式

生成单个标准化 JSON 文件：`exports/<用户标识>_<平台>_<歌单名>_<歌单ID>.json`（契约版本 `flowset.collected-playlist/v1`，内含 `playlist.verification.completeness` 与 `playlist.verification.linkSpotCheck` 校验记录）。
