"""Curated Community Feed — high-quality Free Games (Steam & Epic), standout Deals, and Movies."""

from __future__ import annotations

import logging
import random
import re
import ssl
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import aiohttp
import certifi
import discord
from discord import app_commands
from discord.ext import commands, tasks

import config

log = logging.getLogger("dream_team.community_feed")

USER_AGENT = "DreamTeamBot/1.0 (+discord; community feed)"
_SSL_CTX = ssl.create_default_context(cafile=certifi.where())

EPIC_FREE_URL = (
    "https://store-site-backend-static-ipv4.ak.epicgames.com/freeGamesPromotions"
    "?locale=en-US&country=US&allowCountries=US"
)
CHEAPSHARK_DEALS_URL = "https://www.cheapshark.com/api/1.0/deals"
TMDB_API_BASE = "https://api.themoviedb.org/3"
TMDB_IMG_BASE = "https://image.tmdb.org/t/p/w780"

# Skip DLC, currency packs, soundtracks, and filler items
_JUNK_TITLE_RE = re.compile(
    r"\b(dlc|soundtrack|ost\b|artbook|season\s+pass|starter\s+pack|currency|coins?|gems?|skin\s+pack|bundle\s+pack|demo\b|beta\b|playtest)\b",
    re.I,
)

TMDB_GENRES: dict[str, int] = {
    "action": 28,
    "adventure": 12,
    "animation": 16,
    "comedy": 35,
    "crime": 80,
    "documentary": 99,
    "drama": 18,
    "fantasy": 14,
    "horror": 27,
    "mystery": 9648,
    "romance": 10749,
    "sci-fi": 878,
    "thriller": 53,
}


@dataclass
class FeedCard:
    item_key: str
    kind: str  # "free" | "deal" | "movie"
    title: str
    subtitle: str
    description: str
    url: str
    image_url: str | None = None
    color: int = 0x5865F2
    tag_name: str = "Feed"
    fields: list[tuple[str, str, bool]] = field(default_factory=list)
    cta_label: str = "Open"
    extra_url: str | None = None
    extra_label: str | None = None


def is_junk_title(title: str) -> bool:
    return bool(_JUNK_TITLE_RE.search(title or ""))


def parse_epic_free_games(payload: dict, now: datetime | None = None) -> list[FeedCard]:
    """Extract only currently active 100%-free full games from Epic's catalog."""
    now = now or datetime.now(timezone.utc)
    elements = (
        payload.get("data", {})
        .get("Catalog", {})
        .get("searchStore", {})
        .get("elements", [])
    )
    cards: list[FeedCard] = []
    for item in elements:
        title = (item.get("title") or "").strip()
        if not title or is_junk_title(title):
            continue
        offer_type = (item.get("offerType") or "").upper()
        if offer_type and offer_type not in ("BASE_GAME", "BUNDLE", "EDITION", "OTHERS"):
            continue
        price_info = item.get("price", {}).get("totalPrice", {})
        orig_price = int(price_info.get("originalPrice", 0) or 0)
        disc_price = int(price_info.get("discountPrice", -1))
        if disc_price != 0 or orig_price <= 0:
            continue

        # Must have an active promotional window right now
        promos = (item.get("promotions") or {}).get("promotionalOffers") or []
        end_ts: int | None = None
        active = False
        for group in promos:
            for offer in group.get("promotionalOffers") or []:
                pct = (offer.get("discountSetting") or {}).get("discountPercentage")
                if pct != 0:
                    continue
                start_s = offer.get("startDate")
                end_s = offer.get("endDate")
                if not start_s or not end_s:
                    continue
                try:
                    start_dt = datetime.fromisoformat(start_s.replace("Z", "+00:00"))
                    end_dt = datetime.fromisoformat(end_s.replace("Z", "+00:00"))
                except ValueError:
                    continue
                if start_dt <= now <= end_dt:
                    active = True
                    end_ts = int(end_dt.timestamp())
                    break
            if active:
                break
        if not active:
            continue

        slug = ""
        for m in item.get("catalogNs", {}).get("mappings") or []:
            if m.get("pageSlug"):
                slug = m["pageSlug"]
                break
        slug = slug or item.get("productSlug") or item.get("urlSlug") or ""
        url = (
            f"https://store.epicgames.com/en-US/p/{slug}"
            if slug
            else "https://store.epicgames.com/en-US/free-games"
        )
        image_url = None
        for img in item.get("keyImages") or []:
            if img.get("type") in ("OfferImageWide", "DieselStoreFrontWide", "Thumbnail"):
                image_url = img.get("url")
                if img.get("type") == "OfferImageWide":
                    break
        desc = (item.get("description") or "").strip()
        if len(desc) > 260:
            desc = desc[:257].rstrip() + "…"
        orig_fmt = price_info.get("fmtPrice", {}).get("originalPrice") or f"${orig_price / 100:.2f}"
        fields = [
            ("Store", "Epic Games", True),
            ("Price", f"~~{orig_fmt}~~ **FREE**", True),
        ]
        if end_ts:
            fields.append(("Claim before", f"<t:{end_ts}:R>", True))

        cards.append(
            FeedCard(
                item_key=f"epic:{item.get('id') or slug or title.lower()}",
                kind="free",
                title=title,
                subtitle="Free to Keep · Epic Games",
                description=desc or "Free to claim and keep forever on Epic Games Store.",
                url=url,
                image_url=image_url,
                color=0x22C55E,
                tag_name="Free Game",
                fields=fields,
                cta_label="Claim on Epic",
            )
        )
    return cards


