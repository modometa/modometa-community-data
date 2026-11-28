from unittest.mock import MagicMock
from unittest.mock import patch

import requests

from modometa_community_data.mtgo import extract_mtgo_decklist_players
from modometa_community_data.mtgo import fetch_mtgo_calendar_challenges
from modometa_community_data.mtgo import fetch_mtgo_decklist_players


def test_fetch_mtgo_calendar_challenges_vintage():
    html_content = """
    <html>
      <body>
        <ul class="decklists">
          <li class="decklists-item">
            <h3>Vintage Challenge 32</h3>
            <a href="/decklist/vintage-challenge-32-2025-01-0412726588">Decklist</a>
            <time datetime="2025-01-04T18:00:00Z">Jan 4, 2025</time>
          </li>
          <li class="decklists-item">
            <h3>Legacy Challenge 32</h3>
            <a href="/decklist/legacy-challenge-32-2025-01-0412726589">Decklist</a>
            <time datetime="2025-01-04T18:00:00Z">Jan 4, 2025</time>
          </li>
        </ul>
      </body>
    </html>
    """

    mock_resp_jan = MagicMock()
    mock_resp_jan.status_code = 200
    mock_resp_jan.url = "https://www.mtgo.com/decklists/2025/01"
    mock_resp_jan.text = html_content

    mock_resp_other = MagicMock()
    mock_resp_other.status_code = 200
    mock_resp_other.url = "https://www.mtgo.com/decklists/2025/02"
    mock_resp_other.text = "<html><body></body></html>"

    mock_session = MagicMock()

    def get_side_effect(url, *args, **kwargs):
        if "2025/01" in url:
            return mock_resp_jan
        return mock_resp_other

    mock_session.get.side_effect = get_side_effect

    events = fetch_mtgo_calendar_challenges(
        2025, session=mock_session, format_name="vintage"
    )

    assert "vintage-challenge-32-2025-01-0412726588" in events
    assert "legacy-challenge-32-2025-01-0412726589" not in events
    event = events["vintage-challenge-32-2025-01-0412726588"]
    assert event["name"] == "Vintage Challenge 32"
    assert event["date"] == "2025-01-04"
    assert event["tab"] == "Standings"


def test_extract_mtgo_decklist_players_standings_and_decklists():
    html = """
    <script>
      window.MTGO = window.MTGO || {};
      window.MTGO.decklists = {};
      window.MTGO.decklists.data = {
        "event_id": "123",
        "standings": [
          {"login_name": "Alice", "rank": "1"},
          {"login_name": "Bob", "rank": "2"}
        ],
        "decklists": [
          {"player": "Bob"},
          {"player": "Charlie"}
        ]
      };
    </script>
    """
    assert extract_mtgo_decklist_players(html) == {"alice", "bob", "charlie"}


def test_extract_mtgo_decklist_players_standings_only():
    html = """
    <script>
      window.MTGO.decklists.data = {
        "event_id": "12857693",
        "standings": [
          {"login_name": "ShadowTitan1", "rank": "1"},
          {"login_name": "Nanovo", "rank": "2"}
        ]
      };
    </script>
    """
    assert extract_mtgo_decklist_players(html) == {"shadowtitan1", "nanovo"}


def test_extract_mtgo_decklist_players_missing_or_invalid():
    assert extract_mtgo_decklist_players("<html>no data</html>") == set()
    assert (
        extract_mtgo_decklist_players(
            "<script>window.MTGO.decklists.data = {not valid json;</script>"
        )
        == set()
    )


def test_fetch_mtgo_decklist_players_retries_up_to_twice():
    ok_resp = MagicMock()
    ok_resp.status_code = 200
    ok_resp.raise_for_status.return_value = None
    ok_resp.text = '<script>window.MTGO.decklists.data = {"standings": [{"login_name": "P1"}]};</script>'

    mock_session = MagicMock()
    mock_session.get.side_effect = [
        requests.ReadTimeout("timeout 1"),
        requests.ReadTimeout("timeout 2"),
        ok_resp,
    ]

    with patch("modometa_community_data.mtgo.time.sleep") as mock_sleep:
        players = fetch_mtgo_decklist_players(
            "https://www.mtgo.com/decklist/test", session=mock_session, max_retries=2
        )

    assert players == {"p1"}
    assert mock_session.get.call_count == 3
    assert mock_sleep.call_count == 2


def test_fetch_mtgo_decklist_players_fails_after_two_retries(caplog):
    mock_session = MagicMock()
    mock_session.get.side_effect = requests.ReadTimeout("timed out")

    with patch("modometa_community_data.mtgo.time.sleep") as mock_sleep:
        players = fetch_mtgo_decklist_players(
            "https://www.mtgo.com/decklist/test", session=mock_session, max_retries=2
        )

    assert players is None
    assert mock_session.get.call_count == 3
    assert mock_sleep.call_count == 2
    assert "Failed to fetch MTGO decklist page" in caplog.text
