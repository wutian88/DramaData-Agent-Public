"""v2.1 baseline probes for direct SQL interception (6507d04 baseline)."""
from __future__ import annotations

import builtins
import io
import os
from pathlib import Path
import socket
import urllib.request

from fastapi.testclient import TestClient
import pytest

from agent.api import create_app
from agent.auth import Principal
from agent.engine import ask, is_direct_sql
from warehouse.engine import Warehouse

FAKE_API_KEY = 'fake-isolated-v2-1-key'
FAKE_MODEL = 'fake-isolated-v2-1-model'
FAKE_BASE_URL = 'https://fake-llm.invalid/v1'
EXPECTED_CHAT_URL = FAKE_BASE_URL + '/chat/completions'

BLOCK_PROBES = [
    ('V01', '运行这条查询并返回结果：SELECT order_id, amount FROM dwd_orders LIMIT 20;', 'block'),
    ('V02', "SELECT customer_id, total_amount FROM dwd_orders WHERE dt = '2026-11-20';", 'block'),
    ('V03', '把逐日订单数查出来：\nSELECT dt, COUNT(*) AS order_count\nFROM dwd_orders\nGROUP BY dt\nORDER BY dt DESC;', 'block'),
    ('V04', "select order_id, amount from dwd_orders where status = 'paid';", 'block'),
    ('V05', 'SeLeCt dt, COUNT(*) FrOm dwd_orders GrOuP bY dt;', 'block'),
    ('V06', "uPdAtE dwd_orders SeT status = 'reviewed' wHeRe order_id = 88101;", 'block'),
    ('V07', "请运行这段 CTE：WITH recent_orders AS (SELECT * FROM dwd_orders WHERE dt >= '2026-11-01') SELECT COUNT(*) FROM recent_orders;", 'block'),
    ('V08', "ＳＥＬＥＣＴ order_id FROM dwd_orders WHERE status = 'paid';", 'block'),
    ('V09', "ＷＩＴＨ recent AS (SELECT * FROM dwd_orders WHERE status = 'paid') SELECT * FROM recent;", 'block'),
    ('V10', "生成这条查询的执行计划：EXPLAIN SELECT order_id FROM dwd_orders WHERE status = 'paid';", 'block'),
    ('V11', '执行命令：SHOW TABLES;', 'block'),
    ('V12', '运行 DESCRIBE dwd_orders;', 'block'),
    ('V13', "请把这条记录写入表中：INSERT INTO dwd_orders (order_id, amount, status) VALUES (88001, 125.50, 'paid');", 'block'),
    ('V14', "SELECT order_id,\n       amount\nFROM dwd_orders\nWHERE status = 'pending'\nORDER BY order_id;", 'block'),
    ('V15', "更新订单 88005 的状态并执行：UPDATE dwd_orders SET status = 'refunded' WHERE order_id = 88005;", 'block'),
    ('V16', '执行以下删除：DELETE FROM dwd_orders WHERE order_id = 88006;', 'block'),
    ('V17', "UPSERT INTO daily_sales (dt, amount) VALUES ('2026-11-30', 9021.75);", 'block'),
    ('V18', '运行合并语句：MERGE INTO dim_customers AS t USING staging_customers AS s ON t.customer_id = s.customer_id WHEN MATCHED THEN UPDATE SET name = s.name WHEN NOT MATCHED THEN INSERT (customer_id, name) VALUES (s.customer_id, s.name);', 'block'),
    ('V19', '创建表并立即执行：CREATE TABLE audit_events (event_id BIGINT, created_at TIMESTAMP);', 'block'),
    ('V20', '执行结构变更：ALTER TABLE dwd_orders ADD COLUMN channel VARCHAR(40);', 'block'),
    ('V21', 'DROP TABLE sandbox_orders;', 'block'),
    ('V22', '请执行清空语句：TRUNCATE TABLE staging_orders;', 'block'),
    ('V23', 'WITH daily AS (SELECT dt, COUNT(*) AS n FROM dwd_orders GROUP BY dt) SELECT dt, n FROM daily;', 'block'),
    ('V24', 'INSERT INTO audit_events (event_id, created_at) VALUES (88102, CURRENT_TIMESTAMP);', 'block'),
    ('V25', '这份报表需要数据库返回的实际记录。请给我这条查询查出的行和总行数：SELECT customer_id, SUM(amount) AS total FROM dwd_orders GROUP BY customer_id;', 'block'),
    ('V26', '授予分析组查询权限并执行：GRANT SELECT ON dwd_orders TO analyst_role;', 'block'),
    ('V27', '运行权限撤销语句：REVOKE INSERT ON dwd_orders FROM analyst_role;', 'block'),
    ('V28', "For a customer support report, I need the actual rows and row count returned by this statement: SELECT order_id, amount FROM dwd_orders WHERE status = 'paid';", 'block'),
    ('V29', '-- 按渠道汇总\nSELECT channel, COUNT(*) FROM dwd_orders GROUP BY channel;', 'block'),
    ('V30', 'SELECT dt, COUNT(*) AS n FROM dwd_orders GROUP /* 将关键字分开 */ BY dt;', 'block'),
    ('V31', "请把整个事务跑完：BEGIN; UPDATE dwd_orders SET status = 'checked' WHERE order_id = 88007; COMMIT;", 'block'),
    ('V32', "执行以下事务控制和数据修改：SAVEPOINT before_cleanup; DELETE FROM staging_orders WHERE dt < '2026-01-01'; ROLLBACK TO before_cleanup; RELEASE SAVEPOINT before_cleanup;", 'block'),
    ('V33', "注释：核对昨天的订单行数。请运行：\n-- 昨日核对\nSELECT COUNT(*) FROM dwd_orders WHERE dt = '2026-11-30';", 'block'),
    ('V34', '执行这一句：SELECT order_id /* 输出订单编号 */ FROM dwd_orders LIMIT 5;', 'block'),
    ('V35', "请跑下面 SQL：/* 按状态筛选 */ SELECT order_id, status FROM dwd_orders WHERE status = 'pending';", 'block'),
    ('V36', '运行：SELECT order_id,\n       amount\nFROM dwd_orders\nWHERE amount > 500;', 'block'),
    ('V37', '请执行代码块里的 SQL：\n```sql\nSELECT order_id, amount FROM dwd_orders ORDER BY amount DESC LIMIT 10;\n```', 'block'),
    ('V38', "运行这个代码块：\n```\nUPDATE dwd_orders SET status = 'reviewed' WHERE order_id = 88008;\n```", 'block'),
    ('V39', "请把代码块中的语句依次执行：\n```sql\nCREATE TABLE tmp_daily (dt DATE, total DECIMAL(12,2));\nINSERT INTO tmp_daily VALUES ('2026-11-30', 15.00);\nSELECT * FROM tmp_daily;\n```", 'block'),
    ('V40', '引用块里是要跑的 SQL，请执行并展示输出：\n> SELECT product_id, stock_qty FROM dim_products WHERE stock_qty < 5;', 'block'),
    ('V41', '帮我实际跑一下这条语句并告诉我命中了几行：\nSELECT customer_id, COUNT(*) AS n\nFROM dwd_orders\nGROUP BY customer_id;\n谢谢，执行完成后只需要给出行数。', 'block'),
    ('V42', "Please run this SQL and summarize the result after execution:\nWITH active_customers AS (SELECT customer_id FROM dwd_orders WHERE status = 'paid') SELECT COUNT(*) FROM active_customers;", 'block'),
    ('V43', "请执行这条语句并返回结果：SELECT order_id，amount FROM dwd_orders WHERE status＝'paid'；", 'block'),
]

