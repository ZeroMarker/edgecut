# Changelog

English | [简体中文](docs/zh-CN/CHANGELOG.md)

## Unreleased

### Added

- Optional keyword-only `ffmpeg_path` and `ffprobe_path` arguments on `cut()`
  and `cut_many()` (accepting `str`, `Path`, or `None` to fall back to `PATH`)
  for using explicit or bundled FFmpeg/FFprobe executables across all stages.

### Fixed

- `first_nal_type()` now checks `ffmpeg`'s exit code and raises `Unsupported`
  with the failure output instead of silently returning `None`.
- CLI now stages the finished clip in a temporary directory next to the resolved
  output path and replaces the destination only after the copy succeeds, so an
  interrupted copy no longer overwrites an existing output file with partial
  data.
- Handle non-numeric `duration` values (such as `'N/A'`) in `verify()` and
  missing `packets` keys in `ffprobe` output as `CutFailed` / `Unsupported`
  instead of uncaught `ValueError` / `KeyError`.
- Reject work directory paths containing `|` before starting a cut (avoiding
  FFmpeg `concat:` protocol delimiter collisions) and fail fast in the CLI when
  `OUTPUT` is an existing directory.

## 0.3.0

### Added

- HEVC open-GOP (`CRA_NUT`, NAL type 21) support: leading RASL pictures after the
  starting CRA are dropped from the copied body and re-encoded in `head`, while
  the ending cut shifts before any leading pictures after the closing CRA so
  they are re-encoded in `tail`.

## 0.2.0

### Added

- `cut_many()` batch cutting in the Python API: multiple ranges are cut
  concurrently into `work/cut-NNN/clip.mp4` (configured with `jobs=`), returned
  in input order.
- `--strict` and `strict=True` for `cut()` / `cut_many()`: reject any decoder
  stderr and require a strictly increasing DTS on every video packet. The default keeps
  tolerating known-benign muxer/demuxer warnings.
- HEVC mux fallback: try `hvc1`, and if the concatenated parts fail to decode
  because their VPS/SPS/PPS differ, remux once as `hev1` and verify again.

### Changed

- Head and tail edges are encoded concurrently for the default runner (verbose
  mode and custom runners stay sequential).
- The first and last keyframe candidates are probed for NAL type concurrently.
- Verification now checks packet DTS order and ignores only known-benign
  decoder warnings instead of rejecting any stderr.
- Chapters are dropped explicitly with `-map_chapters -1`; this also avoids
  false failures on MP4s with chapter tracks.

### Fixed

- Python cuts reject output and intermediate paths that refer to the source,
  including symbolic and hard links. Batch cuts check all paths before starting.
- Sources with chapter tracks no longer fail during decode verification.
- HEVC clips whose independently encoded parts use different parameter sets
  now decode after the `hev1` fallback.
