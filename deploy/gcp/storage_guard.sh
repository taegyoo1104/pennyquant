#!/bin/bash
set -Eeuo pipefail
cd /opt/sessionquant
[[ ! -e /etc/sessionquant/maintenance ]] || exit 0
# 봉인된 앱 데이터 밖에 작은 상태 파일 하나만 두며 SQL이나 이력은 남기지 않는다.
python3 deploy/gcp/backup_capacity.py report || echo '백업 공간 상태를 확인하지 못했습니다.' >&2
compose=(docker compose -f deploy/gcp/compose.yaml)
[[ $("${compose[@]}" ps --status running --services app) == app ]] || exit 0
if ! python3 deploy/gcp/storage_check.py --minimum-mib 1024; then
    install -d -m 700 /etc/sessionquant
    # 중지 상태를 유지한다. 공간이 조금 확보되었다고 거래를 자동 재시작하면 안 된다.
    touch /etc/sessionquant/storage-blocked
    chmod 600 /etc/sessionquant/storage-blocked
    echo '저장 공간 부족: 수집·모의매매를 종료하고 DB와 종료 예약을 유지합니다.' >&2
    "${compose[@]}" stop -t 180 app
    exit 1
fi
