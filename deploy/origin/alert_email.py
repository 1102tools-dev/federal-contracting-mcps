"""The one look and sender for 1102tools alert emails (sent through Resend).

alert() describes an email as a headline, a one-line summary and cards, and returns
(html, text); send() mails it. Standard library only: the origin's monitors import it
from the folder their scripts run in.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import urllib.request
from zoneinfo import ZoneInfo

SENDER = "1102tools <noreply@1102tools.com>"
CENTRAL = ZoneInfo("America/Chicago")
SANS = "-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif"
MONO = "ui-monospace,SFMono-Regular,Menlo,Consolas,monospace"
TONES = {"bad": ("#b42318", "#fdecea"), "warn": ("#92400e", "#fef3c7"), "good": ("#007a59", "#e6f4ee")}


def when_text(now: dt.datetime) -> str:
    t = now.astimezone(CENTRAL)
    return f"{t:%a, %b} {t.day}, {t:%I:%M %p} CT".replace(", 0", ", ")


def _card(card: dict) -> str:
    color, tint = TONES[card.get("tone", "bad")]
    e = html.escape
    out = [f'<div style="font-size:16px;font-weight:700;color:#172f2a">{e(card["title"])}</div>']
    if card.get("note"):
        out.append(f'<div style="margin-top:4px;font-size:14px;line-height:1.5;color:#425850">{e(card["note"])}</div>')
    if card.get("details"):
        lines = "<br>".join(e(d) for d in card["details"])
        out.append(f'<div style="margin-top:10px;font-family:{MONO};font-size:12px;line-height:1.55;'
                   f'color:#526961;word-break:break-word">{lines}</div>')
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 12px;'
            f'border-collapse:separate;border:1px solid #dbe4de;border-radius:10px"><tr>'
            f'<td width="92" valign="top" style="padding:16px 0 16px 16px"><span style="display:inline-block;'
            f'padding:3px 9px;border-radius:999px;background:{tint};color:{color};font-size:12px;font-weight:700">'
            f'{e(card.get("label", "Failed"))}</span></td>'
            f'<td valign="top" style="padding:15px 16px">{"".join(out)}</td></tr></table>')


def alert(headline: str, summary: str, cards: list[dict], now: dt.datetime, footer: str = "") -> tuple[str, str]:
    """(html, text). A card is {"title", "note"?, "details"?: [str], "label"?, "tone"?: bad|warn|good}."""
    e = html.escape
    foot = (f'<tr><td style="padding:14px 24px;background:#f1f5f1;border-top:1px solid #dbe4de;font-size:12.5px;'
            f'line-height:1.5;color:#526961">{e(footer)}</td></tr>') if footer else ""
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<meta name="color-scheme" content="light"><title>{e(headline)}</title></head>
<body style="margin:0;padding:0;background:#f1f5f1">
<div style="display:none;max-height:0;overflow:hidden">{e(summary)}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f1f5f1"><tr><td align="center" style="padding:24px 12px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:620px;background:#ffffff;border:1px solid #dbe4de;border-radius:12px;border-collapse:separate;overflow:hidden;font-family:{SANS};color:#172f2a;text-align:left">
<tr><td style="padding:16px 24px;background:#172f2a"><table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>
<td style="font-size:19px;font-weight:800;color:#ffffff">11<span style="color:#4fd1a5">02</span>tools</td>
<td align="right" style="font-size:12.5px;color:#c9d8d1">{e(when_text(now))}</td></tr></table></td></tr>
<tr><td style="padding:24px 24px 6px"><h1 style="margin:0;font-size:23px;line-height:1.25;color:#172f2a">{e(headline)}</h1>
<p style="margin:8px 0 0;font-size:15px;line-height:1.5;color:#425850">{e(summary)}</p></td></tr>
<tr><td style="padding:16px 24px 12px">{"".join(_card(c) for c in cards)}</td></tr>
{foot}</table></td></tr></table></body></html>"""
    text = [headline, summary, ""]
    for c in cards:
        text.append(f"{c.get('label', 'Failed').upper()}: {c['title']}")
        text += [f"  {line}" for line in ([c["note"]] if c.get("note") else []) + list(c.get("details") or [])]
        text.append("")
    return page, "\n".join(text + [footer or "", when_text(now)]).strip() + "\n"


def send(key: str, to: list[str], subject: str, text: str, html_body: str | None = None,
         sender: str = SENDER) -> None:
    payload = {"from": sender, "to": to, "subject": subject, "text": text}
    if html_body:
        payload["html"] = html_body
    req = urllib.request.Request("https://api.resend.com/emails", data=json.dumps(payload).encode(), method="POST",
                                 headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                                          "User-Agent": "1102tools-alerts"})
    urllib.request.urlopen(req, timeout=30).close()
