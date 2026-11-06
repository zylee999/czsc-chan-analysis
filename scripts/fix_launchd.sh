#!/bin/bash
# ============================================================================
# czsc 模拟盘：launchd 注册诊断与修复
#
# 背景（2026-10-15）
#   `launchctl bootout gui/501/com.czsc.paper-loop` 成功（服务优雅退出），
#   但随后的 `launchctl bootstrap` 报：
#       Bootstrap failed: 5: Input/output error
#   plist 本身经 plistlib/expat 严格校验是合法的，所以需要逐层排除：
#       ① launchd 的 gui 域本身能不能注册任务？（环境）
#       ② 换一个存放位置能不能注册？（位置）
#       ③ 去掉 XML 注释能不能注册？（注释）
#
# 结论（2026-10-27 复现并补全）
#   ① 是主因：域级故障。此时 bootstrap / load -w / submit 全部返回同一个
#      `Input/output error`，osascript 走用户 Aqua 会话、脱离沙箱执行也一样
#      ⇒ **只能重启（或注销重登）**，CLI 层无解。
#   ② ③ 均非原因（/tmp 副本与极简 plist 同样失败）。
#   ⚠️ 不要用 `launchctl bootout` 去「重载」这个服务 —— 它正是把域搞死的动作。
#      只改参数不换 plist 时，`kickstart -k` 就够（但它**不重读 plist**）。
#
# 用法
#   bash fix_launchd.sh
#
# 安全性
#   只操作 launchd 的 gui 域和 /tmp 下的临时文件。
#   **不碰 state 目录，不下任何交易单，不改动原 plist。**
#   探测用的临时 label 全部在退出时 bootout 清掉。
# ============================================================================
set -u

LABEL=com.czsc.paper-loop
PL="$HOME/Library/LaunchAgents/$LABEL.plist"
DOM="gui/$(id -u)"
PROBE=$(mktemp -d /tmp/czsc-launchd-probe.XXXXXX)

DOMAIN_OK=0
LOC_OK=0
COMMENT_OK=0
REAL_OK=0

ok()    { printf '  [OK]   %s\n' "$1"; }
bad()   { printf '  [FAIL] %s\n' "$1"; }
info()  { printf '         %s\n' "$1"; }
step()  { printf '\n== %s ==\n' "$1"; }

cleanup() {
    for L in com.czsc.probe.min com.czsc.probe.copy com.czsc.probe.nocomment; do
        launchctl bootout "$DOM/$L" >/dev/null 2>&1
    done
    rm -rf "$PROBE"
}
trap cleanup EXIT

printf 'czsc 模拟盘 launchd 诊断   %s\n' "$(date '+%Y-%m-%d %H:%M:%S')"
printf 'domain = %s\nplist  = %s\n' "$DOM" "$PL"

step "0. 前置检查"
[ -f "$PL" ] || { bad "plist 不存在：$PL"; exit 1; }
if /usr/bin/python3 -c "import plistlib,sys; plistlib.load(open(sys.argv[1],'rb'))" "$PL" 2>/dev/null; then
    ok "plist 严格可解析（plistlib/expat）"
else
    bad "plist 解析失败 —— 先修文件，后续步骤无意义"
    exit 1
fi
if launchctl print "$DOM/$LABEL" >/dev/null 2>&1; then
    ok "服务已加载，无需修复"
    launchctl print "$DOM/$LABEL" | grep -E 'state|pid|runs' | sed 's/^/         /'
    exit 0
fi
info "服务当前未加载"

step "1. 清除扩展属性（com.apple.provenance 等）"
if [ -n "$(xattr "$PL" 2>/dev/null)" ]; then
    info "原有：$(xattr "$PL" 2>/dev/null | tr '\n' ' ')"
    xattr -c "$PL" 2>/dev/null && ok "已清除" || bad "清除失败（不致命）"
else
    info "无扩展属性"
fi

step "2. 对照 A：极简 plist —— 判定 launchd 域本身是否可用"
cat > "$PROBE/min.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>com.czsc.probe.min</string>
<key>ProgramArguments</key><array><string>/bin/echo</string><string>hi</string></array>
</dict></plist>
PLIST
if launchctl bootstrap "$DOM" "$PROBE/min.plist" 2>"$PROBE/e1"; then
    ok "极简 plist 注册成功 ⇒ 域正常"
    launchctl bootout "$DOM/com.czsc.probe.min" >/dev/null 2>&1
    DOMAIN_OK=1
else
    bad "极简 plist 也失败：$(head -1 "$PROBE/e1")"
    info "⇒ 问题在 $DOM 域，与本 plist 无关（继续往下也没意义）"
fi

if [ "$DOMAIN_OK" = 1 ]; then
    step "3. 对照 B：本 plist 的原样副本（放 /tmp）—— 判定「存放位置」是否相关"
    sed "s|<string>$LABEL</string>|<string>com.czsc.probe.copy</string>|" \
        "$PL" > "$PROBE/copy.plist"
    if launchctl bootstrap "$DOM" "$PROBE/copy.plist" 2>"$PROBE/e2"; then
        ok "同内容副本可注册 ⇒ 问题在**存放位置**（~/Library/LaunchAgents）"
        launchctl bootout "$DOM/com.czsc.probe.copy" >/dev/null 2>&1
        LOC_OK=1
    else
        bad "同内容副本也失败：$(head -1 "$PROBE/e2")"
        info "⇒ 与位置无关，是**文件内容**里的某个东西"
    fi

    step "4. 对照 C：去掉全部 XML 注释后的副本 —— 判定「注释」是否相关"
    /usr/bin/python3 - "$PL" "$PROBE/nocomment.plist" <<'PY'
