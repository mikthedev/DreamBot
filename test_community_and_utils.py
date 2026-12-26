"""Unit tests for curated Community Feed quality filters and Utilities."""

from datetime import datetime, timezone
from pathlib import Path

from community_feed import (
    build_movie_card,
    build_series_card,
    build_showcase_list_post,
    compute_free_delete_at,
    filter_steam_deals,
    is_holiday_season,
    is_mainstream_franchise,
    parse_epic_free_games,
)
from database import Database
from utilities import parse_when


def test_epic_free_filters_dlc_and_inactive():
    now = datetime(2026, 12, 26, 20, 0, tzinfo=timezone.utc)
    payload = {
        "data": {
            "Catalog": {
                "searchStore": {
                    "elements": [
                        {
                            "id": "good-1",
                            "title": "Hades",
                            "offerType": "BASE_GAME",
                            "description": "Defy the god of the dead.",
                            "price": {"totalPrice": {"originalPrice": 2499, "discountPrice": 0}},
                            "promotions": {
                                "promotionalOffers": [
                                    {
                                        "promotionalOffers": [
                                            {
                                                "startDate": "2026-12-24T16:00:00.000Z",
                                                "endDate": "2026-12-31T16:00:00.000Z",
                                                "discountSetting": {"discountPercentage": 0},
                                            }
                                        ]
                                    }
                                ]
                            },
                        },
                        {
                            "id": "junk-dlc",
                            "title": "Random Game Starter Pack DLC",
                            "offerType": "BASE_GAME",
                            "price": {"totalPrice": {"originalPrice": 999, "discountPrice": 0}},
                            "promotions": {
                                "promotionalOffers": [
                                    {
                                        "promotionalOffers": [
                                            {
                                                "startDate": "2026-12-24T16:00:00.000Z",
                                                "endDate": "2026-12-31T16:00:00.000Z",
                                                "discountSetting": {"discountPercentage": 0},
                                            }
                                        ]
                                    }
                                ]
                            },
                        },
                    ]
                }
            }
        }
    }
    cards, upcoming = parse_epic_free_games(payload, now=now)
    assert [c.title for c in cards] == ["Hades"]
    assert upcoming == []


def test_fancy_showcase_bundles_multiple_free_games():
    import asyncio

    async def check():
        raw = [
            {
                "title": "Portal",
                "steamAppID": "400",
                "salePrice": "0.00",
                "normalPrice": "9.99",
                "savings": "100",
                "steamRatingPercent": "98",
                "steamRatingCount": "120000",
                "steamRatingText": "Overwhelmingly Positive",
            },
            {
                "title": "Hades",
                "steamAppID": "1145360",
                "salePrice": "0.00",
                "normalPrice": "24.99",
                "savings": "100",
                "steamRatingPercent": "98",
                "steamRatingCount": "220000",
                "steamRatingText": "Overwhelmingly Positive",
            },
        ]
        free_cards, _ = filter_steam_deals(raw)
        title, content, embeds, view = build_showcase_list_post(free_cards, kind="free")
        assert "Portal" in title and "Hades" in title
        assert content is None  # clean editorial cards without spammy top content
        assert len(embeds) == 2
        # No redundant link buttons — only the essential Claimed button!
        assert len(view.children) == 1

    asyncio.run(check())


