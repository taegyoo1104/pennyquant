"""GCP 감독 프로세스의 디스크 상태를 읽어 신규 매수만 차단한다."""
from __future__ import annotations

import json
import os
from pathlib import Path

from ..models import utc


class StorageGate:
    """실계좌 감독 상태는 DB와 분리하며 이상은 해당 실행에서 유지한다."""

    def __init__(self, *, path=None, run_id=None):
        self.path = path if path is not None else os.environ.get('SQ_LIVE_HEALTH_PATH')
        self.run_id = run_id if run_id is not None else os.environ.get('SQ_LIVE_HEALTH_RUN_ID')
        self.blocked = False
        self.reason = None

    @property
    def supervised(self):
        return bool(self.path or self.run_id)

    def permits(self, now):
        # GCP 도우미가 지정한 상태만 사용한다. 일반 로컬 CLI에는 호스트 감독을
        # 자동으로 붙이지 않으며, 둘 중 하나만 지정됐다면 설정 오류로 차단한다.
        if not self.supervised:
            return True
        if self.blocked:
            return False
        try:
            if not self.path or not self.run_id:
                raise ValueError('incomplete_configuration')
            with Path(self.path).open('rb') as source:
                raw = source.read(8193)
            if len(raw) > 8192:
                raise ValueError('invalid_status')
            status = json.loads(raw)
            if (not isinstance(status, dict) or type(status.get('version')) is not int
                    or status['version'] != 1 or status.get('run_id') != self.run_id):
                raise ValueError('wrong_run')
            age = (utc(now) - utc(status['checked_at'])).total_seconds()
            # 엔진 시각을 얻은 직후 감독 파일이 갱신되는 정상 경합을 허용한다.
            if not -5 <= age <= 30:
                raise ValueError('stale_status')
            if status.get('status') != 'OK':
                raise ValueError('storage_blocked')
            return True
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            self.blocked = True
            self.reason = '실계좌 저장 공간 또는 감시 상태를 확인하지 못해 신규 매수를 중지했습니다.'
            return False
