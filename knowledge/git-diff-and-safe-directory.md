---
title: Git Diff 审阅、工作区状态与安全目录排查
source: https://git-scm.com/docs/git-diff
---

# Git Diff 审阅、工作区状态与安全目录排查

`git diff` 显示工作区与暂存区之间的差异；`git diff --staged`（或 `--cached`）显示暂存区与最后一次提交之间的差异；`git diff HEAD` 同时包含已暂存与未暂存的改动。

`git status --short` 用两列状态码展示变更：第一列表示暂存区状态，第二列表示工作区状态，`M` 为修改、`A` 为新增、`D` 为删除、`R` 为重命名、`??` 为未跟踪文件。

`git diff --stat` 汇总每个文件的新增与删除行数；`git diff -- path/to/file.py` 用于只审阅单个文件的改动；`git diff -U0` 只保留改动行上下文，便于精确对应行号。

当出现 `fatal: detected dubious ownership in repository` 时，这是 Git 2.35+ 的 safe.directory 保护机制在阻止访问属主不同的仓库。确认仓库可信后，执行 `git config --global --add safe.directory <仓库路径>` 放行，不要直接删除 `.git` 目录。

`git log -n 5 --oneline` 用于确认最近提交历史；`git restore -- <file>` 可以撤销工作区未暂存的修改，`git stash` 可以临时保存当前改动。
