#!/usr/bin/env bash
# iLink 微信分身：长轮询收消息（hook 版）
# 每一轮脚本运行 = 一次 getupdates 长轮询（服务端 hold 最多 35s，有消息立刻返回）。
# 有新消息 -> 写入 pending 队列并 wake，由 worker agent 生成回复；
# 无消息/出错 -> silent。
# poll 是两段式的：ilink.py poll 只拉取、不推进游标不记去重 ID；本脚本把
# 批次原子落盘 pending 之后才调 ilink.py commit 提交。任何一步崩溃，
# 消息都会在下一轮被重新拉到——宁可重复，绝不丢失。
# 告警闭环（alert-state.json 状态机）：
#   - token 过期：首次立即 wake 报一次，之后每小时复报一次（payload 带 repeat/hours）
#   - token stale(-14 自愈窗内)持续满 10 分钟：提前 wake 一次 token_stale_warn
#     (只提示准备重扫、不要求立刻扫; 每轮 streak 只报一次, 成功/过期即清)
#   - 轮询连续失败：满 10 分钟才报（防抖动误报），之后每小时复报一次
#   - 恢复：曾告警过的异常恢复正常后 wake 一次 recovered（报好不只报坏）；
#     短暂抖动未告警的静默清除状态
#   - worker 卡住：processing 超 240s 无续租被回收时记 stuck 起点，积压超 10 分钟
#     随 pending 的 wake 带 stuck_alert（每小时至多一次）；回收检查在
#     daemon 轮次与 hook wake-check 两条路径都跑（共用回收锁串行化），
#     hook 每 ~5s 一轮，卡死批次最迟约 240+5s 重排，不再等 daemon
#     下一轮长轮询结束（病态轮次可达 180s）
# daemon 自愈（2026-12-17）：环境替换会丢 /etc/systemd/system 下的
# daemon unit，旧恢复链只有 15 分钟看门狗 cron（最坏约 25 分钟）。
# hook 每 5s 都在跑，是现成的恢复触发点：daemon 心跳过期且本轮
# 拿到了驱动锁（daemon 已死、hook 兜底轮询中）满 120s，或心跳
# 过期满 300s 却仍占着驱动锁（daemon 挂死），hook 后台从 canonical
# 副本恢复 unit 并 reset-failed+restart，尝试节流 300s/次、只写
# poll.log 不 wake 不刷屏。daemon 模式从未建立（无心跳文件）的
# 纯 hook 部署不自愈；有意停桥 touch ilink-watchdog-off 或设
# ILINK_DAEMON_SELF_HEAL=0。看门狗 cron 降为 hook 与 daemon 双死
# 时的兜底。
# 可靠性补强：
#   - 单实例锁（flock）：重叠触发时后到的实例安静退出，防两个实例在
#     查队列→poll→落盘→commit→唤醒全程互相覆盖
#   - pending 损坏隔离：队列文件不可解析时改名 .corrupt-<epoch> 保留
#     现场并在日志打 PENDING_CORRUPT 标记，绝不当成空队列覆盖或静默卡死
#   - commit 待提交账本：commit 前先把 payload 原子落盘到
#     ilink-commit-pending.json，成功才删；失败时下一轮开头先补交，
#     补交成功前不 poll——commit 失败只是延迟，不与重拉交叠出重复处理
# 存活心跳（2026-10-25）：
#   - 每轮拿锁成功后 touch ilink-heartbeat；安静轮次不写 poll.log，
#     唯独心跳能证明 hook 活着，供 ilink.py watchdog 看门
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

# Paths are parameterized for this public example. In production these point
# at the bridge's data dir and the hook state dir.
BRIDGE=${ILINK_DATA_DIR:-$HOME/wechat-ilink-data}
# Canonical name/default match `ilink.py health` (ILINK_HOOK_STATE_DIR,
# ~/hooks/state) — the two MUST agree or health inspects an empty dir.
# ILINK_HOOK_STATE is the legacy name, still honored as an alias.
STATE_DIR=${ILINK_HOOK_STATE_DIR:-${ILINK_HOOK_STATE:-$HOME/hooks/state}}
mkdir -p "$STATE_DIR"

NOW=$(date +%s)
PENDING=$STATE_DIR/ilink-pending.json
WAKE_STATE=$STATE_DIR/ilink-wake-state.json

