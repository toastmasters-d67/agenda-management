"""Email marketing: what an email looks like, and handing one to Microsoft 365.

No database and no FastAPI here (that half is in api/index.py, 「Email 行銷」):

- clean_blocks / clean_design: the only shapes an email may have. The editor
  and the MCP tools both send blocks, never HTML.
- render: blocks -> the HTML and plain-text versions. Tables and inline styles
  on purpose — Outlook on Windows lays mail out with Word's engine.
- GraphMailer: one message through Microsoft Graph, app-only.
"""
import base64
import html
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from email.headerregistry import Address
from email.message import EmailMessage
from email.policy import SMTP

MAX_BLOCKS = 60
MAX_HTML_BYTES = 100_000        # Gmail cuts a message off at about 102 KB
STYLES = ("classic", "spotlight", "journal", "gala", "cover", "alternating", "cards")
DEFAULT_COLOR = "#772432"
STYLE_COLORS = {"alternating": "#103926", "cards": "#22155e"}   # same list in EmailEditor.js
PLACEHOLDER = "（請填寫"          # starter text that must be replaced before sending
NAME_TAG = "{{姓名}}"
NO_NAME = "朋友"

_URL_RE = re.compile(r"^(https?://[^\s<>\"]+|mailto:[^\s<>\"]+)$", re.I)
_IMG_RE = re.compile(r"^https?://[^\s<>\"]+$", re.I)
_LINK_MD = re.compile(r"\[([^\]\n]+)\]\(([^)\s]+)\)")
_NOT_MAIL_IMG = re.compile(r"\.(webp|avif|svg|heic)(\?|#|$)", re.I)   # some mail apps show nothing for these
_FONT = "'Helvetica Neue',Helvetica,Arial,'PingFang TC','Microsoft JhengHei',sans-serif"


# ------------------------------------------------------------------ shapes
def _s(v, limit: int, what: str) -> str:
    v = "" if v is None else str(v)
    v = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", v.replace("\r\n", "\n")).strip()
    if len(v) > limit:
        raise ValueError(f"{what}最多 {limit} 字")
    return v


def _url(v, what: str, image: bool = False) -> str:
    v = _s(v, 2000, what)
    if v and not (_IMG_RE if image else _URL_RE).match(v):
        raise ValueError(f"{what}要以 https:// 開頭" + ("" if image else "（或 mailto:）"))
    return v


def clean_block(b) -> dict:
    """One block with known keys only; ValueError says what is wrong with it."""
    if not isinstance(b, dict):
        raise ValueError("區塊格式不正確")
    t = b.get("type")
    if t == "heading":
        return {"type": t, "text": _s(b.get("text"), 200, "標題"), "level": 2 if b.get("level") == 2 else 1}
    if t == "text":
        out = {"type": t, "text": _s(b.get("text"), 5000, "文字")}
        for _, url in _LINK_MD.findall(out["text"]):
            _url(url, "文字裡的連結")
        return out
    if t == "image":
        return {"type": t, "url": _url(b.get("url"), "圖片網址", image=True),
                "alt": _s(b.get("alt"), 200, "圖片說明"), "link": _url(b.get("link"), "圖片連結")}
    if t == "button":
        return {"type": t, "label": _s(b.get("label"), 60, "按鈕文字"), "url": _url(b.get("url"), "按鈕連結")}
    if t == "meeting":
        rows = [{"label": _s(r.get("label"), 20, "欄位名稱"), "value": _s(r.get("value"), 300, "欄位內容")}
                for r in (b.get("rows") or [])[:12] if isinstance(r, dict)]
        return {"type": t, "title": _s(b.get("title"), 100, "標題"), "rows": rows}
    if t == "speakers":
        items = [{"name": _s(i.get("name"), 100, "講者姓名"), "title": _s(i.get("title"), 200, "講題"),
                  "note": _s(i.get("note"), 500, "講者介紹"),
                  "photo": _url(i.get("photo"), "講者照片", image=True)}
                 for i in (b.get("items") or [])[:12] if isinstance(i, dict)]
        return {"type": t, "title": _s(b.get("title"), 100, "標題"), "items": items}
    if t == "divider":
        return {"type": t}
    raise ValueError(f"沒有這種區塊：{t}")


def clean_blocks(blocks) -> list:
    if not isinstance(blocks, list):
        raise ValueError("blocks 要是陣列")
    if len(blocks) > MAX_BLOCKS:
        raise ValueError(f"一封信最多 {MAX_BLOCKS} 個區塊")
    out = []
    for i, b in enumerate(blocks, 1):
        try:
            out.append(clean_block(b))
        except ValueError as e:
            raise ValueError(f"第 {i} 個區塊：{e}")
    return out