def filter_steam_deals(raw_deals: list[dict]) -> tuple[list[FeedCard], list[FeedCard]]:
    """Split CheapShark Steam deals into strictly curated (free_cards, standout_deal_cards)."""
    free_cards: list[FeedCard] = []
    deal_cards: list[FeedCard] = []
    seen_app_ids: set[str] = set()

    for d in raw_deals:
        title = (d.get("title") or "").strip()
        app_id = str(d.get("steamAppID") or "").strip()
        if not title or not app_id or app_id in seen_app_ids or is_junk_title(title):
            continue
        seen_app_ids.add(app_id)

        try:
            sale = float(d.get("salePrice", 999))
            normal = float(d.get("normalPrice", 0))
            savings = float(d.get("savings", 0))
            rating_pct = int(d.get("steamRatingPercent") or 0)
            rating_cnt = int(d.get("steamRatingCount") or 0)
        except (TypeError, ValueError):
            continue

        rating_text = (d.get("steamRatingText") or "").strip()
        url = f"https://store.steampowered.com/app/{app_id}/"
        image_url = f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{app_id}/header.jpg"

        if sale == 0.0 and normal > 0:
            if (
                rating_pct < config.STEAM_FREE_MIN_RATING
                or rating_cnt < config.STEAM_FREE_MIN_REVIEWS
            ):
                continue
            free_cards.append(
                FeedCard(
                    item_key=f"steam-free:{app_id}",
                    kind="free",
                    title=title,
                    subtitle="Free to Keep · Steam",
                    description=f"Highly rated Steam game (**{rating_pct}% {rating_text or 'Positive'}** from {rating_cnt:,} reviews) — currently 100% off to keep.",
                    url=url,
                    image_url=image_url,
                    color=0x22C55E,
                    tag_name="Free Game",
                    fields=[
                        ("Store", "Steam", True),
                        ("Price", f"~~${normal:.2f}~~ **FREE**", True),
                        ("Steam Rating", f"{rating_pct}% ({rating_cnt:,})", True),
                    ],
                    cta_label="Claim on Steam",
                )
            )
            continue

        # Standout paid deals: high discount + high review score + high review volume + real base price
        if (
            savings >= config.STEAM_DEAL_MIN_DISCOUNT
            and normal >= config.STEAM_DEAL_MIN_ORIG_USD
            and rating_pct >= config.STEAM_DEAL_MIN_RATING
            and rating_cnt >= config.STEAM_DEAL_MIN_REVIEWS
        ):
            deal_cards.append(
                FeedCard(
                    item_key=f"steam-deal:{app_id}:{int(round(sale * 100))}",
                    kind="deal",
                    title=title,
                    subtitle=f"Standout Steam Deal · -{int(round(savings))}%",
                    description=f"**{rating_pct}% {rating_text or 'Very Positive'}** across {rating_cnt:,} Steam reviews.",
                    url=url,
                    image_url=image_url,
                    color=0x38BDF8,
                    tag_name="Steam Deal",
                    fields=[
                        ("Price", f"~~${normal:.2f}~~ **${sale:.2f}** (-{int(round(savings))}%)", True),
                        ("Steam Rating", f"{rating_pct}% ({rating_cnt:,})", True),
                    ],
                    cta_label="View on Steam",
                )
            )

    # Sort standout deals by combined quality (rating * log-ish volume + discount)
    deal_cards.sort(
        key=lambda c: int(re.sub(r"[^\d]", "", c.fields[1][1].split("(")[0]) or 0),
        reverse=True,
    )
    return free_cards, deal_cards