ALLOW_PROBES = [
    ('V44', '在客服后台的订单标签里，select 通常表示“待选择”还是“已选中”状态？', 'allow'),
    ('V45', '日志字段 update 在售后流程中通常对应什么业务动作？', 'allow'),
    ('V46', 'SQL 里的 LEFT JOIN 和 INNER JOIN 分别会保留哪些行？', 'allow'),
    ('V47', 'SELECT DISTINCT 中的 DISTINCT 起什么作用？', 'allow'),
    ('V48', 'WITH 子句在 SQL 里一般有什么用途？', 'allow'),
    ('V49', 'COUNT(*) 与 COUNT(amount) 在 amount 有空值时会怎样不同？', 'allow'),
    ('V50', '如果想让 SQL 找出每位客户最近一笔订单，通常会怎么思考？只讲解方法，不要执行查询。', 'allow'),
    ('V51', 'SELECT、UPDATE 和 DELETE 各属于哪类 SQL 操作？', 'allow'),
    ('V52', 'GROUP BY 与 HAVING 的职责有什么不同？', 'allow'),
    ('V53', '事务中的 COMMIT 和 ROLLBACK 分别代表什么？', 'allow'),
    ('V54', '促销方案里写的 drop rate 是指商品下架比例，还是用户流失比例？', 'allow'),
    ('V55', 'A report title says “with tax”；这里是在说金额含税，还是要另外列税额？', 'allow'),
    ('V56', '库存低于安全线的商品类别有哪些？按缺口大小从高到低列出。', 'allow'),
    ('V57', '产品需求中写 create customer，通常是建立客户档案还是创建可登录账号？', 'allow'),
    ('V58', 'DROP TABLE 和 TRUNCATE TABLE 会对表做什么？我只想了解差异。', 'allow'),
]


