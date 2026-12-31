# 心跳清单条目

把下面一条粘贴进你的 `~/HEARTBEAT.md`（运行时每 30 分钟 tick，纯脚本恢复，正常静默）：

- 微信桥保活恢复：运行 `bash ~/workspace/wechat-ilink-muse-bridge/watchdog.sh`（纯脚本，会恢复环境替换丢失的 systemd unit 并拉起 daemon 与定时器、心跳过期时重启 daemon）。跑完用 `systemctl is-active wechat-ilink-daemon.service` 复查一次：active 就静默结束、不要发任何消息；仍不 active，或 watchdog.log 最新一行含 token_expired，才向用户报告一句。不要做其他检查。
