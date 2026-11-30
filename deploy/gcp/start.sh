#!/bin/bash
set -Eeuo pipefail
umask 077
cd /opt/sessionquant
source deploy/gcp/lifecycle_lock.sh
compose=(docker compose -f deploy/gcp/compose.yaml)
if [[ -e /etc/sessionquant/maintenance ]]; then
    echo '점검 모드: 프로그램·장 마감 타이머를 시작하지 않습니다.'
    exit 0
fi
if systemctl is-active --quiet sessionquant-market-close.service || systemctl is-active --quiet sessionquant-cost-guard.service || systemctl is-active --quiet sessionquant-run-limit.service; then
    echo '마감 저장·백업이 진행 중입니다.' >&2
    exit 1
fi
# 실행 중인 거래 실행 환경을 중단하지 않는다. 점검 UI는 읽기 전용이므로
# 시작 전 정리 작업이 저장된 데이터를 확인하는 동안 중지할 수 있다.
sq_app=$("${compose[@]}" ps --status running --services app)
if [[ -n "$sq_app" ]]; then
    sq_command=$(docker inspect sessionquant-app-1 --format '{{json .Config.Cmd}}')
    [[ "$sq_app" == app && "$sq_command" == '["python","-m","sessionquant.inspection_dashboard"]' ]] || {
        echo '매매 프로그램이 이미 실행 중입니다. 먼저 정상 종료하세요.' >&2; exit 1;
    }
fi
systemctl disable --now sessionquant-cost-guard.timer
systemctl stop sessionquant-market-close.timer sessionquant-run-limit.timer 2>/dev/null || true
systemctl reset-failed sessionquant-market-close.service sessionquant-run-limit.service 2>/dev/null || true
if [[ -e /etc/sessionquant/storage-blocked ]]; then
    echo '저장 공간 점검이 필요합니다. 복구·백업 확인 후 storage-blocked 표시를 해제하세요.' >&2
    exit 1
fi
# 수동 시작이 실패해도 같은 날 자동 타이머가 백업·준비 작업을 반복하지 않는다.
python3 deploy/gcp/auto_operating.py attempt
if [[ -n "$sq_app" ]]; then
    "${compose[@]}" stop -t 180 app
fi
bash deploy/gcp/maintenance_ui.sh stop
python3 deploy/gcp/storage_check.py --minimum-mib 2048
"${compose[@]}" up -d --wait --wait-timeout 180 db
# 읽기 전용 검사는 봉인된 야간 백업을 무효화하지 않는다. 보조 프로그램은
# 삭제가 실제로 필요하고 해당 백업을 검증한 경우에만 봉인을 해제한다.
if ! python3 deploy/gcp/startup_handoff.py consume; then
    python3 deploy/gcp/startup_retention.py
fi
python3 deploy/gcp/storage_check.py --minimum-mib 2048
python3 deploy/gcp/backup_capacity.py check
if [[ -f /etc/sessionquant/backup-status ]] && ! grep -q '^UPLOADED ' /etc/sessionquant/backup-status; then
    echo '이전 백업이 완료되지 않았습니다. DB만 켜서 backup.sh를 성공시킨 후 재시작하세요.' >&2
    exit 1
fi
systemctl start sessionquant-storage-guard.timer
# 유지보수는 장 마감이나 자정을 넘길 수 있다. 정리 작업이 잠금을 보유한 동안 종료 타이머가
# 실행되었다가 유실되지 않도록 거래일 일정과 시한은 지금 계산한다.
# 이번 부팅의 단조 시계에 고정한다. OnActiveSec은 daemon-reload로 기준이 바뀌지만,
# OnBootSec은 호스트 서비스 파일을 다시 로드해도 원래 시점을 유지한다.
shutdown_usec() {
    python3 - "$1" <<'PY_CLOCK'
import sys, time
print(time.monotonic_ns() // 1000 + int(sys.argv[1]) * 1_000_000)
PY_CLOCK
}
if ! delay=$(docker run --rm --network none sessionquant:local python -m sessionquant.market_shutdown --startup); then
    echo '거래소 달력 확인 실패: 매매를 시작하지 않고 점검 대시보드만 엽니다.' >&2
    bash deploy/gcp/inspect.sh
    exit 1
fi
[[ "$delay" =~ ^[0-9]+$ ]] || exit 1
if ((delay == 0)); then
    echo '휴장일 또는 오늘 종료 시각 이후입니다. 점검 대시보드로 시작합니다.'
    bash deploy/gcp/inspect.sh
    exit 0
fi
# 앱 건강 확인은 최대 480초 걸린다. 그동안 마감 예약이 실행되어 잠금에 막히지 않도록
# 유지보수 직후 다시 계산한 마감 예약까지의 시간이 15분 미만이면 점검 화면을 유지한다.
if ((delay < 900)); then
    echo '마감 예약이 임박해 운영 모드로 전환하지 않고 점검 화면을 유지합니다.'
    bash deploy/gcp/inspect.sh
    exit 0
fi
sq_close_usec=$(shutdown_usec "$delay")
systemd-run --unit=sessionquant-market-close --on-boot="${sq_close_usec}us" \
    --property=Type=oneshot --property=TimeoutStartSec=16200 \
    /opt/sessionquant/deploy/gcp/stop.sh
sq_limit_usec=$(shutdown_usec 72000)
systemd-run --unit=sessionquant-run-limit --on-boot="${sq_limit_usec}us" \
    --property=Type=oneshot --property=TimeoutStartSec=16200 \
    /opt/sessionquant/deploy/gcp/stop.sh
# 거래 실행 환경을 시작할 때 쓰기를 허용하기 전에 전날 밤의 증빙을 무효화한다.
if [[ -e /etc/sessionquant/nightly-seal.json ]]; then
    python3 deploy/gcp/nightly_checkpoint.py writable
fi
# 서비스 시한 안에 DB 시작과 앱 유예 및 검사 시간을 확보한다.
# 두 서비스가 모두 정상 상태가 되면 Compose가 즉시 반환한다.
"${compose[@]}" up -d --wait --wait-timeout 480
# 같은 거래일에 운영자가 종료한 실행을 자동 전환 타이머가 다시 켜지 않게 한다.
python3 deploy/gcp/auto_operating.py mark
echo '예열 후 대시보드에 접속해 매매 시작을 누르세요. 이번 실행의 장 마감·최대 20시간 종료를 예약했습니다. VM은 자동 종료하지 않습니다.'
