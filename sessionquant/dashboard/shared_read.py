"""익명 방문자에게 세션 간 공유하는 제한된 범위의 스냅숏이며 명령은 캐시하지 않는다."""
import streamlit as st
import hashlib
import json
import os
from pathlib import Path


def cache_scope(path):
    """서버·장부·인증정보 변경을 구분하되 비밀값 원문을 캐시 키에 담지 않는다."""
    from sessionquant.local_env import load_local_env
    load_local_env(database_only=True)
    values = {name: value for name, value in os.environ.items()
              if name.startswith(('SQ_MYSQL_', 'PQ_MYSQL_')) or name in {
                  'SQ_DB_BACKEND', 'PQ_DB_BACKEND', 'SQ_DB_NAMESPACE', 'PQ_DB_NAMESPACE',
                  'SQ_ENVIRONMENT', 'PQ_ENVIRONMENT', 'SQ_DASHBOARD_READ_ONLY', 'SQ_DASHBOARD_ACCESS'}}
    values['path'] = str(Path(path).resolve())
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


@st.cache_data(ttl=5, max_entries=32, show_spinner=False)
def snapshot(path, *, page, news_section=None, panel=None, scope=None):
    from .session_app import load_database
    return load_database(path, page=page, news_section=news_section, panel=panel)


def read_page(path, *, page, news_section=None, panel=None):
    from .access import is_admin, shared_dashboard
    from .session_app import load_database
    if shared_dashboard() and not is_admin():
        return snapshot(path, page=page, news_section=news_section, panel=panel, scope=cache_scope(path))
    return load_database(path, page=page, news_section=news_section, panel=panel)
