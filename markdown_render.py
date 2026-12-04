"""Markdown for everything an admin writes (announcements, incidents, maintenance, the
info page, replies, direct messages) and for the release notes on /admin/about.

One parser, four outputs, so a message reads the same wherever it ends up:

    to_html(text)                    the public page, kiosk and admin panel (CSS classes)
    to_email_html(text, base_url)    an email body (inline styles, no classes needed)
    to_discord(text, base_url)       Discord's own Markdown dialect
    to_plain(text, base_url)         the text/plain email part, ntfy

What is supported: GitHub-flavoured Markdown minus raw HTML and images - headings,
**bold**, *italic*, ~~strike~~, `code`, fenced code, lists, quotes, tables, links,
bare URLs, horizontal rules, and GitHub's five alerts (`> [!NOTE]`, `[!TIP]`,
`[!IMPORTANT]`, `[!WARNING]`, `[!CAUTION]`, plus `[!CRITICAL]` as an alias for CAUTION).

Safety, which is the reason this module exists rather than a few regexes:

* `html=False`: raw HTML in the source is escaped, never passed through. The release
  notes arrive over the network, and anything typed into the admin panel is shown to
  every visitor.
* `_validate_link` allows http(s), mailto, and site-relative links only - no
  `javascript:`, no `data:`. Anything else stays as literal text.
* Images are never rendered as images. `![alt](url)` becomes a link to the picture:
  an email must never fetch anything from the server (it is usually behind Cloudflare
  Access, so it would break, and it would tell the server who opened what), and the
  public page should not hotlink whatever an announcement points at.

No Flask import: notifications.py calls this from the background health-check thread.
"""
import html
import re

from markdown_it import MarkdownIt
from markdown_it.tree import SyntaxTreeNode

# GitHub's five alert types, in GitHub's own order. Label, emoji, and the colours used
# where CSS variables aren't available (email). The public page uses CSS classes.
ALERTS = {
    "note": ("Note", "ℹ️"),
    "tip": ("Tip", "💡"),
    "important": ("Important", "❗"),
    "warning": ("Warning", "⚠️"),
    "caution": ("Caution", "⛔"),
}
# Not GitHub syntax, but the obvious thing to type - accepted rather than shown as a
# plain quote with "[!CRITICAL]" in it.
ALERT_ALIASES = {"critical": "caution", "danger": "caution", "info": "note"}

# Email colours per alert: (border, background, text). Light-on-white, matching the
# email template in notifications.py.
EMAIL_ALERT_COLORS = {
    "note": ("#3b82f6", "#eff6ff", "#1e3a8a"),
    "tip": ("#16a34a", "#f0fdf4", "#14532d"),
    "important": ("#8b5cf6", "#f5f3ff", "#4c1d95"),
    "warning": ("#d97706", "#fffbeb", "#78350f"),
    "caution": ("#dc2626", "#fef2f2", "#7f1d1d"),
}

# `[!TYPE]` at the very start of a quote. GitHub wants it alone on its line; text after
# it on the same line is accepted too and becomes the first line of the alert.
_ALERT_MARKER_RE = re.compile(r"^\[!([A-Za-z]+)\][ \t]*(?:\n|$)?")

_ALLOWED_LINK_RE = re.compile(r"^(?:https?://|mailto:)", re.IGNORECASE)


def _validate_link(url):
    """http(s) and mailto anywhere; `/path` and `#anchor` on the site itself (made
    absolute, or dropped, by the outputs that leave the site)."""
    url = url.strip()
    if _ALLOWED_LINK_RE.match(url):
        return True
    return (url.startswith("/") and not url.startswith("//")) or url.startswith("#")


def _alert_type(raw):
    key = raw.lower()
    key = ALERT_ALIASES.get(key, key)
    return key if key in ALERTS else None


