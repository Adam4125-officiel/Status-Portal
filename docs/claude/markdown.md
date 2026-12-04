## Markdown everywhere an admin writes (`markdown_render.py`) — added in 2.1.0

- **One parser, four outputs.** `to_html()` (site: public page, kiosk, admin, RSS),
  `to_email_html()` (inline styles), `to_discord()` (Discord's dialect) and
  `to_plain()` (text/plain email part, ntfy). Anything new that shows admin-written
  text goes through one of these four, never a fifth hand-rolled formatter — the point
  is that a message reads the same wherever it lands.
- **The `richtext` Jinja filter is a thin wrapper** around `to_html()` that adds the
  `.md` container the CSS hangs off. Templates keep using `|richtext`.
- **Safety is the module's job, not the caller's.** `html=False` escapes raw HTML;
  `_validate_link` allows only http(s), mailto and site-relative links (`/x`, `#x`);
  everything else stays literal text. The release notes on `/admin/about` arrive from
  GitHub and go through the same filter — never switch `html` on.
- **Images are never rendered as images, in any output.** `![alt](url)` becomes a link
  to the picture. Asked for explicitly: the portal usually sits behind Cloudflare
  Access, so an email that fetched from it would show a broken image, and a remote
  image tells the server who opened what. Don't "improve" this into `<img>`.
- **Single newlines stay line breaks** (`breaks=True`). Every announcement written
  before Markdown relied on it; turning it off collapses them into one paragraph.
- **Bare URLs are linked by our own inline rule (`_autolink`)**, not markdown-it-py's
  `linkify`, which needs two more packages (linkify-it-py, uc-micro-py) for one regex.
  Trailing sentence punctuation and an unbalanced `)` are trimmed off.
- **GitHub alerts** (`> [!NOTE]`, `TIP`, `IMPORTANT`, `WARNING`, `CAUTION`) are a core
  rule (`_mark_alerts`) that tags the blockquote's tokens with `meta["alert"]`; each
  output renders that its own way. `[!CRITICAL]` is accepted as CAUTION because it is
  the obvious thing to type and GitHub has no such type. Text on the marker's own line
  is accepted (GitHub would show a plain quote) — friendlier, and harmless.
- **Relative links leave the site through `_absolutize()`**: prefixed with the public
  address (`db.public_url()`, the "Public address" field on Settings) when known, turned back into plain text when
  not — a `/status` link in an email or a Discord post means nothing on its own.
- **Discord inside an embed doesn't show `#` headings**, so `to_discord()` turns them
  into bold lines unless `headings=True`; tables become a monospace code block; text
  is escaped for `* _ ~ \` |` so a service called `4K_Radarr` doesn't start italics.
- The help page for people writing messages is the wiki's **Writing messages
  (Markdown)** page; every admin textarea that is rendered with Markdown links to it.
  Keep it in step when syntax support changes.
- **`db.public_url()` is the one place the portal's own address comes from** (setting
  `public_url`, edited on Settings → Public page, normalised by
  `db.normalize_public_url()`). It is only ever used to *build links* for things read
  outside the site (emails, Discord, RSS). Nothing fetches from it, and it must never
  become a reason to — the portal is often behind Cloudflare Access. Blank is a
  legitimate value: every consumer degrades to "no button / no link".
- **Every Markdown message box gets `md_tools()` (`templates/_md_tools.html`)**: the
  "Formatting help" link (`formatting_help_url`, one global in `app.py`) and the preview
  buttons. A new box whose text is rendered with Markdown gets it too —
  `tests/test_preview.py` lists the pages. Previews (`routes/admin_preview.py`) **must call
  the real send path's functions** (`notifications.build_email`, `discord_embed`,
  `discord_bot.announcement_embed`, `build_status_data`), never a parallel renderer, so a
  preview can't drift from what goes out. Email previews go in `<iframe sandbox srcdoc>`.
- **In a report thread, only the admin's messages are Markdown.** What a visitor typed
  stays literal text — it is their words, shown exactly as written.
