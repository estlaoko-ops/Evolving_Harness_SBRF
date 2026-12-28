"""Private-network HTTP client. Fixed service roots, no proxy or redirect handling."""
import base64
import http.client
import ipaddress
import json
import os
import socket
import ssl
from urllib.parse import urlsplit


NETWORKS = tuple(map(ipaddress.ip_network, (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7",
)))
MAX_BODY = 8 * 1024 * 1024


def authorization(service):
    token = os.environ.get(service + "_TOKEN")
    if token:
        return "Bearer " + token
    login = os.environ.get(service + "_USER")
    password = os.environ.get(service + "_PASSWORD")
    if not login or not password:
        raise ValueError(f"{service}: задайте TOKEN либо USER и PASSWORD")
    encoded = base64.b64encode(f"{login}:{password}".encode()).decode("ascii")
    return "Basic " + encoded


def private_connection(url, loopback):
    host = url.hostname
    if not host or url.username is not None or url.query or url.fragment:
        raise ValueError("Неверный адрес сервиса")
    if loopback:
        if host not in ("127.0.0.1", "::1") or url.scheme != "http":
            raise ValueError("Шлюз LLM должен быть локальным")
        return http.client.HTTPConnection(host, url.port, timeout=60)
    if url.scheme != "https":
        raise ValueError("Для корпоративного подключения требуется HTTPS")
    port = url.port or 443
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for *_, address in addresses:
        ip = ipaddress.ip_address(address[0])
        if not any(ip in network for network in NETWORKS):
            raise ValueError("Адрес вне разрешённой корпоративной сети")
    context = ssl.create_default_context(cafile=os.environ.get("HARNESS_CA_FILE") or None)
    conn = http.client.HTTPSConnection(host, port, timeout=12, context=context)
    # Pin the TCP destination to a validated IP and retain the original TLS SNI.
    raw = socket.create_connection((addresses[0][4][0], port), timeout=12)
    try:
        conn.sock = context.wrap_socket(raw, server_hostname=host)
    except Exception:
        raw.close()
        raise
    return conn


def request(service, path="", method="GET", body=None, action=None):
    gateway = service == "HARNESS"
    variable = "HARNESS_BASE_URL" if gateway else service + "_URL"
    if not os.environ.get(variable):
        raise ValueError(f"{service}: задайте {variable}")
    url = urlsplit(os.environ[variable])
    headers = {"Authorization": authorization(service)}
    if action:
        headers["Content-Type"] = "text/xml; charset=utf-8"
        headers["SOAPAction"] = f'"http://schemas.microsoft.com/exchange/services/2006/messages/{action}"'
    else:
        headers["Accept"] = "application/json"
        if body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(body, ensure_ascii=False).encode()
    conn = private_connection(url, gateway)
    try:
        conn.request(method, url.path.rstrip("/") + path, body=body, headers=headers)
        response = conn.getresponse()
        if not 200 <= response.status < 300:
            raise RuntimeError(f"{service}: HTTP {response.status}")
        payload = response.read(MAX_BODY + 1)
        if len(payload) > MAX_BODY:
            raise ValueError(f"{service}: ответ превышает 8 МБ")
        if action:
            return payload
        return json.loads(payload) if payload else {"ok": True}
    finally:
        conn.close()