def _mark_alerts(state):
    """Core rule, run after block parsing: a blockquote whose first paragraph starts
    with `[!TYPE]` becomes an alert. The marker is removed from the text and the type
    stored in `meta["alert"]` on both the opening and closing token."""
    tokens = state.tokens
    for i, tok in enumerate(tokens):
        if tok.type != "blockquote_open" or i + 2 >= len(tokens):
            continue
        para, inline = tokens[i + 1], tokens[i + 2]
        if para.type != "paragraph_open" or inline.type != "inline":
            continue
        match = _ALERT_MARKER_RE.match(inline.content)
        if not match:
            continue
        kind = _alert_type(match.group(1))
        if not kind:
            continue
        inline.content = inline.content[match.end():].lstrip("\n")
        if not inline.content.strip():
            # Marker on its own with nothing after it in that paragraph: drop the
            # now-empty <p> rather than render a blank line inside the box.
            para.hidden = True
            inline.content = ""
            for j in range(i + 3, len(tokens)):
                if tokens[j].type == "paragraph_close" and tokens[j].level == para.level:
                    tokens[j].hidden = True
                    break
        tok.meta = {**(tok.meta or {}), "alert": kind}
        for j in range(i + 1, len(tokens)):
            if tokens[j].type == "blockquote_close" and tokens[j].level == tok.level:
                tokens[j].meta = {**(tokens[j].meta or {}), "alert": kind}
                break


# A bare URL in running text. markdown-it-py's own linkify needs two more packages
# (linkify-it-py, uc-micro-py) for what is, here, one regex: the portal has always
# turned http(s) URLs into links, and nothing else.
_SCHEME_TAIL_RE = re.compile(r"(?:^|[^A-Za-z0-9.+-])(https?)$", re.IGNORECASE)
_URL_REST_RE = re.compile(r"//[^\s<>\"'`]+")
_TRAILING_PUNCT = ".,;:!?*_~'\""


def _trim_url(url):
    """Trailing punctuation belongs to the sentence, not the link - "see
    https://x.com/a." - and a closing bracket only belongs to the URL when it opened
    one ("(see https://en.wikipedia.org/wiki/Foo_(bar))")."""
    while url:
        last = url[-1]
        if last in _TRAILING_PUNCT:
            url = url[:-1]
        elif last == ")" and url.count(")") > url.count("("):
            url = url[:-1]
        else:
            break
    return url


def _autolink(state, silent):
    if state.linkLevel > 0:
        return False
    pos = state.pos
    if state.src[pos] != ":" or not state.src.startswith("//", pos + 1):
        return False
    match = _SCHEME_TAIL_RE.search(state.pending)
    if not match:
        return False
    proto = match.group(1)
    rest = _URL_REST_RE.match(state.src, pos + 1)
    if not rest:
        return False
    url = _trim_url(proto + ":" + rest.group(0))
    if len(url) <= len(proto) + 3:
        return False
    full_url = state.md.normalizeLink(url)
    if not state.md.validateLink(full_url):
        return False
    if not silent:
        state.pending = state.pending[: -len(proto)]
        token = state.push("link_open", "a", 1)
        token.attrs = {"href": full_url}
        token.markup = "linkify"
        token.info = "auto"
        token = state.push("text", "", 0)
        token.content = state.md.normalizeLinkText(url)
        token = state.push("link_close", "a", -1)
        token.markup = "linkify"
        token.info = "auto"
    state.pos += len(url) - len(proto)
    return True


def _new_parser():
    # breaks=True: a single newline is a line break, as it always was here. Without
    # it every announcement written before Markdown existed would collapse its lines
    # into one paragraph.
    md = MarkdownIt("commonmark", {"breaks": True, "html": False, "typographer": False})
    md.enable(["table", "strikethrough"])
    md.validateLink = _validate_link
    md.core.ruler.after("block", "status_alerts", _mark_alerts)
    md.inline.ruler.before("linkify", "status_autolink", _autolink)
    return md


