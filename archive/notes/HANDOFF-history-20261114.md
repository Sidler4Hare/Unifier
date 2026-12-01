# Unifier 历史交接记录（2026-11-14 及之前归档）

本文保留原根目录 `HANDOFF.md` 中的历史交接记录原件，仅作追溯留存；现行状态以 [当前状态](../../docs/当前状态.md) 为准。

---

# Unifier 当前接手入口

2026-11-23，仓库正式版本为 **Unifier v0.0.8**，CLI 版本为 `0.0.8`。下载与校验见 [v0.0.8 版本说明](../../docs/v0.0.8.md)，本机使用情况与待复验项见 [当前状态](../../docs/当前状态.md)。命令体系的进一步调整按 v0.0.9 设计推进。

## 历史交接记录（保留原文）

2026-11-14：本机日常版本 **v0.0.7**，主工作树保留 **0.0.7.dev0** 版本标记。正式包由已验收候选提升，仅更新产品版本号和版本说明。现行证据及未验收范围见 [当前状态](../../docs/当前状态.md) 和 [v0.0.7 版本说明](../../docs/v0.0.7.md)。部署、回退和旧备份清理见仓库 `artifacts/release-v0.0.7-20261114T155436+0800-EWALREto/report.md`。

- 2026-11-12 v0.0.6补丁已部署：基于日常v0.0.5保留Portal等已有修复，仅合入WPS前台退出策略。全局/FreeCAD/会议入口均为0.0.6，安装目录 `/home/omg/.local/share/unifier-code/releases/0.0.6-32223567047a`；独立发布包943项（5跳过）及安装版6项通过。发布包SHA-256 `32223567047a1c0506b8b79fb732a135287605be384e9e9548aedb5a1ac803e9`。回滚、来源差异和边界见`artifacts/release-v0.0.6-20261112/report.md`。本工作树未整体覆盖到安装版，候选源码在本轮artifacts/source；未提交或推送。以下“尚未部署”为旧阶段状态。
- 部署保全例外：日常钉钉/meeting实例在11:18:09已停止并留下recovery-required租约，早于11:18:50准备命令和11:23入口切换。来源未确认，原状态保留，未自动恢复/重启。其余10个容器状态与65个业务元数据摘要保持；详见`artifacts/release-v0.0.6-20261112/concurrent-state-change.json`。
- 2026-11-12 WPS关闭问题已修复并真实验收：前台命令退出后CEF/cloud辅助树常驻导致租约无法结束；新增显式 `--exit-policy stop-children`，默认等待行为不变，仍须全部后代退出后才释放。88项定向、906项全仓（5跳过）通过；固定Debian整合模式完成两轮编辑保存/重开及三次关闭，均TERM收尾、无KILL，CLI保留，最后租约自动停容器。SH10为PASS，PRE03仅补齐该固定负载，整体一期仍PARTIAL。配额192/256已恢复、256个登记身份退出、11个CID/原文/索引/桌面身份保持。见`artifacts/wps-close-regression-20261112/report.md`与`artifacts/wps-close-regression-20261112/case-ledger.json`。
- 收尾只读核验：当前日常入口实际为 `0.0.5-98f0a9546633`，早先交接中的v0.0.4为旧信息。安装版不含此次退出策略；本次未部署、提交或推送，不能把工作树及隔离验收等同于日常安装版已修复。字体/版式、云账号和其他目标仍未验收。以下旧轮次结果保留历史语义。
- 2026-11-12 用户降低负载后的最新复试：原预算准入通过，50项保护合同通过；私有粘贴首次实测成功，保存标记准确且原文保留，CLI同CID心跳持续。但第一次关闭时窗口已消失、WPS后台执行树未在25秒内退出，SH10为关闭阶段FAIL，重开/第二轮NOT_RUN。本次峰值260任务/约800MiB、宿主可用最低3.95GiB，无资源保护中止。监督器收尾后正式恢复3条租约、恢复192/256配额，44个登记身份退出、11个CID与非目标状态/原文档/索引保持。见`artifacts/expansion-input-r2-20261112/report.md`、`artifacts/expansion-input-r2-20261112/close-finding.md`及`artifacts/expansion-input-r2-20261112/case-ledger.json`。
- 2026-11-12 私有粘贴续跑获批后的最新结果：50项保护合同通过，但GUI准入等待60秒未得到连续15秒合格窗口；可用内存最低2.08GiB，所需2.1875GiB，最长合格窗口3.26秒。BLOCKED_ADMISSION，容器/Writer/CLI/私有显示均未启动，粘贴修正未实测。配额已恢复客体192/汇总256；10个登记身份退出，11个容器状态/PID/启动时间均未变，租约/原输入/环境记录/桌面身份/索引保持。见`artifacts/expansion-input-20261112/report.md`与`artifacts/expansion-input-20261112/case-ledger.json`。
- 2026-11-12 配额方案获批后的最新复试：固定Debian客体256/汇总384任务真实生效，50项保护合同通过；Writer与CLI同时运行，峰值259任务/约800MiB，无保护中止。但第一次保存的输入标记重复/漏字，SH10为输入保真FAIL、归因未定，两轮正常关闭重开未执行。正式恢复3条租约、58个登记身份退出，原配额192/256已恢复，11个CID和非目标状态/桌面身份/索引不变。见`artifacts/expansion-tasks-20261112/report.md`、`artifacts/expansion-tasks-20261112/case-ledger.json`和`artifacts/expansion-tasks-20261112/next-execution-proposal.md`。
- 2026-11-12 扩测续跑：仅修正请求桥恢复测试的dead-worker夹具并补存活会话拒绝对照，87项定向及892项全仓（5跳过）通过；产品源码未改。原固定Debian的SH10在许可确认后的启动阶段达到250/256任务，ABORTED_TASKS。正式恢复3条租约，55个登记进程退出、CID停止、11个容器状态保全、索引未变。见`artifacts/expansion-resume-20261112/report.md`、`artifacts/expansion-resume-20261112/case-ledger.json`及`artifacts/expansion-resume-20261112/next-execution-proposal.md`。

