# XQM Live Monitor

小球迷平台赛事直播的自动监控、录制、百度网盘上传和本地实时看板，运行在 macOS 上。

> 本项目不包含任何小球迷登录态、百度网盘 Cookie、录制视频、日志或本机密码。请勿把 `usertoken`、`config.json`、`dashboard_auth.json` 或 `~/.config/BaiduPCS-Go/` 提交到仓库。

## 功能

- 每 30 秒轮询赛事赛程，发现直播后获取签名直播地址。
- 使用 ffmpeg 先录制 MPEG-TS，再合并转封装为 MP4。
- 直播中断不会立刻结束：会检查比赛状态并自动重连。
- 加时赛、点球大战继续录制；只有平台确认真正完场且距开球超过 90 分钟才最终结束。
- 录制完成后由 BaiduPCS-Go 后台上传到百度网盘个人文件夹。
- 上传队列在后台顺序执行，上传期间自动用 `caffeinate` 防止空闲休眠。
- 本地实时看板：上传速度、进度、预计剩余时间、监控状态、赛程、正在录制、本地录像、日志。
- LaunchAgent 常驻，开机自动启动。

## 录像命名

直播录像最终 MP4 统一命名为：

```text
M月D日H点，主队和客队.mp4
```

例如：

```text
12月15日15点，广州华南商贸职业学院和广东松山职业技术学院.mp4
```

时间使用赛程开球时间，只保留小时，不包含年份、分钟、秒和 matchID。

## 文件结构

```text
.
├── recorder.py                    # 监控、录制、上传、状态输出
├── dashboard.py                   # 本地看板 HTTP API 与服务
├── dashboard.html                 # 看板前端（HTML/CSS/JS 单文件）
├── baidu_session_sync.py          # 从本机百度网盘客户端同步登录态
├── config.example.json            # 配置示例
├── dashboard_auth.example.json    # 看板 Basic Auth 示例
├── requirements.txt
├── launchagents/
│   ├── com.yeye.xqmrecorder.plist.example
│   ├── com.yeye.xqmdashboard.plist.example
│   └── com.yeye.baidusession.plist.example
└── .gitignore
```

运行时文件位于：

```text
~/Library/Application Support/XQMRecorder/
├── recorder.py
├── dashboard.py
├── dashboard.html
├── baidu_session_sync.py
├── config.json                    # 本地配置，不提交
├── usertoken                      # 小球迷登录态，不提交
├── dashboard_auth.json            # 看板 Basic Auth，不提交
├── state.json                     # 运行时状态，不提交
├── status.json                    # 运行时状态，不提交
├── recordings/                    # 本地录像，不提交
└── venv/                          # Python 虚拟环境，不提交
```

## 环境要求

