# 更新日志

[English](../../CHANGELOG.md) | 简体中文

## 未发布（Unreleased）

### 新增

- `cut()` 与 `cut_many()` 新增可选的仅关键字参数 `ffmpeg_path` 和 `ffprobe_path`（支持 `str`、`Path` 或传入 `None` 回退至 `PATH`），支持在探测、剪辑和校验全流程中使用显式指定的 FFmpeg/FFprobe 可执行文件。

### 修复

- `first_nal_type()` 现会检查 `ffmpeg` 退出码，失败时直接抛出包含错误信息的 `Unsupported`，不再静默返回 `None`。
- CLI 现会先将成品片段暂存到解析后目标路径同级的临时目录，仅在复制成功后原子替换目标文件，避免复制中断时用不完整数据覆盖已有的输出文件。
- `verify()` 遇到非数字 `duration`（如 `'N/A'`）以及 `ffprobe` 输出缺少 `packets` 键时，现统一转为 `CutFailed` / `Unsupported`，避免抛出未捕获的 `ValueError` / `KeyError`。
- 剪辑启动前拒绝路径中包含 `|` 的工作目录（避免与 FFmpeg `concat:` 协议分隔符冲突），并在 CLI 传入已有目录作为 `OUTPUT` 时提前快速失败。

## 0.3.0

### 新增

- 支持 HEVC 开放 GOP（`CRA_NUT`，NAL 类型 21）：起始 CRA 之后的前导 RASL 帧会从复制主体中丢弃并由 `head` 重编码，同时结束切点会前移到闭合 CRA 之后的前导帧之前，改由 `tail` 重编码。

## 0.2.0

### 新增

- Python API 新增批量裁剪函数 `cut_many()`：支持并发将多个区间输出至 `work/cut-NNN/clip.mp4`（通过 `jobs=` 配置并发度），并按输入顺序返回路径。
- CLI 新增 `--strict`，`cut()` / `cut_many()` 新增 `strict=True`：拒绝任何解码器 stderr 输出，并要求每个视频包具备严格递增的 DTS。默认模式继续容忍已知的无害封装/解封装警告。
- HEVC 封装回退机制：优先使用 `hvc1` 封装，若因各分段 VPS/SPS/PPS 不同导致拼接后解码失败，则自动改用 `hev1` 重新封装一次并再次校验。

### 变更

- 使用默认 runner 时并发编码首尾边缘（`-v` 详细模式及自定义 runner 保持顺序执行）。
- 并发探测首个和最后一个候选关键帧的 NAL 单元类型。
- 校验逻辑改为检查数据包 DTS 顺序，并仅忽略已知的无害解码警告，而非拒绝一切 stderr。
- 使用 `-map_chapters -1` 显式丢弃章节信息，避免含章节轨道的 MP4 出现误报失败。

### 修复

- Python API 拒绝指向源文件的输出及中间文件路径（包括符号链接和硬链接）；批量裁剪会在启动前统一检查所有路径。
- 修复含章节轨道的源文件在解码校验阶段失败的问题。
- 修复独立编码分段参数集不一致的 HEVC 片段解码问题（通过 `hev1` 回退）。