def test_hidden_gem_filter_series_and_activity_coop(tmp_path: Path):
    assert is_mainstream_franchise("Avengers: Endgame") is True
    assert is_mainstream_franchise("Prisoners") is False
    assert (
        build_movie_card(
            {
                "id": 1,
                "title": "Spider-Man: No Way Home",
                "vote_average": 8.0,
                "vote_count": 5000,
                "overview": "Peter Parker asks Doctor Strange for help.",
            },
            hidden_gem=True,
        )
        is None
    )
    show = build_series_card(
        {
            "id": 87108,
            "name": "Chernobyl",
            "vote_average": 8.7,
            "vote_count": 6000,
            "number_of_seasons": 1,
            "number_of_episodes": 5,
            "overview": "The true story of one of the worst man-made catastrophes in history.",
            "first_air_date": "2019-05-06",
            "genres": [{"name": "Drama"}],
            "watch/providers": {"results": {"UA": {"flatrate": [{"provider_name": "Max"}]}}},
        }
    )
    assert show is not None and show.episodes_label == "1 season · 5 eps" and show.streaming == ["Max"]

    # Too many seasons -> rejected
    long_show = build_series_card(
        {
            "id": 1399,
            "name": "Long Running Show",
            "vote_average": 8.5,
            "vote_count": 5000,
            "number_of_seasons": 8,
            "number_of_episodes": 73,
            "overview": "A very long show.",
        }
    )
    assert long_show is None

    # Activity-aware Co-op check
    db = Database(tmp_path / "coop.db")
    with db.connect() as conn:
        for uid in (10, 20, 30):
            conn.execute(
                "INSERT INTO play_activity (guild_id, user_id, game_key, game_name, first_seen, last_seen) VALUES (1, ?, 'deep rock galactic', 'Deep Rock Galactic', '2026-01-01', '2026-12-01')",
                (uid,),
            )
    assert len(db.list_guild_players_for_game(1, "Deep Rock Galactic")) == 3
    assert db.list_guild_players_for_game(1, "It Takes Two") == []


def test_movie_rich_metadata_and_reactions(tmp_path: Path):
    card = build_movie_card(
        {
            "id": 693134,
            "title": "Dune: Part Two",
            "tagline": "Long live the fighters.",
            "runtime": 166,
            "vote_average": 8.2,
            "vote_count": 4500,
            "overview": "Follow the mythic journey of Paul Atreides. He unites with the Fremen.",
            "release_date": "2026-10-15",
            "genres": [{"name": "Sci-Fi"}, {"name": "Adventure"}],
            "credits": {"crew": [{"job": "Director", "name": "Denis Villeneuve"}]},
            "watch/providers": {"results": {"UA": {"flatrate": [{"provider_name": "Max"}]}}},
        }
    )
    assert card is not None
    assert card.tagline == "Long live the fighters."
    assert card.director == "Denis Villeneuve"
    assert card.streaming == ["Max"]

    db = Database(tmp_path / "reacts.db")
    added, cnt = db.toggle_community_feed_reaction(1, card.item_key, "watch", 42)
    assert added is True and cnt == 1
    added2, cnt2 = db.toggle_community_feed_reaction(1, card.item_key, "watch", 42)
    assert added2 is False and cnt2 == 0


def test_holiday_season_and_15day_auto_delete(tmp_path: Path):
    assert is_holiday_season(datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)) is True
    assert is_holiday_season(datetime(2026, 3, 15, 12, 0, tzinfo=timezone.utc)) is False

    posted = datetime(2026, 12, 26, 20, 0, tzinfo=timezone.utc)
    # Normal 24h promo -> deletes at posted + 15 days
    short_end = int(datetime(2026, 12, 27, 16, 0, tzinfo=timezone.utc).timestamp())
    del_short = compute_free_delete_at(posted, [short_end])
    assert (del_short - posted).days == 15

    # Long 20-day promo -> waits until 24h AFTER promo ends so it never collides!
    long_end = int(datetime(2027, 1, 15, 16, 0, tzinfo=timezone.utc).timestamp())
    del_long = compute_free_delete_at(posted, [long_end])
    assert del_long > datetime.fromtimestamp(long_end, tz=timezone.utc)

    # DB due-to-delete query survives restarts
    db = Database(tmp_path / "cleanup.db")
    db.mark_community_feed_posted(
        1, "epic:test", "free", "Test", thread_id=555, channel_id=10,
        delete_after_at="2026-12-20T00:00:00+00:00",
    )
    due = db.list_community_feed_due_to_delete("2026-12-26T00:00:00+00:00")
    assert len(due) == 1 and due[0]["thread_id"] == 555
    db.mark_community_feed_thread_deleted(1, 555, "2026-12-26T00:01:00+00:00")
    assert db.list_community_feed_due_to_delete("2026-12-26T00:02:00+00:00") == []


