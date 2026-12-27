"""Bounded, certificate-verified download of the public GTFS feed."""
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, build_opener
import ssl

MAX_GTFS_BYTES = 128 * 1024 * 1024


class HttpsOnlyRedirect(HTTPRedirectHandler):
    """Never downgrade a verified HTTPS request to plaintext."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme != "https":
            raise ValueError("GTFS redirect must use HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download_gtfs(url: str, *, max_bytes: int = MAX_GTFS_BYTES) -> bytes:
    if urlsplit(url).scheme != "https":
        raise ValueError("GTFS URL must use HTTPS")
    if max_bytes <= 0:
        raise ValueError("GTFS file size limit must be positive")
    opener = build_opener(HTTPSHandler(context=ssl.create_default_context()), HttpsOnlyRedirect())
    with opener.open(url, timeout=90) as response:
        if urlsplit(response.geturl()).scheme != "https":
            raise ValueError("GTFS response must use HTTPS")
        data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("GTFS download exceeds size limit")
    return data