# Wake节流: 同一 pending 批次 120s 内只 wake 一次 (冷批次曾被重复
# wake 3 次, 多个 worker 抢同一批次)。新消息改变签名即立即 wake;
# 告警类 wake 不走节流。签名只含 message_id 序列的校验和。
pending_sig() {
  if [ -s "$PENDING" ]; then
    jq -c '[.msgs[]? | (.message_id // .text // .kind // "?")]' \
      "$PENDING" 2>/dev/null | cksum | awk '{print $1"-"$2}'
  else
    echo "empty"
  fi
}
wake_throttled() {
  local sig=$1 last_sig last_at
  [ -f "$WAKE_STATE" ] || return 1
  last_sig=$(jq -r '.sig // ""' "$WAKE_STATE" 2>/dev/null || echo "")
  last_at=$(jq -r '.at // 0' "$WAKE_STATE" 2>/dev/null || echo 0)
  case "$last_at" in ''|*[!0-9]*) last_at=0 ;; esac
  [ "$last_sig" = "$sig" ] && [ $((NOW - last_at)) -lt 120 ]
}
record_wake() {
  local tmp="$WAKE_STATE.tmp.$$"
  if jq -cn --arg sig "$1" --argjson at "$NOW" \
       '{sig:$sig, at:$at}' > "$tmp" 2>/dev/null; then
    mv "$tmp" "$WAKE_STATE" 2>/dev/null || rm -f "$tmp"
  else
    rm -f "$tmp"
  fi
}
# 热态守候判定 (原定义在下方, 提前供 wake-check 路径共用):
# warm 心跳新鲜 (<=45s) 且未过总上限 = 已有 worker 在盯队列。
warm_alive() {
  local warm="$STATE_DIR/ilink-warm.json" hb until_n
  [ -f "$warm" ] || return 1
  hb=$(jq -r '.heartbeat // 0' "$warm" 2>/dev/null || echo 0)
  until_n=$(jq -r '.until // 0' "$warm" 2>/dev/null || echo 0)
  case "$hb" in ''|*[!0-9]*) return 1 ;; esac
  case "$until_n" in ''|*[!0-9]*) return 1 ;; esac
  [ $((NOW - hb)) -le 45 ] && [ "$until_n" -gt "$NOW" ]
}
# wake pending 批次: $1=条数 $2=extra JSON 片段 (如 ',"token_expired":true')
# $3=force 时绕过 warm 与节流 (告警/恢复信息不能被吞)。
maybe_wake_pending() {
  local cnt=$1 extra=${2:-} force=${3:-0} sig
  if [ "$force" != "1" ] && warm_alive; then
    log "warm worker on duty, $cnt pending left to it"
    silent "warm worker on duty"
    exit 0
  fi
  sig=$(pending_sig)
  if [ "$force" != "1" ] && wake_throttled "$sig"; then
    silent "pending wake throttled"
    exit 0
  fi
  record_wake "$sig"
  wake "pending_wechat_messages" \
    "{\"count\":$cnt,\"pending_file\":\"$PENDING\"$extra}"
  exit 0
}
# 卡死批次回收（daemon 轮次与 hook wake-check 共用，自包含实现：
# wake-check 路径执行时下方 log_line/queue_count/aset 尚未定义）。
# 阈值 240s：契约要求 worker 每 ~60s touch 续租，240s 无 touch
# 基本可判死；再降会误回收单次长生成/长工具调用中无法 touch 的
# 活 worker（发送账本只兜得住重复发送，兜不住重复副作用）。
# 用 ctime 而非 mtime：mv 认领保留消息落盘的 mtime、刷新 ctime，
# touch 续租同样刷新 ctime。pending 已有更新批次时旧批次合并到
# 队首，绝不覆盖。两条路径可能并发回收，ilink-recycle.lock
# 串行化整段读-改-写，锁内复查 ctime 防重复回收/误回收刚续租者。
recycle_stale_processing() {
  local proc="$STATE_DIR/ilink-processing.json"
  local pend="$STATE_DIR/ilink-pending.json"
  [ -f "$proc" ] || return 0
  local stale_secs=${ILINK_PROCESSING_STALE_SECS:-240}
  case "$stale_secs" in ''|*[!0-9]*) stale_secs=240 ;; esac
  local now_s ctime
  now_s=$(date +%s)
  ctime=$(stat -c %Z "$proc" 2>/dev/null || echo 0)
  case "$ctime" in ''|*[!0-9]*) ctime=0 ;; esac
  [ $((now_s - ctime)) -ge "$stale_secs" ] || return 0
  exec 7>"$STATE_DIR/ilink-recycle.lock"
  if ! flock -w 2 7; then
    exec 7>&-
    return 0
  fi
  if [ -f "$proc" ]; then
    now_s=$(date +%s)
    ctime=$(stat -c %Z "$proc" 2>/dev/null || echo 0)
    case "$ctime" in ''|*[!0-9]*) ctime=0 ;; esac
    if [ $((now_s - ctime)) -ge "$stale_secs" ]; then
      # 死亡监视两段式 (2026-12-22 可靠性优化): 回收前先核查真实
      # 活动信号。租约心跳新鲜 (worker 续租 ilink-processing-lease.json,
      # <=90s) = 慢但活着, 不回收; 无租约时首次 stale 只记警告标记,
      # 宽限期 (默认 60s) 内 ctime 有变化 (touch 续租) 即撤销, 宽限
      # 期满仍 stale 才回收。stale_secs<60 (测试) 时跳过宽限直回收。
      local lease="$STATE_DIR/ilink-processing-lease.json" lease_hb=0
      if [ -f "$lease" ]; then
        lease_hb=$(jq -r '.heartbeat // 0' "$lease" 2>/dev/null || echo 0)
        case "$lease_hb" in ''|*[!0-9]*) lease_hb=0 ;; esac
      fi
      if [ "$lease_hb" -gt 0 ] && [ $((now_s - lease_hb)) -le 90 ]; then
        log "processing stale by ctime but lease heartbeat fresh, not recycling"
        flock -u 7; exec 7>&-; return 0
      fi
      local grace=${ILINK_RECYCLE_GRACE_SECS:-60}
      case "$grace" in ''|*[!0-9]*) grace=60 ;; esac
      if [ "$stale_secs" -ge 60 ] && [ "$grace" -gt 0 ]; then
        local warn="$STATE_DIR/ilink-recycle-warned.json" warn_at=0 warn_ctime=0
        if [ -f "$warn" ]; then
          warn_at=$(jq -r '.at // 0' "$warn" 2>/dev/null || echo 0)
          warn_ctime=$(jq -r '.ctime // 0' "$warn" 2>/dev/null || echo 0)
          case "$warn_at" in ''|*[!0-9]*) warn_at=0 ;; esac
          case "$warn_ctime" in ''|*[!0-9]*) warn_ctime=0 ;; esac
        fi
        if [ "$warn_ctime" != "$ctime" ]; then
          # 首次 stale (或 ctime 已变化=有续租): 记警告, 本轮不回收。
          printf '{"at":%s,"ctime":%s}' "$now_s" "$ctime" > "$warn.tmp.$$" \
            && mv "$warn.tmp.$$" "$warn" 2>/dev/null || rm -f "$warn.tmp.$$"
          log "processing stale, recycle warning recorded (grace ${grace}s)"
          flock -u 7; exec 7>&-; return 0
        fi
        if [ $((now_s - warn_at)) -lt "$grace" ]; then
          flock -u 7; exec 7>&-; return 0
        fi
        rm -f "$warn"
      fi
      # pending 损坏先隔离保留现场，再回收，绝不直接覆盖。
      if [ -s "$pend" ] && ! jq -e 'type == "object" and (.msgs | type == "array")' "$pend" >/dev/null 2>&1; then
        local iso="$pend.corrupt-$(date +%s)-$$"
        if mv "$pend" "$iso" 2>/dev/null; then
          log "PENDING_CORRUPT: quarantined $pend as $iso"
          if [ "${HATCH_HOOK_DRY_RUN:-0}" != "1" ]; then
            echo "[$(date '+%Y-%m-%d %H:%M:%S')] PENDING_CORRUPT: $pend unparseable, quarantined as $iso" >> "$BRIDGE/poll.log"
          fi
        fi
      fi
      local pend_n=0
      if [ -s "$pend" ]; then
        pend_n=$(jq '[.msgs[]?] | length' "$pend" 2>/dev/null || echo 0)
      fi
      if [ "${pend_n:-0}" -eq 0 ] 2>/dev/null; then
        mv "$proc" "$pend" 2>/dev/null || true
      else
        local merge_tmp="$pend.merge.$$"
        # 上游 v1.3.4 借鉴项1（已选定）：回收合并按 message_id
        # 去重（保留首次出现；无 id 的条目无法去重、全部保留），
        # 防同一消息在 processing 与 pending 各一份时重复回复。
        if jq -s '{msgs: (reduce (.[0].msgs + .[1].msgs)[] as $m
          ({seen: {}, out: []};
           if ($m.message_id // null) == null then .out += [$m]
           elif .seen[($m.message_id | tostring)] then .
           else .seen[($m.message_id | tostring)] = true
                | .out += [$m] end) | .out)}' \
          "$proc" "$pend" > "$merge_tmp" 2>/dev/null; then
          mv "$merge_tmp" "$pend"
          rm -f "$proc"
        else
          rm -f "$merge_tmp"
        fi
      fi
      if [ ! -f "$proc" ]; then
        RECYCLED_THIS_ROUND=1
        # 回收后立即重排: 清 wake 节流, 不让同一签名 120s 节流把
        # 新 worker 挡住 (2026-12-18 积压 58 分钟: 回收触发了 7 次,
        # 但 wake-check 路径不带 stuck_alert 且受节流, 升级信号丢失)。
        rm -f "$STATE_DIR/ilink-wake-state.json"
        log "recovered stale processing file to pending"
        if [ "${HATCH_HOOK_DRY_RUN:-0}" != "1" ]; then
          echo "[$(date '+%Y-%m-%d %H:%M:%S')] recovered stale processing file to pending (stale >= ${stale_secs}s)" >> "$BRIDGE/poll.log"
          # stuck 起点只记第一次，积压满 10 分钟随 wake 带 stuck_alert。
          local alert="$BRIDGE/alert-state.json" stuck_since=0
          if [ -f "$alert" ]; then
            stuck_since=$(jq -r '.stuck_since // 0' "$alert" 2>/dev/null || echo 0)
          fi
          case "$stuck_since" in ''|*[!0-9]*) stuck_since=0 ;; esac
          # 回收计数: 同一批反复回收 = worker 反复认领后死/不续租,
          # wake-check 路径据此带 stuck_alert 升级 (见下方)。
          local atmp="$alert.tmp.$$"
          if [ -f "$alert" ]; then
            jq --argjson v $((now_s - stale_secs)) \
              '.stuck_since = (if (.stuck_since // 0) > 0 then .stuck_since else $v end)
               | .recycle_count = ((.recycle_count // 0) + 1)' \
              "$alert" > "$atmp" 2>/dev/null || echo '{}' > "$atmp"
          else
            jq -n --argjson v $((now_s - stale_secs)) \
              '{"stuck_since": $v, "recycle_count": 1}' > "$atmp" 2>/dev/null || echo '{}' > "$atmp"
          fi
          mv "$atmp" "$alert" 2>/dev/null || rm -f "$atmp"
        fi
      fi
    fi
  fi
  flock -u 7
  exec 7>&-
  return 0
}
# daemon 自愈：$1=心跳过期阈值秒。只在 daemon 模式已建立（心跳
# 文件存在）时动手，纯 hook 部署不被擅自装上 daemon。恢复动作
# 后台跑（关锁 fd 防继承 flock），本轮 hook 照常兜底轮询/wake，
# 消息不因恢复动作延迟。节流标记先落盘，失败也计入节流。
maybe_heal_daemon() {
  local stale_limit=$1
  [ "${HATCH_HOOK_DRY_RUN:-0}" = "1" ] && return 0
  [ "${ILINK_DAEMON_SELF_HEAL:-1}" = "0" ] && return 0
  [ -f "$STATE_DIR/ilink-watchdog-off" ] && return 0
  local hb="$STATE_DIR/ilink-daemon-heartbeat"
  [ -f "$hb" ] || return 0
  command -v systemctl >/dev/null 2>&1 || return 0
  local now_s hb_mtime
  now_s=$(date +%s)
  hb_mtime=$(stat -c %Y "$hb" 2>/dev/null || echo 0)
  case "$hb_mtime" in ''|*[!0-9]*) hb_mtime=0 ;; esac
  [ $((now_s - hb_mtime)) -ge "$stale_limit" ] || return 0
  local throttle=${ILINK_DAEMON_HEAL_THROTTLE_SECS:-300}
  case "$throttle" in ''|*[!0-9]*) throttle=300 ;; esac
  local marker="$STATE_DIR/ilink-daemon-heal-attempt"
  if [ -f "$marker" ]; then
    local m_mtime
    m_mtime=$(stat -c %Y "$marker" 2>/dev/null || echo 0)
    case "$m_mtime" in ''|*[!0-9]*) m_mtime=0 ;; esac
    [ $((now_s - m_mtime)) -lt "$throttle" ] && return 0
  fi
  touch "$marker"
  local unit_path=${ILINK_UNIT_PATH:-/etc/systemd/system/wechat-ilink-daemon.service}
  local unit_src=${ILINK_DAEMON_UNIT_SRC:-}
  if [ -z "$unit_src" ]; then
    local client=${ILINK_CLIENT:-$BRIDGE/ilink.py}
    unit_src="$(dirname "$client")/deploy/wechat-ilink-daemon.service"
  fi
  local svc=${ILINK_DAEMON_SERVICE:-wechat-ilink-daemon.service}
  log "daemon heartbeat stale $((now_s - hb_mtime))s, self-heal restart $svc"
  ( exec 9>&- 8>&- 7>&-
    {
      echo "[$(date '+%Y-%m-%d %H:%M:%S')] DAEMON_SELF_HEAL: heartbeat stale $((now_s - hb_mtime))s, restoring $svc"
      restored=0
      if [ ! -f "$unit_path" ] && [ -f "$unit_src" ]; then
        if cp "$unit_src" "$unit_path"; then
          restored=1
          echo "[$(date '+%Y-%m-%d %H:%M:%S')] DAEMON_SELF_HEAL: unit restored from canonical $unit_src"
        fi
      fi
      # 零 token 看门狗/dispatch 定时器同理：环境替换丢 unit 后定时器
      # 自己跑不起来，必须由 hook 这条常驻触发链顺手恢复并拉起，
      # 否则看门狗与维护分发会静默停摆（2026-12-20 agent cron 停用后补）。
      for u in ilink-dispatch.service ilink-dispatch.timer ilink-watchdog.service ilink-watchdog.timer; do
        if [ ! -f "/etc/systemd/system/$u" ] && [ -f "$BRIDGE/$u" ]; then
          if cp "$BRIDGE/$u" "/etc/systemd/system/$u"; then
            restored=1
            echo "[$(date '+%Y-%m-%d %H:%M:%S')] DAEMON_SELF_HEAL: timer unit restored $u"
          fi
        fi
      done
      # 只有真恢复了 unit 文件才需要 daemon-reload + enable；daemon
      # 假死挂住（unit 都在）时直接 reset-failed + restart 即可，
      # 无谓 reload/enable 只会搅动 systemd 且掩盖恢复动作的真实范围。
      if [ "$restored" = "1" ]; then
        timeout 10 systemctl daemon-reload
        timeout 10 systemctl enable --now ilink-dispatch.timer ilink-watchdog.timer
        timeout 10 systemctl enable "$svc"
      fi
      timeout 10 systemctl reset-failed "$svc"
      timeout 20 systemctl restart "$svc"
      echo "[$(date '+%Y-%m-%d %H:%M:%S')] DAEMON_SELF_HEAL: restart issued rc=$?"
    } >> "$BRIDGE/poll.log" 2>&1
  ) &
  return 0
}
# 单实例锁：用 fd 持有 flock 到脚本结束（不要用 flock 命令包裹子命令，
# 那样会漏掉段落）。拿不到锁 = 已有实例在跑，安静退出即可，不是错误。
if [ "${ILINK_DRIVER_LOCK_HELD:-0}" != "1" ]; then
  exec 9>"$STATE_DIR/ilink-watch.lock"
  if ! flock -n 9; then
    silent "another round in progress"
    exit 0
  fi
