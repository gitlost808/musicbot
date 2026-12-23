import pytest

from musicbot.commands import Library, UnsafeUrlError, check_public_url, message_text, parse_command


def test_message_text_unwraps_links_and_entities():
    msg = '!play <a href="https://x.org/a?b=1&amp;c=2">https://x.org/a?b=1&amp;c=2</a>'
    assert message_text(msg) == "!play https://x.org/a?b=1&c=2"
    assert message_text("<p>!search  Tom&#39;s <b>Diner</b></p><br/>") == "!search Tom's Diner"


@pytest.mark.parametrize("msg, expected", [
    ("!play foo bar", ("play", "foo bar")),
    ("!SKIP", ("skip", "")),
    ("hello there", None),
    ("!", None),
])
def test_parse_command(msg, expected):
    assert parse_command(msg) == expected


def test_custom_prefix():
    assert parse_command(".play x", prefix=".") == ("play", "x")
    assert parse_command("!play x", prefix=".") is None


def test_library_search(tmp_path):
    (tmp_path / "Rock" / "Queen").mkdir(parents=True)
    (tmp_path / "Rock" / "Queen" / "Bohemian Rhapsody.flac").touch()
    (tmp_path / "Rock" / "Queen" / "cover.jpg").touch()
    (tmp_path / "Jazz").mkdir()
    (tmp_path / "Jazz" / "So What.MP3").touch()
    (tmp_path / ".hidden").mkdir()
    (tmp_path / ".hidden" / "queen secret.mp3").touch()
    lib = Library(tmp_path)
    assert [lib.relative(f) for f in lib.files()] == ["Jazz/So What.MP3", "Rock/Queen/Bohemian Rhapsody.flac"]
    assert [lib.relative(f) for f in lib.search("queen rhapsody")] == ["Rock/Queen/Bohemian Rhapsody.flac"]
    assert lib.search("queen jazz") == []
    assert Library(None).search("x") == []


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8200/v1/secret", "http://localhost/", "http://10.0.0.5/a.mp3",
    "http://192.168.1.1/", "http://[::1]/", "http://169.254.169.254/latest/meta-data",
])
def test_private_urls_are_refused(url):
    with pytest.raises(UnsafeUrlError):
        check_public_url(url)


def test_public_ip_url_is_allowed():
    check_public_url("https://1.1.1.1/stream")
