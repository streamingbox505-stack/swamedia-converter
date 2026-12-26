"""Public, allowlisted HTTPS direct-download sources (no cookies, credentials or access
bypass): plain .mp4 links, and swamedia.co.tz's own /api/swahilicinema.php?action=download
endpoint, which itself 302-redirects to a presigned Wasabi S3 object URL."""
import hashlib, ipaddress, os, socket, shutil, re, time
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
    return {"swamedia.co.tz", "exom-cdn.b-cdn.net", "vz-396d4e2a-816.b-cdn.net", "uploadzote.online", "storage.djmalogo.com"} | {h.strip().lower() for h in os.environ.get("SWAMEDIA_MP4_HOSTS", "").split(",") if h.strip()}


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
    kind = "avi" if path.endswith(".avi") else "hls" if path.endswith(".m3u8") else "mp4"
    if not (path.endswith((".mp4", ".avi", ".m3u8")) or _is_swahilicinema_download(url)):
        return None
    return DirectRef(kind, kind + "-" + hashlib.sha256(url.encode()).hexdigest()[:24], url)


def direct_file(ref):
    u = urlparse(ref.url)
    if u.path.lower().endswith((".mp4", ".avi", ".m3u8")):
        name = unquote(u.path.rsplit("/", 1)[-1])
    else:
        slug = (parse_qs(u.query).get("slug") or [""])[0]
        name = (unquote(slug).strip() or "download") + ".mp4"
    f = DriveFile(ref.id, name, {"mp4": "video/mp4", "avi": "video/x-msvideo", "hls": "application/vnd.apple.mpegurl"}[ref.kind], None,
                  hashlib.sha256(ref.url.encode()).hexdigest(), None, None, ())
    if has_adult_marker(f.name):
        f.status, f.reason = "excluded", "adult_marker_in_name_or_path"
    f.source_url = ref.url
    f.source_kind = ref.kind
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


def download_mp4(url, dest, session=None, *, kind="mp4"):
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
                if mime not in ({"video/x-msvideo", "video/avi", "application/octet-stream"} if kind == "avi" else {"video/mp4", "application/octet-stream"}):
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
                    header = check.read(64)
                    if not ((header[:4] == b"RIFF" and header[8:12] == b"AVI ") if kind == "avi" else b"ftyp" in header):
                        raise DriveError("html", "Missing media signature")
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