fi
# 共享驱动锁（daemon/hook 二选一落到锁上，不只靠文档）：
# daemon 常驻时会一直持有 $STATE_DIR/ilink-driver.lock；本脚本每轮
# 尝试非阻塞拿同一把锁，拿不到 = daemon 在跑，本轮安静退出，不
# touch 心跳、不 poll、不 wake。反过来，daemon 启动时会先看
# ilink-heartbeat 是否新鲜（本脚本每轮都 touch），新鲜就拒绝启动，
# 所以先跑起来的驱动赢，后到的安静让路。两把锁分工不同：
# ilink-watch.lock 防 hook 自己重叠，ilink-driver.lock 防 hook 与
# daemon 互抢。注意顺序：驱动锁检查必须在 touch 心跳之前，否则
# 一个被 daemon 挡住的 hook 轮次也会刷新心跳，误导 daemon 以为
# hook 还活着。
if [ "${ILINK_DRIVER_LOCK_HELD:-0}" != "1" ]; then
  exec 8>"$STATE_DIR/ilink-driver.lock"
  if ! flock -n 8; then
    # Daemon is the resident driver: this hook round only wake-checks.
    # Touch the wake-check heartbeat first: health/watchdog use it to
    # prove daemon wakes can actually reach a worker.
    touch "$STATE_DIR/ilink-hook-wake-check-heartbeat"
    # 卡死回收快路径：不等 daemon 下一轮长轮询结束，hook 每 ~5s
    # 检查一次，回收后下面的 pending wake 立即重排新 worker。
    recycle_stale_processing
    # 心跳过期满 300s 却仍占驱动锁 = daemon 挂死（正常轮次心跳
    # 每 <=30s 刷新、退避睡眠也续心跳，300s 不可能是活 daemon）：
    # 后台 restart 拉起，节流防重启循环。
    maybe_heal_daemon "${ILINK_DAEMON_HEAL_STALE_SECS_HELD:-300}"
    pend_n=0
    if [ -s "$STATE_DIR/ilink-pending.json" ]; then
      pend_n=$(jq '[.msgs[]?] | length' "$STATE_DIR/ilink-pending.json" 2>/dev/null || echo 0)
    fi
    # typing 续亮: 入队时点亮一次后, 冷启动 73-88s 期间指示会熄,
    # 用户看到的是「没反应」。wake-check 每 ~5s 一轮, 只要还有
    # pending/processing 就异步续点 (cmd_typing 内部 >=10s 限频,
    # 只点主人), worker 不必再花工具轮次刷新 typing。队列排空即停。
    if [ "${HATCH_HOOK_DRY_RUN:-0}" != "1" ]; then
      typing_sender=""
      for qf in "$STATE_DIR/ilink-pending.json" \
                "$STATE_DIR/ilink-processing.json"; do
        if [ -s "$qf" ]; then
          typing_sender=$(jq -r '.msgs[0].from_user_id // empty' \
                          "$qf" 2>/dev/null || true)
          [ -n "$typing_sender" ] && break
        fi
      done
      if [ -n "$typing_sender" ]; then
        typing_owner=$(jq -r '.owner_id // empty' \
                       "$BRIDGE/owner.json" 2>/dev/null || true)
        if [ -n "$typing_owner" ] && [ "$typing_sender" = "$typing_owner" ]; then
          (exec 9>&- 8>&-; python3 "${ILINK_CLIENT:-$BRIDGE/ilink.py}" \
             typing "$typing_sender" start >/dev/null 2>&1 &) || true
        fi
      fi
    fi
    # Consume per-kind wake-requests (alerts first, then messages).
    # Expired requests (>24h) and message requests whose batch was
    # already claimed (pending empty) are dropped, never woken stale.
    for req in "$STATE_DIR"/ilink-wake-request-token_expired.json \
               "$STATE_DIR"/ilink-wake-request-poll_failing.json \
               "$STATE_DIR"/ilink-wake-request-recovered.json \
               "$STATE_DIR"/ilink-wake-request-*.json \
               "$STATE_DIR"/ilink-wake-request.json; do
      [ -s "$req" ] || continue
      if ! jq -e 'type == "object" and (.reason | type == "string")' "$req" >/dev/null 2>&1; then
        rm -f "$req"
        continue
      fi
      req_reason=$(jq -r '.reason' "$req")
      req_at=$(jq -r '.at // 0' "$req" 2>/dev/null || echo 0)
      case "$req_at" in ''|*[!0-9]*) req_at=0 ;; esac
      if [ "$req_at" -gt 0 ] && [ $((NOW - req_at)) -gt 86400 ]; then
        rm -f "$req"
        continue
      fi
      case "$req_reason" in
        new_wechat_messages|pending_wechat_messages)
          if [ "${pend_n:-0}" -eq 0 ] 2>/dev/null; then
            rm -f "$req"
            continue
          fi
          ;;
      esac
      req_payload=$(jq -c '.payload // {}' "$req")
      rm -f "$req"
      wake "$req_reason" "$req_payload"
      exit 0
    done
    if [ "${pend_n:-0}" -gt 0 ] 2>/dev/null; then
      if [ "${RECYCLED_THIS_ROUND:-0}" = "1" ]; then
        # 本轮刚回收卡死批次: 绕过节流立即重排; 回收 >=2 次或
        # 积压 >=10 分钟带 stuck_alert 升级 (此前 wake-check 路径
        # 从不带, daemon 轮次的 stuck_extra 在 daemon 驱动时不跑,
        # 积压 58 分钟无人升级)。
        rc_n=0 stuck_since_w=0 extra_w=""
        if [ -f "$BRIDGE/alert-state.json" ]; then
          rc_n=$(jq -r '.recycle_count // 0' "$BRIDGE/alert-state.json" 2>/dev/null || echo 0)
          stuck_since_w=$(jq -r '.stuck_since // 0' "$BRIDGE/alert-state.json" 2>/dev/null || echo 0)
        fi
        case "$rc_n" in ''|*[!0-9]*) rc_n=0 ;; esac
        case "$stuck_since_w" in ''|*[!0-9]*) stuck_since_w=0 ;; esac
        if [ "$rc_n" -ge 2 ] || { [ "$stuck_since_w" -gt 0 ] && [ $((NOW - stuck_since_w)) -ge 600 ]; }; then
          extra_w=",\"stuck_alert\":true,\"recycle_count\":$rc_n,\"stuck_minutes\":$(( (NOW - stuck_since_w) / 60 ))"
        fi
        maybe_wake_pending "$pend_n" "$extra_w" 1
      fi
      maybe_wake_pending "$pend_n"
    fi
    silent "daemon driving, nothing pending"
    exit 0
  fi
  # 存活心跳：每轮都 touch，看门狗凭它判断 hook 是不是还在跑。
  # 拿不到锁的实例安静退出，不 touch。Daemon 轮次不 touch 本文件
  # （daemon 有自己的 ilink-daemon-heartbeat），否则会误导驱动门禁。
  touch "$STATE_DIR/ilink-heartbeat"
  # 拿到了驱动锁 = daemon 没在跑，本轮 hook 兜底轮询。心跳过期
  # 满 120s（给 systemd RestartSec=5 的自重启留足余量，不与它
  # 打架）就后台恢复 unit+restart，daemon 回来后凭 TAKEOVER
  # 排队等本轮锁释放接管；兜底轮询期间消息照常流动。
  maybe_heal_daemon "${ILINK_DAEMON_HEAL_STALE_SECS:-120}"
