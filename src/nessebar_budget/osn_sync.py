"""Copy newly published municipal documents to the OSN site.

Three kinds, handled the same way. From the council's site, os-nessebar.eu: the
invitation (покана) to each session and the decisions (решения) it took. From
the municipality's announcements, nesebar.bg/obiavi: every notice (уведомление).
All are published as web pages, not files. OSN stores each as a Chrome "print
to PDF" copy of the page. For the council's two it reads the session date (and,
for decisions, the protocol number) from the file name; a notice is sent with
its title, date and topic. This does that for whatever is listed above the
newest one OSN holds.

    python -m nessebar_budget.osn_sync            # render and upload
    python -m nessebar_budget.osn_sync --dry-run  # render only, upload nothing
    python -m nessebar_budget.osn_sync --only invite --since 2025-01-01  # backfill

Nothing is stored between runs: OSN's own lists are the record of what exists.
Every run ends with a short summary, printed and e-mailed (see `send_summary`).
"""

from __future__ import annotations

import argparse
import re
import smtplib
import sys
import time
import traceback
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from datetime import date
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import httpx
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

from nessebar_budget.config import get_settings

SITE = "https://os-nessebar.eu"
OUT_DIR = Path("data/cache/osn_sync")  # gitignored; the workflow keeps it as an artifact
MAX_PAGES = 30  # the council's listings have 11 pages of 10; this bounds a broken pager
_DATE = r"(\d{2})\.(\d{2})\.(\d{4})"
_PROTOCOL = re.compile(rf"№\s*(\d+)\s*[/_]\s*{_DATE}")


def protocol_key(text: str | None) -> tuple[int, str] | None:
    """(protocol number, ISO session date) from a title, or None if it has no date.

    The number alone is not unique: it restarts with every council term.
    """
    m = _PROTOCOL.search(text or "")
    return (int(m[1]), f"{m[4]}-{m[3]}-{m[2]}") if m else None


def session_date(text: str | None) -> str | None:
    """ISO session date from an invitation title, or None if it carries none."""
    m = re.search(_DATE, text or "")
    return f"{m[3]}-{m[2]}-{m[1]}" if m else None


def pdf_name(key: tuple[int, str]) -> str:
    """The decisions file name OSN parses protocol and date from (Chrome's name for the page)."""
    number, (year, month, day) = key[0], key[1].split("-")
    return f"РЕШЕНИЯ ОТ ПРОТОКОЛ № {number}_{day}.{month}.{year} г. _ ОС Несебър.pdf"


def invite_pdf_name(date: str, title: str) -> str:
    """The invitation file name, in the one spelling OSN is known to accept.

    The council's own titles vary ("П О К А Н А за ...", "Покана - за ..."), so only
    the date and whether the session is extraordinary are taken from them.
    """
    year, month, day = date.split("-")
    sort = "ИЗВЪНРЕДНО" if "извънредно" in title.lower() else "РЕДОВНО"
    return (
        f"ПОКАНА ЗА {sort} ЗАСЕДАНИЕ НА ОБЩИНСКИ СЪВЕТ-НЕСЕБЪР {day}.{month}.{year} Г. _ ОС Несебър.pdf"
    )


def notice_key(title: str | None, url: str | None) -> tuple[str, str] | None:
    """(title, ISO date) of an announcement; the date is the one in its address.

    Takes the title as the listing gives it or as the page's own <title> does.
    """
    m = re.search(r"/obiavi/(\d{4})/(\d{2})/(\d{2})/", url or "")
    name = " ".join((title or "").split()).removesuffix(" – ИНФОЦЕНТЪР – ОБЯВИ И СЪОБЩЕНИЯ")
    return (name, f"{m[1]}-{m[2]}-{m[3]}") if m and name else None


def notice_fields(key: tuple[str, str], page: Any) -> dict[str, str]:
    """What OSN asks for with a notice, the topic read from the loaded page."""
    # every announcement is filed under "Обяви", most under one topic as well
    filed = [text.strip() for text in page.locator('a[rel~="category"]').all_inner_texts()]
    topics = [text for text in filed if text != "Обяви"]
    return {"name": key[0], "date": key[1], "section": (topics or ["Обяви"])[0]}


@dataclass(frozen=True)
class Kind:
    name: str  # also the path segment of OSN's API for this kind
    label: str  # what the run summary calls it
    section: str  # path that marks an item's link in the listing
    key: Callable[[str | None, str | None], Hashable | None]  # identity, from title and URL
    osn_key: Callable[[dict[str, Any]], Hashable | None]  # the same identity, from OSN's record
    pdf_name: Callable[[Any, str], str]  # (key, title) -> file name
    listing: str = ""  # URL of listing page {}, when it is not SITE + section + "?page={}"
    fields: Callable[[Any, Any], dict[str, str]] = lambda _key, _page: {}  # sent with the file
    # More new items than this means the comparison with OSN broke, and uploading
    # them would flood the site with duplicates. The council meets about monthly.
    cap: int = 12


