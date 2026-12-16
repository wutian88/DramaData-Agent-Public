"""Isolated synthetic application-state smoke. Run from repo root on local Linux Docker."""
import argparse
import os
from tempfile import TemporaryDirectory
from pathlib import Path
import secrets
import socket
import subprocess
import sys


def loopback_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def tls_config(directory):
    """A short-lived self-signed trust anchor for this loopback smoke only."""
    cert = directory / 'cert.pem'
    subprocess.run([
        'openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
        '-subj', '/CN=127.0.0.1', '-addext', 'subjectAltName=IP:127.0.0.1',
        '-keyout', str(directory / 'key.pem'), '-out', str(cert),
    ], check=True, timeout=20, capture_output=True)
    override = directory / 'tls.yml'
    override.write_text(f"""services:
  knowledge-vector:
    environment:
      QDRANT__SERVICE__ENABLE_TLS: "true"
      QDRANT__TLS__CERT: /tls/cert.pem
      QDRANT__TLS__KEY: /tls/key.pem
    volumes:
      - "{directory}:/tls:ro"
""", encoding='utf8')
    return cert, override


def verify_tls(port, cert):
    import ssl
    import time

    def handshake(ctx):
        with socket.create_connection(('127.0.0.1', port), timeout=3) as raw:
            with ctx.wrap_socket(raw, server_hostname='127.0.0.1') as conn:
                return conn.version()

    trusted = ssl.create_default_context(cafile=str(cert))
    for attempt in range(20):
        try:
            version = handshake(trusted)
            break
        except ssl.SSLCertVerificationError:
            raise
        except OSError:
            if attempt == 19:
                raise
            time.sleep(0.5)
    try:
        handshake(ssl.create_default_context())
    except ssl.SSLCertVerificationError:
        print('Qdrant', version, 'trusted handshake OK, untrusted issuer rejected', flush=True)
    else:
        raise RuntimeError('Unexpected trust of isolated test certificate')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--benchmark', action='store_true')
    with TemporaryDirectory(prefix='drama-tls-') as tmp:
        verify(Path(tmp), parser.parse_args().benchmark)


