# 发布 edgecut

[English](../../RELEASING.md) | 简体中文

发布工作流会构建源码包（sdist）与 wheel，检查其元数据与安装可用性，并在 Python 3.9 和 3.14 上运行 FFmpeg 测试。推送到 `main` 分支以及提交 PR 时会自动执行这些检查，但不会触发发布。

## Trusted Publishing 配置

工作流使用 PyPI Trusted Publishing，无需存储 API Token。请在 GitHub 中配置名为 `pypi` 的 Environment，并在 PyPI 上配置如下发布者信息：

| 字段 | 值 |
| --- | --- |
| PyPI project name | `edgecut` |
| Owner | `ZeroMarker` |
| Repository | `edgecut` |
| Workflow filename | `release.yml` |
| Environment | `pypi` |

首次发布前，请在 <https://pypi.org/manage/account/publishing/> 添加一个 pending publisher。首次上传成功后，PyPI 会自动创建项目并将该 pending publisher 转为正式配置。

## 发布新版本

1. 在 `pyproject.toml` 和 `edgecut.py` 中同步更新为相同的版本号。
2. 提交并推送至 `main` 分支，等待工作流检查全部通过。
3. 基于该 commit 创建并发布 GitHub Release，Tag 名称须与包版本号完全对应（例如 `v0.1.0`）。只有发布正式版（非 prerelease）的 GitHub Release 才会触发 PyPI 上传，仅推送 Tag 不会触发发布。
4. 确认工作流执行成功，且新版本已出现在 <https://pypi.org/project/edgecut/>。运行 `uv tool install edgecut==0.1.0`（替换为实际发布的版本号）验证安装。

PyPI 不允许重复上传已使用过的文件名或版本号。如果某个版本发布存在问题，请准备新版本号重新发布。

## 本地检查

```sh
python -m pip install build twine
python -m unittest discover -s tests -v
python -m build
python -m twine check --strict dist/*
```
