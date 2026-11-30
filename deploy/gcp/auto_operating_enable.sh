#!/bin/bash
# 명시적으로 켠 VM에서만 운영 대기를 자동화한다. 매매 시작은 화면에서 직접 요청한다.
set -Eeuo pipefail
umask 077
[[ $EUID == 0 && $(hostname -s) == sessionquant-paper && $# == 0 ]] || {
    echo 'sessionquant-paper에서 sudo bash deploy/gcp/auto_operating_enable.sh를 실행하세요.' >&2; exit 1;
}
cd /opt/sessionquant
for name in sessionquant.service sessionquant-auto-operating.service sessionquant-auto-operating.timer; do
    [[ $(systemctl is-enabled "$name" 2>/dev/null || true) != masked ]] || {
        echo '점검용 서비스 차단을 먼저 확인하세요.' >&2; exit 1;
    }
done
for name in sessionquant.service sessionquant-auto-operating.service sessionquant-auto-operating.timer; do
    install -m 644 "deploy/gcp/$name" "/etc/systemd/system/$name"
done
install -d -m 700 /etc/sessionquant /var/lib/sessionquant/auto-operating
install -m 600 /dev/null /etc/sessionquant/auto-operating-enabled
systemctl daemon-reload
systemctl enable --now sessionquant-auto-operating.timer
echo '미국 거래일 개장 1시간 전부터 운영 대기로 자동 전환합니다. 매매 시작은 대시보드에서 직접 누르세요.'
