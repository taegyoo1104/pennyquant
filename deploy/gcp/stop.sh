#!/bin/bash
set -uo pipefail
exec 9>/run/sessionquant-stop.lock
flock -n 9 || exit 0
exec 7>/run/sessionquant-update.lock
flock -n 7 || { echo "업데이트 중입니다. 마감 정리를 동시에 실행하지 않습니다." >&2; exit 1; }
cd /opt/sessionquant || exit 1
source deploy/gcp/lifecycle_lock.sh
compose=(docker compose -f deploy/gcp/compose.yaml)
result=0
sq_cleanup_seconds=${SQ_MAINTENANCE_SECONDS:-2700}
[[ $sq_cleanup_seconds =~ ^[0-9]+$ ]] && ((sq_cleanup_seconds >= 1 && sq_cleanup_seconds <= 21600)) || exit 1
systemctl stop sessionquant-market-close.timer sessionquant-run-limit.timer sessionquant-cost-guard.timer || true
echo "장 마감: 저장·종료 → 백업 → 자료 정리(최대 $((sq_cleanup_seconds / 60))분) → 최종 백업. VM과 DB는 유지합니다."
"${compose[@]}" stop -t 180 app || { echo '프로그램 종료 실패: 자료를 변경하지 않습니다.' >&2; exit 1; }
python3 deploy/gcp/nightly_checkpoint.py writable || exit 1
bash deploy/gcp/maintenance_ui.sh start || echo '진행 화면을 열지 못했습니다. 터미널 로그로 확인하세요.' >&2
db_services=$("${compose[@]}" ps --status running --services db)
db_status=$?
if ((db_status != 0)); then
    result=1
    install -d -m 700 /etc/sessionquant
    (umask 077; printf 'FAILED %s phase=DB_STATUS exit_code=%s\n' \
        "$(date -u +%FT%TZ)" "$db_status" > /etc/sessionquant/backup-status) || true
    echo 'DB 실행 상태 조회 실패: 이번 백업을 확인하지 못했습니다. 기존 디스크를 보존하고 종료합니다.' >&2
elif [[ "$db_services" == db ]]; then
    # 90분 백업 두 번, 45분 정리, 충분한 종료 유예를
    # 서비스의 4.5시간 안에 마친다. 시간 초과를 성공으로 처리하지 않는다.
    backup_status_before=$(cat /etc/sessionquant/backup-status 2>/dev/null || echo MISSING)
    timeout --kill-after=30 5400 /opt/sessionquant/deploy/gcp/backup.sh
    backup_result=$?
    if ((backup_result != 0)); then
        result=1
        (umask 077; printf 'SKIPPED %s reason=BACKUP_FAILED\n' "$(date -u +%FT%TZ)" \
            > /etc/sessionquant/retention-status) || true
        # 초기 거부, 시간 초과, 백업 프로세스 강제 종료도 처리한다.
        install -d -m 700 /etc/sessionquant
        # backup.sh가 기록한 단계와 오류를 유지한다. 강제 종료와 초기 실패는 별도로 처리해
        # 이전 UPLOADED 상태가 재시작을 허가하지 못하게 한다.
        if ! grep -q '^FAILED ' /etc/sessionquant/backup-status 2>/dev/null || \
            [[ $(cat /etc/sessionquant/backup-status 2>/dev/null) == "$backup_status_before" ]]; then
            (umask 077; printf 'FAILED %s phase=SHUTDOWN exit_code=%s\n' \
                "$(date -u +%FT%TZ)" "$backup_result" > /etc/sessionquant/backup-status) || true
        fi
        if ((backup_result == 124 || backup_result == 137)); then
            echo '백업 제한 시간 5400초 초과: 미완료 상태를 남기고 DB 디스크를 보존합니다.' >&2
        else
            echo "백업 실패: 종료 코드 $backup_result. DB 디스크는 유지됩니다." >&2
        fi
    else
        # 새 백업을 한 번 검증한 뒤 활성 DB 사용권과 연결을 하나씩 유지한다.
        # 일반 확인 기록은 여전히 만료되며, 재시작 후에는 이 허가가 이어지지 않는다.
        timeout --kill-after=15 "$((sq_cleanup_seconds + 30))" bash /opt/sessionquant/deploy/gcp/retention_after_update.sh "$backup_status_before" --nightly
        retention_result=$?
        if ((retention_result != 0)); then
            result=1
            (umask 077; printf 'FAILED %s exit_code=%s\n' "$(date -u +%FT%TZ)" "$retention_result" \
                > /etc/sessionquant/retention-status) || true
            echo '자료 정리가 끝나지 않았습니다. 성공한 백업을 유지하고 점검 화면에서 확인하세요.' >&2
        else
            # 마지막으로 작은 논리 백업을 만들기 전에 동결한다. 점검 중에는
            # 이 DB 인스턴스를 계속 실행하며, 재시작하면 재사용이 무효화된다.
            if python3 deploy/gcp/nightly_checkpoint.py seal &&
                timeout --kill-after=30 5400 bash /opt/sessionquant/deploy/gcp/backup.sh &&
                python3 deploy/gcp/nightly_checkpoint.py record; then
                echo '야간 정리·최종 백업 완료. 다음 업데이트는 변경이 없으면 백업·정리를 생략합니다.'
            else
                result=1
                echo '최종 백업·완료 증명 실패: 낮 업데이트에서 재사용하지 않습니다. 이전 백업은 보존됩니다.' >&2
            fi
        fi
    fi
else
    echo '실행 중인 DB가 없습니다. 기존 디스크를 보존합니다.'
fi
# 읽기 전용 점검과 백업 재사용을 위해 봉인된 DB를 계속 실행한다.
# 볼륨과 디스크를 제거하지 않으며 실패한 작업에는 체크포인트를 만들지 않는다.
sync
bash deploy/gcp/inspect.sh || result=1
# 점검 대시보드를 사용할 수 있다는 사실이 백업 성공을 입증하지는 않는다.
exit "$result"
