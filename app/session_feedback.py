"""前端会话反馈规则（供 `app/main.py` 与单元测试共用）。

设计约束：
- 本模块**不导入 streamlit / httpx**，只做纯函数判定，因此无需 UI 运行时即可测试。
- 面向用户的文案固定，绝不拼接响应体、异常堆栈、字段名或 trace/request id，
  避免把服务端内部细节透传到界面。
"""
from __future__ import annotations

SESSION_CONTEXT_FORBIDDEN_CODE = 'SESSION_CONTEXT_FORBIDDEN'
SESSION_CONTEXT_FORBIDDEN_MESSAGE = '该历史会话当前不可用'
SESSION_FORBIDDEN_HINT = '已为你清除该会话，重新提问即会新建会话。'
HTTP_ERROR_MESSAGE = '请求未完成（HTTP 状态码 {status}），请稍后重试；如持续失败请联系管理员。'


def classify_ask_response(status_code: int, body) -> dict:
    """把 `POST /ask` 的响应映射成界面决策。

    返回字段：
    - ``kind``：``ok`` / ``session_forbidden`` / ``http_error``
    - ``message``：可直接展示的固定文案（不含响应体原文）
    - ``hint``：仅会话失效时给出的重置引导
    - ``reset_session``：是否应丢弃本地保存的 ``session_id``
    - ``result``：仅 ``ok`` 时携带解析后的响应体
    """
    if status_code == 403 and isinstance(body, dict) and body.get('error_code') == SESSION_CONTEXT_FORBIDDEN_CODE:
        return {
            'kind': 'session_forbidden',
            'message': SESSION_CONTEXT_FORBIDDEN_MESSAGE,
            'hint': SESSION_FORBIDDEN_HINT,
            'reset_session': True,
            'result': None,
        }
    if status_code != 200:
        return {
            'kind': 'http_error',
            'message': HTTP_ERROR_MESSAGE.format(status=int(status_code)),
            'hint': '',
            'reset_session': False,
            'result': None,
        }
    return {
        'kind': 'ok',
        'message': '',
        'hint': '',
        'reset_session': False,
        'result': body if isinstance(body, dict) else {},
    }