现行包是 `src/unifier`，用户入口是 `unifier`，诊断入口是 `python3 tools/unifier.py`。`src/multilinux` 和 `tools/ml.py` 只做旧名字转发。证据在 `archive/evidence`，根目录 `evidence` 是符号链接。已完成的阶段稿和早期调研在 [archive/notes](README.md)。布局见 [docs/布局.md](../../docs/布局.md)。

## 接手时先记住

- 2026-11-10 后续：本机日常入口切到 v0.0.4 的 r3 快照。见 `artifacts/dolphin-file-entry-20261110T141014+0800/report.md`。
- 2026-11-09 最新：共享专项在固定 Debian CID 上的 SH01–SH08 全组通过。见 `artifacts/shared-acceptance-20261109T221135+0800/report.md`。
- 2026-11-08：v0.0.4 组装与切换见 `artifacts/release-v0.0.4-20261108T123341+0800/report.md`。
- 2026-11-07 维护：v0.0.3 切换与备份说明。
- 2026-11-06 续测见 `artifacts/expansion-resume-20261106T095650+0800/report.md`。
- 2026-11-05 架构修复 S1–S4 与测试禁令生效，见 `artifacts/architecture-repair-20261105T104613+0800/report.md` 与 `artifacts/architecture-repair-20261105T111850+0800/report.md`。
- 2026-11-03 续测报告见 `artifacts/expansion-continuation-20261103T100648+0800/report.md`。
- 2026-11-01 续修回执见 `artifacts/continued-repair-20261101T154240+0800/report.md` 与 `artifacts/expansion-fix-20261101/report.md`。
- 2026-10-30 宿主关系策略版本 2，回执见 `artifacts/host-authority-fix-20261030/report.md`。
- 2026-10-31 本机扩测与自动补 ELF 运行库回执见 `artifacts/extension-local-20261031T111237+0800/report.md` 与 `artifacts/auto-deps-20261031/report.md`。
- 容器标签、容器名、MIME、桌面 ID、容器内路径、`.ml-` 前缀、投影 inode 盐和 `MULTILINUX_*` 标记保持原拼写。探针线协议 `multilinux.*.v1` 也保持原样。
- 物理工作区是 `/home/omg/文档/多兼容linux机`。`/home/omg/文档/Unifier` 指向它。路径参与环境身份，搬动物理目录会改变身份。
- 快捷命令测试按英文片段断言。本机 locale 是中文时，用 `LC_ALL=C LANG=C` 跑 `tests/test_cli_shortcuts.py`。
- 统一离线入口是 `python3 tools/check_repo.py`；提交前用 `--staged` 检查独立导出的暂存快照。
