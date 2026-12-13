"""Email delivery via Resend for Free and Pro weekly municipal intelligence briefs."""

from __future__ import annotations

import base64
import logging
import os
import re
from datetime import date
from pathlib import Path
from typing import Any

import markdown
import resend

from src.db.store import format_iso_week

logger = logging.getLogger(__name__)

# Tag-level inline styles for email-client compatibility (Gmail, Outlook, Apple Mail).
INLINE_TAG_STYLES: dict[str, str] = {
    "h1": "margin:0 0 12px;font-size:24px;line-height:1.25;color:#0f172a;font-weight:700;",
    "h2": "margin:24px 0 10px;font-size:19px;line-height:1.3;color:#0f172a;border-bottom:1px solid #e2e8f0;padding-bottom:6px;",
    "h3": "margin:20px 0 8px;font-size:16px;line-height:1.35;color:#1e3a8a;",
    "h4": "margin:16px 0 6px;font-size:15px;line-height:1.4;color:#0f172a;",
    "p": "margin:0 0 12px;font-size:14px;line-height:1.6;color:#334155;",
    "ul": "margin:0 0 12px;padding-left:20px;font-size:14px;line-height:1.6;color:#334155;",
    "ol": "margin:0 0 12px;padding-left:20px;font-size:14px;line-height:1.6;color:#334155;",
    "li": "margin:0 0 4px;",
    "table": "width:100%;border-collapse:collapse;margin:12px 0 18px;font-size:13px;",
    "th": "text-align:left;background:#f1f5f9;color:#0f172a;padding:8px 10px;border:1px solid #cbd5e1;font-weight:600;",
    "td": "padding:8px 10px;border:1px solid #e2e8f0;color:#334155;vertical-align:top;",
    "blockquote": "margin:10px 0 14px;padding:10px 14px;border-left:4px solid #1d4ed8;background:#f8fafc;color:#1e293b;font-style:italic;",
    "code": "background:#f1f5f9;color:#0f172a;padding:2px 5px;border-radius:4px;font-family:Consolas,Monaco,monospace;font-size:12px;",
    "a": "color:#1d4ed8;text-decoration:underline;",
    "hr": "border:none;border-top:1px solid #e2e8f0;margin:20px 0;",
}


def parse_recipients(raw: str | None) -> list[str]:
    """Parse comma- or semicolon-separated email addresses from an env var."""
    if not raw:
        return []
    parts = re.split(r"[,;\n]+", raw)
    return [addr.strip() for addr in parts if addr.strip()]


def _apply_inline_styles(html_fragment: str) -> str:
    """Inject inline style attributes on standard HTML tags for email clients."""
    styled = html_fragment
    for tag, style in INLINE_TAG_STYLES.items():
        # Handle tags with or without existing attributes (e.g., <th align="right"> or <a href="...">)
        pattern = re.compile(rf"<{tag}(\s+[^>]*)?>", re.IGNORECASE)

        def _inject(match: re.Match[str], _tag: str = tag, _style: str = style) -> str:
            attrs = match.group(1) or ""
            if "style=" in attrs.lower():
                return match.group(0)
            return f'<{_tag}{attrs} style="{_style}">'

        styled = pattern.sub(_inject, styled)
    return styled


def markdown_to_email_html(markdown_text: str, edition_label: str) -> str:
    """Convert a Markdown brief to clean, inline-styled HTML suitable for email delivery."""
    raw_html = markdown.markdown(
        markdown_text,
        extensions=["tables", "fenced_code", "sane_lists"],
    )
    styled_body = _apply_inline_styles(raw_html)
    return (
        "<!DOCTYPE html>"
        '<html lang="en"><head><meta charset="UTF-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1.0"></head>'
        '<body style="margin:0;padding:0;background-color:#f6f8fb;'
        'font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',Roboto,Arial,sans-serif;">'
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
        'style="background-color:#f6f8fb;padding:24px 12px;">'
        '<tr><td align="center">'
        '<table role="presentation" width="680" cellspacing="0" cellpadding="0" '
        'style="max-width:680px;width:100%;background-color:#ffffff;border:1px solid #e2e8f0;'
        'border-radius:10px;overflow:hidden;">'
        '<tr><td style="background-color:#0f172a;color:#f8fafc;padding:16px 24px;'
        'font-size:12px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;">'
        f"Municipal Intelligence Brief · {edition_label}"
        "</td></tr>"
        f'<tr><td style="padding:24px;">{styled_body}</td></tr>'
        "</table>"
        "</td></tr></table>"
        "</body></html>"
    )


def build_csv_attachment(csv_path: str | Path) -> dict[str, Any]:
    """Read a CSV file and format it as a base64-encoded Resend attachment payload."""
    path = Path(csv_path)
    raw_bytes = path.read_bytes()
    encoded = base64.b64encode(raw_bytes).decode("ascii")
    return {
        "filename": path.name,
        "content": encoded,
        "content_type": "text/csv",
    }


