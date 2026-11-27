# 2026-11-28 服务器维护

域名入口修复后，服务器维护增加了公开访问链路的核验。先前维护只检查回环地址的应用健康接口，无法发现域名证书不匹配、重定向泄漏内部端口和错误登录页。

## 定时检查

`codex-hub-server-health.timer` 每五分钟运行一次轻量检查，结果写入应用数据目录的 `server-health.json`。检查域名首页、缺少末尾斜杠的入口、健康接口和已安装客户端继续使用的兼容入口。每一步重定向均核对协议、主机和端口，结束页面需具有当前 Hub 版本标记。域名证书余量不足七天、短期 IP 证书余量不足两天时形成异常。

同时检查 Hub、通知服务、Nginx、维护与续期定时器及其最近执行结果，以及磁盘、内存、inode 和数据库备份新鲜度。同一异常连续出现两次后，检查服务返回失败。状态变化写入系统日志，摘要仅保存固定类别和数字。恢复后清除已确认异常。超过十五分钟的摘要标记为过期。

工程师通过已鉴权的维护上下文接口获得 `current_server_health`。派工时的原始快照仍保留。每周督办还需从运行设备访问公开域名，服务器自检与设备实际访问结果分别记录。

## 异常退出与数据库备份

`nginx-hub-recovery.conf` 安装到 `/etc/systemd/system/nginx.service.d/hub-recovery.conf` 后，为 Nginx 配置异常退出后的重启，每五分钟最多三次。部署时只重新加载 systemd 配置，已有 Nginx 进程继续服务。

`codex-hub-database-backup.timer` 每天北京时间 03:15 左右创建数据库快照。使用 SQLite 在线备份接口读取已提交的 WAL 内容，验证完整性并计算 SHA-256，完成后原子替换当日文件。保留最近七份本脚本生成的日期备份，失败时保留已有恢复副本。目录为 `/var/backups/codex-hub-daily`，由 root 保存，单次成功结果记录在 `server-backup.json`。

每日快照覆盖数据库。附件、应用源码和运行配置的完整恢复继续使用项目已有的可迁移备份流程。本轮另在管理电脑上保存并验证一份数据库恢复副本。

## 安装

将本目录四个 `codex-hub-server-health` 和 `codex-hub-database-backup` 服务、定时器文件安装到 `/etc/systemd/system/`，配置 `/etc/codex-hub-health.env` 中的正式和兼容 HTTPS 入口。环境示例位于 `codex-hub-health.env.example`。先建立 root 专用备份目录，然后运行以下命令。

```sh
install -d -m 700 /var/backups/codex-hub-daily
systemctl daemon-reload
systemctl start codex-hub-database-backup.service
systemctl enable --now codex-hub-database-backup.timer codex-hub-server-health.timer
systemctl start codex-hub-server-health.service
systemctl list-timers codex-hub-server-health.timer codex-hub-database-backup.timer certbot-ip-renew.timer
```

验证服务器检测摘要、最新备份完整性、外部域名访问及维护上下文接口。变更前保存配置和程序文件的哈希及恢复副本。恢复先停用新增定时器，再恢复程序与配置、重新加载 systemd 并核验原服务。

本轮维护、排队、诊断及备份回归共 69 项通过。正式服务器的两轮入口检查与定时触发均通过。数据库副本在管理电脑上比对 SHA-256，并用独立只读连接通过完整性验证。每小时维护摘要已包含服务器检查，同周维护任务数量仍为一项。