def verify(tmp, benchmark):
    import psycopg
    from psycopg import sql

    project = 'drama-verify-' + secrets.token_hex(6)
    print('Isolated compose project:', project, flush=True)
    pg_port, vector_port = loopback_port(), loopback_port()
    if pg_port == vector_port:
        raise RuntimeError('Retry with distinct ports')
    password, key, runtime = (secrets.token_hex(24) for _ in range(3))
    env = dict(os.environ, STAGE2_POSTGRES_PASSWORD=password, STAGE2_QDRANT_API_KEY=key,
               STAGE2_POSTGRES_PORT=str(pg_port), STAGE2_QDRANT_PORT=str(vector_port))
    env.pop('DOCKER_CONTEXT', None)
    env['DOCKER_HOST'] = 'unix:///var/run/docker.sock'
    cert, override = tls_config(tmp)
    compose = ['docker', 'compose', '--env-file', '/dev/null', '-p', project,
               '-f', 'infra/docker-compose.stage2.yml', '-f', str(override)]

    def docker(*args, data=None):
        return subprocess.run([*compose, *args], env=env, input=data, check=True,
                              stdout=subprocess.PIPE, timeout=120).stdout

    def db(name):
        return psycopg.connect(host='127.0.0.1', port=pg_port, user='drama_app_admin',
                               password=password, dbname=name, autocommit=True, connect_timeout=5)

    def snapshot(name):
        with db(name) as conn:
            tables = conn.execute("SELECT tablename FROM pg_tables WHERE schemaname='app_state'").fetchall()
            return {t: conn.execute(sql.SQL('SELECT to_jsonb(r) FROM app_state.{} r ORDER BY 1')
                                    .format(sql.Identifier(t))).fetchall() for t, in tables}

    try:
        docker('up', '-d', '--wait', '--wait-timeout', '60', '--pull', 'never')
        verify_tls(vector_port, cert)
        with db('dramadata_app') as conn:
            conn.execute(Path('infra/stage2_application_schema.sql').read_text(encoding='utf8'))
            conn.execute(sql.SQL('CREATE ROLE drama_app_test LOGIN PASSWORD {} IN ROLE drama_app_runtime')
                         .format(sql.Literal(runtime)))
            conn.execute('CREATE DATABASE restored_app')
        test_env = dict(os.environ, LLM_MODE='mock', LLM_ALLOW_LIVE='0', ALLOW_DEMO_AUTH='1', DRAMA_AUTH_CONFIG='', KNOWLEDGE_ALLOW_GEMINI='0',
                        KNOWLEDGE_ALLOW_PAID='0', KNOWLEDGE_ALLOW_SILICONFLOW='0',
                        STAGE2_SQLITE_ROLLBACK='0',
                        STAGE2_APP_DSN=f'postgresql://drama_app_test:{runtime}@127.0.0.1:{pg_port}/dramadata_app',
                        KNOWLEDGE_STAGE2_QDRANT_KEY=key,
                        KNOWLEDGE_STAGE2_QDRANT_CA=str(cert),
                        KNOWLEDGE_STAGE2_QDRANT_URL=f'https://127.0.0.1:{vector_port}')
        result = subprocess.run([sys.executable, '-m', 'pytest', '-q', '--tb=short',
                                 'tests/test_stage2_application_pg.py'], env=test_env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=600)
        output = result.stdout.decode(errors='replace')
        for secret in (password, key, runtime):
            output = output.replace(secret, '[hidden]')
        print(output, flush=True)
        result.check_returncode()
        if benchmark:
            from scripts.application_benchmark import run
            from unittest.mock import patch
            with patch.dict(os.environ, test_env, MAX_CONCURRENT_QUERIES='4', QUERY_QUEUE_WAIT_MS='0'):
                run(test_env['STAGE2_APP_DSN'])
            # Collect plans after timing; synthetic rows never enter the restored data.
            with db('dramadata_app') as conn, conn.transaction() as tx:
                conn.execute("""INSERT INTO app_state.sessions(id, owner, updated)
                                SELECT 'probe-' || i, 'probe', now() FROM generate_series(1,10000) i""")
                conn.execute("""INSERT INTO app_state.requests(id, session_id, owner, status, created_at, lease_until)
                                SELECT id, id, owner, 'running', now(), now() + interval '5 minutes'
                                FROM app_state.sessions WHERE owner='probe'""")
                conn.execute('ANALYZE app_state.sessions')
                conn.execute('ANALYZE app_state.requests')
                conn.execute('SET LOCAL ROLE drama_app_test')
                for query in (
                    "SELECT owner, plan, updated FROM app_state.sessions WHERE id='probe-5000'",
                    "SELECT id FROM app_state.requests WHERE session_id='probe-5000' AND owner='probe' "
                    "AND status='running' AND lease_until <= now()",
                ):
                    plan = conn.execute('EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) ' + query).fetchone()[0][0]
                    node = plan['Plan']
                    print('probe-plan', node['Node Type'], node.get('Index Name'), plan['Execution Time'])
                raise psycopg.Rollback(tx)
        cmd = ('exec', '-T', 'application-db')
        backup = docker(*cmd, 'pg_dump', '-Fc', '-U', 'drama_app_admin', 'dramadata_app')
        docker(*cmd, 'pg_restore', '-e', '-U', 'drama_app_admin', '-d', 'restored_app', data=backup)
        source = snapshot('dramadata_app')
        if not source.get('traces') or source != snapshot('restored_app'):
            raise RuntimeError('Restored data mismatch or no traces')
        print('Restore matched:', {t: len(rows) for t, rows in source.items()})
    finally:
        docker('down')  # Keep named volumes for inspection.


if __name__ == '__main__':
    main()