fi
PENDING=$STATE_DIR/ilink-pending.json
PROC=$STATE_DIR/ilink-processing.json
WARM=$STATE_DIR/ilink-warm.json
COMMIT_PENDING=$STATE_DIR/ilink-commit-pending.json
RESCAN=$BRIDGE/rescan_notified
POLLLOG=$BRIDGE/poll.log
ALERT=$BRIDGE/alert-state.json
DRY=${HATCH_HOOK_DRY_RUN:-0}
NOW=$(date +%s)

now() { date '+%Y-%m-%d %H:%M:%S'; }

# 带时间戳的一行日志进 poll.log（脚本平时落痕的地方；dry-run 不写）
log_line() {
  [ "$DRY" = "1" ] && return 0
  echo "[$(now)] $1" >> "$POLLLOG"
  trim_poll_log
}

# poll.log 上限：health 只读最后一行，但脚本只追加从不截断，文件会
# 无限增长。每次写日志后只保留最近 500 行（安静轮次不写日志，所以
# 截断本身很廉价；单实例锁保证截断时没有别的实例在写）。
trim_poll_log() {
  [ "$DRY" = "1" ] && return 0
  [ -f "$POLLLOG" ] || return 0
  local n
  n=$(wc -l < "$POLLLOG" 2>/dev/null || echo 0)
  if [ "$n" -gt 500 ] 2>/dev/null; then
    tail -n 500 "$POLLLOG" > "$POLLLOG.trim.$$" && mv "$POLLLOG.trim.$$" "$POLLLOG"
  fi
}

