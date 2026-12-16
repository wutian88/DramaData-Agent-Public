"""Tests explicitly opt in to public demo credentials; production defaults closed."""
import ipaddress
import socket
import pytest


def _is_local_host(host):
    if host is None or host == '':
        return True
    if isinstance(host, bytes):
        host = host.decode('ascii', errors='ignore')
    if not isinstance(host, str):
        return False
    lowered = host.strip().lower()
    if lowered in {'localhost', '127.0.0.1', '::1', '0.0.0.0', '::'}:
        return True
    try:
        return ipaddress.ip_address(lowered.split('%', 1)[0]).is_loopback
    except ValueError:
        return False


@pytest.fixture(scope='session', autouse=True)
def offline_network_guard():
    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex
    orig_sendto = socket.socket.sendto
    orig_getaddrinfo = socket.getaddrinfo

    def guarded_connect(self, address):
        if isinstance(address, tuple) and address and not _is_local_host(address[0]):
            raise RuntimeError(f'offline harness blocked connect: {address[0]}')
        return orig_connect(self, address)

    def guarded_connect_ex(self, address):
        if isinstance(address, tuple) and address and not _is_local_host(address[0]):
            raise RuntimeError(f'offline harness blocked connect_ex: {address[0]}')
        return orig_connect_ex(self, address)

    def guarded_sendto(self, data, *args):
        address = args[-1] if args else None
        if isinstance(address, tuple) and address and not _is_local_host(address[0]):
            raise RuntimeError(f'offline harness blocked sendto: {address[0]}')
        return orig_sendto(self, data, *args)

    def guarded_getaddrinfo(host, port, *args, **kwargs):
        if not _is_local_host(host):
            raise RuntimeError(f'offline harness blocked getaddrinfo: {host}')
        return orig_getaddrinfo(host, port, *args, **kwargs)

    socket.socket.connect = guarded_connect
    socket.socket.connect_ex = guarded_connect_ex
    socket.socket.sendto = guarded_sendto
    socket.getaddrinfo = guarded_getaddrinfo
    try:
        yield
    finally:
        socket.socket.connect = orig_connect
        socket.socket.connect_ex = orig_connect_ex
        socket.socket.sendto = orig_sendto
        socket.getaddrinfo = orig_getaddrinfo


@pytest.fixture(autouse=True)
def explicit_demo_auth(monkeypatch):
    monkeypatch.setenv('ALLOW_DEMO_AUTH','1')

@pytest.fixture
def add_intersection_fixture():
    def add(raw):
        for name in ['A','B','C','D']:
            raw['dim_user'].append(dict(user_id='edge-'+name,install_date='2026-01-01',install_channel_id='edge',install_campaign_id='edge',region='test',dt='2026-01-01'))
        for name in ['A','B','D']:
            raw['fact_play_event'].append(dict(event_id='edge-'+name,user_id='edge-'+name,drama_id='d0',event_type='unlock',event_time='2026-01-01T12:00:00',ingest_time='2026-01-03T12:00:00',dt='2026-01-01'))
        for name,status,dt in [('A','paid','2026-01-01'),('B','failed','2026-01-01'),('C','paid','2026-01-01'),('D','refunded','2026-01-02')]:
            raw['fact_order'].append(dict(order_id='edge-'+name,user_id='edge-'+name,amount_cents=100,status=status,pay_time=dt+'T12:00:00',dt=dt))
        return raw
    return add