KINDS = (
    # Invitations first: they only matter before the session.
    Kind(
        "invite",
        "Покани",
        "/zasedaniya-na-obshtinski-savet-i-materiali",
        lambda title, _url: session_date(title),
        lambda record: record.get("date"),
        invite_pdf_name,
    ),
    Kind(
        "decision",
        "Решения",
        "/resheniya",
        lambda title, _url: protocol_key(title),
        lambda record: protocol_key(record.get("protocol")),
        lambda key, _title: pdf_name(key),
    ),
    Kind(
        "notice",
        "Уведомления",
        "/obiavi",
        notice_key,
        lambda record: (" ".join(record["name"].split()), record["date"]),
        # the title can hold "/" and run long; OSN shows the name sent with it, not this
        lambda key, _title: f"{key[1]} {key[0][:80]}.pdf".replace("/", "-"),
        listing="https://nesebar.bg/obiavi/page/{}/",
        fields=notice_fields,
        cap=40,  # several announcements appear on a working day
    ),
)


def new_items(
    fetch_page: Callable[[int], str], have: set[Hashable], kind: Kind, since: str | None = None
) -> tuple[list[tuple[Hashable, str, str]], list[str]]:
    """Items listed above the newest one in `have`, oldest first, as (key, title, url).

    The listing is newest first, so reading stops at the first item OSN already
    has. Also returns the titles above that point that carry no date and
    therefore cannot be matched or named.

    With `since` (an ISO date) it backfills instead: everything dated from then
    on that OSN lacks, wherever it sits among the ones OSN has.
    """
    new: list[tuple[Hashable, str, str]] = []
    unreadable: list[str] = []
    seen = set(have)  # a key listed twice is taken once, from its newer page
    for page_no in range(1, MAX_PAGES + 1):
        links = BeautifulSoup(fetch_page(page_no), "lxml").select(f'h3 a[href*="{kind.section}/"]')
        for a in links:
            title = " ".join(a.get_text().split())
            key = kind.key(title, a["href"])
            if key is None:
                unreadable.append(title)
            elif since is None and key in have:
                return new[::-1], unreadable
            elif since is not None and (key if isinstance(key, str) else key[-1]) < since:
                return new[::-1], unreadable  # the key is the date, or ends with it
            elif key not in seen:
                seen.add(key)
                new.append((key, title, a["href"]))
        if not links:
            if page_no == 1:
                # "nothing new" must not be what a blocked or redesigned page looks like
                raise RuntimeError(f"{kind.name}: the listing shows no items at all.")
            break
    else:
        # reached only when OSN holds nothing listed here, or `since` is far back
        raise RuntimeError(f"{kind.name}: no end of the listing within {MAX_PAGES} pages.")
    return new[::-1], unreadable


def osn_keys(client: httpx.Client, token: str | None, kind: Kind) -> set[Hashable]:
    """What OSN already holds of one kind: the admin list when logged in, else the public one."""
    if token:
        r = client.get(f"/api/admin/os-documents/{kind.name}/all", headers=_auth(token))
        r.raise_for_status()
        records = r.json()
    else:
        if kind.name == "notice":
            # shortcut: no public list of notices is known, so a login-less dry run
            # takes them all as new (use --since). Real runs log in.
            return set()
        r = client.get("/api/public/os-documents/decision/all")
        r.raise_for_status()
        records = r.json()
        if kind.name == "invite":
            # shortcut: the public API shows only invitations already tied to a decision,
            # so a login-less dry run can re-list an upcoming session's. Real runs log in.
            records = [d["invite"] for d in records if d.get("invite")]
    keys = {kind.osn_key(record) for record in records}
    if None in keys:
        # Without a full picture of what exists, "new" could mean a duplicate.
        raise RuntimeError(f"OSN lists a {kind.name} that cannot be identified; refusing to upload.")
    return keys


