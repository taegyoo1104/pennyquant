#!/bin/bash
# 이번 종료의 백업이 성공한 뒤에만 호출하며 backup.sh에서는 호출하지 않는다.
set -Eeuo pipefail
cd /opt/sessionquant
compose=(docker compose -f deploy/gcp/compose.yaml)
status=/etc/sessionquant/backup-status
report=/var/lib/sessionquant/app/retention-last.json
[[ $# == 1 || ( $# == 2 && $2 =~ ^[0-9]+$ && $2 -ge 1 && $2 -le 21600 ) ]] || { echo '이번 종료 직전의 백업 상태가 필요합니다.' >&2; exit 1; }
previous=$1
current=$(cat "$status")
if [[ "$current" != UPLOADED\ * || "$current" == "$previous" ]]; then
    echo '이번 종료의 새 백업 업로드를 확인하지 못했습니다. 자료 정리를 생략합니다.' >&2
    exit 1
fi
if ! app_services=$("${compose[@]}" ps --status running --services app); then
    echo '프로그램 실행 상태 조회 실패: 자료를 삭제하지 않습니다.' >&2
    exit 1
fi
if [[ -n "$app_services" ]]; then
    echo '프로그램이 실행 중입니다. 자료를 삭제하지 않습니다.' >&2
    exit 1
fi
umask 077
container="sessionquant-retention-$(cat /proc/sys/kernel/random/uuid)"
part=$(mktemp /var/lib/sessionquant/app/.retention.XXXXXXXX)
proof=''
cleanup() {
    local code=$?
    trap - EXIT
    # docker 클라이언트만 중지해도 일회성 컨테이너는 중지되지 않는다.
    timeout --kill-after=2 8 docker rm -f "$container" >/dev/null 2>&1 || true
    rm -f -- "$part"
    [[ -z "$proof" ]] || rm -f -- "$proof"
    if ((code != 0)); then
        printf 'FAILED %s exit_code=%s\n' "$(date -u +%FT%TZ)" "$code" > /etc/sessionquant/retention-status
    fi
    exit "$code"
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
# 일반 앱은 UID 1000으로 실행되며 /etc/sessionquant/backup-status는 root 전용이다.
# 비밀이 아닌 이 확인 기록만 공유하고 설정 디렉터리는 공유하지 않는다.
proof=$(mktemp /var/lib/sessionquant/app/.retention-proof.XXXXXXXX)
printf '%s\n' "$current" > "$proof"
chown 1000:1000 "$proof"
printf 'RUNNING %s\n' "$(date -u +%FT%TZ)" > /etc/sessionquant/retention-status
if [[ $# == 2 ]]; then
    "${compose[@]}" run --rm --no-deps -T --name "$container" \
        --volume "$proof:/run/sessionquant-backup-status:ro" app \
        sh -c 'exec python -m sessionquant.database.maintenance --config "${SQ_SESSION_CONFIG:-config/sessionquant.realtime-paper.example.yaml}" --backup-receipt /run/sessionquant-backup-status --seconds "$1" --progress /app/data/maintenance/progress.json' _ "$2" > "$part" < /dev/null &
else
"${compose[@]}" run --rm --no-deps -T --name "$container" \
    --volume "$proof:/run/sessionquant-backup-status:ro" app \
    sh -c 'exec python -m sessionquant data-retention --config "${SQ_SESSION_CONFIG:-config/sessionquant.realtime-paper.example.yaml}" --apply --backup-receipt /run/sessionquant-backup-status' > "$part" < /dev/null &
fi
worker=$!
wait "$worker"
# 이전 결과를 교체하기 전에 범위가 제한되고 원문을 포함하지 않는 보고서를 검증한다.
summary=$(python3 - "$part" <<'PY'
import json,sys
with open(sys.argv[1],encoding='utf-8') as stream:
    report=json.load(stream)
status=report['status']
if status not in {'COMPLETE','PARTIAL','DISABLED'} or report['dry_run'] is not False:
    raise ValueError('자료 정리 결과를 확인할 수 없습니다.')
observability=report.get('observability',{})
backlog=observability.get('backlog_status','UNKNOWN')
attention=observability.get('attention','UNKNOWN')
if backlog not in {'CLEAR','PRESENT','UNKNOWN'} or attention not in {'CLEAR','BACKLOG','UNKNOWN','CAPACITY_REVIEW'}:
    raise ValueError('자료 정리 관측 결과를 확인할 수 없습니다.')
for error in report.get("errors", []):
    print(f"자료 정리 조회 오류: {error['table']} (코드 {error['code']})", file=sys.stderr)
result_status="FAILED" if report.get("errors") else status
print(f"{result_status} scanned={report['scanned']} deleted={report['deleted']} backlog={backlog} attention={attention}")
PY
)
chown 1000:1000 "$part"
mv -- "$part" "$report"
printf '%s %s\n' "$summary" "$(date -u +%FT%TZ)" > /etc/sessionquant/retention-status
echo "오래된 자료 정리: $summary · 상세 /var/lib/sessionquant/app/retention-last.json"

# 데이터베이스 오류로 스캔이 일부만 완료된 경우는 정상적인 제한 범위 내 진행이 아니라
# 실패한 시도다. 다음 재개 시 해당 테이블을 식별할 수 있도록 보고서를 유지한다.
[[ "$summary" != FAILED\ * ]] || exit 1
