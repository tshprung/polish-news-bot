from datetime import datetime, timedelta
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from daily_translation import timely_for_digest
from official_sources import rcb_entries, read_feed, URE_FEED
from summarize import _postprocess_hebrew_summary, summarize_in_hebrew


EVENING = datetime(2026, 12, 21, 20, tzinfo=ZoneInfo("Europe/Warsaw"))


@pytest.mark.parametrize("title, hours, eligible", [
    ("Rosja atakuje Ukrainę. RCB ostrzega mieszkańców", 47, False),
    ("Alert RCB - zagrożenie z powietrza", 0.5, False),
    ("Możliwe przerwy w prądzie. RCB objęło alertem nowe powiaty", 21, False),
    ("Silny wiatr. IMGW ostrzega", 6, True),
    ("Silny wiatr. IMGW ostrzega", 6.1, False),
    ("Nowe zasady rozliczeń za prąd", 36, True),
    ("Nowe zasady rozliczeń za prąd", 49, False),
    ("Nowe zasady rozliczeń za prąd", -24, False),
    ("RCB uruchamia nowy system powiadomień", 12, True),
])
def test_freshness(title, hours, eligible):
    published = EVENING - timedelta(hours=hours)
    assert timely_for_digest({"title": title, "published_epoch": published.timestamp()}, EVENING) is eligible


def test_hebrew_symbols_survive_processing():
    text = "בימים 19–20 בדצמבר צפויות −5°C והמחיר יעמוד על 100 €, 50 $ או 20 ₪."
    assert _postprocess_hebrew_summary(text, "") == (text, None)


def test_shortlisted_tariff_avoids_second_classification(monkeypatch):
    article = {"title": "Jakie ceny energii dla Polaków? Prezes URE zatwierdziła taryfy",
               "summary": "", "link": "https://www.ure.gov.pl/pl/news", "shortlisted": True}
    monkeypatch.setattr("summarize.fetch_article_body", lambda *args: "Zatwierdzono taryfy dla gospodarstw domowych.")
    client = MagicMock()
    choice = client.chat.completions.create.return_value.choices[0]
    choice.finish_reason = "stop"
    choice.message.content = "רשות הפיקוח על משק האנרגיה אישרה תעריפי חשמל למשקי הבית בפולין."
    assert summarize_in_hebrew(client, None, None, article) == (choice.message.content, None)
    client.chat.completions.create.assert_called_once()


def test_rcb_index_only_offers_current_real_alerts():
    card = """<div><div class="event"><span class="date">{date}</span></div>
        <div class="title"><a href="/web/rcb/alert-rcb-test">Alert RCB - {event}</a></div>
        <div class="intro">Silny wiatr.</div></div>"""
    page = (card.format(date="21.12.2026", event="wiatr") +
            card.format(date="21.12.2026", event="trening") +
            card.format(date="20.12.2026", event="śnieg"))
    entries = list(rcb_entries(page, EVENING))
    assert len(entries) == 1
    assert entries[0]["link"] == "https://www.gov.pl/web/rcb/alert-rcb-test"
    assert entries[0]["date_only"] == "21.12.2026"


def test_ure_archive_read_is_bounded(monkeypatch):
    def blocks(size):
        yield b'<rss version="2.0"><channel><title>URE</title>'
        yield b'<item><title>Tariffs</title></item>' * 50 + b'<item><title>Partial'
        pytest.fail("The historical archive should not be downloaded")

    response = MagicMock()
    response.__enter__.return_value.iter_content.side_effect = blocks
    monkeypatch.setattr("official_sources.requests.get", lambda *args, **kwargs: response)
    name, items = read_feed(URE_FEED, EVENING)
    assert name == "URE" and len(items) == 50