# 队列文件三态计数：空/不存在 -> 0；合法队列（对象 + .msgs 数组）-> 条数；
# 损坏或结构不对 -> 立即隔离改名保留现场、日志打 PENDING_CORRUPT
# 标记、本轮按 0 处理。绝不把损坏文件当成空队列：当 0 条会被上层
# 覆盖（丢消息）或误判成"队列已空"而静默卡死。
queue_count() {
  local path=$1 n iso
  [ -s "$path" ] || { echo 0; return; }
  # Strict shape check, not just "parses as JSON": a file like
  # {"msgs": "invalid"} parses fine but is not a queue. Counting it
  # as 0 used to send the script down the silent "pending file empty"
  # branch forever (the pending branch never reaches poll), a quiet
  # total stall. Anything misshapen quarantines like corrupt input.
  if ! jq -e 'type == "object" and (.msgs | type == "array")' "$path" >/dev/null 2>&1; then
    # $$ in the name: two quarantines in the same second must not
    # clobber each other (epoch seconds alone collide).
    iso="$path.corrupt-$(date +%s)-$$"
    if mv "$path" "$iso" 2>/dev/null; then
      log_line "PENDING_CORRUPT: $path unparseable, quarantined as $iso"
      log "PENDING_CORRUPT: quarantined $path as $iso"
    fi
    echo 0
    return
  fi
  n=$(jq '[.msgs[]?] | length' "$path" 2>/dev/null || echo 0)
  echo "${n:-0}"
}

# commit 待提交账本补交：上一轮 commit 失败时 payload 留在
# ilink-commit-pending.json。本轮 poll 之前先补交：成功删账本、继续；
# 失败打 COMMIT_RETRY_FAILED 并返回非 0，本轮跳过 poll（旧批次未提交
# 前拉新批次会交叠）。账本本身损坏则隔离丢弃并明确打标记——payload
# 丢了游标就停在原地，下轮 poll 会把这批消息原样重拉，不丢消息。
flush_commit_pending() {
  [ -f "$COMMIT_PENDING" ] || return 0
  [ "$DRY" = "1" ] && return 0
  local payload iso
  if ! jq -e 'type == "object"' "$COMMIT_PENDING" >/dev/null 2>&1; then
    iso="$COMMIT_PENDING.corrupt-$(date +%s)"
    mv "$COMMIT_PENDING" "$iso" 2>/dev/null || rm -f "$COMMIT_PENDING"
    log_line "COMMIT_PENDING_CORRUPT: $COMMIT_PENDING unparseable, quarantined as $iso; its batch will be re-fetched"
    log "COMMIT_PENDING_CORRUPT: quarantined $COMMIT_PENDING as $iso"
    return 0
  fi
  payload=$(jq -c '.' "$COMMIT_PENDING")
  if printf '%s' "$payload" | python3 "${ILINK_CLIENT:-$BRIDGE/ilink.py}" commit >/dev/null 2>&1; then
    rm -f "$COMMIT_PENDING"
    log "retried pending commit OK"
    return 0
  fi
  log_line "COMMIT_RETRY_FAILED: $COMMIT_PENDING still uncommitted, poll skipped this round"
  log "commit retry failed, poll skipped this round"
  return 1
}

# warm_alive 定义见文件前部 (wake-check 与主轮次共用)

