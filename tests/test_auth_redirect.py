import pytest

from localci.auth_redirect import safe_redirect_path


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("/dashboard", "/dashboard"),
        ("/path?a=1&b=2", "/path?a=1&b=2"),
        ("//evil.example", "/"),
        ("/\\evil.example", "/"),
        ("https://evil.example", "/"),
        ("/https://evil", "/"),
        ("", "/"),
        (None, "/"),
    ],
)
def test_safe_redirect_path(raw, expected):
    assert safe_redirect_path(raw) == expected
