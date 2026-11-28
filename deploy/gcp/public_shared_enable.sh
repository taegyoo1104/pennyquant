#!/bin/bash
# 기존 공개 URL을 명시적으로 이전한다. 거래 엔진은 시작하지 않는다.
set -Eeuo pipefail
[[ $EUID == 0 ]] || exit 1
cd /opt/sessionquant
source deploy/gcp/lifecycle_lock.sh
exec 7>/run/sessionquant-backup.lock
flock -n 7 || { echo '백업이 끝난 뒤 전환하세요.' >&2; exit 1; }
[[ ! -e /etc/sessionquant/maintenance && ! -e /etc/sessionquant/storage-blocked ]] || exit 1
python3 deploy/gcp/shared_setup.py
bash deploy/gcp/inspect.sh
python3 deploy/gcp/check_public_routes.py --shared
tailscale funnel --bg --https=8443 http://127.0.0.1:8501
python3 deploy/gcp/check_public_routes.py --shared --ready
install -m 600 /dev/null /etc/sessionquant/public-shared
# 더 이상 사용하지 않는 뷰어만 제거하며 데이터 볼륨이나 DB 계정은 삭제하지 않는다.
docker compose -f deploy/gcp/compose.public.yaml down
echo '공개 주소(:8443)에서 모든 페이지를 볼 수 있습니다. 매매 시작·청산·저장은 관리자 로그인 후 가능합니다.'