# 告警状态读写（jq，原子写；dry-run 不写状态，保持纯净）
astate() { jq -r ".$1 // 0" "$ALERT" 2>/dev/null || echo 0; }
aset() {
  [ "$DRY" = "1" ] && return 0
  local tmp="$ALERT.tmp.$$"
  if [ -f "$ALERT" ]; then
    jq --argjson v "$2" ".$1 = \$v" "$ALERT" > "$tmp" 2>/dev/null || echo '{}' > "$tmp"
  else
    jq -n --argjson v "$2" "{\"$1\": \$v}" > "$tmp" 2>/dev/null || echo '{}' > "$tmp"
  fi
  mv "$tmp" "$ALERT" 2>/dev/null || true
}

# 更新提醒：每小时最多跑一次 version-check --notify（后台跑，不阻塞
# 消息处理；未订阅时它只打印 NO_SUBSCRIBERS，不发任何消息）
vc_last=$(astate vc_last)
case "$vc_last" in ''|*[!0-9]*) vc_last=0 ;; esac
if [ "$vc_last" -eq 0 ] || [ $((NOW - vc_last)) -ge 3600 ]; then
  aset vc_last "$NOW"
  if [ "$DRY" != "1" ]; then
    (exec 9>&- 8>&-; python3 "${ILINK_CLIENT:-$BRIDGE/ilink.py}" version-check --notify >/dev/null 2>&1 &) || true
  else
    silent "dry-run: would run version-check --notify"
  fi
fi

# 崩溃恢复：上一个 worker 超过阈值没处理完，把消息退回 pending。
# 实现见文件前部 recycle_stale_processing（与 hook wake-check 快
# 路径共用、回收锁串行化；ctime 判定与 240s 阈值理由也在那里）。
# 先 queue_count 隔离损坏 pending，再回收。
pending_msgs=$(queue_count "$PENDING")
recycle_stale_processing
pending_msgs=$(queue_count "$PENDING")

# pending 非空不再堵 poll: 旧批次没被 worker 吃完时, 新消息/审批
# 回复/echo 仍要继续拉取并安全合并入队, 否则一条卡住的批次能把
# 审批数字回复堵到回收为止。合并按 (message_id,kind,text,file_name)
# 出现次数去重 (多 item 同 message_id 不误删, 重拉同批次不重复),
# processing 中的批次只参与去重计数、绝不被覆盖。
pending_msgs=$(queue_count "$PENDING")

# 卡住告警片段: 积压 >=10 分钟且距上次告警 >=1 小时时随 wake 带出
stuck_extra() {
  local stuck_since stuck_last
  stuck_since=$(astate stuck_since)
  stuck_last=$(astate stuck_last)
  case "$stuck_since" in ''|*[!0-9]*) stuck_since=0 ;; esac
  case "$stuck_last" in ''|*[!0-9]*) stuck_last=0 ;; esac
  if [ "$stuck_since" -gt 0 ] && [ $((NOW - stuck_since)) -ge 600 ] \
     && [ $((NOW - stuck_last)) -ge 3600 ]; then
    aset stuck_last "$NOW"
    echo ",\"stuck_alert\":true,\"stuck_minutes\":$(( (NOW - stuck_since) / 60 ))"
  fi
}

# typing 异步点亮: 同步调用曾堵住 commit/wake 且每轮刷新; 现在
# 后台发、cmd_typing 内部再按用户限频 >=10s。只点主人。
typing_async() {
  local sender=$1 owner
  [ -n "$sender" ] || return 0
  owner=$(jq -r '.owner_id // empty' "$BRIDGE/owner.json" 2>/dev/null || true)
  if [ -n "$owner" ] && [ "$sender" = "$owner" ] && [ "$DRY" != "1" ]; then
    # Close lock fds in the subshell: a background child inheriting
    # flock fd 9/8 would block the next round ("another in progress").
    (exec 9>&- 8>&-; python3 "${ILINK_CLIENT:-$BRIDGE/ilink.py}" \
       typing "$sender" start >/dev/null 2>&1 &) || true
  fi
}

# 指令层快速路径 (2026-12-18 延迟量化后落地): 单条 状态/帮助/暂停/
# 恢复/审批数字 等终局指令由 bridge_state.py fastpath 在入队轮次内
# 直接答复 (~1-3s), 不再为一句「状态」冷启动 agent worker
# (实测冷 73-88s / warm 11-37s)。资格判定/认领/发送/失败回滚全在
# bridge_state.py 内 (先窥探后认领, 不合格批次零触碰, 不与 warm
# worker 抢认领; 同 --key 幂等防双发)。本函数只负责调用与记账:
# 返回 0 = 已直答 (调用方 silent, 不 wake); 非 0 = 照常 wake 流程。
# bridge_state.py 不存在 (旧部署/测试假桥) 或 ILINK_FASTPATH=0 时
# 直接跳过。审批决定会另落 approval_decided wake-request, 由
# wake-check 路径唤醒 worker 向主代理报告, 执行仍以审批文件为准。
try_fastpath() {
  [ "${ILINK_FASTPATH:-1}" = "0" ] && return 1
  [ "$DRY" = "1" ] && return 1
  local client=${ILINK_CLIENT:-$BRIDGE/ilink.py}
  local bs="$(dirname "$client")/bridge_state.py"
  [ -f "$bs" ] || return 1
  local t0 out handled action
  t0=$(date +%s)
  out=$(ILINK_DATA_DIR="$BRIDGE" ILINK_CLIENT="$client" \
        timeout 40 python3 "$bs" fastpath "$PENDING" 2>/dev/null || true)
  handled=$(printf '%s' "$out" | jq -r '.handled // false' 2>/dev/null || echo false)
  [ "$handled" = "true" ] || return 1
  action=$(printf '%s' "$out" | jq -r '.action // "?"' 2>/dev/null || echo "?")
  log_line "FASTPATH: $action answered directly in $(( $(date +%s) - t0 ))s (no worker wake)"
  log "fastpath $action answered directly"
  return 0
}

if ! flush_commit_pending; then
  # 上一轮 commit 还没补交成功: 本轮不 poll (避免新旧批次交叠),
  # 但已有 pending 照常 wake, 不让 worker 干等。
  if [ "${pending_msgs:-0}" -gt 0 ] 2>/dev/null; then
    maybe_wake_pending "$pending_msgs" \
      ",\"commit_retry_pending\":true$(stuck_extra)"
  fi
  silent "commit retry pending, poll skipped"
  exit 0
fi

# 长轮询一轮 (服务端 hold 最多 35s)。timeout 180 封顶: poll 2 次
# 尝试 x40s + 媒体批次预算 60s, 病态批次也拖不住队列。
out=$(timeout 180 python3 "${ILINK_CLIENT:-$BRIDGE/ilink.py}" poll 2>/dev/null || true)

