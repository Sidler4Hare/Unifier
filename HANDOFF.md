# Unifier 当前接手入口

- **当前事实入口**：[当前状态](docs/当前状态.md)（正式基线 **v0.0.8**，v0.0.9 本地测试候选 **0.0.9**，本机日用版 `0.0.8b1+refactor.8.xwayland.1`）。
- **测试安全约束**：开工前必须先读 [全项目测试禁令与规范](docs/测试禁令与规范.md) 与 [测试运行器](docs/测试运行器.md)。T1 离线检查入口：`python3 tools/offline_test_guard.py run --out <新回执目录> -- python3 tools/check_repo.py`；提交前必须用 `--staged` 核验暂存快照，详见 [仓库维护](docs/仓库维护.md)。
- **兼容拼写不可变约束**：容器标签、容器名、MIME、桌面 ID、容器内路径、`.ml-` 前缀、投影 inode 盐、`MULTILINUX_*` 环境变量及 `multilinux.*.v1` 探针线协议一律保持原拼写；`src/multilinux` 与 `tools/ml.py` 为对外兼容转发入口。
- **物理路径与布局**：主工作区物理路径为 `/home/omg/文档/多兼容linux机`（参与环境身份计算，勿随意搬动），布局见 [docs/布局.md](docs/布局.md)。
- **历史交接归档**：2026-11-14 及之前的交接原文已归档至 [历史交接记录](archive/notes/HANDOFF-history-20261114.md)。
