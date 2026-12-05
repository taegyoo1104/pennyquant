"""익명 평가 보고서는 로그인 중 업로드한 파일을 재사용하지 않는다."""
import json
from types import SimpleNamespace

from streamlit.testing.v1 import AppTest


def test_public_report_uses_its_own_upload_and_does_not_read_private_report(monkeypatch):
    import streamlit as st
    from sessionquant.dashboard import live_public

    secret = 'PRIVATE_UPLOADED_REPORT'
    body = json.dumps({'report_version': 1, 'results': {secret: {}}}).encode()
    private_file = SimpleNamespace(size=len(body), getvalue=lambda: body)
    keys = []

    def upload(*args, **kwargs):
        keys.append(kwargs['key'])
        return private_file if kwargs['key'] == 'research_report' else None

    monkeypatch.setattr(st, 'file_uploader', upload)
    monkeypatch.setattr(live_public, 'read_public_data', lambda *args, **kwargs:
                        {'connected': True, 'status': 'READY', 'updated_at': None, 'focus': []})
    app = AppTest.from_string('''
from sessionquant.dashboard.live_public import render_live_public
render_live_public('unused.db', selected_page='전략·백테스트', auto_refresh=False)
''').run(timeout=20)
    assert not app.exception
    assert keys == ['public_research_report']
    assert not app.selectbox and not app.json
    assert secret.encode() not in b'\n'.join(node.proto.SerializeToString() for node in app
                                           if getattr(node, 'proto', None) is not None)