def clean_design(d) -> dict:
    d = d if isinstance(d, dict) else {}
    style = d.get("style", "classic")
    if style not in STYLES:
        raise ValueError("沒有這種信件風格")
    color = str(d.get("color") or STYLE_COLORS.get(style, DEFAULT_COLOR))
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        raise ValueError("主色要是 #RRGGBB")
    return {"color": color, "logo": d.get("logo") is not False, "style": style}


def problems(subject: str, blocks: list) -> list:
    """What still has to be fixed before this email may be sent."""
    out = []
    if not subject.strip():
        out.append("還沒有填主旨")
    if not any(b["type"] in ("text", "image", "meeting", "speakers") for b in blocks):
        out.append("信件還沒有內容")
    if PLACEHOLDER in subject or PLACEHOLDER in json.dumps(blocks, ensure_ascii=False):
        out.append("還有「（請填寫…）」的提示文字沒有改掉")
    for i, b in enumerate(blocks, 1):
        if b["type"] == "button" and not (b["label"] and b["url"]):
            out.append(f"第 {i} 個區塊的按鈕缺少文字或連結")
        if b["type"] == "image" and not b["url"]:
            out.append(f"第 {i} 個區塊還沒有選圖片")
        if any(mail_image(u) is False for u in [b.get("url") if b["type"] == "image" else "",
                                                *(x["photo"] for x in b.get("items", []))]):
            out.append(f"第 {i} 個區塊的圖片格式有些信箱看不到，請換成 JPG 或 PNG")
    return out


# ------------------------------------------------------------------ rendering
def links(blocks: list) -> list:
    """Every link in the email, in order. Its position is what a tracked link
    carries, so the redirect can only ever go to a link that was in the email."""
    found = []
    for b in blocks:
        if b["type"] == "text":
            found += [u for _, u in _LINK_MD.findall(b["text"])]
        elif b["type"] == "button":
            found.append(b["url"])
        elif b["type"] == "image":
            found.append(b["link"])
    return list(dict.fromkeys(u for u in found if _IMG_RE.match(u)))


def mail_image(url: str):
    """False when the address is of a format that Outlook for Windows and others do not show."""
    return not _NOT_MAIL_IMG.search(url or "")


def _palette(color: str) -> tuple[str, str, str]:
    """Button text, readable accent on white, and a light panel in the club color."""
    rgb = [int(color[i:i + 2], 16) for i in (1, 3, 5)]
    # Relative luminance gives a contrast ratio of at least 4.5:1 on the button.
    channels = [c / 255 for c in rgb]
    linear = [c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4 for c in channels]
    luminance = sum(v * weight for v, weight in zip(linear, (.2126, .7152, .0722)))
    tint = "#" + "".join(f"{round(255 * .95 + c * .05):02x}" for c in rgb)
    if luminance > .18:
        return "#000000", "#273449", tint
    return "#ffffff", color, tint