# ---------------------------------------------------------------------------
# HTML for the site
# ---------------------------------------------------------------------------
def _external(href):
    return href.lower().startswith(("http://", "https://"))


def _render_link_open(self, tokens, idx, options, env):
    token = tokens[idx]
    if _external(token.attrGet("href") or ""):
        token.attrSet("target", "_blank")
        token.attrSet("rel", "noopener noreferrer")
    return self.renderToken(tokens, idx, options, env)


def _render_image_as_link(self, tokens, idx, options, env):
    """An image becomes a link to it, labelled with its alt text - see the module
    docstring for why nothing here ever loads a picture."""
    token = tokens[idx]
    src = token.attrGet("src") or ""
    label = self.renderInlineAsText(token.children or [], options, env) or src
    extra = ' target="_blank" rel="noopener noreferrer"' if _external(src) else ""
    return f'<a href="{html.escape(src)}"{extra}>🖼 {html.escape(label)}</a>'


def _render_alert_open(self, tokens, idx, options, env):
    kind = (tokens[idx].meta or {}).get("alert")
    if not kind:
        return self.renderToken(tokens, idx, options, env)
    label, emoji = ALERTS[kind]
    return (f'<div class="md-alert md-alert--{kind}">'
            f'<p class="md-alert__title"><span aria-hidden="true">{emoji}</span> {label}</p>\n')


def _render_alert_close(self, tokens, idx, options, env):
    if (tokens[idx].meta or {}).get("alert"):
        return "</div>\n"
    return self.renderToken(tokens, idx, options, env)


def _render_table_open(self, tokens, idx, options, env):
    return '<div class="md-table">' + self.renderToken(tokens, idx, options, env)


def _render_table_close(self, tokens, idx, options, env):
    return self.renderToken(tokens, idx, options, env) + "</div>\n"


_site = _new_parser()
_site.add_render_rule("link_open", _render_link_open)
_site.add_render_rule("image", _render_image_as_link)
_site.add_render_rule("blockquote_open", _render_alert_open)
_site.add_render_rule("blockquote_close", _render_alert_close)
_site.add_render_rule("table_open", _render_table_open)
_site.add_render_rule("table_close", _render_table_close)


def to_html(text, base_url=None):
    """Safe HTML for the site. Returns a plain str; the Jinja filter wraps it in
    Markup (and a `.md` container) - this module stays Flask-free.

    `base_url` is for HTML read somewhere else (the RSS feed): site-relative links are
    made absolute with it. Defined further down, with the email renderer."""
    if not text:
        return ""
    if base_url is None:
        return _site.render(str(text))
    tokens = _site.parse(str(text))
    _absolutize(tokens, base_url)
    return _site.renderer.render(tokens, _site.options, {})


# ---------------------------------------------------------------------------
# HTML for email: same structure, inline styles (email clients drop <style> rules
# unpredictably, and some strip class attributes entirely)
# ---------------------------------------------------------------------------
_FONT_MONO = "'JetBrains Mono',Consolas,'SFMono-Regular',Menlo,monospace"
EMAIL_STYLES = {
    "p": "margin:0 0 12px;",
    "h1": "margin:18px 0 8px;font-size:20px;line-height:1.3;color:#111827;",
    "h2": "margin:18px 0 8px;font-size:18px;line-height:1.3;color:#111827;",
    "h3": "margin:16px 0 6px;font-size:16px;line-height:1.3;color:#111827;",
    "h4": "margin:14px 0 6px;font-size:15px;color:#111827;",
    "h5": "margin:14px 0 6px;font-size:14px;color:#111827;",
    "h6": "margin:14px 0 6px;font-size:13px;color:#4b5563;",
    "ul": "margin:0 0 12px;padding-left:22px;",
    "ol": "margin:0 0 12px;padding-left:22px;",
    "li": "margin:3px 0;",
    "blockquote": "margin:0 0 14px;padding:2px 0 0 12px;border-left:3px solid #d1d5db;color:#4b5563;",
    "a": "color:#3f5fe0;text-decoration:underline;",
    "code": f"font-family:{_FONT_MONO};font-size:13px;background:#f1f3f7;padding:1px 5px;border-radius:4px;",
    "pre": (f"font-family:{_FONT_MONO};font-size:12.5px;line-height:1.5;background:#f6f7f9;"
            "border:1px solid #e5e7eb;border-radius:6px;padding:10px 12px;margin:0 0 14px;"
            "white-space:pre-wrap;word-break:break-word;"),
    "table": "border-collapse:collapse;margin:0 0 14px;font-size:13.5px;",
    "th": "border:1px solid #e5e7eb;padding:6px 10px;background:#f6f7f9;text-align:left;",
    "td": "border:1px solid #e5e7eb;padding:6px 10px;",
    "hr": "border:0;border-top:1px solid #e5e7eb;margin:18px 0;",
    "s": "color:#6b7280;",
}


