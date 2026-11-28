#!/bin/bash
# 실행 환경을 중지한 유지보수 기간 내내 연결 하나와 엔진 사용권 하나를 유지한다.
set -Eeuo pipefail
cd /opt/sessionquant
[[ $# == 1 || ( $# == 2 && $2 == --nightly ) ]] || exit 1
sq_seconds=600
if [[ ${2:-} == --nightly ]]; then sq_seconds=${SQ_MAINTENANCE_SECONDS:-2700}; fi
[[ $sq_seconds =~ ^[0-9]+$ ]] && ((sq_seconds >= 1 && sq_seconds <= 21600)) || exit 1
bash deploy/gcp/retention.sh "$1" "$sq_seconds"
# 작업 프로세스는 새 확인 기록을 한 번 검증하고 완료할 때까지 사용권을 유지한다.
# 타임스탬프 갱신, 새 백업 반복, 검증 없이 행 건너뛰기를 하지 않는다.
python3 - "${2:-}" <<'PY_REPORT'
import json,sys
with open('/var/lib/sessionquant/app/retention-last.json') as stream: r=json.load(stream)
if r.get('dry_run') is not False or r.get('errors') or r.get('status') not in {'COMPLETE','PARTIAL','DISABLED'}:
    raise SystemExit('자료 정리 결과를 확인하지 못했습니다.')
if r['status']=='PARTIAL':
    print('정리 시간 안에 모두 끝나지 않았습니다. 진행 위치와 미완료 상태를 보존합니다.')
    if sys.argv[1]=='--nightly': raise SystemExit(2)
PY_REPORT
