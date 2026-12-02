"""Deny external connections; loopback is needed by Windows asyncio socketpair."""
import ipaddress
import socket
import pytest


@pytest.fixture(autouse=True)
def forbid_network(monkeypatch):
    connect, connect_ex = socket.socket.connect, socket.socket.connect_ex
    getaddrinfo = socket.getaddrinfo
    def local(host):
        try:
            return ipaddress.ip_address(str(host)).is_loopback
        except ValueError:
            return False
    def guarded_connect(self, address):
        if not isinstance(address, tuple) or not local(address[0]):
            raise AssertionError("Tests must not connect to external hosts")
        return connect(self, address)
    def guarded_connect_ex(self, address):
        if not isinstance(address, tuple) or not local(address[0]):
            raise AssertionError("Tests must not connect to external hosts")
        return connect_ex(self, address)
    def guarded_dns(host, *args, **kwargs):
        if not local(host):
            raise AssertionError("Tests must not resolve external hosts")
        return getaddrinfo(host, *args, **kwargs)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_dns)