def _style_tokens(tokens):
    quote_depth = 0
    for token in tokens:
        if token.type == "blockquote_open":
            quote_depth += 1
        elif token.type == "blockquote_close":
            quote_depth -= 1
        if token.nesting in (0, 1) and token.tag in EMAIL_STYLES and token.type != "fence" \
                and token.type != "code_block":
            style = EMAIL_STYLES[token.tag]
            if token.tag == "p" and quote_depth:
                # Tighter inside a quote or alert box, whose own padding already
                # spaces it: the usual 12px bottom margin left a gap under the text.
                style = "margin:0 0 6px;"
            token.attrSet("style", style)
        if token.children:
            _style_tokens(token.children)


def _email_style_rule(state):
    _style_tokens(state.tokens)


def _absolutize(tokens, base_url):
    """Email, Discord and plain text leave the site, so `/status` means nothing there:
    prefix it with the public address, or turn the link back into plain text when the
    portal doesn't know its address."""
    for token in tokens:
        for attr in ("href", "src"):
            value = token.attrGet(attr)
            if value and (value.startswith("/") or value.startswith("#")):
                if base_url:
                    token.attrSet(attr, base_url.rstrip("/") + ("/" if value.startswith("#") else "") + value)
                else:
                    token.attrSet(attr, "")
        if token.children:
            _absolutize(token.children, base_url)


def _render_email_link_open(self, tokens, idx, options, env):
    if not tokens[idx].attrGet("href"):
        env.setdefault("_dropped_links", []).append(idx)
        return ""
    return _render_link_open(self, tokens, idx, options, env)


def _render_email_link_close(self, tokens, idx, options, env):
    # Pair with the opening token: a dropped link drops its closing tag too.
    opened = idx
    depth = 0
    for j in range(idx, -1, -1):
        if tokens[j].type == "link_close":
            depth += 1
        elif tokens[j].type == "link_open":
            depth -= 1
            if depth == 0:
                opened = j
                break
    if not tokens[opened].attrGet("href"):
        return ""
    return self.renderToken(tokens, idx, options, env)


def _render_email_image(self, tokens, idx, options, env):
    token = tokens[idx]
    src = token.attrGet("src") or ""
    label = self.renderInlineAsText(token.children or [], options, env) or src or "image"
    if not src:
        return html.escape(label)
    return (f'<a href="{html.escape(src)}" style="{EMAIL_STYLES["a"]}" target="_blank" '
            f'rel="noopener noreferrer">🖼 {html.escape(label)}</a>')