import re, sys
s = open(sys.argv[1], encoding='utf-8').read()
n_before = s.count('<!--')
s = re.sub(r'<!--.*?-->', '', s, flags=re.S)
s = s.replace('<string>com.czsc.paper-loop</string>',
              '<string>com.czsc.probe.nocomment</string>', 1)
open(sys.argv[2], 'w', encoding='utf-8').write(s)
print(f'         去掉 {n_before} 段注释，{len(s)} 字节')
PY
    if launchctl bootstrap "$DOM" "$PROBE/nocomment.plist" 2>"$PROBE/e3"; then
        ok "去注释版可注册 ⇒ 问题在 **XML 注释**"
        launchctl bootout "$DOM/com.czsc.probe.nocomment" >/dev/null 2>&1
        COMMENT_OK=1
    else
        bad "去注释版也失败：$(head -1 "$PROBE/e3")"
        info "⇒ 注释不是原因"
    fi
fi

step "5. 正式注册 $LABEL"
if launchctl bootstrap "$DOM" "$PL" 2>"$PROBE/e4"; then
    ok "bootstrap 成功"
    REAL_OK=1
else
    bad "bootstrap 失败：$(head -1 "$PROBE/e4")"
    # ⚠️ 这里**不是**「换 load -w 就能好」。2026-10-27 实测：域卡死时
    # bootstrap / load -w / submit 三者返回同一个 EIO，osascript 走用户
    # Aqua 会话、以及脱离 WorkBuddy 沙箱执行，结果都一样。
    # 保留这一步只因为它在「xattr / 文件属性级别」的失败上偶尔有效且无害
    # —— 不要把它当成域级故障的解法。
    info "再试一次旧式 load -w（⚠️ 域卡死时同样失败，别指望它）："
    launchctl load -w "$PL" 2>&1 | sed 's/^/         /'
    if launchctl print "$DOM/$LABEL" >/dev/null 2>&1; then
        ok "load -w 成功"
        REAL_OK=1
    else
        bad "load -w 也失败"
    fi
fi

step "6. 结果"
if [ "$REAL_OK" = 1 ]; then
    launchctl print "$DOM/$LABEL" | grep -E 'state|pid|runs|last exit' | sed 's/^/  /'
    printf '\n  服务已恢复。验证：\n'
    printf '    tail -f /tmp/czsc_paper.out\n'
    printf '    env -u PYTHONPATH /usr/local/bin/python3 %s/check_live_status.py\n' \
           "$(dirname "$PL")"
    exit 0
fi

printf '\n  未能恢复。按诊断结果对症处理：\n\n'
if [ "$DOMAIN_OK" = 0 ]; then
    printf '  【域级问题】连极简 plist 都注册不了，说明 %s 这个域当前拒绝一切注册。\n' "$DOM"
    printf '  这不是 plist 的问题，改文件无用。\n\n'
    printf '  ⇒ 只能**重启**（或注销后重新登录）。重启会重建整个 launchd 域，\n'
    printf '     这是 2026-10-27 实测唯一有效的恢复路径。\n\n'
    printf '  重启后无需手动操作：~/Library/LaunchAgents 下的 plist 会在登录时由\n'
    printf '  launchd 自动加载，本服务 RunAtLoad=true ⇒ 会自动起。\n\n'
    printf '  ⚠️ 以下路径已实测**全部无效**，不必再试（省一轮排查）：\n'
    printf '       launchctl bootstrap       → Bootstrap failed: 5: Input/output error\n'
    printf '       launchctl load -w         → Load failed: 5: Input/output error\n'
    printf '       launchctl submit          → rc=1\n'
    printf '       launchctl enable 后重试    → 仍 EIO（print-disabled 已显示 enabled）\n'
    printf '       osascript 走用户 Aqua 会话  → 仍 EIO\n'
    printf '       脱离 WorkBuddy 沙箱执行     → 仍 EIO\n'
    printf '       换 /tmp 副本 / 极简 plist   → 仍 EIO（⇒ 与文件内容无关）\n\n'
    printf '  若还有别的进程在跑同一策略（如 tmux 会话），重启会一并带走，不必手动停；\n'
    printf '  但若你选择「不重启、等域自愈」，必须先停掉它，否则会与 LaunchAgent\n'
    printf '  双开、各下一单：\n'
    printf '       tmux kill-session -t czsc\n'
elif [ "$LOC_OK" = 1 ]; then
    printf '  【位置问题】内容没问题，是 ~/Library/LaunchAgents 这个位置当前不被接受。\n'
    printf '  常见原因：目录权限、或 launchd 对该路径的缓存。可试：\n'
    printf '    ls -led ~/Library/LaunchAgents          # 期望 drwxr-xr-x 且属主是自己\n'
    printf '    chmod 755 ~/Library/LaunchAgents\n'
    printf '    然后重新登录，让 launchd 重新扫描该目录。\n'
elif [ "$COMMENT_OK" = 1 ]; then
    printf '  【注释问题】XML 注释被 launchd 的 CFXMLParser 拒绝了。\n'
    printf '  修法：把 plist 里的 <!-- ... --> 全部删掉（文档改记到 SKILL.md）。\n'
else
    printf '  【内容问题】位置和注释都不是原因，是 plist 里别的东西。\n'
    printf '  用 root 跑一次拿详细报错：\n'
    printf '    sudo launchctl bootstrap %s "%s"\n' "$DOM" "$PL"
    printf '  并查看 launchd 日志：\n'
    printf '    log show --last 10m --predicate '"'"'process == "launchd"'"'"' | grep -i czsc\n'
fi
printf '\n'
exit 1