if [[ "$out" == TOKEN_STALE* ]]; then
  # -14 退避窗口内: token 可能自愈, 不要求重扫; daemon 按信号退避。
  # 但持续满 10 分钟还不自愈, 提前预警一次 (准备重扫), 不等满 1 小时
  # 变 TOKEN_EXPIRED 才让主人知道——预警只 wake 主聊天, 不发微信。
  stale_since=$(astate stale_since)
  stale_warned=$(astate stale_warned)
  case "$stale_since" in ''|*[!0-9]*) stale_since=0 ;; esac
  case "$stale_warned" in ''|*[!0-9]*) stale_warned=0 ;; esac
  if [ "$stale_since" -eq 0 ]; then
    stale_since=$NOW
    aset stale_since "$NOW"
    aset stale_warned 0
    stale_warned=0
  fi
  stale_mins=$(( (NOW - stale_since) / 60 ))
  if [ "$stale_mins" -ge 10 ] && [ "$stale_warned" -eq 0 ]; then
    aset stale_warned 1
    if [ "${pending_msgs:-0}" -gt 0 ] 2>/dev/null; then
      maybe_wake_pending "$pending_msgs" \
        ",\"token_stale_warn\":true,\"token_stale_minutes\":$stale_mins" 1
    elif [ "$DRY" = "1" ]; then
      silent "dry-run: would wake token_stale_warn"
    else
      wake "token_stale_warn" \
        "{\"minutes\":$stale_mins,\"action\":\"prepare_rescan_if_persists\",\"fallback\":\"main_chat\"}"
    fi
  fi
  if [ "${pending_msgs:-0}" -gt 0 ] 2>/dev/null; then
    maybe_wake_pending "$pending_msgs" ",\"token_stale\":true$(stuck_extra)"
  fi
  silent "token stale, backoff in progress"
elif [[ "$out" == NO_TOKEN* ]] || [[ "$out" == TOKEN_EXPIRED* ]]; then
  aset stale_since 0
  aset stale_warned 0
  exp_since=$(astate exp_since)
  exp_last=$(astate exp_last)
  case "$exp_since" in ''|*[!0-9]*) exp_since=0 ;; esac
  case "$exp_last" in ''|*[!0-9]*) exp_last=0 ;; esac
  if [ "$exp_since" -eq 0 ]; then
    aset exp_since "$NOW"
    aset exp_last "$NOW"
    if [ "$DRY" = "1" ] && [ "${pending_msgs:-0}" -eq 0 ] 2>/dev/null; then
      silent "dry-run: would set expiry state and wake token_expired"
    elif [ "${pending_msgs:-0}" -gt 0 ] 2>/dev/null; then
      [ "$DRY" != "1" ] && touch "$RESCAN"
      maybe_wake_pending "$pending_msgs" ",\"token_expired\":true" 1
    else
      touch "$RESCAN"
      wake "token_expired" "{\"action\":\"rescan_qr\",\"fallback\":\"main_chat\"}"
    fi
  elif [ $((NOW - exp_last)) -ge 3600 ]; then
    aset exp_last "$NOW"
    if [ "$DRY" = "1" ] && [ "${pending_msgs:-0}" -eq 0 ] 2>/dev/null; then
      silent "dry-run: would repeat token_expired alert"
    elif [ "${pending_msgs:-0}" -gt 0 ] 2>/dev/null; then
      maybe_wake_pending "$pending_msgs" \
        ",\"token_expired\":true,\"repeat\":true,\"hours\":$(( (NOW - exp_since) / 3600 ))" 1
    else
      wake "token_expired" \
        "{\"repeat\":true,\"hours\":$(( (NOW - exp_since) / 3600 )),\"action\":\"rescan_qr\",\"fallback\":\"main_chat\"}"
    fi
  else
    if [ "${pending_msgs:-0}" -gt 0 ] 2>/dev/null; then
      maybe_wake_pending "$pending_msgs" ",\"token_expired\":true$(stuck_extra)"
    fi
    silent "token expired, repeat alert throttled"
  fi
elif [[ "$out" == POLL_ERROR* ]] || ! printf '%s' "$out" | jq -e 'type == "object" and has("msgs")' >/dev/null 2>&1; then
  # POLL_ERROR, 或 poll 进程硬崩溃 (空输出/非法 JSON/缺 msgs)。
  if [ "$DRY" != "1" ]; then
    echo "[$(now)] $(printf '%s' "${out:-POLL_CRASH:empty-or-invalid-output}" | head -c 200)" >> "$POLLLOG"
    trim_poll_log
  fi
  err_since=$(astate err_since)
  case "$err_since" in ''|*[!0-9]*) err_since=0 ;; esac
  if [ "$err_since" -eq 0 ]; then
    aset err_since "$NOW"
    err_since=$NOW
  fi
  err_last=$(astate err_last)
  case "$err_last" in ''|*[!0-9]*) err_last=0 ;; esac
  err_dur=$((NOW - err_since))
  if [ "$err_dur" -ge 600 ] && { [ "$err_last" -eq 0 ] || [ $((NOW - err_last)) -ge 3600 ]; }; then
    aset err_last "$NOW"
    if [ "$DRY" = "1" ] && [ "${pending_msgs:-0}" -eq 0 ] 2>/dev/null; then
      silent "dry-run: would wake poll_failing"
    elif [ "${pending_msgs:-0}" -gt 0 ] 2>/dev/null; then
      maybe_wake_pending "$pending_msgs" \
        ",\"poll_failing\":true,\"minutes\":$((err_dur / 60))" 1
    else
      wake "poll_failing" "{\"minutes\":$((err_dur / 60))}"
    fi
  else
    if [ "${pending_msgs:-0}" -gt 0 ] 2>/dev/null; then
      maybe_wake_pending "$pending_msgs" "$(stuck_extra)"
    fi
    silent "poll error"
  fi
