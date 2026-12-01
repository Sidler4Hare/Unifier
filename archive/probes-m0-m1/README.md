# M0 / M1 历史探针与准备脚本归档

本目录存放从 `tools/` 迁出的 17 个 M0 / M1 阶段一次性探针与准备脚本（共 8,955 行），迁移前已核对在 `src/`、`tests/` 与 `config/repository-contract.json` 中均为零引用：

- 并发与生命周期：`prepare_concurrency.py`、`probe_concurrency.py`、`prepare_lifecycle.py`、`probe_lifecycle.py`
- 安装状态与启动诊断：`prepare_install_status.py`、`probe_install_status.py`、`prepare_startup.py`、`probe_startup_failures.py`、`probe_startup_phases.py`、`trace_startup_entry.py`、`verify_startup_evidence.py`
- 早期桌面与共享探测：`probe_desktop_apps.py`、`probe_arch_complex.py`、`probe_tencent_meeting.py`、`probe_wayland_media.py`、`probe_file_sharing.py`、`probe_freecad_macro.py`

这些脚本仍使用早期 `multilinux.*.v1` 线协议或历史环境路径，仅供考古溯源，不随当前日常运行时或发行检查启用。有现行单测或契约引用的工具（如 `probe_headless.py`、`probe_resources.py`、`probe_screencast.py`、`probe_desktop_protocols.py`、`probe_startup.py`、`startup_observer.py`）继续保留在 `tools/`。
