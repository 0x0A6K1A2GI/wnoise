# whitenoise (`wnoise`)

轻量白噪音循环播放 CLI，支持实时调音量、暂停、切歌、定时淡出和混音。在 Linux 和 macOS 上优先使用原生 C 播放器（Linux 走 PulseAudio，macOS 走 CoreAudio），C 播放器不可用或启动失败时自动切换到 `mpv`。仅安装了 `ffplay` 时也能使用基本播放功能。

## 安装

需要 Python 3.10 或更新版本。自动响度均衡使用 `ffmpeg`，音频时长读取使用 `ffprobe`。

克隆仓库后，在仓库目录安装。

```sh
pipx install .
wnoise --help
```

在 Python 虚拟环境中也可以用 `python -m pip install .` 安装。在源码目录可直接运行 `python -m wnoise --help` 或 `./whitenoise.py --help`。

在 Linux 上使用 C 后端需安装 C 编译器、`make`、`pkg-config`，以及 FFmpeg（5.1 或更新）和 PulseAudio 的开发库。PipeWire 的 PulseAudio 兼容服务也支持音频输出。

```sh
make c-player
install -Dm755 build/wnoise-player ~/.local/bin/wnoise-player
```

从源码运行时会直接发现 `build/wnoise-player`，可以省略 `install`。用 pipx 或 pip 安装的命令从 `PATH` 查找 `wnoise-player`。也可以只安装 `mpv` 使用备用后端。

在 macOS 上可以用 Homebrew 安装 `mpv` 和 `ffmpeg` 直接使用；也可以安装 Xcode Command Line Tools 与 `ffmpeg` 后编译原生 CoreAudio 后端（无需 PulseAudio）。

```sh
brew install ffmpeg
make c-player
pipx install .
```

## 默认音库

- 目录：Linux 为 `~/.local/share/wnoise/`，macOS 为 `~/Library/Application Support/wnoise/`（可用 `--dir` 或环境变量 `WHITENOISE_DIR` 覆盖）
- 元数据：音库目录下的 `.whitenoise.json`（缓存时长、显示名、默认音量、标签、上次播放记录）
- 使用 `wnoise add` 导入自己的音频，首次导入时会自动创建音库目录。
- 直接把 `.m4a` / `.mp3` / `.flac` / `.ogg` / `.opus` / `.wav` / `.aac` / `.webm` / `.mka` 放进目录也会被自动识别。

## 常用命令

音量范围为 0–150%。例如 `wnoise play 1 -v 150` 以最高音量播放第 1 条。

```bash
wnoise                                  # 交互式选曲（↑↓ 选择，空格勾选多首混音，回车播放）
wnoise ls                               # 查看音库列表
wnoise play                             # 循环播放上次听的那条（首次为第 1 条）
wnoise play 1 -v 65 -t 45m              # 播第 1 条，音量 65%，45 分钟后淡出停止
wnoise play 雪夜 -t 1h30m               # 按关键词模糊匹配
wnoise mix 1:70 2:40 -t 30m             # 多层白噪音叠加循环，独立指定每层音量

wnoise add ~/Downloads/rain.m4a --name "夜雨" --tag "助眠,雨声" -v 75
wnoise add ~/big.flac --link            # 软链接进音库，不额外占空间
wnoise add ~/new.mp3 --move             # 移动文件进音库
wnoise meta 1 --name "冬季小屋雪夜" -v 70 --tag "雪夜,壁炉"
wnoise rm 2 --delete                    # 从音库删除文件/软链接（软链接不删原文件）
wnoise dir                              # 显示音库目录路径
```

## Bilibili 白噪音下载

内置爬虫通过 B 站 Web API 搜索视频并下载音质最高的音频（优先 AAC，直接存为 `.m4a`），完成后自动写入音库与元数据：显示名取视频标题，标签取视频自带的 B 站标签（可加 `--tag` 追加），并记录 `bvid` 与 `cid` 供去重；多 P 视频的文件名会带 `P1`、`P2` 分 P 后缀和稳定的 `cid`（如 `标题 P1 [BV号_cid].m4a`），分 P 顺序调整也不会互相覆盖。

```bash
wnoise bili search "白噪音 雨声" -l 10            # 搜索视频，列出 BV 号、时长、UP 主
wnoise bili add BV1cv411y7uy                     # 下载 BV 号对应的音频并加入音库
wnoise bili add https://www.bilibili.com/video/BV1cv411y7uy -p 2 --name "夜雨" -v 70 --tag "雨声"
wnoise bili add "白噪音 雨声" -l 2                 # 关键词搜索并下载前 2 条
```