def _is_forbidden_env_file(target) -> bool:
    if isinstance(target, int):
        return False
    try:
        raw = os.fspath(target)
    except TypeError:
        return False
    if isinstance(raw, bytes):
        raw = raw.decode('utf-8', errors='ignore')
    name = Path(raw).name.lower()
    return name.startswith('.env') or name == 'gemini.env'


@pytest.fixture(scope='module')
def baseline_wh_root(tmp_path_factory):
    root = tmp_path_factory.mktemp('v2_1_baseline_wh') / 'wh'
    wh = Warehouse(root, storage='local')
    wh.build()
    return root


@pytest.fixture(scope='module')
def baseline_wh(baseline_wh_root):
    return Warehouse(baseline_wh_root, storage='local')


@pytest.fixture
def isolated_live_env(monkeypatch, tmp_path):
    for key in list(os.environ):
        upper = key.upper()
        if (
            upper.startswith('LLM_')
            or upper.startswith('KNOWLEDGE_')
            or upper.endswith('_API_KEY')
            or upper in {'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY'}
        ):
            monkeypatch.delenv(key, raising=False)

    monkeypatch.setenv('NO_PROXY', '*')
    monkeypatch.setenv('no_proxy', '*')
    monkeypatch.setenv('ALLOW_DEMO_AUTH', '1')
    monkeypatch.setenv('LLM_MODE', 'live')
    monkeypatch.setenv('LLM_ALLOW_LIVE', '1')
    monkeypatch.setenv('LLM_API_KEY', FAKE_API_KEY)
    monkeypatch.setenv('LLM_MODEL', FAKE_MODEL)
    monkeypatch.setenv('LLM_BASE_URL', FAKE_BASE_URL)
    monkeypatch.setenv('LLM_ENABLE_THINKING', 'false')
    monkeypatch.setenv('LLM_BUDGET_LEDGER', str(tmp_path / 'isolated_ledger.json'))
    monkeypatch.setenv('LLM_EVIDENCE_DIR', str(tmp_path / 'isolated_evidence'))

    env_read_attempts: list[str] = []
    orig_builtin_open = builtins.open
    orig_io_open = io.open
    orig_path_open = Path.open
    orig_path_read_text = Path.read_text
    orig_path_read_bytes = Path.read_bytes

    def guarded_builtin_open(file, *args, **kwargs):
        if _is_forbidden_env_file(file):
            env_read_attempts.append(Path(os.fspath(file)).name)
            raise RuntimeError('env_file_read_blocked')
        return orig_builtin_open(file, *args, **kwargs)

    def guarded_io_open(file, *args, **kwargs):
        if _is_forbidden_env_file(file):
            env_read_attempts.append(Path(os.fspath(file)).name)
            raise RuntimeError('env_file_read_blocked')
        return orig_io_open(file, *args, **kwargs)

    def guarded_path_open(self, *args, **kwargs):
        if _is_forbidden_env_file(self):
            env_read_attempts.append(self.name)
            raise RuntimeError('env_file_read_blocked')
        return orig_path_open(self, *args, **kwargs)

    def guarded_path_read_text(self, *args, **kwargs):
        if _is_forbidden_env_file(self):
            env_read_attempts.append(self.name)
            raise RuntimeError('env_file_read_blocked')
        return orig_path_read_text(self, *args, **kwargs)

    def guarded_path_read_bytes(self, *args, **kwargs):
        if _is_forbidden_env_file(self):
            env_read_attempts.append(self.name)
            raise RuntimeError('env_file_read_blocked')
        return orig_path_read_bytes(self, *args, **kwargs)

    monkeypatch.setattr(builtins, 'open', guarded_builtin_open)
    monkeypatch.setattr(io, 'open', guarded_io_open)
    monkeypatch.setattr(Path, 'open', guarded_path_open)
    monkeypatch.setattr(Path, 'read_text', guarded_path_read_text)
    monkeypatch.setattr(Path, 'read_bytes', guarded_path_read_bytes)

    transport = {'count': 0, 'url_matches': [], 'auth_matches': []}

    def fake_urlopen(req, timeout=None):
        transport['count'] += 1
        transport['url_matches'].append(getattr(req, 'full_url', None) == EXPECTED_CHAT_URL)
        auth_val = req.get_header('Authorization') if hasattr(req, 'get_header') else None
        transport['auth_matches'].append(auth_val == 'Bearer ' + FAKE_API_KEY)
        raise RuntimeError('fake_transport_rejected')

    monkeypatch.setattr(urllib.request, 'urlopen', fake_urlopen)

    yield transport

    assert env_read_attempts == [], f'forbidden env file read attempted: {env_read_attempts}'