- macOS（LaunchAgent、`caffeinate`、`launchctl`）
- Python 3.12
- ffmpeg：通过 `imageio-ffmpeg` 提供，也可使用系统 ffmpeg
- [BaiduPCS-Go](https://github.com/qjfoidnh/BaiduPCS-Go) v4.0.2（百度网盘上传）
- 本机 [百度网盘客户端](https://pan.baidu.com/download)（用于自动同步登录态）
- 可选：[BaiduPCS-Go-HTTP](https://github.com/aki66938/BaiduPCS-Go-HTTP) 的扫码登录工具（备用登录方式）
- 小球迷账号的登录 token（`usertoken`）

## 安装

```bash
# 1. Python 环境
python3.12 -m venv "$HOME/Library/Application Support/XQMRecorder/venv"
"$HOME/Library/Application Support/XQMRecorder/venv/bin/python" -m pip install -r requirements.txt

# 2. 复制程序文件到运行时目录
mkdir -p "$HOME/Library/Application Support/XQMRecorder"
cp recorder.py dashboard.py dashboard.html "$HOME/Library/Application Support/XQMRecorder/"
```

### 配置

复制配置模板并修改：

```bash
cp config.example.json "$HOME/Library/Application Support/XQMRecorder/config.json"
```

配置字段：

| 字段 | 说明 |
| --- | --- |
| `competition_id` / `competition_name` / `season_id` | 要监控的赛事。 |
| `poll_seconds` | 赛程轮询间隔。 |
| `min_live_minutes` | 开球后至少录制多少分钟才允许结束。 |
| `max_live_hours` | 单个直播会话的最大录制时长。 |
| `prevent_sleep` | 录制/上传期间是否使用 caffeinate。 |
| `download_vod` | 是否下载回放（默认关闭）。 |
| `baidu_upload` | 是否启用百度网盘上传。 |
| `baidu_pcs_go` | BaiduPCS-Go 可执行文件路径。 |
| `baidu_remote_dir` | 百度网盘个人文件夹中的目标目录。 |
| `baidu_upload_policy` | 同名文件策略：`skip` / `overwrite` / `rsync`。 |
| `baidu_upload_retry` | 上传失败重试次数。 |
| `upload_priority_teams` | 优先上传的球队关键字列表，例如 `["汕头大学"]`；匹配的视频会排在其它上传任务前面。 |
| `upload_preempt_priority` | 优先视频入队时，是否中止当前正在上传的普通视频并重新排队；默认 `true`。 |

### 小球迷登录 token

在小球迷已登录页面执行：

```javascript
JSON.parse(localStorage.getItem("userInformation")).accessToken.token
```

把输出写入：

```text
~/Library/Application Support/XQMRecorder/usertoken
```

权限设为 600。不要把 token 发到聊天或提交到仓库。

### 百度网盘上传

1. 下载 [BaiduPCS-Go](https://github.com/qjfoidnh/BaiduPCS-Go) 并放到例如 `~/Library/Application Support/XQMRecorder/bin/BaiduPCS-Go`。
2. 推荐登录方式：本机安装并登录百度网盘客户端后，运行 `baidu_session_sync.py`。它会读取客户端当前登录 Cookie 并登录 BaiduPCS-Go，不再需要反复扫码。
   ```bash
   "$HOME/Library/Application Support/XQMRecorder/venv/bin/python" \
     "$HOME/Library/Application Support/XQMRecorder/baidu_session_sync.py"
   ```
   上传工作线程每次上传前都会自动刷新一次；另有一个 LaunchAgent 每 15 分钟刷新一次。客户端必须保持登录。Cookie 值不会写入日志。
3. 扫码登录仍可作为备用方式：使用 [BaiduPCS-Go-HTTP](https://github.com/aki66938/BaiduPCS-Go-HTTP) 的 `baidupcs-qr qrlogin --timeout 600`。
4. 登录成功后再启动监控。百度登录态保存在 `~/.config/BaiduPCS-Go/`，不要提交。
5. 在 `config.json` 中设置 `baidu_upload: true` 和 `baidu_remote_dir`。

上传日志写到：

```text
~/Library/Logs/XQMRecorder_uploads/
```

### 看板与局域网访问

看板需要 `dashboard_auth.json` 作为局域网访问的登录信息。示例：

```json
{
  "username": "xqm",
  "password": "change-me"
}
```

权限设为 600。本机 `127.0.0.1` 访问免密；非本机访问需要 HTTP Basic Auth。

启动看板：

```bash
"$HOME/Library/Application Support/XQMRecorder/venv/bin/python" \
  "$HOME/Library/Application Support/XQMRecorder/dashboard.py"
```

默认访问地址：

- `http://127.0.0.1:8787/` 总览
- `http://127.0.0.1:8787/upload` 上传速度
- `http://127.0.0.1:8787/monitor` 监控状态

看板默认监听 `0.0.0.0:8787`，请在可信局域网使用；如需公网访问，请使用 Tailscale / Cloudflare Tunnel 等安全隧道，不要把端口直接暴露到公网。

### GitHub Pages 入口

- 入口页面：<https://ccyouye.github.io/xqm-live-monitor/>
- 实时看板（Tailscale Funnel）：<https://macbook-air.tailef4be2.ts.net/>
- 上传速度：<https://macbook-air.tailef4be2.ts.net/upload>
- 监控状态：<https://macbook-air.tailef4be2.ts.net/monitor>

GitHub Pages 只托管静态入口页；实时数据需要本机 Mac 运行 Tailscale，并在 Tailscale 管理后台的 DNS 页面开启 HTTPS Certificates 后启动 Funnel。

### 学校与阶段目录

每场比赛的最终视频会同时保存到两所参赛学校的阶段文件夹，例如：

```text
/省长杯录像/汕头大学/16强/12月16日8点，汕头大学和广东培正学院.mp4
/省长杯录像/广东培正学院/16强/12月16日8点，汕头大学和广东培正学院.mp4
```

阶段按照 `roundName` 自动判断：

| 比赛阶段 | 文件夹 |
| --- | --- |
| 1/8决赛 | `16强` |
| 1/4决赛 | `8强` |
| 半决赛 | `半决赛` |
| 5-8名排位赛 | `5-8名排位赛` |
| 决赛 | `决赛` |
| 季军赛 | `季军赛` |
| 5.6名 | `5.6名` |
| 7.8名 | `7.8名` |

上传到第一所学校后，通过 BaiduPCS-Go 服务端 `cp` 复制到第二所学校；如果复制失败，会自动改为重新上传到第二所学校。

当前只预创建各校的 `16强` 文件夹。后续轮次的小球迷赛程更新后，上传对应比赛时会自动创建需要的阶段文件夹（例如 `8强`、`半决赛`、`季军赛`）。

### launchd

把 `launchagents/*.plist.example` 复制到 `~/Library/LaunchAgents/`，把文件中的 `CHANGEME` 改成当前用户名，然后：

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.yeye.xqmrecorder.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.yeye.xqmdashboard.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.yeye.baidusession.plist
```

服务标签默认是 `com.yeye.xqmrecorder` 和 `com.yeye.xqmdashboard`；如果你修改了标签，请同步修改 `dashboard.py` 中的 `SERVICE_LABEL`。

## 运行与调试

```bash
# 跑一轮后退出
python recorder.py --once

# 只检查，不录制
python recorder.py --once --dry-run
```

主要输出：

- 主日志：`~/Library/Logs/XQMRecorder.log`
- 状态文件：`~/Library/Application Support/XQMRecorder/status.json`
- 上传逐文件日志：`~/Library/Logs/XQMRecorder_uploads/`

## 说明

- 只在平台状态为真正完场（状态码 4/10/12/19）且距开球超过 `min_live_minutes` 后才结束录制；状态码 5/6/13/14/15/18 等不会被当作完场。
- 比赛画面流中断会进入重连检查，不会立即结束整场录制。
- 上传采用后台优先级队列，不会阻塞监控主循环。匹配 `upload_priority_teams` 的视频优先上传；如果其时已有普通视频正在上传，且 `upload_preempt_priority` 为 `true`，会中止当前上传并把它重新排队，优先上传目标视频。
- BaiduPCS-Go 不支持上传断点续传，被中止的普通视频会在优先视频上传完成后从头重传。
- 百度上传功能依赖第三方 BaiduPCS-Go；请遵守其许可和百度网盘的使用条款。
- 本项目只用于个人监控和备份，请遵守赛事平台、场馆和网络服务的使用规则。

## 女子丙组

除男子甲B组外，项目还录制女子丙组：

- competitionID：`400027593`
- season：`2026`
- 独立运行配置：`~/Library/Application Support/XQMRecorderWomen/`
- LaunchAgent：`com.yeye.xqmrecorderwomen`
- 本地录像：`~/Desktop/未命名文件夹/小球迷直播录像/女子丙组/`
- 百度网盘：`/省长杯录像/女子丙组/`（扁平目录，不按学校拆分）
- 上传优先级：不继承男子甲B组的汕头大学优先规则
- 女子丙组当前只做直播录制；已结束的历史场次不会被补录

女子丙组通过环境变量复用同一份程序：

```bash
XQM_APP_DIR="$HOME/Library/Application Support/XQMRecorderWomen" \
XQM_LOG_FILE="$HOME/Library/Logs/XQMRecorderWomen.log" \
"$HOME/Library/Application Support/XQMRecorder/venv/bin/python" \
"$HOME/Library/Application Support/XQMRecorder/recorder.py"
```

配置样例见 `config.women.example.json`，LaunchAgent 模板见 `launchagents/com.yeye.xqmrecorderwomen.plist.example`。

### 男子丙B指定场次

男子丙B组 competitionID 为 `400027583`。当前仅录制用户指定的这一场：

- 比赛：广东水利电力职业技术学院 vs 广东茂名农林科技职业学院
- 时间：2026-12-17 08:30
- roundName：第 2 轮
- matchID：`401198097`

配置方式：独立 profile `~/Library/Application Support/XQMRecorderMenCB/`，服务 `com.yeye.xqmrecordermencb`，通过 `only_match_ids` 只保留该场。

- 本地录像：`~/Desktop/未命名文件夹/小球迷直播录像/男子丙B/`
- 百度网盘：`/省长杯录像/男子丙B/`（扁平目录）
- 配置样例：`config.mencb.example.json`
- LaunchAgent 模板：`launchagents/com.yeye.xqmrecordermencb.plist.example`

如需改为录制男子丙B全部场次，把 `only_match_ids` 改为空数组并重启该服务即可。

### 临时上传策略（2026-12-17）

按用户要求，2026-12-17 上午和下午的比赛先全部录制到本地，只上传两场重点比赛：

- 女子丙组：广州幼儿师范高等专科学校 vs 广州华商职业学院（09:00，matchID `401197645`）
- 男子丙B：广东水利电力职业技术学院 vs 广东茂名农林科技职业学院（08:30，matchID `401198097`）

其余比赛暂时只下载、不上传：

- 男子甲B组 1/4 决赛：`baidu_upload` 临时设为 `false`，只录到本地；原配置备份为 `config.before-pause-20261217.json`。
- 女子丙组其它场次：通过 `upload_whitelist_match_ids` 只允许 `401197645` 上传，其余录像保留在本地。
- 男子丙B服务本来就只录指定场次 `401198097`，保持上传。

`upload_whitelist_match_ids` 为空数组时允许该服务上传全部录像；非空时仅上传 ID 在其中的比赛。上传开关和名单都在各服务的 `config.json` 里，之后恢复上传只需调整配置并重启对应服务。