- `add` 支持 BV 号、av 号、视频链接或搜索关键词；`-l/--limit` 为关键词搜索时下载的条数（默认 1），`--page` 翻页，`-p/--part` 选择多 P 视频的分 P
- 同一视频的同一分 P（`bvid` + `cid`）已在音库中会自动跳过，`--force` 可重新下载；下载先写 `.part` 临时文件，仅在服务器 `ETag` / `Last-Modified` 与上次一致时断点续传，否则丢弃旧进度重新下载
- 默认匿名访问；设置 `WHITENOISE_COOKIES=1` 后才会读取本机 Firefox 的 bilibili.com 登录 cookie（临时拷贝读取，不落盘）以获得更好的音质，且 cookie 只会发送给 bilibili.com API 域名，不会发给音频 CDN；也可用 `WHITENOISE_COOKIES_DB`（或 `BILI_COOKIES_DB`）指定 cookies.sqlite 路径

## 自动响度均衡

单轨播放和混音默认按 EBU R128 分析每条音轨，目标为 −20 LUFS。增益在播放时应用，并为采样中测到的峰值保留余量。`-v`、混音里的 `音轨:音量` 和播放中的音量键仍可以调整相对音量。

首次播放时会测量并缓存结果。长录音取开头、中段和后段各 15 秒，逐段解码后一起测量，临时采样在分析结束后自动清理。文件变化后会重新测量。没有可用的测量结果且 `ffmpeg` 无法完成分析时，会按原始响度播放。

如需临时关闭均衡，运行 `wnoise play 1 --no-normalize`、`wnoise mix 1 2 --no-normalize` 或 `wnoise --no-normalize`。

## 终端界面

在支持 ANSI 的终端里，`wnoise ls` 与选曲界面使用圆角边框与低饱和度配色，播放时显示多行实时状态栏（音量条、定时、暂停/静音/淡出状态）。选曲界面用 `↑`/`↓`（或 `j`/`k`）移动、`空格` 勾选多首混音、`回车` 播放、`1`–`9` 直达对应编号、`q` 或 `Esc` 退出；鼠标不需要，列表超出高度时自动滚动。

非 TTY 输出、`NO_COLOR=1`、`TERM=dumb` 或 `--no-color` 会退回无样式的纯文本表格。

## 播放中按键

C 播放器和 `mpv` 支持以下实时控制。`ffplay` 提供基本循环、切歌和定时停止。

- `空格` / `p`：暂停 / 继续
- `+` / `-` 或 `↑` / `↓`：音量 ±5（混音模式下作用于当前选中层）
- `m`：静音 / 取消静音
- `n` / `b` 或 `←` / `→`：切换上一条 / 下一条（单轨模式）
- `1`–`9`：单轨模式跳转对应编号；混音模式切换待调节的层
- `t`：追加 +15 分钟定时淡出
- `q` / `Ctrl+C`：立即干净退出

## 媒体接口（MPRIS）

播放时会在会话总线注册 `org.mpris.MediaPlayer2.wnoise`，iNiR 等桌面壳的媒体控件、媒体键以及 `playerctl --player=wnoise` 都能识别当前播放的白噪音。

- 元数据：标题（混音时为各层名称以 ` + ` 连接）、`wnoise`、标签列表（混音时为「混音」）、文件地址与单轨时长；播放位置按循环取模
- 支持的控制：播放 / 暂停、音量、单轨模式的上一条 / 下一条、停止
- 需要 Python 的 D-Bus 绑定（Arch 上安装 `python-dbus` 和 `python-gobject`，或 `pip install '.[mpris]'`）；缺少时自动跳过，不影响播放。设置 `WHITENOISE_MPRIS=0` 可关闭
- MPRIS 仅在 Linux 上启用，macOS 等其他平台自动跳过

## 环境变量

- `WHITENOISE_DIR`：自定义默认音库路径
- `WHITENOISE_PLAYER`：设为 `mpv` 可跳过 C 后端
- `WHITENOISE_AO`：C 后端在 Linux 支持 `pulse`（默认）和 `null`（无声测试），在 macOS 支持 `coreaudio`（默认）和 `null`。其他值由 `mpv` 的 `--ao` 处理
- `WHITENOISE_MPRIS`：设为 `0` 时不注册 MPRIS 媒体接口
- `WHITENOISE_COOKIES`：设为 `1` 时 `wnoise bili` 才会读取本机 Firefox 的登录 cookie（默认匿名）
- `WHITENOISE_COOKIES_DB`：`wnoise bili` 读取登录 cookie 的 Firefox cookies.sqlite 路径（指定路径即视为开启）

## 开发

源码在 `wnoise/`。在仓库目录运行 `python -m unittest discover -s tests` 可检查播放器资源清理和响度均衡。

### C 播放后端

Python 处理音库、响度测量、按键和定时。`wnoise-player` 流式解码各音轨，以单个 48 kHz 立体声音频流输出混音。音频输出按平台选择：Linux 使用 PulseAudio（`native/output_pulse.c`），macOS 使用 AudioQueue/CoreAudio（`native/output_coreaudio.c`）。

对于常见的单音轨 AAC-LC `.m4a`，C 后端直接分页读取文件内的采样表，长录音无需在内存中保存每个 AAC 包的索引。其他格式和含复杂编辑的 M4A 交由 FFmpeg 解复用。

## 许可证

[MIT](LICENSE)
