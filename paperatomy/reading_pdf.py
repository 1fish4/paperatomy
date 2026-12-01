"""Get openly available PDFs from the locations indexed for a saved work."""

from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import time
from html.parser import HTMLParser
from urllib.parse import quote, urljoin, urlsplit

MAX_BYTES = 40 * 1024 * 1024
MAX_SOURCES = 3
MAX_HTML_BYTES = 256 * 1024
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


class _PDFLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta" and (attrs.get("name") or "").lower() == "citation_pdf_url":
            self.links.append(attrs.get("content"))
        elif (tag == "link" and "alternate" in (attrs.get("rel") or "").lower().split()
              and (attrs.get("type") or "").lower() == "application/pdf"):
            self.links.append(attrs.get("href"))


def _fetch_candidate(url, deadline, referrer=""):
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
            headers = {
                "User-Agent": "Paperatomy (open-source paper reader)",
                "Accept": "application/pdf, application/octet-stream;q=0.9, text/html;q=0.8",
                "Accept-Encoding": "identity",
            }
            if _web_url(referrer) and urlsplit(referrer).hostname == parts.hostname:
                referrer_path = quote(urlsplit(referrer).path or "/", safe="/%:@!$&'()*+,;=-._~")
                headers["Referer"] = f"https://{host}{referrer_path}"
            conn.request("GET", path, headers=headers)
            with conn.getresponse() as response:
                if response.status in _REDIRECTS and response.getheader("Location"):
                    url = urljoin(url, response.getheader("Location"))
                    continue
                if response.status != 200:
                    raise PDFUnavailable(f"全文来源返回 HTTP {response.status}")
                mime = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
                content = bytearray(response.read(5))
                is_pdf = content.startswith(b"%PDF-")
                if not is_pdf and mime not in {"text/html", "application/xhtml+xml", ""}:
                    raise PDFUnavailable("全文来源返回的内容不是 PDF")
                limit = MAX_BYTES if is_pdf else MAX_HTML_BYTES
                if is_pdf and response.length is not None and response.length + len(content) > limit:
                    raise PDFUnavailable("PDF 超过 40 MB 上限")
                while is_pdf or len(content) < limit:
                    connection.settimeout(_remaining(deadline))
                    remaining = 65536 if is_pdf else min(65536, limit - len(content))
                    data = response.read1(remaining)
                    if not data:
                        break
                    content.extend(data)
                    if len(content) > limit:
                        raise PDFUnavailable("PDF 超过 40 MB 上限")
                if is_pdf and response.length:
                    raise PDFUnavailable("PDF 下载未完成")
                return is_pdf, bytes(content), url
        finally:
            conn.close()
    raise PDFUnavailable("全文链接重定向次数过多")


def verify_pdf(blob):
    import fitz

    if not blob.startswith(b"%PDF-"):
        raise ValueError("文件内容不是 PDF")
    try:
        with fitz.open(stream=blob, filetype="pdf") as doc:
            if doc.page_count > 0:
                return
    except (ValueError, RuntimeError) as exc:
        raise ValueError("无法打开 PDF，文件可能已损坏") from exc
    raise ValueError("PDF 没有可读取的页面")


def download_public_pdf(urls, landing=""):
    candidates = list(dict.fromkeys([*urls[:MAX_SOURCES], *([landing] if landing else [])]))
    if not candidates:
        raise PDFUnavailable("OpenAlex 未提供可尝试的开放 PDF 来源。")
    tried = set()
    reasons = []
    for first in candidates:
        if first in tried:
            continue
        tried.add(first)
        deadline = time.monotonic() + 14.0
        try:
            is_pdf, content, final_url = _fetch_candidate(first, deadline, landing)
            if not is_pdf:
                page = _PDFLinks()
                page.feed(content.decode("utf-8", errors="replace"))
                links = (_web_url(urljoin(final_url, href.strip())) for href in page.links
                         if isinstance(href, str) and 0 < len(href.strip()) <= 2500)
                link = next((url for url in links if url and url not in tried), "")
                if not link:
                    raise PDFUnavailable("全文网页未标明公开 PDF 链接")
                tried.add(link)
                is_pdf, content, final_url = _fetch_candidate(link, deadline, final_url)
                if not is_pdf:
                    raise PDFUnavailable("网页提供的链接仍返回网页")
            verify_pdf(content)
            return content, urlsplit(final_url).hostname
        except (PDFUnavailable, ValueError) as exc:
            reasons.append(str(exc))
        except (OSError, http.client.HTTPException):
            reasons.append("无法连接来源或下载超时")
    reason = "、".join(dict.fromkeys(reasons[:2]))
    raise PDFUnavailable(f"{reason}。可在浏览器下载，然后点「导入已下载 PDF」。")
