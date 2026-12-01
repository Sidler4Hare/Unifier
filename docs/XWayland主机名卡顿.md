# KDE Wayland 下的 XWayland 切页卡顿

在当前 KDE Wayland 会话的终端运行诊断，并把 `debian13` 换成应用所在的环境 ID。已使用 `UNIFIER_HOME` 指向其他管理根时，沿用该路径。

```sh
UNIFIER_HOME="$HOME/.local/share/unifier" unifier env desktop-integration debian13 --xwayland
```

诊断只查询已运行的环境。从 XRes 取得窗口所属进程并核对它与登记容器的关系后，读取窗口的 `WM_CLIENT_MACHINE`。诊断仅连接本机 XWayland，检查宿主 `/etc/hosts`，无外部名称查询或系统文件写入。

- `observed` 至少找到一个经核对的 XWayland 窗口。`scan_complete: false` 表示结果可能只覆盖部分窗口。
- `hosts_entry` 表示该名称在 `/etc/hosts` 有有效的地址记录。`no_hosts_entry` 表示宿主文件中查不到，系统缓存或其他 NSS 来源仍需独立核对。`local_name` 表示窗口报告了宿主自身名称或 `localhost`。
- `no_verified_window`、`scan_incomplete` 和 `timeout` 一类状态表示本轮缺少完整窗口证据。窗口是否使用原生 Wayland 仍需单独确认。
- `compositor.version` 仅在能够读到正在运行的 KWin 库版本时填入。`installed_rpm_version` 来自本机 RPM 数据库，单独记录。

KWin 在销毁短命 XWayland 窗口时可能等待仍未完成的客户端名称查询，期间合成器停止推进帧。短主机名缺少本地记录是排查线索，归因仍需同一应用、同一组动作的前后对照。现场测试中，腾讯会议的切回主界面、屏幕共享与设置操作在加入经核准的本地记录后恢复流畅。QQ 的同组设置对照前后均未触发 KWin 告警。[KDE 工单 523909](https://bugs.kde.org/show_bug.cgi?id=523909) · [KWin 6.8.2 客户端名称查询](https://github.com/KDE/kwin/blob/v6.8.2/src/client_machine.cpp#L63-L97)

受影响的宿主可由管理员暂时为已核验的短主机名保留局部映射，并记录原文件和回退方法。客体重建后重新核对实际窗口名称。长期验收以含修复的 KWin 提交和宿主发行包为准，在无局部映射的条件下复测。