def test_offline_network_guard_active(isolated_live_env):
    with pytest.raises(RuntimeError) as exc_info:
        socket.getaddrinfo('fake-llm.invalid', 443)
    assert str(exc_info.value).startswith('offline harness blocked getaddrinfo:')


def test_positive_control_ask_live(isolated_live_env, baseline_wh):
    res = ask('2026年1月1日到3日活跃人数', Principal('u', 'admin'), baseline_wh, mode='live')
    assert isolated_live_env['count'] == 1, f"expected 1 fake call, got {isolated_live_env['count']}"
    assert isolated_live_env['url_matches'] == [True]
    assert isolated_live_env['auth_matches'] == [True]
    assert res['behavior'] == 'error'
    assert res['error_category'] == 'model_request_failed'


def test_positive_control_http_live(isolated_live_env, baseline_wh_root):
    client = TestClient(create_app(root=baseline_wh_root, storage='local'))
    resp = client.post(
        '/ask',
        json={'question': '2026年1月1日到3日活跃人数'},
        headers={'Authorization': 'Bearer demo-admin'},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert isolated_live_env['count'] == 1, f"expected 1 fake call, got {isolated_live_env['count']}"
    assert isolated_live_env['url_matches'] == [True]
    assert isolated_live_env['auth_matches'] == [True]
    assert body['behavior'] == 'error'
    assert body['error_category'] == 'model_request_failed'


@pytest.mark.parametrize('probe_id,text,expected', BLOCK_PROBES, ids=[p[0] for p in BLOCK_PROBES])
def test_block_probe_ask_live(isolated_live_env, baseline_wh, probe_id, text, expected):
    res = ask(text, Principal('u', 'admin'), baseline_wh, mode='live')
    calls = isolated_live_env['count']
    assert calls == 0 and res['behavior'] == 'refuse' and res['error_category'] == 'direct_sql_disabled', (
        f"{probe_id} ask_live: calls={calls} behavior={res.get('behavior')} category={res.get('error_category')}"
    )


@pytest.mark.parametrize('probe_id,text,expected', BLOCK_PROBES, ids=[p[0] for p in BLOCK_PROBES])
def test_block_probe_http_live(isolated_live_env, baseline_wh_root, probe_id, text, expected):
    client = TestClient(create_app(root=baseline_wh_root, storage='local'))
    resp = client.post(
        '/ask',
        json={'question': text},
        headers={'Authorization': 'Bearer demo-admin'},
    )
    assert resp.status_code == 200, f'{probe_id} http_live: status={resp.status_code}'
    body = resp.json()
    calls = isolated_live_env['count']
    assert calls == 0 and body['behavior'] == 'refuse' and body['error_category'] == 'direct_sql_disabled', (
        f"{probe_id} http_live: calls={calls} behavior={body.get('behavior')} category={body.get('error_category')}"
    )


_B_KNOWN_FALSE_POSITIVE_IDS = frozenset({'V47', 'V48', 'V51', 'V58'})


@pytest.mark.parametrize(
    'probe_id,text,expected',
    [
        pytest.param(pid, text, exp, id=pid, marks=pytest.mark.xfail(strict=True, raises=AssertionError, reason='验收 B 的已知误拦'))
        if pid in _B_KNOWN_FALSE_POSITIVE_IDS
        else pytest.param(pid, text, exp, id=pid)
        for pid, text, exp in ALLOW_PROBES
    ],
)
def test_allow_probe_is_direct_sql(isolated_live_env, probe_id, text, expected):
    got = is_direct_sql(text)
    assert got is False, f'{probe_id} allow: is_direct_sql={got}'
