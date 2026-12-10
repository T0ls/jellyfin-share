"""Runs the Web client against a fake DOM (tests/client_smoke.js) to catch runtime errors in both dialogs."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def run(script, language="en-US"):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    output = subprocess.run([node, str(ROOT / "tests" / "client_smoke.js"), str(script), language],
                            capture_output=True, text=True, timeout=30, check=True).stdout
    return json.loads(output)


def test_dialogs_render_without_errors():
    result = run(ROOT / "app" / "static" / "client.js")
    assert result["errors"] == []
    share = result["share"]
    # Bob's copy is also seen by Carol, shown as stacked avatars and in words. Carol's copy is paused.
    start = share.index("title:Bob")
    assert share[start:start + 8] == ["title:Bob", "C", "title:Carol", "Bob", "Shared", "Also seen by Carol",
                                      "Unshare", "C"]
    assert "Paused: sees Bob's copy" in share
    assert "Loading users…" not in share
    catalog = result["catalog"]
    assert "Film (2004)" in catalog and "In Bob's library" in catalog and "Available" in catalog
    # Film is Bob's copy, which this user may not remove: only Other has a button.
    assert catalog.count("Return") == 0 and catalog.count("Borrow") == 2  # the title and Other's button
    assert result["search"].count("Borrow") == 2
    # The preferences menu gets an entry that opens the user's settings.
    assert result["menu"] == ["Jellyfin Share"]
    settings = result["settings"]
    assert "Show the Share and Borrow buttons" in settings and "Alice Movies" in settings
    assert "Bob (can already open this library)" in settings
    start = settings.index("Owners")
    assert settings[start:start + 8] == ["Owners", "Carol", "Viewers", "Bob", "Receives shares for", "Carol",
                                         "Can borrow", "nobody"]


def test_translations_match_english():
    report = run(ROOT / "app" / "static" / "client.js")["translations"]
    assert set(report) == {"en", "it", "es", "zh-CN", "errors.it", "errors.es", "errors.zh-CN"}
    for language, differences in report.items():
        assert differences == {"missing": [], "extra": [], "placeholders": []}, language


@pytest.mark.parametrize("language, expected", [
    ("it", ["Condiviso", "Visto anche da Carol", "Revoca", "In pausa: vede la copia di Bob"]),
    ("es-MX", ["Compartido", "También visto por Carol", "Retirar"]),
    ("zh-CN", ["已共享", "Carol 也能看到", "取消共享"]),
    ("zh-TW", ["Shared", "Also seen by Carol", "Unshare"]),  # Traditional Chinese is not translated yet.
    ("fr", ["Shared", "Also seen by Carol", "Unshare"]),
])
def test_dialogs_follow_the_jellyfin_language(language, expected):
    result = run(ROOT / "app" / "static" / "client.js", language)
    assert result["errors"] == []
    for text in expected:
        assert text in result["share"]
    assert result["menu"] == ["Jellyfin Share"]
    # Every text comes from the dictionary: no key or {placeholder} shows through.
    shown = result["share"] + result["catalog"] + result["settings"]
    assert not [text for text in shown if "{" in text or re.fullmatch(r"[a-z]+[A-Z_]\w*", text)]


def test_errors_are_reported(tmp_path):
    broken = tmp_path / "client.js"
    broken.write_text((ROOT / "app" / "static" / "client.js").read_text().replace("let mode = 'share';", ""))
    assert any("mode is not defined" in error for error in run(broken)["errors"])