def _render_email_alert_open(self, tokens, idx, options, env):
    kind = (tokens[idx].meta or {}).get("alert")
    if not kind:
        return self.renderToken(tokens, idx, options, env)
    label, emoji = ALERTS[kind]
    border, bg, fg = EMAIL_ALERT_COLORS[kind]
    return (f'<div class="md-alert md-alert--{kind}" style="margin:0 0 14px;padding:10px 14px 6px;'
            f'border-left:4px solid {border};background:{bg};color:{fg};border-radius:6px;">'
            f'<p style="margin:0 0 4px;font-size:12.5px;font-weight:700;letter-spacing:.03em;'
            f'text-transform:uppercase;">{emoji} {label}</p>\n')


def _render_email_fence(self, tokens, idx, options, env):
    token = tokens[idx]
    return f'<pre style="{EMAIL_STYLES["pre"]}">{html.escape(token.content)}</pre>\n'


_email = _new_parser()
_email.core.ruler.push("status_email_styles", _email_style_rule)
_email.add_render_rule("link_open", _render_email_link_open)
_email.add_render_rule("link_close", _render_email_link_close)
_email.add_render_rule("image", _render_email_image)
_email.add_render_rule("blockquote_open", _render_email_alert_open)
_email.add_render_rule("blockquote_close", _render_alert_close)
_email.add_render_rule("fence", _render_email_fence)
_email.add_render_rule("code_block", _render_email_fence)


def to_email_html(text, base_url=""):
    """Inline-styled HTML for the body of an email."""
    if not text:
        return ""
    tokens = _email.parse(str(text))
    _absolutize(tokens, base_url)
    return _email.renderer.render(tokens, _email.options, {})


# ---------------------------------------------------------------------------
# Discord and plain text: walked from the syntax tree
# ---------------------------------------------------------------------------
_DISCORD_SPECIAL_RE = re.compile(r"([\\*_~`|])")


def _discord_escape(text):
    return _DISCORD_SPECIAL_RE.sub(r"\\\1", text)