def _auth(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


def _fetch_listing(kind: Kind, page_no: int) -> str:
    # The council's site now and then answers 503, or 200 with a page that lists
    # nothing (seen from GitHub on 2026-12-31); both pass on a later try.
    for attempt in range(3):
        url = (kind.listing or SITE + kind.section + "?page={}").format(page_no)
        r = httpx.get(url, timeout=60, follow_redirects=True)
        listed = page_no > 1 or f'{kind.section}/' in r.text  # only page 1 must list something
        if (r.status_code < 500 and listed) or attempt == 2:
            break
        time.sleep(30)
    r.raise_for_status()
    return r.text


def _sync(
    kind: Kind,
    osn: httpx.Client,
    token: str | None,
    page: Any,
    args: argparse.Namespace,
    say: Callable[[str], None],
) -> None:
    have = osn_keys(osn, token, kind)
    new, unreadable = new_items(lambda n: _fetch_listing(kind, n), have, kind, args.since)
    if len(new) > kind.cap and not (args.limit or args.since):
        raise RuntimeError(f"{len(new)} new items is implausible; rerun with --limit to override.")
    new = new[: args.limit or None]
    say(f"{kind.label}: {len(new) or 'няма'} нови (в OSN вече има {len(have)})")
    refused = 0

    for key, title, url in new:  # oldest first, so a failure never leaves a gap
        response = page.goto(url, wait_until="networkidle")
        if not (response and response.ok) or kind.key(page.title(), page.url) != key:
            raise RuntimeError(f"{url} did not load as {key}; nothing uploaded for it.")
        # 0.4in is Chrome's print-dialog default, as in the copies already on OSN.
        edges = ("top", "right", "bottom", "left")
        pdf = page.pdf(format="A4", margin=dict.fromkeys(edges, "0.4in"))
        name = kind.pdf_name(key, title)
        (OUT_DIR / name).write_bytes(pdf)
        fields = kind.fields(key, page)
        time.sleep(10)  # nesebar.bg asks crawlers to wait 10 s between pages; matters in a backfill
        if args.dry_run:
            say(f"  проба, не е качено: {name} ({len(pdf) // 1024} KB) {fields or ''}".rstrip())
            continue
        r = osn.post(
            f"/api/admin/os-documents/{kind.name}/upload",
            headers=_auth(token),
            params=fields,
            files={"file": (name, pdf, "application/pdf")},
        )
        if r.is_error:
            # with the server's own words, which the status line lacks
            refusal = f"OSN отказа {name}: {r.status_code} {r.text[:300]}"
            if not args.since:
                raise RuntimeError(refusal)  # stop here: the next run resumes from this one
            say(f"  {refusal}")  # a backfill fills gaps whenever it runs, so it goes on
            refused += 1
            continue
        # OSN derives the identity from the file on its side; confirm it read it as
        # expected before sending the next one.
        if key not in osn_keys(osn, token, kind):
            raise RuntimeError(f"Uploaded {name} but OSN does not list {key}; stopping.")
        say(f"  качено: {name}")

    if unreadable:
        say(f"  заглавия без дата, качете ги ръчно: {unreadable}")
        raise RuntimeError(f"{kind.name}: titles without a date (listed above)")
    if refused:
        raise RuntimeError(f"{kind.name}: OSN refused {refused} (listed above)")


def send_summary(subject: str, body: str) -> None:
    """E-mail the run summary; without the SMTP settings it only says so."""
    s = get_settings()
    if not (s.smtp_username and s.smtp_password and s.notify_email_to):
        print("Summary e-mail not sent: it needs SMTP_USERNAME, SMTP_PASSWORD and NOTIFY_EMAIL_TO.")
        return
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, s.smtp_username, s.notify_email_to
    msg.set_content(body)
    # shortcut: implicit TLS on port 465 only (Gmail and most providers); add a
    # port setting if a provider needs STARTTLS on 587.
    with smtplib.SMTP_SSL(s.smtp_host, 465, timeout=60) as smtp:
        smtp.login(s.smtp_username, s.smtp_password)
        smtp.send_message(msg)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="render PDFs, upload nothing")
    parser.add_argument("--limit", type=int, default=0, help="send at most N per kind, oldest first")
    parser.add_argument("--only", choices=[kind.name for kind in KINDS], help="sync this kind only")
    parser.add_argument(
        "--since",
        type=lambda text: date.fromisoformat(text).isoformat(),
        help="backfill: also send older items OSN lacks, back to this date (YYYY-MM-DD)",
    )
    args = parser.parse_args()

    settings = get_settings()
    if not settings.osn_api_url:
        sys.exit("OSN_API_URL is not set.")
    have_login = bool(settings.osn_username and settings.osn_password)
    if not args.dry_run and not have_login:
        sys.exit("OSN_USERNAME / OSN_PASSWORD are not set (use --dry-run to only render).")

    failed = False
    report: list[str] = []

    def say(line: str) -> None:
        print(line)
        report.append(line)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    # TLS verification stays on: this client sends the admin password.
    with httpx.Client(base_url=settings.osn_api_url, timeout=300) as osn, sync_playwright() as pw:
        token = None
        if have_login:
            # shortcut: one login per run. If the token expires mid-backlog the run
            # fails and the next run resumes; add a re-login if that ever happens.
            r = osn.post(
                "/api/authenticate",
                json={"username": settings.osn_username, "password": settings.osn_password},
            )
            r.raise_for_status()
            token = r.json()["accessToken"]

        browser = pw.chromium.launch()
        page = browser.new_page()
        for kind in KINDS:
            if args.only and kind.name != args.only:
                continue
            try:
                _sync(kind, osn, token, page, args, say)
            except Exception as exc:  # noqa: BLE001 -- one kind failing must not hold back the other
                traceback.print_exc()
                say(f"{kind.label}: ГРЕШКА: {exc}")
                failed = True
        browser.close()

    uploaded = sum(line.startswith("  качено:") for line in report)
    subject = "грешка при синхронизацията" if failed else "няма нови документи"
    if uploaded:
        subject = f"качени документи: {uploaded}" + (", но има и грешка" if failed else "")
    try:
        send_summary(("[проба] " if args.dry_run else "") + f"OSN: {subject}", "\n".join(report))
    except Exception:  # noqa: BLE001 -- the uploads are done; a mail problem only turns the run red
        traceback.print_exc()
        failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
