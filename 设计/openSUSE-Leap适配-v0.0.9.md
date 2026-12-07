# openSUSE Leap 16.1 适配计划

v0.0.9 以 [Unifier v0.0.8 正式版](../docs/v0.0.8.md)为开发基线，计划加入第四个客体 openSUSE Leap 16.1。到 v0.1.0 前维持 Debian 13、Fedora 44、Arch 和 Leap 四个客体。v0.0.9 首轮先准备目标契约、包驱动和验收输入。[开工与诊断记录](v0.0.9-开工与切页诊断-2026-11-25.md)

2026-11-15 排期补充：v0.0.7 已发布，接续的 v0.0.8 集中于本机/服务器 CPU 与 Intel、NVIDIA V100、AMD HD 7470 硬件专项，同时交付统一目标目录、设备/能力协议和可复用探针。v0.0.9 在核验后的 v0.0.8 基线上接入 Leap；本文件原候选来源与镜像记录继续保留历史语义。[v0.0.8 准备交接](v0.0.8-硬件专项与v0.0.9准备.md#7-为-v009-准备什么)

前版只准备公共接口、CPU 最低要求判定和候选拒绝契约；zypper 驱动、Leap 实库/依赖适配、镜像启用及新增实例仍属于 v0.0.9。新客体必须重新验证硬件用户空间与宿主驱动组合，不能继承旧客体的通过状态。

## 候选镜像和范围

首选 openSUSE 官方 OBS 的普通 Leap 16.1 Base Container，`linux/amd64`，候选 ID 为 `opensuse-leap161`。独立契约 fixture 保留 2026-11-12 核过的 `16.1.3.79` 样本。2026-11-25 从官方 registry 重新解析 `16.1`，校验索引、amd64 manifest 和配置摘要，得到构建 `16.1.3.82`，单个压缩层为 42,741,272 字节（约 40.8 MiB）。首测锁定下列引用。11 月 28 日已取回完整镜像，清单、配置、压缩层和解压内容的 SHA-256 均已核对。[候选契约与首测锁](../fixtures/opensuse-leap161/target-candidate.toml) · [OBS 镜像源码](https://build.opensuse.org/package/show/openSUSE:Leap:16.1:Images/opensuse-leap-image?rev=a242da914461a46c641a5808d1e92dbe)

```text
registry.opensuse.org/opensuse/leap@sha256:241056219dc4cc8b5c5e2b0192a1e6fba12f3df422e0789ea485623d04880f0d
```

ISO 用于安装 Leap 实体机或虚拟机。Unifier 在 Fedora 44 等异派系宿主上验证 Leap 客体时直接使用上述容器镜像。若后续需要 Leap 宿主，x86_64 离线安装介质约 4.2 GiB，取回后以官方签名和 SHA-512 核对。[官方发布公告](https://news.opensuse.org/2026/11/03/leap-unites-traditional-and-immutable) · [安装介质](https://get.opensuse.org/leap/16.1/) · [SHA-512](https://download.opensuse.org/distribution/leap/16.1/offline/Leap-16.1-offline-installer-x86_64.install.iso.sha512)

首版限定 glibc、FHS、rootless Podman、同 Leap 版本的原地包更新。镜像的 `/etc/os-release`、运行命令、CPU ISA 要求、`C.UTF-8`、RPM 宏与数据库后端均由实际镜像验证。SUSE 派系仍适用同派系禁止规则。Tumbleweed、SLES、SLED 和 immutable Leap 不进入本期客体范围。[Leap 16.1 发行说明](https://doc.opensuse.org/release-notes/x86_64/openSUSE/Leap/16.1/html/release-notes-leap-161/)

## 实现顺序

| 工作 | 基线现状和接入要求 |
|---|---|
| 目录与准入 | `catalog.py` 已可描述 zypper，`compatibility.py` 已识别 SUSE 宿主。当前 `PREPARED` 和产品目录只收三目标。接入时核对 `install.load_catalog()` 的目录契约与 `relationship_plan()` 的三目标 ID 映射，从已验证的目标契约读预期发行版身份。原三目标 ID、记录和数据路径继续按既有契约读取。 |
| 原生包驱动 | 增加 `ZypperDriver`，用 zypper 完成仓库安装、同发布线 `update`、删除和本地 RPM 事务，复用 RPM 的版本和文件查询。无交互命令将 `--non-interactive` 放在子命令前，PTY 入口在对应位置剥离。按子命令保留原始码与实际 RPM 清单。重点核对 104 缺能力或无查询结果、106 跳过仓库、107 脚本失败且包可能已登记、105 信号退出，以及 102/103 的重启或续跑语义。仓库、密钥和本地 RPM 的签名路径分别实测。 |
| 只读 RPM 库 | 先验证 `rpm --eval` 的数据库路径、后端和锁，以及 libzypp 与 RPM 的并发关系。当前适配器按 dnf 分派，只支持标准路径、有原生锁且已 checkpoint 的 SQLite。格式和锁约定匹配后共用解码器，并用该镜像的 `rpm -qa` 对齐。布局、非空 WAL 或原生锁不满足时明确拒绝，避免阻塞时用旧缓存当作实时清单。 |
| 文件和安装路由 | 现有 `route_package` 已能从目录返回多个 RPM 候选。Fedora 与 Leap 都可用时显式选择目标，非交互调用要求 `--target`。Fedora、RHEL 和 SUSE 宿主的 RPM 双击仍由宿主处理。包名、文件列表和数据库审计已由驱动选取命令。启用前还需验证安装器在两个可用 RPM 客体间的选择、错误提示和原生签名拒绝。 |
| 依赖和桌面客户端 | 在固定镜像验证 zypper 提供者查询、架构筛选、已安装包与文件归属，验证受管应用所需的客体 Python 3。GTK、Qt 和 PipeWire 分别确认实际仓库包名及文件，之后接入 `desktop_clients`。缺少查询证据时返回未支持，既有 apt、dnf 和 pacman 行为继续回归。 |

### 2026-11-28 首批实现

固定镜像的 `/etc/os-release` 指向 `/usr/lib/os-release`，其中 `ID=opensuse-leap`、`VERSION_ID=16.1`。RPM 宏指定 NDB，`/usr/lib/sysimage/rpm/` 含 `Packages.db`、`Index.db` 和 `.rpm.lock`。在数据库私有副本上，宿主 RPM 读出 124 条记录，其中 zypper 为 1.14.101、RPM 为 4.20.1。SUSE02 因此需要验证 NDB 的写锁、索引一致性和中断恢复。Fedora 停止态适配器继续只接受已核验的 SQLite 布局。

工作树新增候选 zypper 驱动，覆盖仓库安装、同发布线更新、删除和本地 RPM。Fedora 与 Leap 的包版本、清单、文件归属列表、本地包名和数据库审计共用 RPM 命令。交互执行仅移除 zypper 的全局无交互选项。事务记录保留原始退出码，能区分缺包、仓库跳过和 RPM 脚本出错。命令语义按镜像包版本的上游手册核对，已写入离线用例。镜像内执行、信任链与包事务留给 SUSE01–03；正式目录仍只列三个已准入目标。[驱动实现](../src/unifier/packages.py) · [候选回归](../tests/test_leap_candidate.py) · [zypper 1.14.101 手册](https://github.com/openSUSE/zypper/blob/1.14.101/doc/zypper.8.txt)

本机镜像与回执在 `artifacts/leap161-20261128T212314-nwqZoY/`。`image/` 可由 skopeo 的 `dir:` 传输读取，`base-inventory.tsv` 保存基础镜像的原生包清单。

整仓离线检查运行 1,287 项，通过 1,281 项，条件跳过 6 项。驱动生成的 RPM 清单、zypper 版本及文件列表查询在镜像数据库私有副本上读回一致。宿主 RPM 6.0.2 对副本执行 `--verifydb` 时获取 `.rpm.lock` 返回权限拒绝，原始退出码 255。真实客体的 RPM 4.20.1 数据库审计和包事务仍待验收。

### 2026-11-30 停止态 NDB 清单

候选存储后端在 `.rpm.lock` 上取得 POSIX 共享锁，在 `Packages.db` 上取得 NDB 共享文件锁。两者均为非阻塞获取。读取器校验每条主记录的校验和、主库与索引的共同代际、18 个二级索引的布局，以及包名索引对主记录的指向。遇到未登记的数据块、残留的重建索引或读取期间换文件时，保留数据库并返回错误。两份文件共用 32 MiB 输入预算。[读取器](../src/unifier/rpm_ndb.py) · [RPM 的主库锁与写入顺序](https://github.com/rpm-software-management/rpm/blob/rpm-4.20.1-release/lib/backend/ndb/rpmpkg.c) · [RPM 的索引代际检查](https://github.com/rpm-software-management/rpm/blob/rpm-4.20.1-release/lib/backend/ndb/glue.c)

固定镜像的数据库为第 133 代。读取器得到 124 条记录，宿主 RPM 在另一份私有副本上全量查询及按 119 个不同包名查询，三份规范化清单逐字节相同。41 项定向回归通过，包含独立写进程争锁、缺索引、代际不符、校验和错误、中断写入残留、文件替换和原有 Fedora SQLite 读取。正式目标仍执行三目标准入。SUSE02 的真实同管理根观察和客体内的恢复继续按下表验收。[候选回归](../tests/test_rpm_ndb.py)

## 启用和验收

| 顺序 | 验收目标 |
|---|---|
| SUSE01 镜像和初始运行 | 固定 amd64 digest，验证发布 ID、版本、仓库、基础工具、CPU、数据目录与 UID 映射。初次选择、私有安装根和原三目标升级读取合同通过。 |
| SUSE02 停止态与同管理根 | 同一原始管理根下至少一对已准入跨派系环境。Leap 实库与原生查询对齐，旁路写入、busy/日志、挂载遮蔽、运行态同伴分别有拒绝证据。同伴未被唤醒或改包。 |
| SUSE03 包事务与恢复 | 正式入口跑仓库安装、同版本更新、删除、已签名本地 RPM 1.0 → 2.0 → 删除。验证库、文件、版本、事务及维护输出，分别覆盖签名、网络、缺包、脚本失败和一次获准的受控中断恢复。 |
| SUSE04 生命周期与用户路径 | 固定实例、三 CLI 同容器、租约 3→0、最后退出自动停止。再验收选择、安装、应用入口、启动、退出。首次 GUI 按独立显示和资源预算单独准入。 |
| SUSE05 四目标回归 | 原三目标的 CLI、RPM 宿主分流、同派系拒绝、旧数据和候选包构建均通过；记录四目标支持边界、升级与回退证据。 |

2026-11-25 本机 Fedora 44 的 rootless Podman 存储记录中，16 个现有容器的名称及来源镜像中未找到 Leap 候选。CPU 报告具备 x86-64-v2 所需增量特性，实际镜像中的指令、locale、RPM 数据库和 UID 映射仍待核对。若首测安排在本机，先登记一个专用 Leap 客体的固定摘要、资源、私有数据范围和停机收尾，按项目规范取得该次新建许可。当前可建目标仍为 v0.0.8 的三发行版。[当前状态](../docs/当前状态.md) · [测试规范](../docs/测试禁令与规范.md)

## 2026-11-30 开发工作树实测

开发版本 `0.0.9a1` 使用固定的 Leap 16.1.3.82 amd64 镜像。目标 ID 为 `opensuse-leap161`。目录、镜像锁、宿主派系准入、zypper 驱动与停止态 NDB 后端已接入产品。两个 RPM 客体均启用时，非交互安装须显式指定目标。隔离网络中的 zypper 使用本地仓库，直接安装 RPM 前通过客体受信密钥同时校验签名与摘要。

| 范围 | 本机 Fedora 44 实测 |
|---|---|
| 创建与库存 | 原 Arch 管理根新增一个 rootless Leap 实例，网络为 none。首次运行的 RPM 清单与停机 NDB 的 124 条记录逐字节一致。独立原生包写入后，停止态读数随之变化，正式恢复重新对齐清单。 |
| 包事务 | 已签名本地 RPM 完成 1.0 安装、升级至 2.0、删除。签名离线仓库分别通过安装、同发行线更新和删除。发行版签名的 GNU hello 通过默认依赖检查，并实际输出问候。未签名 RPM、未知签名密钥、损坏的仓库签名及不可达仓库均有拒绝回执。 |
| 中断恢复 | 脚本失败产生原始码 107，RPM 已登记。单次 SIGTERM 产生 143，事务进入 needs-recovery。原 CID 停机后执行 pkg recover，RPM 审计通过，原生清单和停止态 NDB 的 SHA-256 完全一致，随后移除了中断测试包。 |
| 应用与并发 | unifier install 实际补齐 python3-base 并登记 CLI，独立菜单目录收到入口。应用运行后正常退出。三个 CLI 同时存活，共用一个 CID、一次启动，租约从 3 降至 0，最后一次退出后实例停止。 |
| 桌面范围 | 已从受信发行仓库核对 GTK3、Qt6 平台主题和 PipeWire 客户端包及其文件。图形会话、文件对话框和屏幕共享仍待实机验收。 |

本机回执 `artifacts/v009-leap-integration-20261130T125315-ScfYMb/report.md` 记录了专项实测的命令、输入摘要、完整 CID、进程身份、资源峰值和各阶段结果。发布与日常安装仍按各自版本记录。

## 2026-12-07 Leap 16.1.3.97 私有图形和媒体实测

复用此前的 16.1.3.97 候选实例。它创建时未挂入用户桌面，测试在同一客体内启动私有 Xvfb、D-Bus、PipeWire 和 Portal。工作树正式镜像锁仍指向 16.1.3.82。本机回执 `artifacts/leap97-media-20261207T1607-M7vyjb/report.md` 记录了合成素材、各进程身份、失败样本和收尾。

| 用例 | 结果 |
| --- | --- |
| GTK 3.24.52 | 私有显示中通过 XTest 输入并按 Ctrl+S 保存，关闭窗口后在新窗口读回相同文本，核对绘制前后的像素。 |
| GTK 文件选择器 | 原生 FileChooserDialog 取消保存后没有创建文件。通过保存和打开两个对话框选取带重音字符和空格的文件名，重读的 UTF-8 内容与原始 34 字节一致。 |
| 音频 | PipeWire 1.6.8 的 Pulse 服务完成播放回录和虚拟麦克风录音。两组均为 48 kHz 双声道，对四个频率、时长及振幅分别做了检查。 |
| 视频 | 将合成画面编码成 VP8 后解码并逐帧核验 GTK 窗口。独立接收程序从 PipeWire 虚拟摄像头读到红绿蓝各 6 帧，退出后节点释放。 |
| 屏幕共享 | 客体原生 Portal v5、xdg-dbus-proxy、工作树的文件桥和 ScreenCast 客户端完成取消、允许、获取 FD 和停止。私有选择后端只采集指定测试窗口，独立接收端收到三色各 8 帧，停止后新增 0 字节。未测试宿主原生选窗、跨宿主与客体的挂载、真实设备和远端会议。 |

本次发现两项通用问题。图形依赖安装后有 395 条 RPM 记录，两个 NDB 文件共 42,724,160 字节。流式读取器现在独立限制合计输入为 64 MiB，继续校验每条记录、索引、锁、读取期限和输出大小。其他数据库后端的上限不变。

PulseAudio 的 14 个调用方通过绝对 RUNPATH 使用私有库。依赖检查只从软件包清单内已扫描的 ELF 取证。对于补库提供者，所有直接调用方都必须在其有效的绝对搜索目录中找到文件名和 SONAME 同时相符的候选。显式上报的加载失败仍需处理。静态候选与实际动态加载、应用工作流分别记录。
