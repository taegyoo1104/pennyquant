# 수명주기 진입점에서 불러온다. 자식 보조 프로그램은 파일 디스크립터 8과 해당 잠금을 상속한다.
# systemd는 별도 프로세스를 시작하므로 업데이트 과정에서 시작 전에 잠금을 해제해야 한다.
sq_lifecycle_lock=/run/sessionquant-lifecycle.lock
if [[ $(readlink "/proc/$$/fd/8" 2>/dev/null || true) != "$sq_lifecycle_lock" ]]; then
    exec 8>"$sq_lifecycle_lock"
fi
flock -n 8 || { echo '다른 시작·업데이트·마감 작업이 진행 중입니다.' >&2; exit 1; }
[[ ! -e /var/lib/sessionquant/live-cd/attempt.json && ! -e /etc/sessionquant/live/cd-maintenance.json ]] || {
    echo '실계좌 자동 배포가 진행 중이거나 결과 확인이 필요합니다. 모의 환경 전환을 보류합니다.' >&2; exit 1;
}
[[ ! -e /etc/sessionquant/projection-preparation-blocked ]] || {
    echo '조회 요약 준비 작업의 종료를 확인하지 못했습니다. 해당 컨테이너를 확인한 뒤 재개하세요.' >&2; exit 1;
}
[[ ! -e /etc/sessionquant/live-recovery-required ]] || {
    echo '실계좌 실행의 주문·잔고 확인이 필요합니다. 자동 모의 전환·배포·마감을 보류합니다.' >&2; exit 1;
}
