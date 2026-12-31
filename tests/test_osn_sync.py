import httpx
import pytest

from nessebar_budget import osn_sync
from nessebar_budget.osn_sync import (
    KINDS,
    invite_pdf_name,
    new_items,
    notice_fields,
    notice_key,
    pdf_name,
    protocol_key,
    session_date,
)

INVITE, DECISION, NOTICE = KINDS


def _page(section: str, *titles: str) -> str:
    return "".join(
        f'<article><h3><a href="https://os-nessebar.eu{section}/s{i}">\n  {t}\n</a></h3></article>'
        for i, t in enumerate(titles)
    )


def test_protocol_key_reads_site_titles_and_osn_values():
    assert protocol_key("РЕШЕНИЯ ОТ ПРОТОКОЛ № 31/19.11.2026 г.") == (31, "2026-11-19")
    assert protocol_key("№ 26/05.05.2026 Г.") == (26, "2026-05-05")
    assert protocol_key("РЕШЕНИЯ ОТ ПРОТОКОЛ  № 12 /12.05.2017г.") == (12, "2017-05-12")
    assert protocol_key("РЕШЕНИЯ ОТ ПРОТОКОЛ № 27") is None


def test_pdf_name_round_trips_to_the_same_key():
    name = pdf_name((31, "2026-11-19"))
    assert name == "РЕШЕНИЯ ОТ ПРОТОКОЛ № 31_19.11.2026 г. _ ОС Несебър.pdf"
    assert protocol_key(name) == (31, "2026-11-19")


def test_invite_names_use_the_spelling_osn_accepts_whatever_the_title_looks_like():
    regular = "ПОКАНА ЗА РЕДОВНО ЗАСЕДАНИЕ НА ОБЩИНСКИ СЪВЕТ-НЕСЕБЪР 19.11.2026 Г."
    extraordinary = "П О К А Н А за извънредно заседание на Общински съвет-Несебър на 24.09.2026 г."
    assert session_date(regular) == "2026-11-19"
    assert session_date(extraordinary) == "2026-09-24"
    assert session_date("П О К А Н А за редовно заседание на Общински съвет-Несебър") is None
    # the first is, letter for letter, the name of the one invitation OSN already held
    assert invite_pdf_name("2026-05-05", regular) == (
        "ПОКАНА ЗА РЕДОВНО ЗАСЕДАНИЕ НА ОБЩИНСКИ СЪВЕТ-НЕСЕБЪР 05.05.2026 Г. _ ОС Несебър.pdf"
    )
    assert invite_pdf_name("2026-09-24", extraordinary) == (
        "ПОКАНА ЗА ИЗВЪНРЕДНО ЗАСЕДАНИЕ НА ОБЩИНСКИ СЪВЕТ-НЕСЕБЪР 24.09.2026 Г. _ ОС Несебър.pdf"
    )
    assert session_date(invite_pdf_name("2026-09-24", extraordinary)) == "2026-09-24"


def test_new_items_stops_at_the_newest_one_osn_has():
    section = DECISION.section
    pages = {
        1: _page(
            section,
            "РЕШЕНИЯ ОТ ПРОТОКОЛ № 28/04.09.2026 г.",
            "РЕШЕНИЯ ОТ ПРОТОКОЛ № 27",  # no date: cannot be matched
            "РЕШЕНИЯ ОТ ПРОТОКОЛ № 26/26.06.2026 г.",
        ),
        2: _page(
            section,
            "РЕШЕНИЯ ОТ ПРОТОКОЛ № 25/05.05.2026 г.",  # already on OSN
            "РЕШЕНИЯ ОТ ПРОТОКОЛ № 1/10.11.2023 г.",  # older and absent: not our job
        ),
    }
    fetched = []

    def fetch(n):
        fetched.append(n)
        return pages.get(n, "")

    new, unreadable = new_items(fetch, {(25, "2026-05-05")}, DECISION)

    assert [key for key, _, _ in new] == [(26, "2026-06-26"), (28, "2026-09-04")]  # oldest first
    assert new[0][2] == "https://os-nessebar.eu/resheniya/s2"
    assert unreadable == ["РЕШЕНИЯ ОТ ПРОТОКОЛ № 27"]
    assert fetched == [1, 2]


def test_new_items_ends_on_an_empty_page_when_osn_has_nothing():
    only_page = _page(DECISION.section, "РЕШЕНИЯ ОТ ПРОТОКОЛ № 2/17.11.2015 г.")
    new, _ = new_items(lambda n: only_page if n == 1 else "", set(), DECISION)
    assert [key for key, _, _ in new] == [(2, "2015-11-17")]


