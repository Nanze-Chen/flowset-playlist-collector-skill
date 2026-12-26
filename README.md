# Flowset Playlist Collector Skill

零第三方依赖的 **网易云音乐 & QQ 音乐「我喜欢的音乐 / 我喜欢」收藏歌单采集与严格脱敏导出 Skill**（仅需 Python 3.8+ 标准库）。

支持 **Claude Code、Cursor、Codex、Antigravity** 等常见 AI Agent 直接读取执行，也支持 Windows / macOS 用户双击脚本一键运行。

## 隐私与安全保障

- **免登录、零凭据**：公开歌单全程免登录拉取，无需账号密码，无需安装任何第三方依赖包。
- **严格白名单脱敏**：导出前自动执行字段白名单与凭据零残留校验，只保留曲目元数据与你填写的测试代号（`userTag`），**绝不包含**平台账号 ID、头像、真实昵称或任何 Cookie。
- **全量不截断**：自动突破网易云未登录 10/20 首截断与 QQ 音乐 500 首分页上限，并完整保留灰歌标记（`playable: false`）。
- **代码透明**：全部逻辑位于单个标准库脚本 [`scripts/collect_playlist.py`](scripts/collect_playlist.py)，导出结果是纯文本 `.json` 文件，随时可用记事本检查后再发回。

## 文件说明

| 文件 | 用途 |
| --- | --- |
| [`SKILL.md`](SKILL.md) | 面向 AI Agent 的 4 步自动采集执行规范 |
| [`scripts/collect_playlist.py`](scripts/collect_playlist.py) | 零依赖 Python 抓取、自动分页、打标与脱敏导出脚本 |
| [`FRIEND_GUIDE.md`](FRIEND_GUIDE.md) | 面向测试用户的 30 秒极简操作说明 |
| `一键采集歌单.cmd` / `一键采集歌单.command` | Windows / macOS 免命令行双击启动器 |

## 快速使用

### 方式一：交给你的 AI Agent 全自动完成（推荐）

先在网易云音乐或 QQ 音乐打开「我喜欢的音乐 / 我喜欢」→ 右上角「分享 → 复制链接」（若设为仅自己可见，可先在 App 隐私设置临时改为公开 1 分钟，导完再改回私密），然后把下面这段话发给你的 AI Agent：

> 请访问 https://github.com/Nanze-Chen/flowset-playlist-collector-skill ，阅读里面的 `SKILL.md` 并克隆或下载到本地，帮我采集并严格脱敏导出我的收藏歌单：我的测试用户标识填 `【换成你的昵称或英文代号】`，我的歌单分享链接是 `【粘贴刚才复制的网易云或 QQ 音乐链接】`。导出成功后请核验脱敏结果，并告诉我生成的单个 `.json` 文件路径，方便我发回给朋友。

### 方式二：手动下载双击运行

1. 点击本页右上角 **Code → Download ZIP** 并解压（或 `git clone https://github.com/Nanze-Chen/flowset-playlist-collector-skill.git`）。
2. Windows 双击 `一键采集歌单.cmd`；macOS 双击 `一键采集歌单.command`（或终端运行 `python3 scripts/collect_playlist.py`）。
3. 按提示输入你的测试代号并粘贴歌单分享链接，把 `exports/` 目录里生成的单个 `.json` 文件发回即可。

### 命令行直接调用

```bash
# macOS / Linux
python3 scripts/collect_playlist.py "<歌单分享链接或整段分享文案>" --user-tag "<你的代号>"

# Windows
python scripts/collect_playlist.py "<歌单分享链接或整段分享文案>" --user-tag "<你的代号>"
```

## 输出格式

生成单个标准化 JSON 文件：`exports/<用户标识>_<平台>_<歌单名>_<歌单ID>.json`（契约版本 `flowset.collected-playlist/v1`）。
