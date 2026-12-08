import pytest

from isle_vulnona_tracker import is_vulnona_map_url, looks_like_coordinates, normalize


@pytest.mark.parametrize("text", [
    "-396,757.688, -20,889.048, 27,760.469",          # Evrima, English number format
    "-396,757.688, -20,889.048, 27,760.469\r\n",      # trailing newline
    "  -396,757.688, -20,889.048, 27,760.469  ",
    "-396.757,688; -20.889,048; 27.760,469",          # comma-decimal locales
    "-396 757,688, -20 889,048, 27 760,469",  # non-breaking space thousands
    "-396 757,688 -20 889,048 27 760,469",
    "−396,757.688, −20,889.048, 27,760.469",  # unicode minus
    "-396,-20",                                        # Vulnona short code
    "-396, -20",
    "-123,123",
    "(X=-396757.688,Y=-20889.048,Z=27760.469)",
    "(Lat: -396.7 Long: -20.8 Alt: 27.7)",             # Legacy style
])
def test_accepts_location_codes(text):
    assert looks_like_coordinates(text)


@pytest.mark.parametrize("text", [
    None,
    "",
    "   ",
    "hello",
    "meet at -396, -20",                               # words
    "https://vulnona.com/game/map/#map=Gateway_v0.21.7",
    "76561198000000000",                               # single number (Steam ID)
    "3.14",
    "18:36",
    "12/07/2026",
    "$1,299.99",
    "-396,757.688,\n-20,889.048",                      # multiple lines
    ", ".join(["1"] * 40),                             # too long
    "Box 12, 13",
])
def test_rejects_other_text(text):
    assert not looks_like_coordinates(text)


def test_normalize_collapses_whitespace():
    assert normalize("  -1,  2 ,\t3 \r\n") == "-1, 2 , 3"


@pytest.mark.parametrize("url,expected", [
    ("https://vulnona.com/game/map/#map=Gateway_v0.21.7", True),
    ("https://vulnona.com/game/map/", True),
    ("https://www.vulnona.com/game/map/index.html#map=x", True),
    ("https://vulnona.com/game/map/howto.html", False),
    ("https://vulnona.com/game/the_isle/", False),
    ("https://evil.example/vulnona.com/game/map/", False),
    ("about:blank", False),
])
def test_map_url_detection(url, expected):
    assert is_vulnona_map_url(url) is expected
