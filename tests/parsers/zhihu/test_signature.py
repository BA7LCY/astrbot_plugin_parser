"""Verify deterministic Zhihu x-zse-96 signing."""

from data.plugins.astrbot_plugin_parser.core.parsers.zhihu import signature

REQUEST_URI = "/api/v4/search_v3?t=general&q=Python&correction=1&offset=0&limit=20"


def test_signature_is_stable_for_same_inputs(monkeypatch):
    monkeypatch.setattr(signature.secrets, "randbelow", lambda _: 42)

    headers = signature.build_zse_headers(REQUEST_URI, "fixture-dc0")

    assert headers == signature.build_zse_headers(REQUEST_URI, "fixture-dc0")
    assert headers["x-zse-93"] == "101_3_3.0"
    assert headers["x-zse-96"] == (
        "2.0_P5B7hDScFX=tVFxF73UQgHx4ZGW8kkKs9KWgtswjcMRidCw2Qu=biGTlczlKoqbn"
    )


def test_signature_depends_on_uri_and_cookie(monkeypatch):
    monkeypatch.setattr(signature.secrets, "randbelow", lambda _: 42)

    baseline = signature.build_zse_headers(REQUEST_URI, "fixture-dc0")
    other_uri = signature.build_zse_headers(REQUEST_URI + "&offset=20", "fixture-dc0")
    other_cookie = signature.build_zse_headers(REQUEST_URI, "other-dc0")

    assert baseline["x-zse-96"] != other_uri["x-zse-96"]
    assert baseline["x-zse-96"] != other_cookie["x-zse-96"]