def test_steam_deals_strict_quality_bar():
    raw = [
        # High-rated freebie -> kept
        {
            "title": "Portal",
            "steamAppID": "400",
            "salePrice": "0.00",
            "normalPrice": "9.99",
            "savings": "100",
            "steamRatingPercent": "98",
            "steamRatingCount": "120000",
            "steamRatingText": "Overwhelmingly Positive",
        },
        # Low-rated shovelware freebie -> dropped
        {
            "title": "Asset Flip 99",
            "steamAppID": "999999",
            "salePrice": "0.00",
            "normalPrice": "4.99",
            "savings": "100",
            "steamRatingPercent": "42",
            "steamRatingCount": "30",
        },
        # Standout deal -> kept
        {
            "title": "The Witcher 3: Wild Hunt",
            "steamAppID": "292030",
            "salePrice": "3.99",
            "normalPrice": "39.99",
            "savings": "90",
            "steamRatingPercent": "96",
            "steamRatingCount": "700000",
            "steamRatingText": "Overwhelmingly Positive",
        },
        # Weak discount -> dropped
        {
            "title": "Mild Sale Game",
            "steamAppID": "12345",
            "salePrice": "24.99",
            "normalPrice": "29.99",
            "savings": "17",
            "steamRatingPercent": "90",
            "steamRatingCount": "5000",
        },
    ]
    free_cards, deal_cards = filter_steam_deals(raw)
    assert [c.title for c in free_cards] == ["Portal"]
    assert [c.title for c in deal_cards] == ["The Witcher 3: Wild Hunt"]


def test_movie_quality_bar():
    good = build_movie_card(
        {
            "id": 101,
            "title": "Dune: Part Two",
            "vote_average": 8.2,
            "vote_count": 4500,
            "overview": "Paul Atreides unites with the Fremen.",
            "release_date": "2026-10-15",
        }
    )
    bad = build_movie_card(
        {
            "id": 102,
            "title": "Mediocre Flick",
            "vote_average": 5.9,
            "vote_count": 400,
            "overview": "Forgettable.",
            "release_date": "2026-10-15",
        }
    )
    assert good is not None and good.item_key == "tmdb-movie:101"
    assert bad is None


def test_parse_when_and_db_reminders(tmp_path: Path):
    now = datetime(2026, 12, 26, 18, 0, tzinfo=timezone.utc)
    dt = parse_when("in 2h 30m", now_utc=now)
    assert dt == datetime(2026, 12, 26, 20, 30, tzinfo=timezone.utc)

    db = Database(tmp_path / "test.db")
    rid = db.add_reminder(1, 2, 3, "Grab Epic freebie", dt.isoformat(), dm=False)
    assert len(db.list_user_reminders(1, 3)) == 1
    assert len(db.list_due_reminders(datetime(2026, 12, 26, 20, 31, tzinfo=timezone.utc).isoformat())) == 1
    assert db.cancel_reminder(rid, 3) is True
    assert db.list_user_reminders(1, 3) == []

    # Community feed channel settings + deduplication
    assert db.get_community_feed_channel(1) is None
    db.set_community_feed_channel(1, 999)
    assert db.get_community_feed_channel(1) == 999
    assert db.list_community_feed_guilds() == [(1, 999)]
    assert db.was_community_feed_posted(1, "epic:hades") is False
    db.mark_community_feed_posted(1, "epic:hades", "free", "Hades")
    assert db.was_community_feed_posted(1, "epic:hades") is True
    assert db.count_community_feed_recent(1, "free", 24) == 1
    db.set_community_feed_channel(1, None)
    assert db.get_community_feed_channel(1) is None