def render(subject: str, preheader: str, blocks: list, design: dict, club: dict,
           name: str = "", unsubscribe: str = "", track=None, size=None) -> tuple:
    """(html, text). club: {name, logo, footer}. track(n) -> the tracked URL of links()[n].
    size(url) -> (width, height) of a picture, or None when it cannot be read."""
    e = lambda s: html.escape(s, quote=True)
    fill = lambda s: s.replace(NAME_TAG, name.strip() or NO_NAME)
    style = design.get("style", "classic")
    color = design["color"]
    ink, accent, tint = _palette(color)
    index = {u: n for n, u in enumerate(links(blocks))}
    href = lambda u: track(index[u]) if track and u in index else u

    def inline(s: str) -> str:
        out, at = [], 0
        bold = lambda t: re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", e(t))
        for m in _LINK_MD.finditer(s):
            out.append(bold(s[at:m.start()]))
            out.append(f'<a href="{e(href(m[2]))}" style="color:{accent};text-decoration:underline">{bold(m[1])}</a>')
            at = m.end()
        return "".join(out) + bold(s[at:])

    def paragraphs(s: str) -> str:
        parts = []
        for para in re.split(r"\n\s*\n", fill(s)):
            lines = para.split("\n")
            if all(re.match(r"^[-•]\s+", x) for x in lines):
                parts.append('<ul style="margin:0 0 14px;padding-left:22px">' + "".join(
                    f'<li style="margin:0 0 6px">{inline(re.sub(r"^[-•]\s+", "", x))}</li>' for x in lines) + "</ul>")
            else:
                parts.append(f'<p style="margin:0 0 14px">{"<br>".join(inline(x) for x in lines)}</p>')
        return "".join(parts)

    def plain(s: str) -> str:
        return _LINK_MD.sub(lambda m: f"{m[1]}（{m[2]}）", fill(s)).replace("**", "")

    # Outlook for Windows lays out with Word: padding works on <td> only, margin not on <img>,
    # no max-width, no rounded corners. Keep spacing on cells.
    font = f"font-family:{_FONT};"
    canvas, paper, footer = "#f0f3f6", "#ffffff", "#f8fafc"
    masthead, brand, align = paper, accent, "left"
    rule = f"border-top:6px solid {color};border-bottom:1px solid #e2e6eb;"
    heading_font, heading_color, heading_size = font, "#192638", 30
    panel = f"border-left:4px solid {color};border-radius:0 10px 10px 0;"
    button_radius, image_radius = 8, 10
    if style == "spotlight":
        canvas, masthead, brand, align = tint, color, ink, "center"
        rule = ""
        heading_color, heading_size = ink, 34
        panel = f"border-top:4px solid {color};border-radius:12px;"
        button_radius, image_radius = 28, 16
    elif style == "journal":
        canvas, paper, footer = "#eae5db", "#fffdf7", "#f6f1e6"
        masthead, align = paper, "center"
        rule = "border-bottom:4px double #40372e;"
        heading_font = "font-family:Georgia,'Songti TC','PMingLiU',serif;"
        heading_color, heading_size = "#40372e", 32
        tint, panel = "#f6f1e6", "border-top:1px solid #b6a78c;border-bottom:1px solid #b6a78c;"
        button_radius = image_radius = 0
    elif style == "gala":
        canvas, masthead, brand, align = "#0c1626", "#172943", "#f2d599", "center"
        rule = "border-top:4px solid #d3ae67;border-bottom:1px solid #d3ae67;"
        heading_color, heading_size = "#172943", 32
        heading_font = "font-family:Georgia,'Songti TC','PMingLiU',serif;"
        tint, panel = "#fffbf2", "border:1px solid #d3ae67;"
        button_radius = image_radius = 2
    elif style == "cover":
        canvas, masthead, brand, rule = "#eee8de", "#201b19", "#fff5de", ""
        tint, panel, button_radius = "#fff3dc", "", 6
    elif style == "alternating":
        canvas, paper, footer = "#e6ebe6", "#fffcf4", "#f3f1e8"
        masthead, heading_color = paper, accent
        heading_font = "font-family:Georgia,'Songti TC','PMingLiU',serif;"
        heading_size, rule = 36, f"border-bottom:2px solid {accent};"
        tint, panel, button_radius, image_radius = "#f4f1e6", "", 0, 0
    elif style == "cards":
        canvas, paper, footer = "#e1dbfa", "#f3efff", "#eee8ff"
        masthead, align, rule = paper, "center", ""
        heading_size, heading_color, button_radius = 36, brand, 32
    base = f"{font}color:#303c4d;overflow-wrap:anywhere;"

    def dims(url: str, width: int = 0, height: int = 0) -> str:
        """Both attributes: given only one, Word keeps the other at the file's own size and distorts the picture."""
        w, h = (size(url) if size else None) or (0, 0)
        if w and h:
            width, height = width or max(1, round(height * w / h)), height or max(1, round(width * h / w))
        return " ".join(f'{k}="{v}"' for k, v in (("width", width), ("height", height)) if v)
    cell = lambda inner, pad="0 32px": f'<tr><td class="gutter" style="padding:{pad};{base}font-size:16px;line-height:1.75;word-break:break-word">{inner}</td></tr>'
    sub = lambda s: (f'<div style="font-size:19px;font-weight:bold;line-height:1.5;color:{accent};margin:0 0 10px">'
                     f'{e(fill(s))}</div>') if s else ""
    rows, text = [], []
    hero = False
    # Keep the plain-text alternative in author order, independent of the visual layout.
    for b in blocks:
        t = b["type"]
        if t == "heading" and b["text"]:
            text.append(f"■ {fill(b['text'])}")
        elif t == "text" and b["text"]:
            text.append(plain(b["text"]))
        elif t == "image" and b["url"]:
            if b["alt"] or b["link"]:
                text.append(" ".join(x for x in (b["alt"], b["link"]) if x))
        elif t == "button" and b["label"] and b["url"]:
            text.append(f"{fill(b['label'])}：{b['url']}")
        elif t == "meeting" and b["rows"]:
            details = [r for r in b["rows"] if r["value"]]
            if not details:
                continue
            text.append("\n".join([b["title"] or "例會資訊"] + [f"{r['label']}：{r['value']}" for r in details]))
        elif t == "speakers" and b["items"]:
            text.append("\n".join([b["title"] or "講者"] + [
                "- " + "｜".join(x for x in (i["name"], i["title"], i["note"]) if x) for i in b["items"]]))
        elif t == "divider":
            text.append("----------")

    table = '<table role="presentation" cellpadding="0" cellspacing="0" border="0"'
    grid = table + ' width="100%" style="table-layout:fixed"'
    used = set()
    feature_no = 0

    def picture(item, width):
        img = (f'<img src="{e(item["url"])}" alt="{e(item["alt"])}" {dims(item["url"], width=width)} '
               f'style="display:block;width:100%;height:auto;border:0;border-radius:{image_radius}px">')
        return f'<a href="{e(href(item["link"]))}">{img}</a>' if item["link"] else img

    def button(item, left=False):
        bg = "#ffb318" if left and color == DEFAULT_COLOR else color
        fg = "#201b19" if bg != color else ink
        # No align="left": Word floats such a table over the heading above it.
        side = "" if left else 'align="center" '
        wide = 'width="100%" ' if style == "alternating" else ""
        return (f'{table} {wide}{side}class="cta" style="max-width:100%"><tr>'
                f'<td align="center" bgcolor="{bg}" style="background:{bg};border-radius:{button_radius}px;'
                f'mso-padding-alt:13px 30px"><a href="{e(href(item["url"]))}" '
                f'style="display:block;padding:13px 30px;line-height:24px;letter-spacing:1px;{font}font-size:16px;'
                f'font-weight:bold;color:{fg};text-decoration:none">{e(fill(item["label"]))}</a></td></tr></table>')

    def first(kind, valid):
        return next((j for j, item in enumerate(blocks) if item["type"] == kind and valid(item)), None)

    def take(kind, valid):
        j = first(kind, valid)
        if j is not None:
            used.add(j)
            return blocks[j]

    if style == "cover":
        image = take("image", lambda x: x["url"])
        headline = take("heading", lambda x: x["level"] == 1 and x["text"])
        action = take("button", lambda x: x["label"] and x["url"])
        hero = True
        # A real image row for Word. Other clients use the photo behind live text.
        background = ""
        if image and headline:
            background = f' background="{e(image["url"])}"'
            rows.append(f'<!--[if mso]><tr><td>{picture(image, 600)}</td></tr><![endif]-->')
        elif image:
            rows.append(f'<tr><td>{picture(image, 600)}</td></tr>')
        if headline or action:
            title = ""
            if headline:
                label = e(fill(headline["text"]))
                if image and image["link"]:
                    label = (f'<a href="{e(href(image["link"]))}" title="{e(image["alt"])}" '
                             f'style="color:#ffffff;text-decoration:none">{label}</a>')
                title = (f'<h1 style="{font}font-size:39px;line-height:1.25;color:#ffffff;margin:0 0 24px;'
                         f'max-width:340px;text-wrap:balance">{label}</h1>')
            alt = f' aria-label="{e(image["alt"])}"' if background and image["alt"] else ""
            # Word shows the photo in its own row, so there the title needs no height to cover it.
            box = 'class="cover gutter" valign="middle"'
            shade = ('style="padding:36px 32px;background-color:rgba(0,0,0,.56);'
                     'background:linear-gradient(90deg,rgba(0,0,0,.85),rgba(0,0,0,.53) 64%,rgba(0,0,0,.12))"')
            opening = f'<td {box} {shade}>'
            if background:
                opening = (f'<!--[if mso]><td {box} style="padding:28px 32px"><![endif]-->'
                           f'<!--[if !mso]><!--><td height="340" {box} {shade}><!--<![endif]-->')
            rows.append(
                f'<tr><td{background}{alt} bgcolor="#201b19" style="background-size:cover;background-position:center">'
                f'{grid}><tr>{opening}'
                f'{title}{button(action, True) if action else ""}</td></tr></table></td></tr>')
        if rows:
            rows.append('<tr><td height="20" style="font-size:0">&nbsp;</td></tr>')

    def feature(art, copy):
        nonlocal feature_no
        feature_no += 1
        # Reverse columns visually only. Phones always read image, then copy.
        direction = "ltr" if feature_no % 2 else "rtl"
        return (f'{grid} dir="{direction}" class="feature"><tr>'
                f'<td class="stack" dir="ltr" width="50%" valign="middle">{art}</td>'
                f'<td class="stack" dir="ltr" width="50%" valign="middle">'
                f'{grid}><tr><td style="padding:14px 20px;{base}font-size:15px;line-height:1.65">'
                f'<div style="font:italic bold 34px Georgia,serif;color:#ac3325;margin-bottom:8px">{feature_no:02}</div>'
                f'{copy}</td></tr></table></td></tr></table>')

    def speaker_grid(items):
        cards = []
        for n, item in enumerate(items):
            bg = ("#d5c0ff", "#d1f982")[n % 2]
            name = e(item["name"])
            if item["photo"]:
                width = 268 if style == "alternating" else 248
                art = (f'<img src="{e(item["photo"])}" alt="" width="{width}" height="{width}" '
                       'style="display:block;width:100%;height:auto;border-radius:12px">')
            else:
                tile = bg if style == "cards" else "#e5e9db"
                art = (f'{table} width="100%"><tr><td height="150" align="center" valign="middle" bgcolor="{tile}" '
                       f'style="background:{tile};border-radius:12px;{font}color:{heading_color};font-size:54px;'
                       f'line-height:1;font-weight:bold">{e(item["name"][:1]) or f"{n+1:02}"}</td></tr></table>')
            line = f'style="{base}line-height:1.5;'
            copy = (f'{grid}><tr><td {line}font-size:23px;font-weight:bold;color:{heading_color}">{name}</td></tr>'
                    + (f'<tr><td style="padding:4px 0 6px">{grid}><tr><td width="4" bgcolor="{bg}"></td>'
                       f'<td {line}padding-left:8px;font-size:15px;font-weight:bold;color:{accent}">{e(item["title"])}'
                       '</td></tr></table></td></tr>' if item["title"] else "")
                    + (f'<tr><td {line}font-size:14px;color:#495368">{e(item["note"]).replace(chr(10), "<br>")}</td></tr>'
                       if item["note"] else "") + '</table>')
            if style == "alternating":
                cards.append(feature(art, copy))
            else:
                cards.append(f'<td class="stack" valign="top" style="padding:6px">{table} width="100%" bgcolor="#ffffff" '
                             f'style="table-layout:fixed;border-radius:16px"><tr><td style="padding:4px">{art}</td></tr>'
                             f'<tr><td style="padding:8px 16px 16px">{copy}</td></tr></table></td>')
        if style == "alternating":
            return "".join(cards)
        pairs = []
        for j in range(0, len(cards), 2):
            width = 268 if j + 1 == len(cards) else 536
            pairs.append(f'{table} class="pair" align="center" width="{width}" style="table-layout:fixed">'
                         f'<tr>{"".join(cards[j:j+2])}</tr></table>')
        return "".join(pairs)

    def facts(details):
        bg, fg = (color, ink) if style == "cards" else (tint, heading_color)
        entries = []
        for r in details:
            value = e(r["value"]).replace(chr(10), "<br>")
            entries.append(f'<td class="stack" valign="middle" align="center" '
                           f'style="padding:10px 6px;{font}font-size:13px;color:{fg}">{e(r["label"])}'
                           f'<div style="font-size:17px;font-weight:bold;line-height:1.5">{value}</div></td>')
        lines = "".join(f'<tr><td>{grid}><tr>{"".join(entries[j:j+3])}</tr></table></td></tr>'
                        for j in range(0, len(entries), 3))
        return f'{table} width="100%" bgcolor="{bg}" style="table-layout:fixed;border-radius:10px">{lines}</table>'

    # Promote featured content without changing the draft or the tracked link indices.
    order = list(range(len(blocks)))
    if style == "cards":
        heading = first("heading", lambda x: x["level"] == 1 and x["text"])
        speakers = first("speakers", lambda x: x["items"])
        if speakers is not None:
            featured = [j for j in (heading, speakers) if j is not None]
            order = featured + [j for j in order if j not in featured]
    elif style == "cover":
        meeting = first("meeting", lambda x: any(r["value"] for r in x["rows"]))
        if meeting is not None:
            order.insert(0, order.pop(meeting))
    for pos in order:
        if pos in used:
            continue
        b = blocks[pos]
        t = b["type"]
        if t == "heading" and b["text"]:
            level = b["level"]
            px, title_color = (heading_size, heading_color) if level == 1 else (21, accent)
            title = (f'<h{level} style="{heading_font}margin:0;font-size:{px}px;line-height:1.4;'
                     f'color:{title_color};text-wrap:balance">{e(fill(b["text"]))}</h{level}>')
            if style == "spotlight" and level == 1:
                top = 28 if rows else 8         # first: it continues the masthead
                hero = hero or not rows
                rows.append(f'<tr><td class="gutter" align="center" bgcolor="{color}" '
                            f'style="background:{color};padding:{top}px 32px 32px">{title}</td></tr>'
                            '<tr><td height="20" style="font-size:0;line-height:0">&nbsp;</td></tr>')
            elif style == "cards" and level == 1:
                rows.append(cell(f'<div style="text-align:center">{title}'
                                 '<div style="margin:12px auto 0;width:96px;border-top:6px solid #b0ed32"></div></div>',
                                 "0 32px 22px"))
            elif style == "gala" and level == 1:
                rows.append(cell(f'<div style="text-align:center">{title}'
                                 '<div style="color:#997431;font-size:14px">— ◆ —</div></div>', "8px 32px 14px"))
            else:
                rows.append(cell(title, "12px 32px 14px"))
        elif t == "text" and b["text"]:
            rows.append(cell(paragraphs(b["text"]), "4px 32px 0"))
        elif t == "image" and b["url"]:
            if style == "alternating":
                j = pos + 1
                copy = ""
                if j < len(blocks) and blocks[j]["type"] == "heading" and blocks[j]["level"] == 2:
                    copy = sub(blocks[j]["text"])
                    j += 1
                if j < len(blocks) and blocks[j]["type"] == "text" and blocks[j]["text"]:
                    copy += paragraphs(blocks[j]["text"])
                    j += 1
                if copy:
                    used.update(range(pos + 1, j))
                    rows.append(cell(feature(picture(b, 268), copy), "8px 32px 16px"))
                    continue
            rows.append(cell(picture(b, 536), "8px 32px 16px"))
        elif t == "button" and b["label"] and b["url"]:
            rows.append(cell(button(b), "10px 32px 32px"))
        elif t == "meeting" and b["rows"]:
            details = [r for r in b["rows"] if r["value"]]
            if not details:
                continue
            if style in ("cards", "cover", "alternating"):
                rows.append(cell(sub(b["title"]) + facts(details), "8px 32px 20px"))
                continue
            trs = "".join(
                f'<tr><td width="24%" valign="top" style="{font}font-size:14px;line-height:26px;color:#546174;'
                f'padding:4px 8px 4px 0">{e(r["label"])}</td><td valign="top" style="{font}font-size:16px;'
                f'line-height:26px;color:#192638;padding:4px 0">{e(r["value"]).replace(chr(10), "<br>")}</td></tr>'
                for r in details)
            rows.append(cell(
                '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>'
                f'<td class="details" bgcolor="{tint}" style="background:{tint};padding:18px 22px;'
                f'{panel}">{sub(b["title"])}'
                '<table role="presentation" width="100%" style="table-layout:fixed" cellpadding="0" cellspacing="0" '
                f'border="0">{trs}</table></td></tr></table>', "8px 32px 20px"))
        elif t == "speakers" and b["items"]:
            if style in ("cards", "alternating"):
                section = sub(b["title"])
                if style == "cards" and section:
                    section = f'<div style="text-align:center">{section}</div>'
                rows.append(cell(section + speaker_grid(b["items"]), "8px 32px 16px"))
                continue
            trs = []
            for n, i in enumerate(b["items"], 1):
                line = "border-top:1px solid #e2e6eb;" if n > 1 else ""
                if i["photo"]:
                    portrait = (f'<img src="{e(i["photo"])}" alt="" '
                                f'{dims(i["photo"], width=56) if size and size(i["photo"]) else dims("", 56, 56)} '
                                'style="display:block;width:56px;height:56px;object-fit:cover;border-radius:50%">')
                else:
                    portrait = (f'<div style="width:44px;line-height:44px;text-align:center;font-size:16px;'
                                f'font-weight:bold;background:{tint};color:{accent};border-radius:50%">{n:02}</div>')
                trs.append(
                    f'<tr><td width="56" valign="top" style="padding:14px 12px 14px 0;{line}">{portrait}</td>'
                    f'<td valign="top" style="{base}font-size:16px;line-height:1.6;padding:14px 0;{line}">'
                    f'<strong style="font-size:17px;color:#192638">{e(i["name"])}</strong>'
                    + (f'<div style="color:{accent};font-weight:bold">{e(i["title"])}</div>' if i["title"] else "")
                    + (f'<div style="color:#546174;font-size:15px;margin-top:4px">{e(i["note"]).replace(chr(10), "<br>")}</div>' if i["note"] else "")
                    + "</td></tr>")
            rows.append(cell(sub(b["title"]) + '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
                             f'border="0">{"".join(trs)}</table>', "8px 32px 16px"))
        elif t == "divider":
            rows.append(cell('<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>'
                             '<td height="1" bgcolor="#e2e6eb" style="height:1px;background:#e2e6eb;font-size:0;line-height:0">'
                             '&nbsp;</td></tr></table>',
                             "12px 32px 20px"))
    logo = (f'<td valign="middle" style="padding:0 12px 0 0"><img src="{e(club["logo"])}" alt="" {dims(club["logo"], height=44)} '
            'style="display:block;height:44px;width:auto;max-width:108px;object-fit:contain;border:0"></td>') if design["logo"] and club.get("logo") else ""
    why = f"你會收到這封信，是因為你是{club['name']}的會員，或曾留下 Email 同意收到我們的消息。"
    foot = "".join(f"{e(x)}<br>" for x in [club["name"], *club.get("footer", "").split("\n")] if x)
    unsub = (f'<a href="{e(unsubscribe)}" style="color:#546174;text-decoration:underline">取消訂閱</a>'
             if unsubscribe else "取消訂閱")
    gap = "" if hero else '<tr><td style="height:16px;font-size:0;line-height:0">&nbsp;</td></tr>'
    out = (
        '<!DOCTYPE html><html lang="zh-Hant" xmlns:o="urn:schemas-microsoft-com:office:office"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="color-scheme" content="light">'
        '<meta name="supported-color-schemes" content="light"><meta name="x-apple-disable-message-reformatting">'
        '<meta name="format-detection" content="telephone=no,date=no,address=no,email=no,url=no">'
        '<!--[if mso]><xml><o:OfficeDocumentSettings><o:PixelsPerInch>96</o:PixelsPerInch></o:OfficeDocumentSettings></xml>'
        "<style>table{border-collapse:collapse;mso-table-lspace:0;mso-table-rspace:0}"
        "td,div,p,li,a,h1,h2{font-family:Arial,'Microsoft JhengHei',sans-serif !important}</style><![endif]-->"
        '<style>@media only screen and (max-width:480px){.outer{padding:0!important}'
        '.gutter{padding-left:20px!important;padding-right:20px!important}'
        '.details{padding:14px!important}h1{font-size:25px!important}'
        '.stack{display:block!important;box-sizing:border-box;width:100%!important}.pair{width:100%!important}'
        '.cover{height:auto!important;padding-top:68px!important;padding-bottom:36px!important;'
        'background:linear-gradient(90deg,rgba(0,0,0,.8),rgba(0,0,0,.5))!important}'
        '.cover h1{font-size:30px!important;max-width:80%!important}'
        '.cta{width:100%!important;table-layout:fixed}}</style>'
        f"<title>{e(fill(subject))}</title></head>"
        f'<body style="margin:0;padding:0;background:{canvas}">'
        + (f'<div style="display:none;mso-hide:all;font-size:1px;line-height:1px;max-height:0;overflow:hidden;opacity:0">'
           f'{e(fill(preheader))}</div>' if preheader else "") +
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{canvas}"><tr>'
        '<td class="outer" align="center" style="padding:24px 10px">'
        '<!--[if mso]><table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0"><tr><td><![endif]-->'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{paper}" '
        f'style="max-width:600px;background:{paper};table-layout:fixed;overflow-wrap:anywhere">'
        f'<tr><td class="gutter" align="{align}" bgcolor="{masthead}" style="{rule}background:{masthead};padding:18px 32px">'
        f'<table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>{logo}<td valign="middle" '
        f'style="{heading_font}font-size:17px;font-weight:bold;line-height:1.5;color:{brand}">{e(club["name"])}</td></tr></table></td></tr>'
        f'{gap}{"".join(rows)}'
        f'<tr><td class="gutter" bgcolor="{footer}" style="padding:22px 32px 28px;border-top:1px solid #e2e6eb;{font}font-size:13px;line-height:1.8;'
        f'color:#546174">{foot}{e(why)}<br>{unsub}</td></tr></table>'
        "<!--[if mso]></td></tr></table><![endif]--></td></tr></table></body></html>")
    text.append("\n".join(x for x in ("----------", club["name"], club.get("footer", ""), why,
                                      f"取消訂閱：{unsubscribe}" if unsubscribe else "") if x))
    return out, "\n\n".join(text)


