# Hermes 陪玩客户端（Windows）

让 [Hermes Agent](https://github.com/NousResearch/hermes-agent) 角色“坐在旁边看你玩”：
本程序在电脑上低频截取游戏画面，**只在画面有明显变化、你按热键或对方想看时**才上传一张压缩图；
服务端判断值得开口时，角色会在你的聊天软件（如放在旁边的手机/平板上的飞书）里搭话。
你在手机上问“你看这个”“这关怎么过”，角色也会让电脑立刻传一张最新画面再回答。

本仓库只有电脑端。服务端（Hermes 插件 + 截图接收端）不在这里，接口见文末。

## 游戏语音（可选）

在已开启的陪玩会话中，电脑会播报伙伴的陪玩消息。默认仅在符合条件的游戏窗口运行。将 `voice.desktop_wake` 设为 `true` 后，普通桌面和窗口游戏也会持续使用麦克风。语音功能需要配套服务端，旧安装不含 `voice` 配置时保持原行为。

- 听到伙伴说完后，在 5 秒内开口就能接话。以开口时间为准，可以说完整句。想撤销时单独说「取消」。
- 开启 `voice.beep_enabled` 后，本机在允许收音期间持续检测「小祥」。在名字附近单独核验说话人，即使前一声没通过也继续听下一声。连喊名字会按一次呼叫处理。较高的「滴」表示听到了疑似称呼，可以继续说。独立的同音称呼，或命中关键词但声纹分数只接近要求的短音，只能触发本地回应。发消息仍须整段核验通过。正式回答或「我在」播完后，麦克风开始收到数据时响较低的短音，此时可以接话。手动录音也有开麦提示。提示音长 80 毫秒，不会暂停收音。
- 在 Windows 上用 Python 启动、且指定麦克风的客户端，常规监听会用独立子进程收音。它只接收设备选择和开关指令，通过本机进程间管道把音频块送给识别进程。播报、暂停和锁屏时释放麦克风，客户端退出时子进程一起结束。启动失败会退回同一设备直接收音。需要手动关闭独立收音时设 `voice.isolated_input=false` 并重启。
- 发生输入中断后，丢弃断点两侧无法连贯识别的旧片段，继续处理第一块新声音。若已唤醒或正在接话，则重新开放接话窗口。客户端日志记录断流类型、采集和读取延迟、每分钟的采样时长、人声段数、声纹通过数、关键词候选与提示次数，不记录麦克风原声或转写正文。
- 语音长轮询偶发超时或连接中断时，客户端可在最近一次成功订阅后的 39 秒内沿用原游标重试一次接收。这段时间仍可唤醒。停用、锁屏和隐私窗口继续生效，发出的口述请求不会自动重发。
- 在普通桌面窗口也能从托盘点击「测试接话一次（会发给伙伴）」。听到「接话测试，现在请说」后直接说话。提示本身不会发到聊天中，客户端只发送你在接话窗口内说出并通过验证的一句，收到回答后播报一次。没有确认接话时不发消息。测试结束后自动恢复先前的语音范围。托盘菜单显示上次测试结果和未发送的原因。
- 接话时会保留短句前后少量原声用于本机声纹和转写。两段单人短句声纹都接近门槛时会合在一起再核验一次，只有整段通过单人验证才会转写。连续重复的「在吗」只发一次。
- 直接说「小祥，帮我看一下这关怎么走」，或在问题中间、末尾叫「小祥」。句首称呼作为唤醒词去掉，句中和句末的称呼保留。只有称呼、喊之前带有语气词但没有实质前文时，不会发送空话。高提示音响起后可以直接往下说。根据声学关键词和语境纠正部分称呼误识别，不统一替换第三人称或地名。
- 配置 `context_seconds` 和 `end_silence_seconds` 后，主动唤醒会带上此前最多 10 秒中通过声纹的近期短句，停顿约 2 秒再一次发出。例如先说「刚才那关没过」，再说「小祥，帮我看看地图」，接着补充「该往哪边走」，三段按顺序发成一条。长句在本机分段核验，按唤醒前约 10 秒保留能对齐的前文，到停顿后再一起提交，每条最多 300 字。在这段时间内，原声仅保留在本机内存。常规断句没检测到的较轻人声可在唤醒时和收尾前再检查一次，仍需单独通过声纹核验。已判为旁人的片段不会重新转写。语音状态会显示先前已接上的段数。在等待期间单独说「取消」可丢弃本轮。播报后的接话不带上轮前文。没有唤醒或接话时，短句仅在内存中暂留。持续的背景人声可能延长等待。
- 配套服务端会把通过声纹的语音送到原飞书私聊。可以像平时打字一样请伙伴办事，沿用原有工具和审批流程，无需固定口令。支持任务回报的服务端会将能确认属于本次语音请求的后台结果再播报一次，历史里单独标为「语音任务结果」。桌面上短暂打开菜单或切换窗口时，最多保留 3 秒原有的结果订阅，期间停麦并跳过收到的播报。暂停、重新订阅或任务过期后不补播，可在飞书查看。
- 配置并预制短提示后，单叫名字且没有前文时，听到高提示音后会持续收音至少 5 秒。没有继续说话才回应「我在」，随后再开 5 秒接话。关闭提示音时，单叫名字后按通常的停顿时间回应。连着说完问题则只在整句进入发送队列时回应一次「听到了」「我看看」或「等我一下」。计时以麦克风实际采到的声音为准。识别较慢时会先读完积压的声音，等提示音和最后一句都过去约 2 秒，再留不到半秒给下一句起音检测。发送和提示播放并行。提示表示本机已听到，送达和收到回答要看语音记录。提示本身不进入聊天或记录，不会打开多余的接话窗口。播报提示时会暂时关闭麦克风。
- `Ctrl+Alt+V` 切换本机语音，托盘可在「游戏和桌面」与「仅游戏」之间临时切换。重启恢复配置。锁屏、黑名单窗口、暂停、打开声纹设置或陪玩结束时暂停语音。默认键鼠空闲时也暂停，明确设置 `voice.pause_when_idle` 为 `false` 可在陪玩开启时持续听唤醒词。此开关不影响截图和自动结束陪玩的规则。
- 可选的 `history_file` 须使用本地绝对路径。托盘「语音记录」可看最近 100 条已提交的文字和收到的回复，发送未确认会单独标注。较新的服务端会返回筛选后的最终文字和回复关联标记。不会把未唤醒的前文、拦截的背景声、原声或测试提示写入记录。记录用当前 Windows 用户的 DPAPI 保护，支持选择复制和清空。允许桌面唤醒时，打开记录也能说话。窗口显示实时输入电平和最近一次识别状态，状态通过本机共享内存传递，不含原话。清空只影响本机，不影响原聊天和网关。
- 在托盘选「声纹设置与本机录音测试」或运行 `python -X utf8 -m companion.enroll --config config.json`。先暂停外放，按提示录三句。点击录制才开始采样，读完可提前结束。之后可以开电视测试，窗口显示估计人数和通过声纹的转写，不会提交给伙伴。没有有效声纹时只播报。
- Windows 端用指定麦克风的原生采样率收音，优先选信号较好的通道并重采样至 16 kHz。Silero 检测人声，Pyannote 估计说话人数和时间段，ERes2NetV2 比对本机声纹，SenseVoice 负责中文转写，另有中文关键词检测。音量突然变化会让同一个人被估成两个人，两段都符合本人声纹时仍保留。已识别的外人和重叠时段排除后，只转写余下片段。声音相似、持续重叠或远场噪声仍可能误收、漏收。声纹不能用于授权操作。
- 本机不保存原声。声纹文件用 Windows DPAPI 保护。设置日志只包含设备参数、时长、音量、匹配数值、字数和判断结果。电脑与陪玩服务器间的语音接口只传文字。聊天内容受原聊天平台、模型服务和网关现有日志策略约束。播报由电脑把需朗读的文字提交给配置的线上语音合成服务，音频流在内存里播放。播放时关闭麦克风。

### 配置

在原虚拟环境中运行 `python -m pip install -r requirements-voice.txt`。模型使用 [sherpa-onnx 发布页](https://github.com/k2-fsa/sherpa-onnx/releases) 的下列资源，存放在同一个 `model_dir` 目录中。保留模型许可文件。

- `sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17/` 和 `sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01/` 两个解压目录
- `silero_vad.onnx`、`3dspeaker_speech_eres2netv2_sv_zh-cn_16k-common.onnx`、`sherpa-onnx-pyannote-segmentation-3-0.onnx`

将以下对象合入现有 `config.json`。用 `python -m sounddevice` 确认输入端点。建议指定设备名及主机接口，避免重启后数字编号变化。命名设备不在时，客户端不会改用其他麦克风。

```json
{
  "voice": {
    "enabled": true,
    "beep_enabled": true,
    "reply_seconds": 5,
    "desktop_wake": false,
    "pause_when_idle": true,
    "context_seconds": 10,
    "end_silence_seconds": 2,
    "history_file": "D:/Voice/private/voice-history.dpapi",
    "feedback_file": "D:/Voice/private/voice-feedback.dpapi",
    "input_device": "替换为录音设备名 WASAPI",
    "model_dir": "D:/Voice/models",
    "profile_file": "D:/Voice/private/speaker.dpapi",
    "token_file": "D:/Voice/private/voice.dpapi",
    "tts": {
      "endpoint": "https://api.minimaxi.com/v1/t2a_v2",
      "model": "speech-2.8-hd",
      "voice_id": "替换为已授权的音色",
      "speed": 1.0,
      "vol": 1.0,
      "pitch": 0,
      "emotion": "neutral",
      "sample_rate": 32000,
      "playback_gain": 0.60,
      "key_file": "D:/Voice/private/tts.dpapi",
      "proxy": "direct"
    }
  }
}
```

要和飞书语音对齐，请使用同一模型、音色、语速、合成音量、音调、情绪和采样率。想让播报轻一点，只改 `voice.tts.playback_gain` 并重启客户端。取值大于 0 且不超过 1，省略时为 1。示例的 0.60 会将本机播放振幅调到原来的 60%，不改变系统、游戏或麦克风音量。

可选的 `feedback_file` 使用独立的本机绝对路径，扩展名为 `.dpapi`。配置好在线音色与密钥后，运行 `python -X utf8 -m companion.voice_feedback --config config.json`，首次会调用在线语音服务合成上述四句，按服务商标准计费。预制不播放，也不使用麦克风。短提示用当前 Windows 用户的 DPAPI 加密，重启客户端后直接本机播放。更换音色、合成参数或采样率后加 `--refresh` 重新预制。如果只调播放增益，无需重新合成。删除配置项并重启可关闭反馈。缓存缺失或不可用时不会自动产生付费请求。

语音专用令牌必须和截图令牌不同，至少 32 字符。合成密钥由语音服务提供。使用绝对路径，并在运行客户端的 Windows 账户下分别封装这两项凭据。下面的命令会提示输入并拒绝覆盖已有文件。声纹文件由录入程序创建。

```powershell
python -c "import getpass,pathlib,win32crypt; p=pathlib.Path('D:/Voice/private'); p.mkdir(parents=True,exist_ok=True); [ (p/(name+'.dpapi')).open('xb').write(win32crypt.CryptProtectData(getpass.getpass(name+' > ').strip().encode(),name,None,None,None,1)) for name in ('voice','tts') ]"
```

服务端在原有 HTTPS 路径下提供 `GET /voice/events?after=...` 与 `POST /voice/text`。首次请求只取得游标。后续按来源接收新回复，不补播旧消息。提交消息只含随机 ID、`wake` 或 `reply` 类型和文字。服务端按原会话路由，并可过滤背景转写。发送未确认时不自动重发，避免重复。

## 自动陪玩（默认开启）

不用在聊天里说“开始陪玩”：

- **进游戏自动开**：前台窗口铺满所选显示器（全屏/无边框）且不是浏览器、桌面、编辑器、办公、播放器、启动器等常见程序（`non_game_processes`），就视为在玩游戏并自动开启。填了 `allow_processes` 时只认白名单（不要求铺满）。
- **离开自动关**：最后一次见到游戏后 `auto_stop_after_s`（默认 600 秒）自动结束，服务端删除截图。切出去查攻略不会立刻关。只关自动开启的那一次，手动开启的不会被自动关。
- **尊重手动结束**：游戏中在聊天或托盘结束陪玩后，退出这个游戏（或换一款游戏）之前不会再自动开启。
- **热键也能开**：陪玩未开启时按 `Ctrl+Alt+S` 直接开启并让伙伴看一眼。
- 不想要自动行为：`"auto_session": false`，只用托盘、热键或聊天开关。

## 日常陪伴（服务端开关）

不玩游戏时也可以偶尔瞄一眼你在干嘛，像室友路过随口一句。开关在服务端：跟角色说“日常也陪我/日常别看了”，或托盘“日常也陪”。

- 开启后，只要人在电脑前（键鼠 `daily_idle_s`=300 秒内有操作、未锁屏）、前台窗口在陪玩屏且不在黑名单，就自动开启陪玩；离开 10 分钟自动结束。
- 节奏很低：画面变化最少隔 5 分钟传一张（`daily_min_upload_s`），无变化 15 分钟兜底（`daily_timer_upload_s`）；服务端主动开口最快 25 分钟一次、每小时最多 3 次。
- 日常画面可以概括你在做什么，但不抄录聊天、邮件、账号、密码等具体信息；聊天/邮件/网银等画面判为敏感不说话。黑名单进程照旧不截。
- 填了 `allow_processes` 时日常模式不生效（只陪白名单游戏）。窗口化（未铺满屏）的游戏请加进白名单，否则会按日常节奏处理。

## 双屏：副屏陪看（只在电脑上开）

主屏照常自动陪玩/日常；副屏（看电视、追剧、直播）默认**不截**。想一起看时在电脑上按 `Ctrl+Alt+W` 或托盘“陪看副屏”，再按一次结束——不需要在聊天里说任何指令，角色也不会宣告“开始陪看”，只会在觉得值得时自然接一句。

- 需在 `config.json` 填 `watch_monitor`（副屏编号，`--list-monitors` 查看）；不填则没有该功能。
- 开启后约每 3 分钟截一张副屏整屏（`watch_upload_s`，每次随机浮动 ±40%），每分钟比一次帧判断是否还在播；**不看键鼠**，看电视不碰电脑也不会被当作离开。
- 画面 15 分钟不动（暂停/关了，`watch_static_stop_s`）或满 3 小时（`watch_max_s`）自动结束，服务端删除副屏截图。
- 副屏中央是聊天等黑名单进程时不截。主屏在玩游戏时，陪看只截不说，避免两边同时开口。
- 配置了 `last_upload_dir` 时，副屏最后一次成功上传图单独保存在该目录的 `watch/` 下，与主屏留档互不覆盖。
- 在聊天里问“这人是谁”时，角色会同时看主屏和副屏再回答。

## 工作方式

```
每 3 秒截一次所选显示器 → 缩成 64x36 灰度图和上次上传比
  ├─ 变化够大且距上次上传 ≥15 秒 → 上传（change）
  ├─ 两分钟都没变化 → 兜底传一张（timer）
  ├─ 服务端请求新画面（你在手机上问了）→ 上传（request）
  ├─ 按热键 → 上传并让角色立刻说话（hotkey）
  └─ 服务端冷却/正在聊天期间（state.quiet_for_s）只响应热键和取帧请求，自动上传暂停
上传前：裁成前台窗口 → 缩到 1600 宽 → JPEG 70 → 限速 1.5Mbps
```

采集参数（间隔、阈值、宽度、限速）由服务端下发，改服务端配置即可生效，不用重装客户端。定时类间隔每次上传后按 `upload_jitter`（默认 ±40%）随机浮动，避免过于规律。

## 性能与带宽

- 截图在每 3 秒一次的低频下进行，比帧只处理 64x36 的缩略图；压缩只在要上传时发生。
- 首次部署请用 `--bench` 在游戏机上实测（见下文），同时观察游戏帧数和 1% Low。
- 4K 显示器上 `mss`（GDI）后端每次复制约几十毫秒 CPU；在意的话安装 `dxcam` 改用 DXGI 后端。
- 单张上传约 100–300KB；按默认节流，平均约每分钟 0–4 张，每小时 0–30MB。
- 上传限速默认 1.5Mbps，避免联网游戏瞬时延迟尖峰；可在服务端调 `upload_kbps`。

## 隐私

- 陪玩**未开启时不截图**（自动陪玩只读前台窗口的进程名和位置，不截图）；开启/结束可自动、托盘或直接跟角色说。
- 只截所选显示器，且前台窗口必须在这块屏幕上；默认只裁前台窗口区域，同屏其它窗口不外传。
- 主屏跳过任务栏、托盘面板、菜单、工具提示及临时工具窗口，保留上一张正常画面；待回到正常窗口后再处理未完成的取帧请求。普通小窗口、窗口化游戏仍可截图，不按尺寸一刀切。
- 前台是聊天、邮件、密码管理器、远程桌面等进程时不截（`deny_processes`，可增删）。
  需要更严格时填 `allow_processes`，只截名单里的游戏。
- `Ctrl+Alt+P` 随时暂停本机截图；结束陪玩时服务端会删除已收截图。
- 服务端看图模型会把聊天/文档等非游戏画面标为隐私，不描述其内容。

## 安装

需要 Python 3.10+（Windows 10/11）。

```powershell
git clone https://github.com/chosenperson/hermes-companion-client
cd hermes-companion-client
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy config.example.json config.json   # 然后填写 server_url、token、monitor
.venv\Scripts\python -m companion --list-monitors
.venv\Scripts\python -m companion --check
.venv\Scripts\python -m companion --bench 20
.venv\Scripts\python -m companion
```

打包成单个 exe（可选）：

```powershell
.venv\Scripts\pip install pyinstaller
.venv\Scripts\pyinstaller --onefile --noconsole --name hermes-companion companion\__main__.py
```

`config.json` 放在 exe 同目录。开机自启：把 exe 快捷方式放进 `shell:startup`。

## 配置 `config.json`

| 字段 | 说明 |
|---|---|
| `server_url` | 接收端地址，形如 `https://<域名>/companion/v1`；也可用环境变量 `COMPANION_SERVER_URL` |
| `token` | 上传令牌，也可用环境变量 `COMPANION_TOKEN`；不要提交到仓库 |
| `source` | 本机/屏幕标识，如 `pc-c/4k` |
| `monitor` | 显示器编号（`--list-monitors` 查看），选打游戏的那块 |
| `backend` | `mss`（默认）或 `dxcam` |
| `capture_area` | `window`（只截前台窗口，默认）或 `monitor`（整块屏） |
| `allow_processes` / `deny_processes` | 进程白名单 / 黑名单（如 `eldenring.exe`） |
| `auto_session` / `auto_stop_after_s` | 进游戏自动开、离开多少秒后自动关（默认 `true` / `600`） |
| `non_game_processes` | 铺满屏也不当游戏的程序；默认含主流浏览器、资源管理器、编辑器、Office、播放器、Steam/Epic/WeGame 启动器 |
| `watch_monitor` / `hotkey_watch` | 副屏编号（填了才有陪看）/ 陪看开关热键（默认 `ctrl+alt+w`） |
| `hotkey_look` / `hotkey_pause` | 默认 `ctrl+alt+s` 让角色看一眼，`ctrl+alt+p` 暂停截图 |
| `proxy` | 留空走系统代理；`direct` 显式直连；也可填 HTTP 代理地址。显式设置时不继承环境代理 |
| `last_upload_dir` | 默认空，不保存图片；填写 `last-upload` 或本地绝对目录后，仅保留最近一次服务端接受的原始 JPEG 和 `last-upload.json`（时间、程序、窗口、SHA256）。用于核对实际上传内容，目录内的图片和元数据均不要提交或分享 |

独占全屏游戏可能截出黑屏，请在游戏设置里改“无边框窗口”。HDR 开启时截图颜色可能偏灰，不影响识别。

## 托盘图标

灰 = 陪玩未开启，绿 = 陪玩中，黄 = 本机暂停。菜单：开始/结束陪玩、主动搭话、只在问时看、日常也陪（开/关）、让伙伴看一眼、暂停截图、退出。

## 服务端接口（供自建）

均需 `Authorization: Bearer <token>`（health 除外）：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/companion/v1/health` | 存活检查 |
| GET | `/companion/v1/state` | `{enabled, mode, daily, want_frame_after, quiet_for_s, daily_quiet_for_s, server_time, client:{采集参数}}` |
| POST | `/companion/v1/frame` | body 为 JPEG/PNG/WebP；头 `X-Companion-Source/Trigger/Change/Title/Scene`（Title 为 URL 编码，Scene 为 game/daily/watch）；返回 `{accepted, frame_ts, state}` |
| POST | `/companion/v1/control` | `{"action": "start|stop|auto|passive|daily_on|daily_off|watch_on|watch_off"}` |

## 开发

```bash
pip install Pillow requests psutil pytest
python -m pytest -q tests
```

逻辑（比帧、上传决策、限速、隐私过滤）都在 `companion/logic.py`，不依赖 Windows，可在任意系统测试。

## License

MIT
