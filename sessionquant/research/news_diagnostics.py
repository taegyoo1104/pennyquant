"""작은 운영용 뉴스 스냅숏이며 완전한 재생 근거를 대신하지 않는다."""

REFERENCE_LIMIT = 16


def _scalar(value):
    # 줄인 식별자를 유효한 참조처럼 보이게 만들어서는 안 된다.
    if value is None or type(value) in (bool, int, float):
        return value
    if isinstance(value, str) and len(value) <= 256:
        return value
    return None


def _references(values):
    values = values if isinstance(values, list) else []
    sample = [value for value in values[:REFERENCE_LIMIT]
              if isinstance(value, str) and len(value) <= 256]
    return {'sample': sample, 'count': len(values), 'omitted': len(values) - len(sample)}


def summarize(context, evidence):
    """기사/사유 트리 대신 크기를 제한한 스칼라 판단값과 버전 참조를 복사한다.

    원래의 문맥/근거와 주문에 연결된 선정 보관 기록은 그대로 둔다.
    개수와 생략 표식으로 이 표본이 완전한 재생과 다름을 명시한다.
    """
    context = context if isinstance(context, dict) else {}
    evidence = evidence if isinstance(evidence, dict) else {}
    decision = {key: _scalar(context.get(key)) for key in (
        'status', 'block_entries', 'major_adverse', 'blackout', 'force_liquidation',
        'llm_role', 'macro_score_applied') if key in context}
    reasons = context.get('reasons') or []
    reasons = reasons if isinstance(reasons, list) else []
    decision['reason_count'] = len(reasons)
    # 긴 자유 텍스트는 의도적으로 생략하며 완전한 내용이라고 잘못 표시하지 않는다.
    decision['reason_sample'] = [r[:240] for r in reasons[:3] if isinstance(r, str)]
    score = context.get('candidate_score_signal') or {}
    if isinstance(score, dict):
        decision['candidate_score_signal'] = {
            key: _scalar(score.get(key)) for key in (
                'status', 'value', 'symbol', 'observed_at', 'valid_until',
                'reason', 'policy_version', 'macro_score_applied') if key in score}
        for key in ('analysis_ids', 'llm_call_ids'):
            decision['candidate_score_signal'][key] = _references(score.get(key))
    result = {'format': 'news_diagnostic_v1', 'full_evidence': False, 'context': decision}
    for group, fields in (
        ('analyses', ('id', 'analysis_id', 'news_id', 'model', 'prompt_version',
                      'analyzed_at', 'published_at', 'received_at')),
        ('economic_events', ('id', 'known_at', 'scheduled_at')),
    ):
        rows = evidence.get(group) or []
        rows = rows if isinstance(rows, list) else []
        sample = [{key: _scalar(row.get(key)) for key in fields if key in row}
                  for row in rows[:REFERENCE_LIMIT] if isinstance(row, dict)]
        count = evidence.get(group + '_count', len(rows))
        count = count if type(count) is int and count >= len(rows) else len(rows)
        result[group] = {'sample': sample, 'count': count, 'omitted': count - len(sample)}
    if evidence.get('error_type'):
        result['error_type'] = _scalar(evidence['error_type'])
    return result