def fill_name(s: str, name: str) -> str:
    return s.replace(NAME_TAG, name.strip() or NO_NAME)


def account_mail(title: str, lines: list, label: str, url: str, ignore: str) -> tuple:
    """(html, text) of an email from the platform itself: one button, or without a url, `label` as a code."""
    e = lambda s: html.escape(s, quote=True)
    font = "font-family:'PingFang TC','Microsoft JhengHei',Arial,sans-serif;"
    cell = lambda pad, body, more="": f'<tr><td style="padding:{pad};{font}{more}">{body}</td></tr>'
    small = "font-size:13px;line-height:1.7;color:#546174;"
    out = (
        '<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(title)}</title></head>'
        '<body style="margin:0;padding:0;background:#f0f3f6">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="#f0f3f6">'
        '<tr><td align="center" style="padding:32px 12px">'
        '<table role="presentation" width="480" cellpadding="0" cellspacing="0" border="0" bgcolor="#ffffff"'
        ' style="width:100%;max-width:480px;border-top:5px solid #772432">'
        + cell("30px 32px 4px", e(title), "font-size:22px;line-height:1.4;font-weight:bold;color:#1f2937;")
        + "".join(cell("10px 32px 0", e(x), "font-size:16px;line-height:1.75;color:#273449;") for x in lines)
        + (cell("20px 32px", e(label), "font-size:32px;line-height:1.3;font-weight:bold;letter-spacing:6px;color:#772432;") if not url else
          '<tr><td style="padding:24px 32px"><table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>'
          '<td bgcolor="#772432" style="border-radius:6px;padding:13px 28px;mso-padding-alt:13px 28px">'
          f'<a href="{e(url)}" style="{font}font-size:16px;font-weight:bold;color:#ffffff;text-decoration:none">'
          f'{e(label)}</a></td></tr></table></td></tr>'
          + cell("0 32px 8px", f'按鈕打不開時，請複製這個網址：<br><a href="{e(url)}" style="color:#004165;word-break:break-all">{e(url)}</a>', small))
        + cell("8px 32px 30px", e(ignore), small)
        + "</table></td></tr></table></body></html>")
    return out, "\n\n".join([title, *lines, f"{label}：{url}" if url else label, ignore])


