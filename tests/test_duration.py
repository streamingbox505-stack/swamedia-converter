from swamedia.converter import media_duration


def test_video_duration_not_doubled_container():
    info = {"format": {"duration": "11393.1"}, "streams": [
        {"codec_type": "video", "width": 1280, "height": 720, "duration": "5696.5", "index": 0},
        {"codec_type": "audio", "duration": "11393.1", "index": 1}]}
    assert media_duration(info) == 5696.5


def test_missing_stream_duration_uses_container():
    info = {"format": {"duration": "100"}, "streams": [
        {"codec_type": "video", "width": 2, "height": 2, "index": 0}]}
    assert media_duration(info) == 100
