"""Public, allowlisted HTTPS direct-download sources (no cookies, credentials or access
bypass): plain .mp4 links, and swamedia.co.tz's own /api/swahilicinema.php?action=download
endpoint, which itself 302-redirects to a presigned Wasabi S3 object URL."""
import hashlib, ipaddress, os, socket, shutil
from dataclasses import dataclass
from urllib.parse import urlparse, urljoin, unquote, parse_qs
from .drive import DriveFile, DriveError
from .policy import has_adult_marker

@dataclass(frozen=True)
class DirectRef:
    kind: str
    id: str
    url: str


def allowed_hosts():
    """Hosts a catalog/episode source URL is allowed to point at directly."""
    return {"swamedia.co.tz"} | {h.strip().lower() for h in os.environ.get("SWAMEDIA_MP4_HOSTS", "").split(",") if h.strip()}


def _host_allowed(hostname):
    """allowed_hosts() PLUS swamedia.co.tz's own download-redirect target (Wasabi S3) --
    never a separate site the record itself points at, only where swamedia's own
    /api/swahilicinema.php?action=download redirects to after we've already validated the
    original URL. Kept as a hostname suffix match since Wasabi may use other regions."""
    h = (hostname or "").lower()
    return h in allowed_hosts() or h.endswith(".wasabisys.com")


def valid_url(url):
    try:
        u = urlparse(url)
        return u.scheme == "https" and _host_allowed(u.hostname) and not u.username and not u.password and u.port in (None, 443)
    except ValueError:
        return False


def _is_swahilicinema_download(url):
    u = urlparse(url)
    return (u.hostname or "").lower() == "swamedia.co.tz" and u.path.lower() == "/api/swahilicinema.php" \
        and parse_qs(u.query).get("action") == ["download"]


def direct_ref(url):
    """Recognize a plain .mp4 link OR swamedia.co.tz's own swahilicinema download-action
    link (which the server itself 302-redirects to a signed Wasabi S3 .mp4 URL -- the
    actual file-type check happens again, by Content-Type, in download_mp4() below)."""
    if not valid_url(url):
        return None
    path = urlparse(url).path.lower()
    if not (path.endswith(".mp4") or _is_swahilicinema_download(url)):
        return None
    return DirectRef("mp4", "mp4-" + hashlib.sha256(url.encode()).hexdigest()[:24], url)


def direct_file(ref):
    u = urlparse(ref.url)
    if u.path.lower().endswith(".mp4"):
        name = unquote(u.path.rsplit("/", 1)[-1])
    else:
        slug = (parse_qs(u.query).get("slug") or [""])[0]
        name = (unquote(slug).strip() or "download") + ".mp4"
    f = DriveFile(ref.id, name, "video/mp4", None,
                  hashlib.sha256(ref.url.encode()).hexdigest(), None, None, ())
    if has_adult_marker(f.name):
        f.status, f.reason = "excluded", "adult_marker_in_name_or_path"
    f.source_url = ref.url
    return f


def validate_destination(url):
    if not valid_url(url):
        raise DriveError("permission", "MP4 host not allowlisted")
    try:
        addresses = socket.getaddrinfo(urlparse(url).hostname, 443, type=socket.SOCK_STREAM)
    except OSError:
        raise DriveError("network", "MP4 DNS failed") from None
    if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
        raise DriveError("permission", "Non-public MP4 destination")


def download_mp4(url, dest, session=None):
    import requests
    client = session or requests.Session()
    client.trust_env = False
    limit = int(os.environ.get("SWAMEDIA_MAX_MP4_BYTES", str(4 * 1024**3)))
    try:
        for _ in range(6):
            validate_destination(url)
            client.cookies.clear()
            response = client.get(url, stream=True, timeout=(15, 60), allow_redirects=False,
                                  headers={"User-Agent": "swamedia-converter/1.0"})
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("Location")
                response.close()
                if not location:
                    raise DriveError("network", "Missing redirect target")
                url = urljoin(url, location)
                continue
            try:
                if response.status_code in (401, 403):
                    raise DriveError("permission", "MP4 access denied")
                if response.status_code != 200:
                    raise DriveError("network", f"MP4 HTTP {response.status_code}")
                mime = response.headers.get("Content-Type", "").split(";")[0].lower()
                if mime not in {"video/mp4", "application/octet-stream"}:
                    raise DriveError("html", "Not an MP4 response")
                expected = int(response.headers.get("Content-Length", 0))
                if expected > limit:
                    raise DriveError("size", "MP4 exceeds size limit")
                total = 0
                with open(dest, "wb") as out:
                    for chunk in response.iter_content(1024 * 1024):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > limit or shutil.disk_usage(os.path.dirname(dest) or ".").free < len(chunk) + 128*1024**2:
                            raise DriveError("size", "MP4 size/disk guard")
                        out.write(chunk)
                if total == 0 or (expected and total != expected):
                    raise DriveError("size", "Incomplete MP4")
                with open(dest, "rb") as check:
                    if b"ftyp" not in check.read(64):
                        raise DriveError("html", "Missing MP4 signature")
                return
            finally:
                response.close()
        raise DriveError("permission", "MP4 redirect limit")
    except Exception as error:
        if os.path.exists(dest):
            os.remove(dest)
        if isinstance(error, DriveError):
            raise
        raise DriveError("network", type(error).__name__) from None