def build_movie_card(movie: dict, trailer_url: str | None = None) -> FeedCard | None:
    """Build a curated movie card from a TMDB movie object if it passes the quality bar."""
    movie_id = movie.get("id")
    title = (movie.get("title") or "").strip()
    if not movie_id or not title:
        return None
    rating = float(movie.get("vote_average") or 0)
    votes = int(movie.get("vote_count") or 0)
    if rating < config.MOVIE_MIN_RATING or votes < config.MOVIE_MIN_VOTES:
        return None

    overview = (movie.get("overview") or "").strip()
    if not overview:
        return None
    if len(overview) > 320:
        overview = overview[:317].rstrip() + "…"

    release_date = (movie.get("release_date") or "").strip()
    year = release_date[:4] if len(release_date) >= 4 else "New"
    poster = movie.get("backdrop_path") or movie.get("poster_path")
    image_url = f"{TMDB_IMG_BASE}{poster}" if poster else None
    url = f"https://www.themoviedb.org/movie/{movie_id}"

    fields = [
        ("Rating", f"**{rating:.1f}/10** ({votes:,} votes)", True),
        ("Released", release_date or year, True),
    ]
    genres = movie.get("genres")
    if isinstance(genres, list) and genres:
        gnames = [g.get("name", "") for g in genres if isinstance(g, dict) and g.get("name")]
        if gnames:
            fields.append(("Genres", ", ".join(gnames[:3]), True))

    return FeedCard(
        item_key=f"tmdb-movie:{movie_id}",
        kind="movie",
        title=f"{title} ({year})",
        subtitle="Curated Movie Pick",
        description=overview,
        url=url,
        image_url=image_url,
        color=0xF59E0B,
        tag_name="Movie Pick",
        fields=fields,
        cta_label="TMDB Details",
        extra_url=trailer_url,
        extra_label="Watch Trailer" if trailer_url else None,
    )


def card_to_embed_and_view(card: FeedCard) -> tuple[discord.Embed, discord.ui.View]:
    embed = discord.Embed(
        title=card.title,
        description=card.description,
        url=card.url,
        color=card.color,
    )
    embed.set_author(name=card.subtitle)
    for name, value, inline in card.fields:
        embed.add_field(name=name, value=value, inline=inline)
    if card.image_url:
        embed.set_image(url=card.image_url)

    view = discord.ui.View()
    view.add_item(discord.ui.Button(label=card.cta_label, url=card.url, style=discord.ButtonStyle.link))
    if card.extra_url and card.extra_label:
        view.add_item(
            discord.ui.Button(label=card.extra_label, url=card.extra_url, style=discord.ButtonStyle.link)
        )
    return embed, view


