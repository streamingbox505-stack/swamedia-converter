"""swamedia.co.tz/api/swahilicinema.php?action=download links: recognized as a direct
HTTPS source (not just .mp4/Drive links), while unrelated hosts/actions stay unsupported."""
from swamedia.media import direct_ref, direct_file, valid_url


DOWNLOAD_URL = "https://swamedia.co.tz/api/swahilicinema.php?slug=vijaypath-dj-jumakhan&action=download"


def test_swahilicinema_download_action_is_recognized():
    ref = direct_ref(DOWNLOAD_URL)
    assert ref is not None
    assert ref.kind == "mp4"


def test_plain_mp4_link_still_recognized():
    ref = direct_ref("https://swamedia.co.tz/video.mp4")
    assert ref is not None and ref.kind == "mp4"


def test_wrong_host_is_not_recognized():
    assert direct_ref("https://evil.example.com/api/swahilicinema.php?slug=x&action=download") is None


def test_wrong_action_is_not_recognized():
    assert direct_ref("https://swamedia.co.tz/api/swahilicinema.php?slug=x&action=preview") is None


def test_direct_file_names_from_slug_when_path_has_no_mp4_suffix():
    ref = direct_ref(DOWNLOAD_URL)
    f = direct_file(ref)
    assert f.name == "vijaypath-dj-jumakhan.mp4"
    assert f.source_url == DOWNLOAD_URL


def test_wasabi_redirect_target_is_allowed_as_download_destination():
    # swamedia.co.tz's own download action 302-redirects here; never a URL a catalog
    # record points at directly.
    assert valid_url("https://s3.ap-southeast-1.wasabisys.com/swahilicinema/uploads/x.mp4")
