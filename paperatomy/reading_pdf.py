"""Get openly available PDFs from the locations indexed for a saved work."""

from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import time
from urllib.parse import quote, urljoin, urlsplit

MAX_BYTES = 40 * 1024 * 1024
MAX_SOURCES = 3
_REDIRECTS = {301, 302, 303, 307, 308}


class PDFUnavailable(RuntimeError):
    pass


def _web_url(value):
    if (not isinstance(value, str) or len(value) > 2500
            or "\\" in value or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        return ""
    try:
        parts = urlsplit(value)
        port = {"https": 443, "http": 80}.get(parts.scheme)
        if (port and parts.hostname and parts.username is None and parts.password is None
                and parts.port in (None, port)):
            return value
    except ValueError:
        pass
    return ""


def access_summary(work):
    access = work.get("open_access") or {}
    best = work.get("best_oa_location") or {}
    locations = [best, *(work.get("locations") or [])]
    direct = []
    landing = ""
    for location in locations:
        if not isinstance(location, dict) or location.get("is_oa") is not True:
            continue
        landing = landing or _web_url(location.get("landing_page_url"))
        pdf = _web_url(location.get("pdf_url"))
        if pdf and pdf not in direct:
            direct.append(pdf)
    oa_url = _web_url(access.get("oa_url")) if access.get("is_oa") is True else ""
    if oa_url and urlsplit(oa_url).path.lower().endswith(".pdf") and oa_url not in direct:
        direct.append(oa_url)
    if access.get("is_oa") is True or any(
        isinstance(location, dict) and location.get("is_oa") is True for location in locations
    ):
        status = "open"
    elif access.get("is_oa") is False:
        status = "not_indexed"
    else:
        status = "unknown"
    return {"status": status, "landing": landing or oa_url, "pdf_urls": direct[:MAX_SOURCES]}


def _public_addresses(host):
    if "." not in host or "%" in host:
        raise PDFUnavailable("全文链接的主机无效")
    entries = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(entry[4][0] for entry in entries))
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if (not ip.is_global or ip.is_multicast or ip.is_reserved
                or (ip.version == 6 and (ip.sixtofour or ip.teredo))):
            raise PDFUnavailable("全文链接指向非公开网络地址")
    if not addresses:
        raise PDFUnavailable("找不到全文来源")
    return addresses


def _remaining(deadline):
    delay = deadline - time.monotonic()
    if delay <= 0:
        raise TimeoutError("获取 PDF 超时")
    return min(delay, 8.0)


def _open_https(host, deadline):
    # Connect to the inspected address directly and validate TLS against the
    # original hostname. This keeps DNS re-resolution from changing the target.
    context = ssl.create_default_context()
    addresses = _public_addresses(host)
    for address in addresses[:4]:
        try:
            raw = socket.create_connection((address, 443), timeout=_remaining(deadline))
            try:
                raw.settimeout(_remaining(deadline))
                return context.wrap_socket(raw, server_hostname=host)
            except (OSError, ValueError):
                raw.close()
                raise
        except OSError:
            continue
    raise PDFUnavailable("无法连接全文来源")


def _download(url, deadline):
    for _ in range(5):
        if not _web_url(url):
            raise PDFUnavailable("全文链接格式无效")
        parts = urlsplit(url)
        if parts.scheme == "http":
            # Try the encrypted endpoint for historical HTTP metadata.
            url = parts._replace(scheme="https", netloc=parts.hostname).geturl()
            parts = urlsplit(url)
        host = parts.hostname.encode("idna").decode("ascii")
        path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
        if parts.query:
            path += "?" + quote(parts.query, safe="/?%:@!$&'()*+,;=-._~")
        conn = http.client.HTTPSConnection(host, timeout=_remaining(deadline))
        try:
            connection = _open_https(host, deadline)
            conn.sock = connection
            conn.request("GET", path, headers={
                "User-Agent": "Paperatomy (open-source paper reader)",
                "Accept": "application/pdf, application/octet-stream;q=0.9",
                "Accept-Encoding": "identity",
            })
            with conn.getresponse() as response:
                if response.status in _REDIRECTS and response.getheader("Location"):
                    url = urljoin(url, response.getheader("Location"))
                    continue
                if response.status != 200:
                    raise PDFUnavailable("全文来源拒绝或无法提供 PDF")
                if response.length is not None and response.length > MAX_BYTES:
                    raise PDFUnavailable("PDF 超过 40 MB 上限")
                content = bytearray()
                while True:
                    connection.settimeout(_remaining(deadline))
                    data = response.read1(65536)
                    if not data:
                        break
                    content.extend(data)
                    if len(content) >= 5 and not content.startswith(b"%PDF-"):
                        raise PDFUnavailable("全文来源返回的内容不是 PDF")
                    if len(content) > MAX_BYTES:
                        raise PDFUnavailable("PDF 超过 40 MB 上限")
                if response.length or not content.startswith(b"%PDF-"):
                    raise PDFUnavailable("全文来源返回的内容不是 PDF")
                return bytes(content), host
        finally:
            conn.close()
    raise PDFUnavailable("全文链接重定向次数过多")


def download_public_pdf(urls):
    if not urls:
        raise PDFUnavailable("OpenAlex 未提供可直接下载的开放 PDF，可尝试打开全文页面。")
    for url in urls[:MAX_SOURCES]:
        try:
            blob, host = _download(url, time.monotonic() + 14.0)
            import fitz

            with fitz.open(stream=blob, filetype="pdf") as doc:
                if doc.page_count < 1:
                    continue
            return blob, host
        except (OSError, ValueError, http.client.HTTPException, RuntimeError):
            continue
    raise PDFUnavailable("开放 PDF 链接暂未下载成功。来源可能限制自动下载、链接失效或文件超过 40 MB。")
