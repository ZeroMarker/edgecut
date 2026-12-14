# edgecut

[English](../../README.md) | 简体中文

秒级完成 H.264 与 HEVC 视频的帧精确剪辑。edgecut 在关键帧之间直接无损流复制原始视频，仅对片段首尾边缘的少量帧进行重编码，因此输出片段中几乎每一帧都与源文件逐比特一致。

整个工具仅包含单个 Python 文件，除标准库外无任何第三方依赖。所有视频处理均通过 `ffmpeg` 和 `ffprobe` 命令行工具完成。

灵感来自 [skeskinen/smartcut](https://github.com/skeskinen/smartcut) 及其在剪辑点附近最小化重编码的思路。

```sh
edgecut movie.mkv 1:02:03.5 1:04:10 clip.mp4
```

## 安装

环境要求：Python 3.9+，以及带 libx264（处理 HEVC 源文件时需带 libx265）的 FFmpeg。

```sh
uv tool install edgecut
# 或
pipx install edgecut
```

也可以直接将 `edgecut.py` 复制到你的项目中。

如需可复现的安装，可使用 `uv tool install edgecut==0.4.0`。
查看[更新日志](CHANGELOG.md)了解当前版本的变更内容。

## 使用方法

```
edgecut [-v] [--strict] [--mode {smart,auto,reencode}] [--crf CRF | --bitrate BITRATE] [--preset PRESET] [--ffmpeg PATH] [--ffprobe PATH] SOURCE START END OUTPUT
```

- `START` 和 `END` 支持秒数、`MM:SS` 或 `HH:MM:SS` 格式（允许小数）。输出片段包含源文件时间轴上 `[START, END)` 区间内显示的全部帧。
- `OUTPUT` 为 MP4 文件，视频流标记为 `avc1`（HEVC 为 `hvc1`/`hev1`），启用 `+faststart`，且时间戳从 0 开始。
- CLI 会拒绝指向源文件的输出路径，包括符号链接和硬链接。
- 失败时会保留已有输出文件：CLI 会先将成品片段暂存到目标路径同级的临时目录，仅在复制成功后原子替换目标文件。
- `-v` 打印剪辑计划以及执行的每一条 FFmpeg 命令。
- `--strict` 拒绝任何解码器诊断信息，并要求每个视频包都带有解码时间戳（DTS），且 DTS 按包顺序严格递增。默认校验仅拒绝倒退的 DTS、允许相等的 DTS，并容忍已知的无害警告。
- `--mode` 选择剪辑策略：`smart`（默认，关键帧间流复制，不适用时以退出码 `2` 退出）、`auto`（不适合 smart 剪辑时自动回退为全量 H.264 `yuv420p` 重编码）、`reencode`（始终全量重编码为 H.264 `yuv420p`）。无效源文件或越界/空区间在所有模式下均以退出码 `2` 报错。
- `--crf`（默认 `23`）、`--preset`（默认 `veryfast`）与 `--bitrate`（与 `--crf` 互斥）用于配置全量重编码模式下的 libx264 编码参数。
- `--ffmpeg` 与 `--ffprobe` 用于显式指定可执行文件路径，替代通过 `PATH` 查找。
- 退出码：`0` 表示成功；`2` 表示源文件或区间不受支持（未写入任何文件）；`1` 表示某个步骤或输出校验失败。

### Python API

```python
from pathlib import Path

import edgecut

work = Path("single-cut")
work.mkdir(exist_ok=True)
clip = edgecut.cut("movie.mp4", 0.37, 2.37, work, strict=True)
print(clip)  # single-cut/clip.mp4
```

`cut()` 要求工作目录已存在。若无法制定剪辑计划会抛出 `Unsupported`；若输出路径与源文件指向同一文件，或处理/校验步骤失败，则会抛出 `CutFailed`。

使用 `cut_many()` 可从同一源文件批量裁剪多个区间。它会自动创建工作目录，并按输入顺序返回结果路径。

```python
import edgecut

paths = edgecut.cut_many("movie.mp4", [(0.37, 2.37), (3.37, 5.37)], "batch", jobs=2)
# batch/cut-000/clip.mp4, batch/cut-001/clip.mp4
```

使用默认执行器（runner）时，`jobs` 控制并发裁剪的区间数，默认值为 4。批量模式下每个片段的首尾边缘按顺序编码。若某个区间失败，已完成的其他片段可能仍保留在磁盘上。

两个 API 都会在各自片段的工作目录中保留使用 `body.ts`、`head.ts`、`tail.ts` 和 `clip.mp4`。请使用专用目录，因为这些路径上的已有文件会被覆盖。API 会拒绝解析后指向源文件的路径（包括符号链接和硬链接）。批量裁剪会在开始前检查所有目标路径。传入 `strict=True` 可启用与 `--strict` 相同的严格校验。

两个 API 均接受可选的 `run(argv, engine) -> (returncode, output)` 和 `event(status, **details)` 回调。如果自定义 runner 支持并发调用，可在其上设置 `run.parallel_safe = True`。批量事件包含从 0 开始的 `cut` 索引，且可能并发到达。

两个 API 还支持可选的仅关键字参数 `mode`（`'smart'`、`'auto'` 或 `'reencode'`）、`crf`、`preset`、`bitrate`（`crf` 与 `bitrate` 互斥），用于启用全量 H.264 `yuv420p` 重编码回退或强制重编码；以及 `ffmpeg_path` 与 `ffprobe_path`（接受 `str` 或 `Path`），用于在探测、剪辑与校验全流程中显式指定可执行文件路径（省略或传入 `None` 时默认通过 `PATH` 查找）。

时间参数使用源文件的绝对显示时间戳（PTS）。对于起始时间非零的源文件（常见于 MPEG-TS），需在 `START` 和 `END` 中包含该偏移；可用以下命令查看起始时间：
`ffprobe -v error -show_entries format=start_time -of default=nw=1 SOURCE`。
CLI 会精确解析小数时间；Python 调用方可直接传入 `Fraction`，传入 `float` 时会按其十进制字面值精确解释。

## 工作原理

```
source   ──K0──────s──K1════════════════════K2──e────K3──
clip               [head)[      body       )[tail)
                   重编码       流复制        重编码
```

1. **计划（Plan）**：使用 ffprobe 探测而不解码。列出从 `start` 之前的关键帧到 `end` 之后 3 秒内的视频包（存在 B 帧时，显示时间早于 `end` 的帧在解码顺序上可能靠后）。`K1` 为 `start` 及之后的第一个 IDR 或 HEVC CRA 关键帧，`K2` 为 `end` 及之前的最后一个此类关键帧；每个候选关键帧都会检查其 NAL 单元类型（H.264 为 5，HEVC 为 19/20/21）。对于 HEVC 开放 GOP 的 `CRA`（NAL 21）关键帧，复制主体中会丢弃位于 `K1` 之前的前导 RASL 帧（`pts < K1`）并改由 `head` 重编码，同时 `K2` 会前移到结束 CRA 之后解码的前导帧之前，使其由 `tail` 重编码。如果安全关键帧少于两个，或存在跨越 `[K1, K2)` 边界的数据包，则会拒绝该剪辑。
2. **主体（Body）**：将 `[K1, K2)` 以原始时间戳和带内参数集流复制到 MPEG-TS。
3. **首尾边缘（Head & Tail）**：使用 libx264（`veryfast`，CRF 16）或 libx265（`superfast`，CRF 18）重编码 `[start, K1)` 和 `[K2, end)`，禁用 B 帧，并保持与源文件一致的像素格式、H.264 profile、色彩属性和时间基（对旋转源使用 `-noautorotate`，确保编码尺寸与 `body` 一致）。单次剪辑在使用默认 runner 时会并发编码首尾两段，CLI 的 `-v` 详细模式则按顺序执行。边缘段的 DTS 会根据复制主体测得的重排延迟进行偏移，从而保证两处拼接点的时间戳均符合解码顺序。
4. **封装（Mux）**：拼接各 TS 分段（若源带旋转元数据则通过 `-display_rotation:v:0` 写回），合并源音频（AAC/MP3 直接流复制，其他格式重编码为 AAC），将首帧时间戳平移至 0，输出不含章节与元数据的 MP4。HEVC 输出优先使用 `hvc1` 标签；若拼接点附近的解码校验失败，edgecut 会改用 `hev1` 重新封装一次并再次校验。
5. **校验（Check）**：将输出的视频包数量和时长与计划比对，检查视频 DTS 顺序，并对开头及每个拼接点前后 2 秒窗口进行解码检查。输出时长与请求时长的误差须在 0.5 秒以内。

在 `auto`（不适合 smart 剪辑时）或 `reencode` 模式下，步骤 2–4 会替换为单次帧精确的 libx264 `yuv420p` 全量重编码直接输出 MP4，音频处理与 `verify()` 校验逻辑保持一致。

输入定位使用绝对时间戳（`-seek_timestamp 1`）。Matroska 会定位到 cue 点，而 MPEG-TS 可能落在 GOP 内部，因此计划阶段会向前探测直到包含起始位置之前的关键帧。随后每个步骤均按源 PTS 精确筛选帧或包：`noise` 比特流滤镜与视频 `select` 滤镜使用整数时间基刻度，解码音频使用 `atrim`。包边界严格遵循 `[start, end)`，不引入固定时间容差。

整个过程仅读取目标片段及其定位所需的前置 GOP，因此耗时不随源文件总长度增长，而主要由边缘重编码决定，与源文件的关键帧间隔相关。

## 实测结果

在真实 1080p–1440p 源文件（MP4 与 MKV，片段时长 28–140 秒）上，与同区间的帧精确全量解码参考对比：

- 单片段耗时 3.4–16.5 秒（中位数 5.8 秒），而同等片段全量 libx264 重编码约需 145 秒。
- 帧数与参考完全一致；所有复制帧逐比特一致；边缘重编码帧 PSNR 为 47–69 dB。
- 音频包与源文件一致；音视频均从 0 开始；时间戳与源文件偏差在 0.011 ms 以内。
- 可在 Chromium 中无媒体错误播放，包括跨拼接点拖动进度条。

## 限制

- 默认 smart 模式（`mode='smart'`）支持带 IDR 关键帧的 H.264，以及带 IDR 或开放 GOP CRA 关键帧的 HEVC（并保留旋转显示矩阵元数据）。H.264 开放 GOP 源文件、其他视频编码，以及短于约两个关键帧间隔的片段都会抛出 `Unsupported`；传入 `mode='auto'`（或 `--mode auto`）可自动回退为帧精确的全量 H.264 `yuv420p` 重编码，传入 `mode='reencode'` 则始终全量重编码（同时通过 FFmpeg 自动旋转烘焙画面方向）。
- 仅保留第一条视频流与第一条音频流；字幕、章节与元数据会被丢弃。
- HEVC 输出默认使用 `hvc1` 标签。若因各分段参数集不同导致无法解码，会回退为 `hev1` 重新封装一次；Safari/iOS 可能不支持 `hev1`。

## 测试

```sh
python3 -m unittest discover -s tests -v
```

测试套件会用 FFmpeg 生成短视频并逐帧比对输出片段与源区间：涵盖带 B 帧的 H.264、HEVC（封闭 GOP 与开放 GOP）、10-bit、旋转视频、MPEG-4/Xvid AVI、单 GOP 短片段、Matroska、从 0 开始的片段，以及起止点恰好落在关键帧上的情况；同时验证对不支持源文件的拒绝及步骤失败时的错误处理。

测试还会校验：复制主体帧的逐帧一致性、显示时间戳、跨拼接点递增的 DTS、边缘帧画质（PSNR）、AAC/MP3 数据包哈希与音频时序、PCM 转 AAC、无音频视频、分数帧率、色彩元数据与 MP4 faststart。失败场景测试覆盖非法区间、损坏输出、各编码/封装阶段失败、CLI 退出码、失败时保留已有输出以及临时文件清理。

输入校验、探测逻辑与 CLI 失败路径的契约测试无需 FFmpeg 即可运行：

```sh
python3 -m unittest discover -s tests -p test_contracts.py -v
```

CI 会在 Ubuntu 24.04 上使用 Python 3.9 与 3.14 运行全部测试，使用 `coverage.py` 统计语句和分支覆盖率，要求综合覆盖率不低于 95%。

## 许可证

MIT

发布维护者请参阅 [RELEASING.md](RELEASING.md)，了解打包检查与 PyPI Trusted Publishing 发布流程。
