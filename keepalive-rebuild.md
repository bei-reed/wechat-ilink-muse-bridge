# 敲门 / 钉子 / 心跳重建说明

云端环境会被替换重启并在闲时休眠，替换清掉 /etc/systemd/system/ 下的 unit，daemon 与恢复机制一起死。恢复靠环境外登记的触发器把环境敲醒，hook 再自愈恢复 unit。三层叠加，全部零 token（不启动 agent 推理）：

1. **钉子（每 1 分钟）**：建一个空间，唯一动作在服务端等待约 55 秒后返回时间戳（不读写数据）；建定时任务每 1 分钟调用该动作。作用是密敲加快恢复。注意：它不能阻止环境替换，只是缩短断线窗口。
2. **敲门（每 2 分钟）**：用任意已有空间的只读动作（如待办清单的 list 动作），建定时任务每 2 分钟调用，不改数据。作用是敲醒环境让 hook 自愈。
3. **心跳（每 30 分钟）**：运行时自带 heartbeat tick，把 heartbeat-entry.md 的条目粘贴进 ~/HEARTBEAT.md，tick 时跑纯脚本 watchdog.sh 恢复 unit 并复查 daemon，active 静默结束。

hook 本身每 5 秒一轮：unit 缺失时先跑 watchdog 恢复再做唤醒检查。watchdog 定时器（ilink-watchdog.timer）是 hook 与 daemon 双死时的兜底。