def build_free_email_payload(
    free_brief_path: str | Path,
    email_from: str,
    recipients: list[str],
    issue_id: str,
    report_date: str,
    free_html_path: str | Path | None = None,
) -> dict[str, Any]:
    """Build the Resend payload for the Free-tier brief (uses bespoke HTML when available)."""
    if free_html_path is not None and Path(free_html_path).exists():
        html = Path(free_html_path).read_text(encoding="utf-8")
    else:
        md_text = Path(free_brief_path).read_text(encoding="utf-8")
        html = markdown_to_email_html(md_text, edition_label="Free Edition")
    return {
        "from": email_from,
        "to": recipients,
        "subject": f"Municipal Intelligence Weekly Brief (Free) — {issue_id} ({report_date})",
        "html": html,
    }


def build_pro_email_payload(
    pro_brief_path: str | Path,
    csv_path: str | Path,
    email_from: str,
    recipients: list[str],
    issue_id: str,
    report_date: str,
    pro_html_path: str | Path | None = None,
) -> dict[str, Any]:
    """Build the Resend payload for the Pro-tier brief with CSV attachment."""
    if pro_html_path is not None and Path(pro_html_path).exists():
        html = Path(pro_html_path).read_text(encoding="utf-8")
    else:
        md_text = Path(pro_brief_path).read_text(encoding="utf-8")
        html = markdown_to_email_html(md_text, edition_label="Pro Edition")
    return {
        "from": email_from,
        "to": recipients,
        "subject": f"Municipal Intelligence Weekly Brief (Pro) — {issue_id} ({report_date})",
        "html": html,
        "attachments": [build_csv_attachment(csv_path)],
    }


def send_weekly_briefs(
    free_brief_path: str | Path,
    pro_brief_path: str | Path,
    csv_path: str | Path,
    report_date: date | None = None,
    issue_id: str | None = None,
    api_key: str | None = None,
    email_from: str | None = None,
    free_recipients: list[str] | None = None,
    pro_recipients: list[str] | None = None,
    free_html_path: str | Path | None = None,
    pro_html_path: str | Path | None = None,
) -> dict[str, Any]:
    """Deliver Free and Pro weekly briefs via Resend.

    Reads RESEND_API_KEY, EMAIL_FROM, FREE_RECIPIENTS, and PRO_RECIPIENTS from environment
    when not explicitly passed. Prefers bespoke HTML email templates when provided.
    """
    resolved_key = (api_key or os.getenv("RESEND_API_KEY") or "").strip()
    if not resolved_key:
        raise ValueError("Missing RESEND_API_KEY in environment or .env for --send.")

    resolved_from = (email_from or os.getenv("EMAIL_FROM") or "").strip()
    if not resolved_from:
        raise ValueError("Missing EMAIL_FROM in environment or .env for --send.")

    resolved_free = (
        free_recipients
        if free_recipients is not None
        else parse_recipients(os.getenv("FREE_RECIPIENTS"))
    )
    resolved_pro = (
        pro_recipients
        if pro_recipients is not None
        else parse_recipients(os.getenv("PRO_RECIPIENTS"))
    )

    if not resolved_free and not resolved_pro:
        raise ValueError(
            "Neither FREE_RECIPIENTS nor PRO_RECIPIENTS is configured for --send."
        )

    effective_date = report_date or date.today()
    date_str = effective_date.isoformat()
    resolved_issue = issue_id or format_iso_week(effective_date)

    resend.api_key = resolved_key
    results: dict[str, Any] = {"free": None, "pro": None}

    if resolved_free:
        free_payload = build_free_email_payload(
            free_brief_path=free_brief_path,
            email_from=resolved_from,
            recipients=resolved_free,
            issue_id=resolved_issue,
            report_date=date_str,
            free_html_path=free_html_path,
        )
        results["free"] = resend.Emails.send(free_payload)
        logger.info("Sent Free brief via Resend to %d recipient(s).", len(resolved_free))
    else:
        logger.warning("FREE_RECIPIENTS is empty; skipping Free brief email.")

    if resolved_pro:
        pro_payload = build_pro_email_payload(
            pro_brief_path=pro_brief_path,
            csv_path=csv_path,
            email_from=resolved_from,
            recipients=resolved_pro,
            issue_id=resolved_issue,
            report_date=date_str,
            pro_html_path=pro_html_path,
        )
        results["pro"] = resend.Emails.send(pro_payload)
        logger.info(
            "Sent Pro brief (+ %s) via Resend to %d recipient(s).",
            Path(csv_path).name,
            len(resolved_pro),
        )
    else:
        logger.warning("PRO_RECIPIENTS is empty; skipping Pro brief email.")

    return results