def build_mime(sender: str, sender_name: str, to: str, to_name: str, subject: str, html_body: str,
               text_body: str, reply_to: str = "", unsubscribe: str = "") -> bytes:
    def addr(a, n=""):
        user, domain = a.rsplit("@", 1)
        return Address(display_name=re.sub(r"[\r\n]+", " ", n), username=user, domain=domain)
    m = EmailMessage(policy=SMTP)
    m["From"] = addr(sender, sender_name)
    m["To"] = addr(to, to_name)
    if reply_to:
        m["Reply-To"] = addr(reply_to)
    m["Subject"] = re.sub(r"\s+", " ", subject).strip()
    if unsubscribe:
        # RFC 8058: the mail app's own unsubscribe button POSTs to this.
        m["List-Unsubscribe"] = f"<{unsubscribe}>"
        m["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    m.set_content(text_body, cte="base64")
    m.add_alternative(html_body, subtype="html", cte="base64")
    return m.as_bytes()


# ------------------------------------------------------------------ Microsoft 365
class MailError(Exception):
    """
    kind says what the queue may do about it:
      retry   nothing was sent; try this copy again later
      failed  this recipient was refused
      unknown it may have been sent — never repeated by itself
      config  no copy can go out until someone fixes the setup
    """

    def __init__(self, kind: str, message: str, retry_after: float = 30):
        super().__init__(message)
        self.kind, self.message, self.retry_after = kind, message, retry_after


class GraphMailer:
    LOGIN = "https://login.microsoftonline.com"
    GRAPH = "https://graph.microsoft.com/v1.0"

    def __init__(self, tenant: str, client_id: str, secret: str):
        self.tenant, self.client_id, self.secret = tenant, client_id, secret
        self._token, self._until, self._lock = "", 0.0, threading.Lock()

    def _access_token(self) -> str:
        with self._lock:
            if self._token and time.monotonic() < self._until:
                return self._token
            body = urllib.parse.urlencode({
                "client_id": self.client_id, "client_secret": self.secret, "grant_type": "client_credentials",
                "scope": "https://graph.microsoft.com/.default"}).encode()
            try:
                with urllib.request.urlopen(urllib.request.Request(
                        f"{self.LOGIN}/{urllib.parse.quote(self.tenant)}/oauth2/v2.0/token", data=body), timeout=20) as r:
                    got = json.loads(r.read())
            except urllib.error.HTTPError as e:
                if e.code == 429 or e.code >= 500:
                    raise MailError("retry", f"Microsoft 登入服務暫時無法使用（{e.code}）")
                raise MailError("config", f"Microsoft 拒絕了寄信用的 App：{_error_text(e)}")
            except (OSError, ValueError):
                raise MailError("retry", "連不上 Microsoft 登入服務")
            self._token = got["access_token"]
            self._until = time.monotonic() + max(60, int(got.get("expires_in", 3600)) - 300)
            return self._token

    def send(self, sender: str, mime: bytes):
        """Returns once Microsoft 365 has accepted the message; MailError otherwise."""
        req = urllib.request.Request(
            f"{self.GRAPH}/users/{urllib.parse.quote(sender)}/sendMail", data=base64.b64encode(mime), method="POST",
            headers={"Authorization": f"Bearer {self._access_token()}", "Content-Type": "text/plain"})
        try:
            with urllib.request.urlopen(req, timeout=40):
                return
        except urllib.error.HTTPError as e:
            detail = _error_text(e)
            if e.code == 429:
                after = e.headers.get("Retry-After") or ""
                raise MailError("retry", "已達 Microsoft 365 的寄信速度上限，稍後會自動繼續",
                                min(3600, float(after)) if after.isdigit() else 60)
            if e.code in (401, 403, 404):
                self._token = ""
                raise MailError("config", f"Microsoft 365 不允許用 {sender} 寄信：{detail}")
            if e.code >= 500:
                raise MailError("unknown", f"Microsoft 365 回應錯誤（{e.code}），不確定有沒有寄出")
            raise MailError("failed", detail)
        except (urllib.error.URLError, OSError) as e:
            cause = getattr(e, "reason", e)
            if isinstance(cause, (socket.gaierror, ConnectionRefusedError)):
                raise MailError("retry", "連不上 Microsoft 365")      # never got through
            raise MailError("unknown", "和 Microsoft 365 的連線中斷，不確定有沒有寄出")


def _error_text(e) -> str:
    try:
        got = json.loads(e.read())
        err = got.get("error")
        text = f"{err.get('code')}：{err.get('message')}" if isinstance(err, dict) else got.get("error_description") or err
        return str(text).split("\r\n")[0][:300]
    except Exception:
        return f"HTTP {e.code}"


def from_env():
    """The configured mailer, or None."""
    got = [os.getenv(k, "").strip() for k in ("MAIL_TENANT_ID", "MAIL_CLIENT_ID", "MAIL_CLIENT_SECRET")]
    return GraphMailer(*got) if all(got) else None