else
  # 轮询成功: 恢复记账 (曾告警过的异常恢复了要报平安)
  aset stale_since 0
  aset stale_warned 0
  recovered=""
  exp_since=$(astate exp_since)
  err_since=$(astate err_since)
  case "$exp_since" in ''|*[!0-9]*) exp_since=0 ;; esac
  case "$err_since" in ''|*[!0-9]*) err_since=0 ;; esac
  if [ "$exp_since" -gt 0 ]; then
    recovered="{\"kind\":\"token\",\"minutes\":$(( (NOW - exp_since) / 60 ))}"
    aset exp_since 0
    aset exp_last 0
    if [ "$DRY" != "1" ]; then rm -f "$RESCAN"; fi
  elif [ "$err_since" -gt 0 ]; then
    if [ "$(astate err_last)" -gt 0 ] 2>/dev/null; then
      recovered="{\"kind\":\"poll_error\",\"minutes\":$(( (NOW - err_since) / 60 ))}"
    fi
    aset err_since 0
    aset err_last 0
  fi
  # 卡住收尾: 队列排空且无人处理中才清 stuck 状态
  if [ "${pending_msgs:-0}" -eq 0 ] 2>/dev/null && [ ! -f "$PROC" ] \
     && [ "$(astate stuck_since)" -gt 0 ] 2>/dev/null; then
    aset stuck_since 0
    aset stuck_last 0
    aset recycle_count 0
  fi
  cnt=$(printf '%s' "$out" | jq '[.msgs[]?] | length' 2>/dev/null || echo 0)
  commit_json=$(printf '%s' "$out" | jq -c '.commit // empty' 2>/dev/null || true)
  # 提交本轮 poll: 只能在批次可靠落盘 (合并入队) 之后。payload 先
  # 原子落盘待提交账本再 commit、成功才删账本 (见 flush_commit_pending)。
  do_commit() {
    if [ "$DRY" != "1" ] && [ -n "$commit_json" ]; then
      local ctmp="$COMMIT_PENDING.tmp.$$"
      printf '%s' "$commit_json" > "$ctmp" && mv "$ctmp" "$COMMIT_PENDING"
      if printf '%s' "$commit_json" | python3 "${ILINK_CLIENT:-$BRIDGE/ilink.py}" commit >/dev/null 2>&1; then
        rm -f "$COMMIT_PENDING"
      else
        echo "[$(now)] COMMIT_FAILED: payload kept in $COMMIT_PENDING, retried next round" >> "$POLLLOG"
        trim_poll_log
      fi
    fi
  }
  added=0
  total_pending=${pending_msgs:-0}
  if [ "${cnt:-0}" -gt 0 ] 2>/dev/null; then
    if [ "$DRY" = "1" ]; then
      silent "dry-run: $cnt messages fetched, left uncommitted for live poll"
      exit 0
    fi
    # 合并入队 (去重见文件头注释): added = 真正新增条数
    existing_files=()
    [ -s "$PENDING" ] && existing_files+=("$PENDING")
    [ -s "$PROC" ] && existing_files+=("$PROC")
    if [ "${#existing_files[@]}" -gt 0 ]; then
      existing=$(jq -sc '[.[].msgs[]?]' "${existing_files[@]}" 2>/dev/null || echo '[]')
    else
      existing='[]'
    fi
    pend_existing='[]'
    if [ -s "$PENDING" ]; then
      pend_existing=$(jq -c '[.msgs[]?]' "$PENDING" 2>/dev/null || echo '[]')
    fi
    new_msgs=$(printf '%s' "$out" | jq -c '[.msgs[]?]')
    added_msgs=$(jq -cn --argjson existing "$existing" --argjson new "$new_msgs" '
      def key: if .message_id == null then null
               else [.message_id, .kind, (.text // ""), (.file_name // "")] end;
      reduce $new[] as $m
        ({counts: (reduce $existing[] as $e ({};
             if ($e | key) == null then .
             else .[($e | key | tojson)] =
                    ((.[($e | key | tojson)] // 0) + 1) end)),
          added: []};
         if ($m | key) == null then .added += [$m]
         elif (.counts[($m | key | tojson)] // 0) > 0
           then .counts[($m | key | tojson)] -= 1
         else .added += [$m] end)
      | .added')
    added=$(printf '%s' "$added_msgs" | jq 'length')
    if [ "${added:-0}" -gt 0 ] 2>/dev/null; then
      tmp="$PENDING.tmp.$$"
      # 合并时序显式标记 (2026-12-22): 无 processing = 回复未开始,
      # 新消息并入当前批次 (open); 有 processing = 回复已开始生成,
      # 本批排队下一轮 (queued_next), worker 不应再并入当前回复。
      if [ -f "$PROC" ]; then merge_state=queued_next; else merge_state=open; fi
      jq -cn --argjson old "$pend_existing" --argjson add "$added_msgs" \
        --arg ms "$merge_state" --argjson at "$NOW" \
        '{msgs: ($old + $add), merge_state: $ms, merged_at: $at}' > "$tmp"
      mv "$tmp" "$PENDING"
      log "received $added new messages (merged, pending was $pending_msgs)"
    else
      log "polled $cnt messages, all duplicates of queued/processing"
    fi
    total_pending=$(queue_count "$PENDING")
    do_commit
    sender=$(printf '%s' "$out" | jq -r '.msgs[0].from_user_id // empty' 2>/dev/null || true)
    typing_async "$sender"
    rec_extra=""
    if [ -n "$recovered" ]; then rec_extra=",\"recovered\":$recovered"; fi
    if [ "${added:-0}" -gt 0 ] 2>/dev/null && try_fastpath; then
      # 指令已直答, 不 wake worker; 恢复告警仍要报 (不能被直答吞掉)。
      if [ -n "$recovered" ]; then
        wake "recovered" "$recovered"
      else
        silent "fastpath answered command directly"
      fi
    elif [ "${added:-0}" -gt 0 ] 2>/dev/null; then
      if [ -z "$recovered" ] && warm_alive; then
        log "warm worker on duty, batch left to it"
        silent "warm worker on duty"
      else
        record_wake "$(pending_sig)"
        wake "new_wechat_messages" \
          "{\"count\":$total_pending,\"pending_file\":\"$PENDING\"$rec_extra}"
      fi
    elif [ "${total_pending:-0}" -gt 0 ] 2>/dev/null; then
      if [ -n "$recovered" ]; then
        maybe_wake_pending "$total_pending" "$rec_extra" 1
      else
        maybe_wake_pending "$total_pending" "$(stuck_extra)"
      fi
    elif [ -n "$recovered" ]; then
      wake "recovered" "$recovered"
    else
      silent "no new messages (duplicates only)"
    fi
  elif [ "${total_pending:-0}" -gt 0 ] 2>/dev/null; then
    # 无新消息但旧批次还在: commit 空批次推进游标, 再 wake pending
    do_commit
    if [ -n "$recovered" ]; then
      maybe_wake_pending "$total_pending" ",\"recovered\":$recovered" 1
    else
      maybe_wake_pending "$total_pending" "$(stuck_extra)"
    fi
  elif [ -n "$recovered" ]; then
    do_commit
    if [ "$DRY" != "1" ]; then
      wake "recovered" "$recovered"
    else
      silent "dry-run: would wake recovered"
    fi
  else
    do_commit
    silent "no new messages"
  fi
fi