class _TextRenderer:
    """Renders the syntax tree as Discord Markdown (`discord=True`) or as plain text.

    Discord understands bold/italic/strike/code/quotes/lists/masked links, but not
    tables, alerts, images or horizontal rules, and headings only outside embeds -
    each of those is translated into the nearest thing it does show."""

    def __init__(self, discord, base_url="", headings=False):
        self.discord = discord
        self.base_url = (base_url or "").rstrip("/")
        self.headings = headings

    # -- inline --------------------------------------------------------------
    def href(self, url):
        if url.startswith("/") or url.startswith("#"):
            if not self.base_url:
                return ""
            return self.base_url + ("/" if url.startswith("#") else "") + url
        return url

    def inline(self, node):
        parts = []
        for child in node.children:
            parts.append(self.inline_node(child))
        return "".join(parts)

    def inline_node(self, node):
        kind = node.type
        if kind == "text":
            return _discord_escape(node.content) if self.discord else node.content
        if kind in ("softbreak", "hardbreak"):
            return "\n"
        if kind == "strong":
            inner = self.inline(node)
            return f"**{inner}**" if self.discord else inner
        if kind == "em":
            inner = self.inline(node)
            return f"*{inner}*" if self.discord else inner
        if kind == "s":
            inner = self.inline(node)
            return f"~~{inner}~~" if self.discord else inner
        if kind == "code_inline":
            if not self.discord:
                return node.content
            fence = "``" if "`" in node.content else "`"
            return f"{fence}{node.content}{fence}"
        if kind in ("link", "image"):
            url = self.href(node.attrs.get("href") or node.attrs.get("src") or "")
            if kind == "image":
                label = "".join(c.content for c in (node.children or [])) or node.content or url
                label = "🖼 " + (_discord_escape(label) if self.discord else label)
            else:
                label = self.inline(node)
            if not url:
                return label
            plain_label = label.replace("\\", "")
            if plain_label == url or node.info == "auto":
                return url
            if self.discord:
                return f"[{label}]({url})"
            return f"{label} ({url})"
        if node.children:
            return self.inline(node)
        return node.content or ""

    # -- blocks --------------------------------------------------------------
    def blocks(self, node):
        out = []
        for child in node.children:
            rendered = self.block(child)
            if rendered is not None and rendered != "":
                out.append(rendered)
        return "\n\n".join(out)

    def block(self, node):
        kind = node.type
        if kind == "paragraph":
            # Not `node.hidden`: that only means "no <p> tags" (every paragraph in a
            # tight list is hidden), not "no text".
            return self.inline(node.children[0]) if node.children else ""
        if kind == "inline":
            return self.inline(node)
        if kind == "heading":
            text = self.inline(node.children[0]) if node.children else ""
            if not self.discord:
                return text
            level = int(node.tag[1])
            if self.headings and level <= 3:
                return "#" * level + " " + text
            return f"**{text}**"
        if kind in ("bullet_list", "ordered_list"):
            return self.list_block(node)
        if kind == "blockquote":
            return self.quote(node)
        if kind in ("fence", "code_block"):
            content = node.content.rstrip("\n")
            if self.discord:
                lang = (node.info or "").split()[0] if node.info else ""
                return f"```{lang}\n{content.replace('```', 'ʼʼʼ')}\n```"
            return "\n".join("    " + line for line in content.splitlines())
        if kind == "hr":
            return "──────────" if self.discord else "----------"
        if kind == "table":
            return self.table(node)
        if node.children:
            return self.blocks(node)
        return node.content or ""

    def list_block(self, node):
        lines = []
        start = int(node.attrs.get("start", 1)) if node.type == "ordered_list" else 1
        for n, item in enumerate(node.children):
            if node.type == "ordered_list":
                marker = f"{start + n}. "
            else:
                marker = "- " if self.discord else "• "
            body = "\n".join(filter(None, (self.block(c) for c in item.children)))
            body_lines = body.split("\n") if body else [""]
            lines.append(marker + body_lines[0])
            pad = " " * len(marker) if not self.discord else "  "
            lines.extend(pad + line if line else line for line in body_lines[1:])
        return "\n".join(lines)

    def quote(self, node):
        kind = (node.meta or {}).get("alert")
        inner = self.blocks(node)
        if kind:
            label, emoji = ALERTS[kind]
            title = f"{emoji} **{label}**" if self.discord else f"{label.upper()}:"
            inner = title + ("\n" + inner if inner else "")
        if self.discord:
            return "\n".join("> " + line if line else ">" for line in inner.split("\n"))
        if kind:
            return inner
        return "\n".join("> " + line if line else ">" for line in inner.split("\n"))

    def table(self, node):
        rows = []
        for section in node.children:  # thead / tbody
            for tr in section.children:
                cells = []
                for cell in tr.children:
                    plain = _TextRenderer(False, self.base_url)
                    cells.append(plain.inline(cell.children[0]) if cell.children else "")
                rows.append(cells)
        if not rows:
            return ""
        width = max(len(r) for r in rows)
        rows = [r + [""] * (width - len(r)) for r in rows]
        widths = [max(len(r[i]) for r in rows) for i in range(width)]
        lines = []
        for n, row in enumerate(rows):
            lines.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
            if n == 0:
                lines.append("  ".join("-" * w for w in widths))
        text = "\n".join(lines)
        return f"```\n{text}\n```" if self.discord else text


def _tree(text):
    return SyntaxTreeNode(_site.parse(str(text)))


def to_discord(text, base_url="", headings=False):
    """Discord Markdown. `headings=True` keeps `#`/`##`/`###` as real headings, which
    Discord shows in plain messages; inside an embed they are turned into bold lines."""
    if not text:
        return ""
    return _TextRenderer(True, base_url, headings).blocks(_tree(text)).strip()


def to_plain(text, base_url=""):
    """Readable plain text: the email's text/plain part, ntfy, anywhere Markdown
    syntax would just be noise. Links keep their address in brackets."""
    if not text:
        return ""
    return _TextRenderer(False, base_url).blocks(_tree(text)).strip()
