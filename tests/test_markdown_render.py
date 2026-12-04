"""markdown_render: one Markdown source, four outputs (site, email, Discord, plain).

The safety tests come first because they are the reason the module exists: everything
here renders text typed into the admin panel to every visitor, and the release notes
arrive from the network."""
import pytest

import markdown_render as md


# ---------------------------------------------------------------------------
# Safety
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("source", [
    "<script>alert(1)</script>",
    "<img src=x onerror=alert(1)>",
    "<a href='javascript:alert(1)'>x</a>",
    "<iframe src=//evil></iframe>",
])
def test_raw_html_is_escaped_in_every_html_output(source):
    for render in (md.to_html, md.to_email_html):
        out = render(source)
        assert "<script" not in out and "<img" not in out and "<iframe" not in out
        assert "<a href='javascript" not in out
        assert "&lt;" in out


@pytest.mark.parametrize("url", [
    "javascript:alert(1)", "JAVASCRIPT:alert(1)", "vbscript:msgbox(1)",
    "data:text/html;base64,PHNjcmlwdD4=", "file:///etc/passwd", "//evil.example/x",
])
def test_dangerous_link_targets_stay_plain_text(url):
    for render in (md.to_html, md.to_email_html):
        out = render(f"[click]({url})")
        assert "href" not in out, (render.__name__, url, out)


def test_images_are_never_loaded_only_linked():
    """An email must never fetch from the server (Cloudflare Access would block it,
    and it would leak who opened what), and the public page doesn't hotlink."""
    source = "![the diagram](https://example.com/pic.png)"
    for out in (md.to_html(source), md.to_email_html(source)):
        assert "<img" not in out
        assert 'href="https://example.com/pic.png"' in out
        assert "the diagram" in out
    assert "<img" not in md.to_html("![x](javascript:alert(1))")


def test_external_links_open_in_a_new_tab_without_opener():
    out = md.to_html("[site](https://example.com)")
    assert 'target="_blank"' in out and 'rel="noopener noreferrer"' in out


# ---------------------------------------------------------------------------
# What already worked before Markdown keeps working
# ---------------------------------------------------------------------------
def test_old_richtext_features_still_render():
    out = md.to_html("**bold** line one\nline two http://example.com/a?b=1")
    assert "<strong>bold</strong>" in out
    assert "<br />" in out  # a single newline is still a line break
    assert '<a href="http://example.com/a?b=1"' in out


@pytest.mark.parametrize("text,url", [
    ("see https://example.com/a.", "https://example.com/a"),
    ("(see https://example.com/a)", "https://example.com/a"),
    ("https://en.wikipedia.org/wiki/Foo_(bar) ok", "https://en.wikipedia.org/wiki/Foo_(bar)"),
    ("go to https://x.example/path, then", "https://x.example/path"),
])
def test_bare_urls_drop_the_sentences_punctuation(text, url):
    assert f'href="{url}"' in md.to_html(text)


def test_a_word_ending_in_http_is_not_a_link():
    assert "href" not in md.to_html("nothttp://example.com")


# ---------------------------------------------------------------------------
# GitHub alerts
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("kind", ["NOTE", "TIP", "IMPORTANT", "WARNING", "CAUTION"])
def test_the_five_github_alerts(kind):
    out = md.to_html(f"> [!{kind}]\n> Body text")
    assert f"md-alert--{kind.lower()}" in out
    assert "[!" not in out and "Body text" in out


def test_critical_is_accepted_as_caution():
    assert "md-alert--caution" in md.to_html("> [!CRITICAL]\n> Down")


def test_unknown_alert_type_stays_a_plain_quote():
    out = md.to_html("> [!BANANA]\n> text")
    assert "md-alert" not in out and "<blockquote>" in out and "[!BANANA]" in out


def test_alert_text_on_the_marker_line_is_kept():
    out = md.to_html("> [!WARNING] Downloads are paused")
    assert "md-alert--warning" in out and "Downloads are paused" in out


def test_alerts_in_email_carry_inline_colours():
    out = md.to_email_html("> [!WARNING]\n> careful")
    assert "border-left:4px solid #d97706" in out and "careful" in out


# ---------------------------------------------------------------------------
# Email
# ---------------------------------------------------------------------------
def test_email_html_is_styled_inline():
    out = md.to_email_html("# Title\n\npara with `code`\n\n- item")
    assert '<h1 style="' in out and '<p style="' in out and '<code style="' in out
    assert '<ul style="' in out and 'class="md"' not in out


def test_relative_links_become_absolute_with_a_public_address():
    out = md.to_email_html("[status](/status)", "https://status.example/")
    assert 'href="https://status.example/status"' in out


def test_relative_links_become_text_without_a_public_address():
    out = md.to_email_html("[status](/status) after")
    assert "href" not in out and "status after" in out


def test_code_blocks_in_email_are_escaped():
    out = md.to_email_html("```\n<b>x</b>\n```")
    assert "&lt;b&gt;" in out and "<pre" in out


# ---------------------------------------------------------------------------
# Discord
# ---------------------------------------------------------------------------
def test_discord_keeps_its_own_markdown():
    out = md.to_discord("**bold** *it* ~~gone~~ `code` [link](https://x.example)")
    assert out == "**bold** *it* ~~gone~~ `code` [link](https://x.example)"


def test_discord_alert_becomes_a_quote_with_its_emoji():
    out = md.to_discord("> [!WARNING]\n> paused, not lost")
    assert out.splitlines() == ["> ⚠️ **Warning**", "> paused, not lost"]


def test_discord_headings_are_bold_inside_embeds_and_real_when_asked():
    assert md.to_discord("## When?") == "**When?**"
    assert md.to_discord("## When?", headings=True) == "## When?"
    assert md.to_discord("#### Deep", headings=True) == "**Deep**"


def test_discord_tables_become_code_blocks():
    out = md.to_discord("| a | b |\n|---|---|\n| 1 | 22 |")
    assert out.startswith("```") and out.endswith("```") and "1  22" in out


def test_discord_escapes_literal_formatting_characters():
    assert md.to_discord(r"4K_Radarr and a \*star") == r"4K\_Radarr and a \*star"


def test_discord_lists_and_nesting():
    out = md.to_discord("- one\n  - two\n- three")
    assert out.splitlines() == ["- one", "  - two", "- three"]


def test_discord_drops_relative_links_without_an_address():
    assert md.to_discord("[status](/status)") == "status"
    assert md.to_discord("[status](/status)", "https://s.example") == "[status](https://s.example/status)"


# ---------------------------------------------------------------------------
# Plain text
# ---------------------------------------------------------------------------
def test_plain_text_has_no_markdown_syntax_left():
    out = md.to_plain("> [!NOTE]\n> **Heads** up, see [the page](https://x.example).\n\n- a\n- b")
    assert out.splitlines() == ["NOTE:", "Heads up, see the page (https://x.example).", "",
                                "• a", "• b"]


def test_empty_input_is_empty_everywhere():
    for render in (md.to_html, md.to_email_html, md.to_discord, md.to_plain):
        assert render("") == "" and render(None) == ""
