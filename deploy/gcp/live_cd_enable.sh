#!/bin/bash
# 실행 중인 실계좌 프로그램은 유지하고 별도 CD 타이머만 설치하거나 해제한다.
set -Eeuo pipefail
exec python3 -B "$(dirname -- "${BASH_SOURCE[0]}")/live_cd_install.py" "$@"