def download_hls(url, dest, session=None):
    """Materialize finite, unencrypted HLS locally; ffmpeg never fetches remote URIs.
    Every playlist, segment, init map and redirect uses the same destination guard.
    Alternate external audio, DRM/encryption and live playlists fail closed.
    """
    import requests
    client = session or requests.Session()
    client.trust_env = False
    directory = dest + ".hls"
    os.makedirs(directory, exist_ok=True)
    limit = int(os.environ.get("SWAMEDIA_MAX_MP4_BYTES", str(4 * 1024**3)))
    total, count = 0, 0
    deadline = time.monotonic() + 3600
    seen = set()

    def fetch(target, cap):
        nonlocal total, count
        count += 1
        if count > 20000 or time.monotonic() > deadline:
            raise DriveError("size", "HLS request/time limit")
        for _ in range(6):
            validate_destination(target)
            client.cookies.clear()
            response = client.get(target, stream=True, timeout=(15, 60), allow_redirects=False,
                                  headers={"User-Agent": "swamedia-converter/1.0"})
            try:
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("Location")
                    if not location:
                        raise DriveError("network", "Missing HLS redirect target")
                    target = urljoin(target, location)
                    continue
                if response.status_code in (401, 403):
                    raise DriveError("permission", "HLS access denied")
                if response.status_code != 200:
                    raise DriveError("network", f"HLS HTTP {response.status_code}")
                expected = int(response.headers.get("Content-Length", 0))
                if expected > cap or total + expected > limit:
                    raise DriveError("size", "HLS size limit")
                data = bytearray()
                for chunk in response.iter_content(1024 * 1024):
                    total += len(chunk)
                    if len(data) + len(chunk) > cap or total > limit or time.monotonic() > deadline \
                            or shutil.disk_usage(directory).free < len(chunk) + 128*1024**2:
                        raise DriveError("size", "HLS size/disk/time limit")
                    data.extend(chunk)
                if not data or (expected and len(data) != expected):
                    raise DriveError("size", "Incomplete HLS resource")
                if bytes(data[:128]).lstrip().lower().startswith((b"<!doctype", b"<html")):
                    raise DriveError("html", "HTML is not HLS media")
                return bytes(data), target
            finally:
                response.close()
        raise DriveError("permission", "HLS redirect limit")

    def playlist(target, depth=0):
        if depth > 4 or target in seen:
            raise DriveError("size", "HLS nesting/cycle limit")
        seen.add(target)
        raw, final_url = fetch(target, 2*1024**2)
        text = raw.decode("utf-8-sig")
        if not text.startswith("#EXTM3U"):
            raise DriveError("html", "Not an HLS playlist")
        lines = [line.strip() for line in text.splitlines()]
        if any(line.startswith(("#EXT-X-KEY:", "#EXT-X-SESSION-KEY:")) and "METHOD=NONE" not in line for line in lines):
            raise DriveError("permission", "Encrypted HLS is not supported")
        if any(line.startswith("#EXT-X-MEDIA:") and "URI=" in line for line in lines):
            raise DriveError("permission", "External HLS audio/subtitles need review")
        variants = [i for i, line in enumerate(lines) if line.startswith("#EXT-X-STREAM-INF:")]
        if variants:
            i = variants[0] + 1
            if i >= len(lines) or not lines[i] or lines[i].startswith("#"):
                raise DriveError("html", "Missing HLS variant")
            return playlist(urljoin(final_url, lines[i]), depth+1)
        if "#EXT-X-ENDLIST" not in lines:
            raise DriveError("permission", "Live HLS is not supported")
        out, segments = [], 0
        def resource(uri):
            data, _ = fetch(urljoin(final_url, uri), min(limit, 128*1024**2))
            suffix = os.path.splitext(urlparse(uri).path)[1].lower()
            suffix = suffix if suffix in {".ts", ".mp4", ".m4s", ".aac"} else ".ts"
            name = f"segment-{count}{suffix}"
            with open(os.path.join(directory, name), "wb") as f:
                f.write(data)
            return name
        for line in lines:
            if line and not line.startswith("#"):
                out.append(resource(line)); segments += 1
            elif re.search(r"URI\s*=", line, re.I):
                if not line.startswith("#EXT-X-MAP:"):
                    raise DriveError("permission", "Unsupported HLS URI tag")
                match = re.search(r'URI="([^"\r\n]+)"', line)
                if not match:
                    raise DriveError("html", "Malformed HLS map")
                out.append(line[:match.start(1)] + resource(match.group(1)) + line[match.end(1):])
            else:
                out.append(line)
        if not segments:
            raise DriveError("html", "Empty HLS playlist")
        return "\n".join(out) + "\n"
    try:
        text = playlist(url)
        # Segment names are relative to the .src file, not the resource directory.
        text = re.sub(r'(?m)^(segment-[^\n]+)$', lambda m: os.path.basename(directory) + "/" + m.group(1), text)
        text = text.replace('URI="segment-', 'URI="' + os.path.basename(directory) + '/segment-')
        with open(dest, "w", encoding="utf-8") as f:
            f.write(text)
    except Exception as error:
        cleanup_media(dest)
        if isinstance(error, DriveError):
            raise
        raise DriveError("network", type(error).__name__) from None


def cleanup_media(dest):
    if os.path.exists(dest):
        os.remove(dest)
    shutil.rmtree(dest + ".hls", ignore_errors=True)


def download_media(url, dest, kind="mp4", session=None):
    if kind == "hls":
        return download_hls(url, dest, session)
    if kind not in {"mp4", "avi"}:
        raise DriveError("permission", "Unsupported media kind")
    return download_mp4(url, dest, session, kind=kind)