class CommunityFeedCog(commands.Cog):
    """Curated high-quality Free Games, standout Steam Deals, and Movies."""

    feed_group = app_commands.Group(
        name="feed",
        description="Configure the curated Free Games, Deals & Movies feed",
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._session: aiohttp.ClientSession | None = None

    async def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(ssl=_SSL_CTX)
            self._session = aiohttp.ClientSession(
                connector=connector,
                headers={"User-Agent": USER_AGENT},
                timeout=aiohttp.ClientTimeout(total=20),
            )
        return self._session

    async def cog_load(self) -> None:
        self.feed_loop.change_interval(hours=config.COMMUNITY_FEED_CHECK_HOURS)
        self.feed_loop.start()

    async def cog_unload(self) -> None:
        self.feed_loop.cancel()
        if self._session and not self._session.closed:
            await self._session.close()

    # --- Data fetchers ---

    async def fetch_epic_free(self) -> list[FeedCard]:
        http = await self._http()
        try:
            async with http.get(EPIC_FREE_URL) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json()
            return parse_epic_free_games(data)
        except Exception as exc:
            log.warning("Epic free games fetch failed: %s", exc)
            return []

    async def fetch_steam_curated(self) -> tuple[list[FeedCard], list[FeedCard]]:
        http = await self._http()
        raw: list[dict] = []
        # 1) Free-to-keep on Steam
        try:
            async with http.get(
                CHEAPSHARK_DEALS_URL,
                params={"storeID": "1", "upperPrice": "0", "pageSize": "15"},
            ) as resp:
                if resp.status == 200:
                    raw.extend(await resp.json())
        except Exception as exc:
            log.warning("CheapShark Steam free fetch failed: %s", exc)
        # 2) Top standout Steam deals
        try:
            async with http.get(
                CHEAPSHARK_DEALS_URL,
                params={
                    "storeID": "1",
                    "sortBy": "DealRating",
                    "AAA": "1",
                    "onSale": "1",
                    "pageSize": "30",
                },
            ) as resp:
                if resp.status == 200:
                    raw.extend(await resp.json())
        except Exception as exc:
            log.warning("CheapShark Steam deals fetch failed: %s", exc)
        return filter_steam_deals(raw)

    async def fetch_curated_movies(
        self, genre_id: int | None = None, limit: int = 8
    ) -> list[FeedCard]:
        if not config.TMDB_API_KEY:
            return []
        http = await self._http()
        since = (datetime.now(timezone.utc) - timedelta(days=120)).strftime("%Y-%m-%d")
        params: dict[str, str] = {
            "api_key": config.TMDB_API_KEY,
            "language": "en-US",
            "sort_by": "vote_average.desc",
            "include_adult": "false",
            "primary_release_date.gte": since,
            "vote_count.gte": str(config.MOVIE_MIN_VOTES),
            "vote_average.gte": str(config.MOVIE_MIN_RATING),
        }
        if genre_id:
            params["with_genres"] = str(genre_id)
        try:
            async with http.get(f"{TMDB_API_BASE}/discover/movie", params=params) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json()
        except Exception as exc:
            log.warning("TMDB discover failed: %s", exc)
            return []

        cards: list[FeedCard] = []
        for m in (data.get("results") or [])[:limit]:
            trailer_url = await self._fetch_tmdb_trailer(int(m["id"])) if m.get("id") else None
            card = build_movie_card(m, trailer_url=trailer_url)
            if card:
                cards.append(card)
        return cards

    async def _fetch_tmdb_trailer(self, movie_id: int) -> str | None:
        if not config.TMDB_API_KEY:
            return None
        http = await self._http()
        try:
            async with http.get(
                f"{TMDB_API_BASE}/movie/{movie_id}/videos",
                params={"api_key": config.TMDB_API_KEY, "language": "en-US"},
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
            for v in data.get("results") or []:
                if v.get("site") == "YouTube" and v.get("type") == "Trailer" and v.get("key"):
                    return f"https://www.youtube.com/watch?v={v['key']}"
        except Exception:
            return None
        return None

    # --- Posting ---

    async def _post_card(
        self, channel: discord.abc.GuildChannel, card: FeedCard
    ) -> bool:
        embed, view = card_to_embed_and_view(card)
        try:
            if isinstance(channel, discord.ForumChannel):
                tag = next(
                    (
                        t
                        for t in channel.available_tags
                        if t.name.lower() == card.tag_name.lower()
                    ),
                    None,
                )
                kwargs = {"name": card.title[:100], "embed": embed, "view": view}
                if tag:
                    kwargs["applied_tags"] = [tag]
                await channel.create_thread(**kwargs)
                return True
            if isinstance(channel, discord.TextChannel):
                await channel.send(embed=embed, view=view)
                return True
        except Exception as exc:
            log.warning("Failed to post community feed card %s: %s", card.item_key, exc)
        return False

    async def run_feed_for_guild(
        self, guild_id: int, channel_id: int, only_kind: str = "all"
    ) -> int:
        guild = self.bot.get_guild(guild_id)
        if not guild:
            return 0
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
            return 0

        posted = 0
        db = self.bot.db

        if only_kind in ("all", "free"):
            epic_free = await self.fetch_epic_free()
            steam_free, _ = await self.fetch_steam_curated()
            for card in epic_free + steam_free:
                if db.was_community_feed_posted(guild_id, card.item_key):
                    continue
                if await self._post_card(channel, card):
                    db.mark_community_feed_posted(guild_id, card.item_key, card.kind, card.title)
                    posted += 1

        if only_kind in ("all", "deals"):
            recent_deals = db.count_community_feed_recent(guild_id, "deal", hours=24)
            if recent_deals < config.STEAM_DEAL_MAX_PER_DAY or only_kind == "deals":
                _, steam_deals = await self.fetch_steam_curated()
                for card in steam_deals:
                    if db.was_community_feed_posted(guild_id, card.item_key):
                        continue
                    if await self._post_card(channel, card):
                        db.mark_community_feed_posted(guild_id, card.item_key, card.kind, card.title)
                        posted += 1
                        break  # Max 1 standout deal per run

        if only_kind in ("all", "movies") and config.TMDB_API_KEY:
            interval_hours = config.MOVIE_POST_INTERVAL_DAYS * 24
            recent_movies = db.count_community_feed_recent(guild_id, "movie", hours=interval_hours)
            if recent_movies == 0 or only_kind == "movies":
                movies = await self.fetch_curated_movies()
                for card in movies:
                    if db.was_community_feed_posted(guild_id, card.item_key):
                        continue
                    if await self._post_card(channel, card):
                        db.mark_community_feed_posted(guild_id, card.item_key, card.kind, card.title)
                        posted += 1
                        break  # 1 curated movie pick per interval

        return posted

    @tasks.loop(hours=4)
    async def feed_loop(self) -> None:
        await self.bot.wait_until_ready()
        for guild_id, channel_id in self.bot.db.list_community_feed_guilds():
            try:
                await self.run_feed_for_guild(guild_id, channel_id)
            except Exception as exc:
                log.warning("Community feed error for guild %s: %s", guild_id, exc)

    # --- Slash Commands ---

    @feed_group.command(name="channel", description="Set the text or forum channel for curated free games, deals, and movies")
    @app_commands.describe(channel="Text or Forum channel to post curated picks into")
    async def feed_channel(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | discord.ForumChannel,
    ) -> None:
        if not interaction.guild:
            return
        self.bot.db.set_community_feed_channel(interaction.guild.id, channel.id)
        tmdb_note = (
            "Movies: **enabled** (TMDB)."
            if config.TMDB_API_KEY
            else "Movies: add `TMDB_API_KEY` to `.env` to enable curated movie picks."
        )
        await interaction.response.send_message(
            f"Curated feed channel set to {channel.mention}.\n"
            f"Checks every **{config.COMMUNITY_FEED_CHECK_HOURS}h** for high-rated free games & standout Steam deals.\n"
            f"{tmdb_note}",
            ephemeral=True,
        )

    @feed_group.command(name="off", description="Disable automatic curated feed posting")
    async def feed_off(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        self.bot.db.set_community_feed_channel(interaction.guild.id, None)
        await interaction.response.send_message("Curated feed disabled for this server.", ephemeral=True)

    @feed_group.command(name="status", description="Show curated feed configuration")
    async def feed_status(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        ch_id = self.bot.db.get_community_feed_channel(interaction.guild.id)
        ch_txt = f"<#{ch_id}>" if ch_id else "Not configured (use `/feed channel`)"
        tmdb_txt = "Configured" if config.TMDB_API_KEY else "Missing `TMDB_API_KEY` in `.env`"
        await interaction.response.send_message(
            f"**Community Feed Status**\n"
            f"- Channel: {ch_txt}\n"
            f"- Steam Deal bar: ≥{config.STEAM_DEAL_MIN_DISCOUNT}% off, ≥{config.STEAM_DEAL_MIN_RATING}% rating, ≥{config.STEAM_DEAL_MIN_REVIEWS:,} reviews\n"
            f"- Movies (TMDB): {tmdb_txt} (≥{config.MOVIE_MIN_RATING}/10, ≥{config.MOVIE_MIN_VOTES} votes)",
            ephemeral=True,
        )

    @feed_group.command(name="now", description="Immediately check and post any new curated picks")
    @app_commands.choices(
        kind=[
            app_commands.Choice(name="All", value="all"),
            app_commands.Choice(name="Free Games", value="free"),
            app_commands.Choice(name="Standout Steam Deals", value="deals"),
            app_commands.Choice(name="Curated Movie", value="movies"),
        ]
    )
    async def feed_now(
        self, interaction: discord.Interaction, kind: str = "all"
    ) -> None:
        if not interaction.guild:
            return
        ch_id = self.bot.db.get_community_feed_channel(interaction.guild.id)
        if not ch_id:
            await interaction.response.send_message(
                "Set a channel first with `/feed channel`.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        count = await self.run_feed_for_guild(interaction.guild.id, ch_id, only_kind=kind)
        await interaction.followup.send(
            f"Posted **{count}** new curated item(s) to <#{ch_id}>."
            if count
            else "No new items passed the quality bar right now (or they were already posted).",
            ephemeral=True,
        )

    @app_commands.command(name="deals", description="Show the best curated free games & standout Steam deals right now")
    async def deals_cmd(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        epic_free = await self.fetch_epic_free()
        steam_free, steam_deals = await self.fetch_steam_curated()
        picks = (epic_free + steam_free)[:3] + steam_deals[:2]
        if not picks:
            await interaction.followup.send(
                "Nothing currently clears the quality bar for freebies or standout Steam deals — check back soon!"
            )
            return
        embeds = [card_to_embed_and_view(c)[0] for c in picks[:4]]
        await interaction.followup.send(embeds=embeds)

    @app_commands.command(name="movie", description="Get a curated high-rated recent movie recommendation")
    @app_commands.choices(
        genre=[
            app_commands.Choice(name=k.title(), value=k) for k in TMDB_GENRES
        ]
    )
    async def movie_cmd(
        self, interaction: discord.Interaction, genre: str | None = None
    ) -> None:
        if not config.TMDB_API_KEY:
            await interaction.response.send_message(
                "Movie recommendations need a free `TMDB_API_KEY` set in `.env`.",
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        genre_id = TMDB_GENRES.get(genre) if genre else None
        movies = await self.fetch_curated_movies(genre_id=genre_id, limit=10)
        if not movies:
            await interaction.followup.send(
                "Couldn't find a recent high-rated movie matching that filter right now."
            )
            return
        pick = random.choice(movies)
        embed, view = card_to_embed_and_view(pick)
        await interaction.followup.send(embed=embed, view=view)
