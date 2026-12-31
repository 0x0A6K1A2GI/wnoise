# whitenoise (`wnoise`)

> 轻量、无干扰的命令行白噪音播放器。

`wnoise` 把本地白噪音变成一个随手可用的循环音源：无缝循环、多层混音、定时淡出、自动响度均衡，还能直接从 Bilibili 搜索并下载白噪音入库。

- **原生性能**：Linux（PulseAudio）与 macOS（CoreAudio）使用原生 C 混音播放器，其余情况自动回退到 `mpv`
- **安静专注**：行内音库、实时搜索和混音台，听着一组声音就能挑选下一组
- **后台播放**：关闭终端后继续循环或混音，随时从另一个终端查看状态或停止
- **省心音质**：EBU R128 自动响度均衡，不同来源的白噪音听感一致
- **B 站下载**：内置爬虫，搜索、下载、写入元数据一步完成
- **桌面集成**：Linux 下提供 MPRIS 媒体接口，可被桌面壳、媒体键和 `playerctl` 识别

## 目录

- [安装](#安装)
- [快速开始](#快速开始)
- [音库](#音库)
- [播放与混音](#播放与混音)
- [Bilibili 白噪音下载](#bilibili-白噪音下载)
- [自动响度均衡](#自动响度均衡)
- [终端界面](#终端界面)
- [媒体接口（MPRIS）](#媒体接口mpris)
- [环境变量](#环境变量)
- [开发](#开发)
- [常见问题](#常见问题)
- [许可证](#许可证)

## 安装

### 环境要求

| 依赖 | 用途 | 是否必需 |
| --- | --- | --- |
| Python 3.10+ | 运行 `wnoise` | 必需 |
| `ffmpeg` / `ffprobe` | 响度均衡、音频时长探测 | 建议安装 |
| `mpv` | 备用播放后端（支持完整播控） | 未编译 C 播放器时需要 |
| `ffplay` | 没有 `mpv` 时的最简循环播放 | 可选 |
| `libcava` | 原生播放器的实时频谱 | 可选 |
| D-Bus 绑定（`python-dbus`、`python-gobject`） | Linux 上的 MPRIS 媒体接口 | 可选 |

### 安装命令

克隆仓库后，在仓库目录执行：

```sh
pipx install .
wnoise --help
```

也可以在虚拟环境中用 `python -m pip install .` 安装，或直接在源码目录运行 `python -m wnoise --help` / `./whitenoise.py --help`。

Linux 下可通过系统包管理器安装 `mpv` 与 `ffmpeg`（例如 Arch：`sudo pacman -S mpv ffmpeg`）。

### 编译原生 C 播放器（可选）

**Linux**：需要 C 编译器、`make`、`pkg-config`，以及 FFmpeg（5.1 或更新）和 PulseAudio 的开发库（PipeWire 的 PulseAudio 兼容服务同样可用）。

```sh
make c-player
install -Dm755 build/wnoise-player ~/.local/bin/wnoise-player
```

**macOS**：需要 Xcode Command Line Tools 与 Homebrew 安装的 `ffmpeg`，无需 PulseAudio。

```sh
brew install ffmpeg mpv
make c-player
pipx install .
```

从源码运行时会自动发现 `build/wnoise-player`，可省略 `install`；通过 pipx / pip 安装的命令会从 `PATH` 查找 `wnoise-player`。也可以不编译 C 后端，只安装 `mpv` 使用备用后端。

编译时若 `pkg-config --exists libcava` 成功，会自动启用 CAVA 频谱。后来安装了开发库可用 `make -B c-player` 重新编译。没有这个库时仍能编译，使用普通进度条。

## 快速开始

```bash
wnoise add ~/Downloads/rain.m4a --name "夜雨" --tag "助眠,雨声" -v 75
wnoise                                  # 打开交互式选曲界面
wnoise play 雪夜 -b -v 65 -t 45m        # 后台播放「雪夜」，45 分钟后淡出停止
wnoise mix 1:70 2:40 -t 1h              # 两层白噪音叠加混音，分别设为 70% 与 40%
wnoise bili add "白噪音 雨声" -l 2       # 从 B 站搜索并下载 2 条白噪音入库
```

## 音库

| 平台 | 默认音库目录 |
| --- | --- |
| Linux | `~/.local/share/wnoise/` |
| macOS | `~/Library/Application Support/wnoise/` |

可通过 `--dir <路径>` 或环境变量 `WHITENOISE_DIR` 覆盖。

- 元数据保存在音库目录下的 `.whitenoise.json`，记录显示名、默认音量、标签、时长缓存与上次播放记录
- 首次 `wnoise add` 会自动创建音库目录
- 直接把 `.m4a`、`.mp3`、`.flac`、`.ogg`、`.opus`、`.wav`、`.aac`、`.webm`、`.mka`、`.m4s` 放进目录也会被自动识别

### 音库管理

| 命令 | 说明 |
| --- | --- |
| `wnoise ls`（别名 `list`） | 列出音库中的所有白噪音 |
| `wnoise add <文件>` | 添加本地音频，支持 `-n/--name`、`-v/--volume`、`--tag`、`--filename`、`--force`、`--link`、`--move` |
| `wnoise meta <目标>` | 修改显示名、默认音量或标签；支持 `--clear-tags`，`--name ""` 恢复为文件名 |
| `wnoise rm <目标>` | 清除音轨元数据；加 `--delete` 同时删除音库中的文件或软链接 |
| `wnoise dir` | 打印当前音库目录路径 |

```bash
wnoise add ~/big.flac --link                  # 软链接进音库，不额外占空间
wnoise add ~/new.mp3 --move                   # 移动文件进音库
wnoise meta 1 --name "冬季小屋雪夜" -v 70 --tag "雪夜,壁炉"
wnoise rm 2 --delete                          # 软链接只删链接，不动原文件
```

## 播放与混音

音量范围为 0–150%。`play` / `mix` 的目标支持**编号、显示名、文件名关键词或标签**；`play` 不带参数时循环播放上次听的那条（首次为第 1 条）。

| 命令 | 说明 |
| --- | --- |
| `wnoise play [目标] [-v 音量] [-t 定时] [-b]` | 单轨无限循环播放 |
| `wnoise mix <目标[:音量]> ... [-t 定时] [-b]` | 多层白噪音同时循环，每层可独立指定初始音量 |
| `wnoise`（无参数） | 交互式选曲，可单选或勾选多首混音 |

定时支持 `30`、`30m`、`1h30m`、`45s`、`01:00:00` 等写法，结束前自动淡出（最长 15 秒）。加 `--no-normalize` 可按原始响度播放。

```bash
wnoise play 1 -v 65 -t 45m
wnoise play 雪夜 -t 1h30m
wnoise mix 1:70 2:40 -t 30m
```

### 后台播放

在 Linux 或 macOS 上，给 `play` 或 `mix` 加 `-b` / `--background`。启动命令会在播放器就绪后返回，关闭终端后声音继续播放。每个用户同时运行一个后台会话，切换前可用 `wnoise stop` 停止当前会话。

```bash
wnoise play 雨声 --background -t 45m
wnoise status                           # 查看音轨、音量和剩余定时
wnoise stop                             # 停止后台播放并释放播放器
wnoise mix 1:70 2:40 -b -t 30m
```

后台会话同样支持定时和响度均衡。Linux 上启用 MPRIS 后，还可以用桌面媒体控件调节播放。

### 播放中按键

原生 C 播放器与 `mpv` 支持以下实时控制；`ffplay` 提供基本循环、切歌和定时停止。

| 按键 | 作用 |
| --- | --- |
| `空格` / `p` | 暂停 / 继续 |
| `+` / `-` 或 `↑` / `↓` | 音量 ±5（混音模式作用于当前选中层） |
| `m` | 静音 / 取消静音 |
| `←` / `→` | 单轨切换上一首 / 下一首，混音切换调节层（支持 10 层以上） |
| `b` / `n` | 单轨切换上一首 / 下一首 |
| `1`–`9` | 单轨模式跳转对应编号；混音模式切换待调节的层 |
| `t` / `T` | 每次追加 15 分钟定时，暂停时继续倒计时 |
| `v` | 显示或隐藏 CAVA 频谱（原生后端支持时） |
| `Esc` | 回到音库，当前声音继续播放 |
| `i` / `?` | 查看当前音轨详情 / 快捷键 |
| `q` / `Ctrl+C` | 立即干净退出 |

## Bilibili 白噪音下载

内置爬虫直接调用 B 站 Web API 搜索视频，并下载音质最高的音频流（优先 AAC，直接存为 `.m4a`；FLAC 等其他编码交由 FFmpeg 解复用）。

```bash
wnoise bili search "白噪音 雨声" -l 10            # 搜索视频，列出 BV 号、时长、UP 主
wnoise bili add BV1cv411y7uy                     # 下载 BV 号对应的音频并加入音库
wnoise bili add https://www.bilibili.com/video/BV1cv411y7uy -p 2 --name "夜雨" -v 70 --tag "雨声"
wnoise bili add "白噪音 雨声" -l 2                 # 关键词搜索并下载前 2 条
```

| 子命令 | 参数 |
| --- | --- |
| `bili search <关键词>` | `-l/--limit` 显示条数（默认 10）、`--page` 页码 |
| `bili add <目标>` | 目标支持 BV 号、av 号、视频链接或搜索关键词；支持 `-l/--limit`、`--page`、`-p/--part`、`-n/--name`、`-v/--volume`、`--tag`、`--force` |

### 文件、去重与断点续传

- **自动入库**：下载完成后写入音库和元数据——显示名取视频标题，标签合并手动 `--tag` 与视频自带标签（最多 8 个），并记录 `bvid`、`cid`、来源与时长
- **命名规则**：单 P 视频为 `标题 [BV号].m4a`；多 P 视频带分 P 与稳定 `cid`，如 `标题 P1 [BV号_cid].m4a`，即使分 P 顺序调整也不会互相覆盖
- **去重**：同一视频的同一分 P（`bvid` + `cid`）已在音库中会自动跳过，`--force` 可重新下载；目标文件已存在但无法确认是同一分 P 时会拒绝覆盖
- **断点续传**：下载先写 `.part` 临时文件，并在 `.part.json` 记录服务器 `ETag` / `Last-Modified`；只有资源标识一致时才带 `Range` + `If-Range` 续传，否则丢弃旧进度重新下载

### Cookie 与隐私

- **默认匿名访问**：不会自动读取或发送任何登录凭据
- 设置 `WHITENOISE_COOKIES=1` 后，才会读取本机 Firefox 的 bilibili.com 登录 cookie（临时拷贝读取，不落盘）以获得更好的音质
- Cookie 只会发送给 `https://*.bilibili.com` API 域名，不会发给音频 CDN，跨域重定向也会剥离
- 也可用 `WHITENOISE_COOKIES_DB`（或 `BILI_COOKIES_DB`）直接指定 `cookies.sqlite` 路径（指定即视为开启）

## 自动响度均衡

单轨播放和混音默认按 **EBU R128** 分析每条音轨，目标响度为 **−20 LUFS**，并在播放时应用增益，同时为采样中测到的峰值保留余量。`-v`、混音中的 `目标:音量` 和播放中的音量键调整的都是相对音量。

- 首次播放时测量并缓存结果；文件变化后自动重新测量
- 长录音取开头、中段、后段各 15 秒测量，临时采样在分析完成后自动清理
- 没有可用测量结果且 `ffmpeg` 无法分析时，按原始响度播放
- 临时关闭均衡：`wnoise play 1 --no-normalize`、`wnoise mix 1 2 --no-normalize` 或 `wnoise --no-normalize`

## 终端界面

直接运行 `wnoise` 打开行内音库，光标默认停在上次播放的音轨。`wnoise play` 和 `wnoise mix` 直接进入播控，按 `Esc` 都可以回到音库。

```text
  wnoise    音库                             已选 2 首  ·  共 3 首

  ────────────────────────────────────────────────────────────────
    ● 01    林间晨雾                                       1:20:00
  ▸ ● 02    冬季小屋雪夜                                   8:00:00
      03  ▶ 雨打芭蕉                                         58:42
  ────────────────────────────────────────────────────────────────
  冬季小屋雪夜
  雪夜 · 壁炉                                         默认音量 75%

  ▶  雨打芭蕉                                      80%  定时 32:00
  Enter 应用混音   Tab 播控   / 搜索   空格 勾选   ↑↓ 移动   ? 帮助
```

`▸` 指向当前焦点，`●` 标记准备播放的音轨，`▶` 标记实际播放的音轨。底部显示正在播放的声音和剩余定时。

| 音库按键 | 作用 |
| --- | --- |
| `↑↓` / `j k` | 移动焦点，首尾循环 |
| `Home` / `End` | 跳到首尾 |
| `1–9` | 按原音库编号定位，必要时清除筛选 |
| `/` | 按显示名、文件名或标签实时筛选，可输入或粘贴中文 |
| `Enter` | 输入时确认筛选，浏览时播放勾选组合；没有勾选时播放焦点音轨 |
| `空格` / `c` | 切换勾选 / 清空勾选，筛选时保留其他勾选 |
| `Tab` | 回到正在播放的界面，保留尚未应用的勾选 |
| `i` / `?` | 查看完整标题、路径等详情 / 快捷键，长内容用上下键滚动 |
| `Esc` | 关闭详情或帮助、清除搜索，或返回播控；未播放时退出音库 |
| `q` / `Ctrl+C` | 退出程序，搜索输入期间 `q` 作为文字输入 |

**调整混音**时，按 `Esc` 回到音库，修改勾选后按回车。勾选过程中原声音继续播放。组合没变时直接回到播控。组合改变时会重启播放，声音可能短暂停顿并从头循环。保留层沿用当前音量和静音状态，新增层使用默认音量，定时截止时间保持不变。

单轨进度条显示本轮播放位置，时长未知时只显示累计播放时间。音量条的 `┊` 标记 100%，最大值为 150%。`ffplay` 仅支持基础循环、切歌和定时停止，帮助页只列出可用操作。

支持 CAVA 时，单轨进度条会显示由低到高的实时频谱，圆点标出播放位置。混音台在空间充足时用下方分隔线显示整体频谱。暂停或全部静音时恢复细线。频谱只分析播放器自身的混音数据，不录制麦克风或其他应用的声音。`mpv` 和 `ffplay` 保留普通进度条。

界面按终端大小自动调整，优先保留曲名和播放状态。`--no-color` 和 `NO_COLOR` 关闭颜色，保留行内键盘交互。非交互环境和 `TERM=dumb` 使用静态文本输出，`wnoise dir` 始终只输出路径。

## 媒体接口（MPRIS）

播放时会在 D-Bus 会话总线注册 `org.mpris.MediaPlayer2.wnoise`，iNiR 等桌面壳的媒体控件、媒体键以及 `playerctl --player=wnoise` 都能识别当前播放的白噪音。

- **元数据**：标题（混音时为各层名称以 ` + ` 连接）、`wnoise`、标签列表（混音时为「混音」）、文件地址与单轨时长；播放位置按循环取模
- **控制**：播放 / 暂停、音量、单轨模式的上一条 / 下一条、停止
- **依赖**：`pip install '.[mpris]'`，或从系统包安装 `python-dbus` 与 `python-gobject`；缺少时自动跳过，不影响播放
- **平台**：仅 Linux 启用，macOS 等其他平台自动跳过；设置 `WHITENOISE_MPRIS=0` 可关闭

### 实验性 C 媒体服务

在 Linux 安装 `libsystemd` 的开发库后，可以单独编译和启用 C 版 MPRIS。C 助手只处理 D-Bus，播放会话仍负责定时、音量和切歌。助手需要能连接到当前用户的 D-Bus 会话总线。

```sh
make c-mpris
WHITENOISE_MPRIS=native wnoise play 1 -b
playerctl --player=wnoise status
wnoise stop
```

从源码运行时会自动找到 `build/wnoise-mpris`。通过 pipx 或 pip 安装时，把该可执行文件加到 `PATH`。`WHITENOISE_MPRIS=native` 只使用 C 实现，助手启动失败时声音仍会继续播放。默认仍使用 Python 版 MPRIS。

## 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `WHITENOISE_DIR` | 平台默认音库目录 | 自定义默认音库路径 |
| `WHITENOISE_PLAYER` | 自动 | 设为 `mpv` 可跳过 C 后端 |
| `WHITENOISE_AO` | Linux `pulse` / macOS `coreaudio` | C 后端音频输出；也可设为 `null`（无声测试）。其他值交给 `mpv --ao` 处理 |
| `WHITENOISE_MPRIS` | 启用 | `0` 关闭桌面媒体接口；`native` 启用实验性 C 媒体服务 |
| `WHITENOISE_COOKIES` | 匿名 | 设为 `1` 时 `wnoise bili` 读取本机 Firefox 登录 cookie |
| `WHITENOISE_COOKIES_DB` | 自动查找 | 指定 Firefox `cookies.sqlite` 路径（别名 `BILI_COOKIES_DB`） |
| `NO_COLOR` | 未设置 | 任意值关闭彩色输出 |

## 开发

```text
wnoise/
├── cli.py            # 命令行参数与各子命令
├── library.py        # 音库扫描、元数据读写、ffprobe 时长探测
├── player.py         # mpv / ffplay 备用播放后端
├── native_player.py  # C 混音进程控制接口（长度前缀分帧）
├── session.py        # 播放会话、定时淡出、按键与媒体接口调度
├── background.py     # 后台进程与本地播控
├── terminal.py       # 终端配色、UTF-8 按键读取与行内重绘
├── browser.py        # 音库浏览、搜索与勾选状态
├── views.py          # 音库、播放、混音和详情布局
├── output.py         # 帮助、静态列表、命令反馈和下载进度
├── loudness.py       # EBU R128 响度分析与缓存
├── mpris.py          # Linux MPRIS 媒体接口
├── media_state.py    # 两个 MPRIS 后端共用的状态
├── native_mpris.py   # C 媒体服务控制通道
└── bilibili.py       # Bilibili 搜索、下载与元数据
native/
├── player.c          # C 播放器主循环与控制通道
├── decoder.c         # FFmpeg 解码与重采样
├── m4a.c             # AAC-LC M4A 采样表直读
├── mpris.c           # Linux C 媒体服务
├── output.h          # 音频输出接口
├── output_pulse.c    # Linux PulseAudio 输出
└── output_coreaudio.c # macOS AudioQueue / CoreAudio 输出
tests/                # 单元测试
```

运行测试：

```sh
python -m unittest discover -s tests
```

### C 播放后端

Python 负责音库、响度测量、按键、定时与媒体接口；`wnoise-player` 流式解码各音轨，并以单个 48 kHz 立体声 float32 流输出混音。

- 音频输出按平台选择：Linux 使用 PulseAudio，macOS 使用 AudioQueue（CoreAudio）
- 常见单音轨 AAC-LC `.m4a` 直接分页读取采样表，长录音无需在内存中保存每个包索引；其他格式和复杂 M4A 交由 FFmpeg 解复用
- 控制通道使用 4 字节大端长度前缀分帧的 `SOCK_STREAM` socketpair；新版 Python 启动前会用 `wnoise-player --protocol` 探测协议版本，旧版 helper 会被立即跳过
- 真实音频输出在首块成功写入后才向 Python 报告就绪，启动失败会立即回退到 `mpv`

## 常见问题

**提示未找到 `mpv` 或 `ffplay`？**\
安装 `mpv`（推荐）或 `ffmpeg`（自带 `ffplay`），或编译原生 C 播放器，也可以临时设置 `WHITENOISE_PLAYER=mpv` 检查回退路径。

**播放没有声音？**\
运行 `WHITENOISE_AO=null wnoise play 1 -t 10s` 可做无声自检，确认音轨解码和定时正常。

**B 站请求失败（HTTP 412 / 429）？**\
触发了 B 站风控或频率限制，稍后重试并减少一次下载或搜索的条数。

**不同白噪音音量忽大忽小？**\
默认已开启自动响度均衡；确认没有传 `--no-normalize`，且系统已安装 `ffmpeg`。

**终端里颜色或边框显示异常？**\
使用 `--no-color`、设置 `NO_COLOR=1`，或确认终端支持 ANSI 转义序列。

## 许可证

[MIT](LICENSE)