def test_new_invites_are_matched_by_session_date_and_ignore_other_sections():
    page = _page(
        INVITE.section,
        "ПОКАНА ЗА РЕДОВНО ЗАСЕДАНИЕ НА ОБЩИНСКИ СЪВЕТ-НЕСЕБЪР 19.11.2026 Г.",
        "П О К А Н А за извънредно заседание на Общински съвет-Несебър на 24.09.2026 г.",
        "ПОКАНА ЗА РЕДОВНО ЗАСЕДАНИЕ НА ОБЩИНСКИ СЪВЕТ-НЕСЕБЪР 05.05.2026 Г.",
    ) + _page(DECISION.section, "РЕШЕНИЯ ОТ ПРОТОКОЛ № 31/19.11.2026 г.")

    new, unreadable = new_items(lambda n: page if n == 1 else "", {"2026-05-05"}, INVITE)

    assert [(key, title[:9]) for key, title, _ in new] == [
        ("2026-09-24", "П О К А Н"),
        ("2026-11-19", "ПОКАНА ЗА"),
    ]
    assert unreadable == []
    assert INVITE.osn_key({"date": "2026-05-05"}) == "2026-05-05"
    assert DECISION.osn_key({"protocol": "№ 26/05.05.2026 Г."}) == (26, "2026-05-05")


def test_backfill_takes_what_osn_lacks_back_to_the_date_each_key_once():
    page = _page(
        INVITE.section,
        "ПОКАНА ЗА РЕДОВНО ЗАСЕДАНИЕ НА ОБЩИНСКИ СЪВЕТ-НЕСЕБЪР 19.11.2026 Г.",  # on OSN
        "ПОКАНА ЗА РЕДОВНО ЗАСЕДАНИЕ НА ОБЩИНСКИ СЪВЕТ-НЕСЕБЪР 04.09.2026 Г.",
        "Покана - за редовно заседание на 04.09.2026 г.",  # same session listed twice
        "ПОКАНА ЗА РЕДОВНО ЗАСЕДАНИЕ НА ОБЩИНСКИ СЪВЕТ-НЕСЕБЪР 26.06.2026 Г.",  # on OSN
        "ПОКАНА ЗА РЕДОВНО ЗАСЕДАНИЕ НА ОБЩИНСКИ СЪВЕТ-НЕСЕБЪР 05.02.2025 Г.",
        "ПОКАНА ЗА РЕДОВНО ЗАСЕДАНИЕ НА ОБЩИНСКИ СЪВЕТ-НЕСЕБЪР 20.12.2024 Г.",  # before the date
        "ПОКАНА ЗА РЕДОВНО ЗАСЕДАНИЕ НА ОБЩИНСКИ СЪВЕТ-НЕСЕБЪР 01.03.2025 Г.",  # never reached
    )
    have = {"2026-11-19", "2026-06-26"}

    new, _ = new_items(lambda n: page if n == 1 else "", have, INVITE, since="2025-01-01")

    assert [(key, title[:6]) for key, title, _ in new] == [
        ("2025-02-05", "ПОКАНА"),
        ("2026-09-04", "ПОКАНА"),
    ]
    # decisions are keyed (number, date); the date is still what is compared
    decisions = _page(DECISION.section, "РЕШЕНИЯ ОТ ПРОТОКОЛ № 9/05.02.2025 г.", "№ 8/20.12.2024 г.")
    new, _ = new_items(lambda n: decisions if n == 1 else "", set(), DECISION, since="2025-01-01")
    assert [key for key, _, _ in new] == [(9, "2025-02-05")]


def test_summary_is_mailed_only_when_the_smtp_account_is_set(monkeypatch, capsys):
    sent = []

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            sent.append((host, port))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def login(self, user, password):
            sent.append((user, password))

        def send_message(self, msg):
            sent.append((msg["To"], msg["From"], msg["Subject"], msg.get_content().strip()))

    monkeypatch.setattr(osn_sync.smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.chdir("/")  # away from any local .env
    for name in ("SMTP_USERNAME", "SMTP_PASSWORD", "NOTIFY_EMAIL_TO", "SMTP_HOST"):
        monkeypatch.delenv(name, raising=False)

    osn_sync.send_summary("OSN: няма нови документи", "Покани: няма нови")
    assert sent == [] and "not sent" in capsys.readouterr().out

    monkeypatch.setenv("SMTP_USERNAME", "sender@example.org")
    monkeypatch.setenv("SMTP_PASSWORD", "app-password")
    monkeypatch.setenv("NOTIFY_EMAIL_TO", "reader@example.org")
    osn_sync.send_summary("OSN: качени документи: 1", "Покани: 1 нови\n  качено: x.pdf")
    assert sent == [
        ("smtp.gmail.com", 465),
        ("sender@example.org", "app-password"),
        (
            "reader@example.org",
            "sender@example.org",
            "OSN: качени документи: 1",
            "Покани: 1 нови\n  качено: x.pdf",
        ),
    ]


def test_notices_are_matched_by_title_and_the_date_in_their_address():
    site = "https://nesebar.bg/obiavi"
    title = "СЪОБЩЕНИЕ  изх. № Н2-УТ-7889-001/18.12.2026г."
    key = ("СЪОБЩЕНИЕ изх. № Н2-УТ-7889-001/18.12.2026г.", "2026-12-23")
    assert notice_key(title, f"{site}/2026/12/23/x/") == key
    # the page's own <title>, which the upload is checked against
    assert notice_key(f"{title} – ИНФОЦЕНТЪР – ОБЯВИ И СЪОБЩЕНИЯ", f"{site}/2026/12/23/x/") == key
    assert notice_key(title, f"{site}/category/x/") is None
    assert NOTICE.osn_key({"name": key[0], "date": "2026-12-23", "section": "Търгове"}) == key
    assert NOTICE.pdf_name(key, title) == "2026-12-23 СЪОБЩЕНИЕ изх. № Н2-УТ-7889-001-18.12.2026г..pdf"

    page = "".join(
        f'<article><h3 class="post-title"><a href="{site}/{path}/">{text}</a></h3></article>'
        for path, text in [
            ("2026/12/27/a", "Заповеди"),
            ("2026/12/23/b-2", title),  # posted twice
            ("2026/12/23/b", title),
            ("2026/12/22/c", "Уведомление РИОСВ"),  # on OSN
            ("2026/12/21/d", "Конкурс"),
        ]
    )
    new, unreadable = new_items(
        lambda n: page if n == 1 else "", {("Уведомление РИОСВ", "2026-12-22")}, NOTICE
    )
    assert [k for k, _, _ in new] == [key, ("Заповеди", "2026-12-27")]
    assert new[0][2] == f"{site}/2026/12/23/b-2/" and unreadable == []


def test_a_notice_is_sent_with_its_topic_or_the_general_one():
    class Page:
        def __init__(self, *filed):
            self.filed = filed

        def locator(self, selector):
            assert selector == 'a[rel~="category"]'
            return self

        def all_inner_texts(self):
            return list(self.filed)

    key = ("Уведомление РИОСВ", "2026-12-23")
    expected = {"name": "Уведомление РИОСВ", "date": "2026-12-23"}
    assert notice_fields(key, Page("Обяви", " Устройство на територията ")) == {
        **expected,
        "section": "Устройство на територията",
    }
    assert notice_fields(key, Page("Обяви")) == {**expected, "section": "Обяви"}


def test_a_listing_with_no_end_is_an_error_not_a_partial_result():
    page = _page(DECISION.section, "РЕШЕНИЯ ОТ ПРОТОКОЛ № 2/17.11.2015 г.")
    with pytest.raises(RuntimeError, match="no end of the listing"):
        new_items(lambda n: page, set(), DECISION)
    with pytest.raises(RuntimeError, match="no items at all"):
        new_items(lambda n: "<html>blocked</html>", {(2, "2015-11-17")}, DECISION)


def test_the_listing_is_fetched_again_when_page_one_lists_nothing(monkeypatch):
    listing = _page(DECISION.section, "РЕШЕНИЯ ОТ ПРОТОКОЛ № 2/17.11.2015 г.")
    answers = [httpx.Response(503), httpx.Response(200, text="<html>busy</html>"), httpx.Response(200, text=listing)]
    asked = []

    def get(url, **_):
        asked.append(url)
        response = answers[len(asked) - 1]
        response.request = httpx.Request("GET", url)
        return response

    monkeypatch.setattr(osn_sync.httpx, "get", get)
    monkeypatch.setattr(osn_sync.time, "sleep", lambda seconds: None)

    assert osn_sync._fetch_listing(DECISION, 1) == listing
    assert asked == ["https://os-nessebar.eu/resheniya?page=1"] * 3
