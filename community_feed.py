"""Curated Community Feed — high-quality Free Games (Epic & Steam), standout Deals, and Movies.

Forum-first design:
- Custom Steam & Epic Games application logo emojis (uploaded from assets/stores/)
- Clean, uncluttered editorial cards (no redundant copy, no duplicate title descriptions)
- Strict anti-indie / anti-shovelware quality bar (automatically relaxed during holiday sales)
- Persistent 15-day auto-delete for Free Game posts (survives restarts; never deletes while claimable)
- Curated recent high-rated Movies via TMDB (supports TMDB_READ_TOKEN or TMDB_API_KEY)
"""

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
STEAM_APPDETAILS_URL = "https://store.steampowered.com/api/appdetails"
TMDB_API_BASE = "https://api.themoviedb.org/3"
TMDB_IMG_BASE = "https://image.tmdb.org/t/p/w780"

STORE_EMOJI_FILES = {
    "steam": ("shop_steam", config.BASE_DIR / "assets" / "stores" / "steam.png"),
    "epic": ("shop_epic", config.BASE_DIR / "assets" / "stores" / "epic.png"),
}

_JUNK_TITLE_RE = re.compile(
    r"\b(dlc|soundtrack|ost\b|artbook|season\s+pass|starter\s+pack|currency|coins?|gems?|skin\s+pack|bundle\s+pack|demo\b|beta\b|playtest)\b",
    re.I,
)

FEED_TAG_SPECS: dict[str, tuple[str, str]] = {
    "free": ("Free Games", "🎁"),
    "deal": ("Steam Deals", "🔥"),
    "movie": ("Movies", "🎬"),
}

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
    store: str = ""  # "Epic Games" | "Steam"
    steam_app_id: str | None = None
    original_price: str = ""
    original_cents: int = 0
    sale_price: str = ""
    discount_pct: int = 0
    rating_pct: int | None = None
    rating_count: int | None = None
    rating_text: str = ""
    ends_ts: int | None = None
    image_url: str | None = None
    color: int = 0x5865F2
    tag_name: str = "Free Games"
    fields: list[tuple[str, str, bool]] = field(default_factory=list)
    cta_label: str = "Claim"
    extra_url: str | None = None
    extra_label: str | None = None


@dataclass
class UpcomingFreebie:
    title: str
    starts_ts: int


def is_junk_title(title: str) -> bool:
    return bool(_JUNK_TITLE_RE.search(title or ""))


def _norm_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (title or "").lower())


def is_holiday_season(now: datetime | None = None) -> bool:
    """True during major seasonal events where even indie freebies are often standout picks."""
    now = now or datetime.now(timezone.utc)
    m, d = now.month, now.day
    # Winter Holiday / Christmas / New Year (Dec 15 – Jan 5)
    if (m == 12 and d >= 15) or (m == 1 and d <= 5):
        return True
    # Epic Mega Sale / Summer kickoff (May 15 – Jun 15)
    if (m == 5 and d >= 15) or (m == 6 and d <= 15):
        return True
    # Halloween Sale (Oct 25 – Nov 2)
    if (m == 10 and d >= 25) or (m == 11 and d <= 2):
        return True
    return False


def compute_free_delete_at(
    posted_at: datetime, ends_timestamps: list[int | None]
) -> datetime:
    """Delete 15 days after posting, but never before 24h after the promo leaves the shop."""
    base = posted_at + timedelta(days=config.FREE_GAME_DELETE_DAYS)
    valid_ends = [ts for ts in ends_timestamps if ts]
    if not valid_ends:
        return base
    safe = datetime.fromtimestamp(max(valid_ends), tz=timezone.utc) + timedelta(hours=24)
    return max(base, safe)


def _clean_description(title: str, desc: str) -> str:
    """Drop descriptions that merely repeat the game title or generic filler."""
    d = " ".join((desc or "").split()).strip()
    if not d:
        return ""
    if _norm_title(d) == _norm_title(title):
        return ""
    if len(d) < 12:
        return ""
    if len(d) > 150:
        d = d[:147].rstrip() + "…"
    return d


def parse_epic_free_games(
    payload: dict, now: datetime | None = None
) -> tuple[list[FeedCard], list[UpcomingFreebie]]:
    """Extract currently active 100%-free full games AND upcoming teasers from Epic's catalog."""
    now = now or datetime.now(timezone.utc)
    elements = (
        payload.get("data", {})
        .get("Catalog", {})
        .get("searchStore", {})
        .get("elements", [])
    )
    cards: list[FeedCard] = []
    upcoming: list[UpcomingFreebie] = []

    for item in elements:
        title = (item.get("title") or "").strip()
        if not title or is_junk_title(title):
            continue
        offer_type = (item.get("offerType") or "").upper()
        if offer_type and offer_type not in ("BASE_GAME", "BUNDLE", "EDITION", "OTHERS"):
            continue

        promotions = item.get("promotions") or {}
        for group in promotions.get("upcomingPromotionalOffers") or []:
            for offer in group.get("promotionalOffers") or []:
                pct = (offer.get("discountSetting") or {}).get("discountPercentage")
                start_s = offer.get("startDate")
                if pct != 0 or not start_s:
                    continue
                try:
                    start_dt = datetime.fromisoformat(start_s.replace("Z", "+00:00"))
                except ValueError:
                    continue
                if start_dt > now:
                    upcoming.append(
                        UpcomingFreebie(title=title, starts_ts=int(start_dt.timestamp()))
                    )
                    break

        price_info = item.get("price", {}).get("totalPrice", {})
        orig_price = int(price_info.get("originalPrice", 0) or 0)
        disc_price = int(price_info.get("discountPrice", -1))
        if disc_price != 0:
            continue

        end_ts: int | None = None
        active = False
        for group in promotions.get("promotionalOffers") or []:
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
            if img.get("type") in (
                "OfferImageWide",
                "DieselStoreFrontWide",
                "VaultClosed",
                "Thumbnail",
            ):
                image_url = img.get("url")
                if img.get("type") == "OfferImageWide":
                    break
        desc = _clean_description(title, item.get("description") or "")
        orig_fmt = ""
        if orig_price > 0:
            orig_fmt = (
                price_info.get("fmtPrice", {}).get("originalPrice")
                or f"${orig_price / 100:.2f}"
            )

        cards.append(
            FeedCard(
                item_key=f"epic:{item.get('id') or slug or title.lower()}",
                kind="free",
                title=title,
                subtitle="Epic Games",
                description=desc,
                url=url,
                store="Epic Games",
                original_price=orig_fmt,
                original_cents=orig_price,
                sale_price="FREE",
                discount_pct=100,
                ends_ts=end_ts,
                image_url=image_url,
                color=0x22C55E,
                tag_name="Free Games",
                cta_label="Claim",
            )
        )

    upcoming.sort(key=lambda u: u.starts_ts)
    return cards, upcoming


def filter_steam_deals(
    raw_deals: list[dict], holiday: bool = False
) -> tuple[list[FeedCard], list[FeedCard]]:
    """Split CheapShark Steam deals into strictly curated (free_cards, standout_deal_cards)."""
    free_cards: list[FeedCard] = []
    deal_cards: list[FeedCard] = []
    seen_app_ids: set[str] = set()

    min_free_rating = 65 if holiday else config.STEAM_FREE_MIN_RATING
    min_free_reviews = 200 if holiday else config.STEAM_FREE_MIN_REVIEWS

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
            if rating_pct < min_free_rating or rating_cnt < min_free_reviews:
                continue
            free_cards.append(
                FeedCard(
                    item_key=f"steam-free:{app_id}",
                    kind="free",
                    title=title,
                    subtitle="Steam",
                    description="",
                    url=url,
                    store="Steam",
                    steam_app_id=app_id,
                    original_price=f"${normal:.2f}",
                    original_cents=int(round(normal * 100)),
                    sale_price="FREE",
                    discount_pct=100,
                    rating_pct=rating_pct,
                    rating_count=rating_cnt,
                    rating_text=rating_text,
                    image_url=image_url,
                    color=0x22C55E,
                    tag_name="Free Games",
                    cta_label="Claim",
                )
            )
            continue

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
                    subtitle="Steam",
                    description="",
                    url=url,
                    store="Steam",
                    steam_app_id=app_id,
                    original_price=f"${normal:.2f}",
                    original_cents=int(round(normal * 100)),
                    sale_price=f"${sale:.2f}",
                    discount_pct=int(round(savings)),
                    rating_pct=rating_pct,
                    rating_count=rating_cnt,
                    rating_text=rating_text,
                    image_url=image_url,
                    color=0x38BDF8,
                    tag_name="Steam Deals",
                    cta_label="View",
                )
            )

    deal_cards.sort(
        key=lambda c: ((c.rating_pct or 0), c.discount_pct, (c.rating_count or 0)),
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
    if len(overview) > 300:
        overview = overview[:297].rstrip() + "…"

    release_date = (movie.get("release_date") or "").strip()
    year = release_date[:4] if len(release_date) >= 4 else "New"
    poster = movie.get("backdrop_path") or movie.get("poster_path")
    image_url = f"{TMDB_IMG_BASE}{poster}" if poster else None
    url = f"https://www.themoviedb.org/movie/{movie_id}"

    fields = [
        ("Rating", f"⭐ **{rating:.1f}/10** · {votes:,} votes", True),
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
        subtitle="Movie Pick",
        description=overview,
        url=url,
        image_url=image_url,
        color=0xF59E0B,
        tag_name="Movies",
        fields=fields,
        cta_label="Details",
        extra_url=trailer_url,
        extra_label="Trailer" if trailer_url else None,
    )


def _store_emoji_str(
    store: str, store_emojis: dict[str, discord.Emoji] | None
) -> tuple[str, discord.Emoji | None]:
    key = "epic" if "epic" in (store or "").lower() else "steam" if "steam" in (store or "").lower() else ""
    em = (store_emojis or {}).get(key)
    if em is not None:
        return str(em), em
    return ("🛒" if key == "epic" else "🎮" if key == "steam" else ""), None


def _clean_meta_line(
    card: FeedCard, store_emojis: dict[str, discord.Emoji] | None = None
) -> str:
    """Compact, airy single-line metadata using store logo emoji and zero redundant filler."""
    em_str, _ = _store_emoji_str(card.store, store_emojis)
    parts: list[str] = []

    if card.kind == "free":
        if em_str and card.original_price:
            parts.append(f"{em_str} ~~{card.original_price}~~")
        elif em_str:
            parts.append(em_str)
        elif card.original_price:
            parts.append(f"~~{card.original_price}~~")
        if card.rating_pct and card.rating_count:
            parts.append(f"★ **{card.rating_pct}%** *({card.rating_count:,})*")
        elif card.rating_pct:
            parts.append(f"★ **{card.rating_pct}%**")
        if card.ends_ts:
            parts.append(f"Ends <t:{card.ends_ts}:R>")
    else:
        price_seg = f"~~{card.original_price}~~ **{card.sale_price}** (-{card.discount_pct}%)"
        parts.append(f"{em_str} {price_seg}".strip())
        if card.rating_pct and card.rating_count:
            parts.append(f"★ **{card.rating_pct}%** *({card.rating_count:,})*")
        elif card.rating_pct:
            parts.append(f"★ **{card.rating_pct}%**")

    return "  ·  ".join(p for p in parts if p)


def build_single_post(
    card: FeedCard,
    upcoming: list[UpcomingFreebie] | None = None,
    store_emojis: dict[str, discord.Emoji] | None = None,
) -> tuple[str, str | None, list[discord.Embed], discord.ui.View]:
    """Build a clean, editorial single-item Forum post (no cramped header content)."""
    if card.kind in ("free", "deal"):
        meta = _clean_meta_line(card, store_emojis)
        body = f"{meta}\n\n{card.description}" if card.description else meta
        embed = discord.Embed(
            title=card.title,
            description=body,
            url=card.url,
            color=card.color,
        )
    else:
        embed = discord.Embed(
            title=card.title,
            description=card.description,
            url=card.url,
            color=card.color,
        )
        for name, value, inline in card.fields:
            embed.add_field(name=name, value=value, inline=inline)

    if card.image_url:
        embed.set_image(url=card.image_url)

    # Quiet, subtle footer only when there's a real named upcoming title (skip "Mystery Game" noise)
    if card.kind == "free" and upcoming:
        named = [u for u in upcoming if "mystery game" not in u.title.lower()]
        if named:
            embed.set_footer(text=f"Next on Epic: {named[0].title}")

    _, em_obj = _store_emoji_str(card.store, store_emojis)
    view = discord.ui.View()
    view.add_item(
        discord.ui.Button(
            label=card.cta_label,
            url=card.url,
            emoji=em_obj,
            style=discord.ButtonStyle.link,
        )
    )
    if card.extra_url and card.extra_label:
        view.add_item(
            discord.ui.Button(
                label=card.extra_label, url=card.extra_url, style=discord.ButtonStyle.link
            )
        )

    if card.kind == "free":
        thread_title = card.title
    elif card.kind == "deal":
        thread_title = f"{card.title} (-{card.discount_pct}%)"
    else:
        thread_title = card.title
    return thread_title[:100], None, [embed], view


def build_showcase_list_post(
    cards: list[FeedCard],
    kind: str,
    upcoming: list[UpcomingFreebie] | None = None,
    now: datetime | None = None,
    store_emojis: dict[str, discord.Emoji] | None = None,
) -> tuple[str, str | None, list[discord.Embed], discord.ui.View]:
    """Build a clean, non-duplicate multi-game showcase: 1 crisp visual card per game + logo buttons."""
    if len(cards) == 1:
        return build_single_post(cards[0], upcoming=upcoming, store_emojis=store_emojis)

    now = now or datetime.now(timezone.utc)
    date_lbl = now.strftime("%b %d")
    shown = cards[:5]
    is_free = kind == "free"
    color = 0x22C55E if is_free else 0x38BDF8

    embeds: list[discord.Embed] = []
    view = discord.ui.View()

    for c in shown:
        meta = _clean_meta_line(c, store_emojis)
        desc = f"{meta}\n\n{c.description}" if (is_free and c.description) else meta
        card_embed = discord.Embed(
            title=c.title,
            description=desc,
            url=c.url,
            color=color,
        )
        if c.image_url:
            card_embed.set_image(url=c.image_url)
        embeds.append(card_embed)

        _, em_obj = _store_emoji_str(c.store, store_emojis)
        btn_label = c.title if len(c.title) <= 32 else c.title[:31].rstrip() + "…"
        view.add_item(
            discord.ui.Button(
                label=btn_label,
                url=c.url,
                emoji=em_obj,
                style=discord.ButtonStyle.link,
            )
        )

    if is_free:
        if len(shown) == 2 and len(shown[0].title) + len(shown[1].title) <= 60:
            thread_title = f"{shown[0].title} & {shown[1].title}"
        else:
            thread_title = f"Free Games · {date_lbl} ({len(shown)} Games)"
    else:
        thread_title = f"Steam Deals · {date_lbl} ({len(shown)} Picks)"

    return thread_title[:100], None, embeds, view


class CommunityFeedCog(commands.Cog):
    """Curated high-quality Free Games (Epic & Steam), standout Steam Deals, and Movies."""

    feed_group = app_commands.Group(
        name="feed",
        description="Configure the curated Free Games, Deals & Movies feed",
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._session: aiohttp.ClientSession | None = None
        self._store_emojis: dict[str, discord.Emoji] = {}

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
        self.cleanup_loop.start()

    async def cog_unload(self) -> None:
        self.feed_loop.cancel()
        self.cleanup_loop.cancel()
        if self._session and not self._session.closed:
            await self._session.close()

    async def _ensure_store_emojis(self) -> dict[str, discord.Emoji]:
        """Load or upload Steam & Epic Games application emojis once."""
        if len(self._store_emojis) == len(STORE_EMOJI_FILES):
            return self._store_emojis
        try:
            existing = {e.name: e for e in await self.bot.fetch_application_emojis()}
        except Exception as exc:
            log.warning("Could not fetch application emojis: %s", exc)
            return self._store_emojis

        for key, (ename, path) in STORE_EMOJI_FILES.items():
            if ename in existing:
                self._store_emojis[key] = existing[ename]
                continue
            if not path.exists():
                continue
            try:
                created = await self.bot.create_application_emoji(
                    name=ename, image=path.read_bytes()
                )
                self._store_emojis[key] = created
                log.info("Uploaded application emoji :%s:", ename)
            except Exception as exc:
                log.warning("Could not upload application emoji :%s:: %s", ename, exc)
        return self._store_emojis

    # --- Data fetchers & quality filters ---

    async def _is_steam_indie(self, app_id: str) -> bool:
        """Return True if Steam Store lists 'Indie' as one of the game's genres."""
        http = await self._http()
        try:
            async with http.get(
                STEAM_APPDETAILS_URL,
                params={"appids": app_id, "filters": "genres"},
            ) as resp:
                if resp.status != 200:
                    return False
                data = await resp.json()
            genres = (data.get(str(app_id)) or {}).get("data", {}).get("genres") or []
            return any((g.get("description") or "").lower() == "indie" for g in genres)
        except Exception:
            return False

    async def _lookup_steam_info(self, title: str) -> tuple[str | None, int, int, str] | None:
        """Cross-check an Epic freebie against Steam reviews via CheapShark."""
        http = await self._http()
        try:
            async with http.get(
                CHEAPSHARK_DEALS_URL,
                params={"storeID": "1", "title": title, "pageSize": "5"},
            ) as resp:
                if resp.status != 200:
                    return None
                rows = await resp.json()
        except Exception:
            return None

        target = _norm_title(title)
        for d in rows or []:
            cand = _norm_title(d.get("title") or "")
            if cand != target and target not in cand:
                continue
            try:
                pct = int(d.get("steamRatingPercent") or 0)
                cnt = int(d.get("steamRatingCount") or 0)
            except (TypeError, ValueError):
                continue
            app_id = str(d.get("steamAppID") or "").strip() or None
            if pct > 0 and cnt > 0:
                return app_id, pct, cnt, (d.get("steamRatingText") or "").strip()
        return None

    async def fetch_epic_free(self) -> tuple[list[FeedCard], list[UpcomingFreebie]]:
        http = await self._http()
        try:
            async with http.get(EPIC_FREE_URL) as resp:
                if resp.status != 200:
                    return [], []
                data = await resp.json()
            raw_cards, upcoming = parse_epic_free_games(data)
        except Exception as exc:
            log.warning("Epic free games fetch failed: %s", exc)
            return [], []

        holiday = is_holiday_season()
        curated: list[FeedCard] = []
        for card in raw_cards:
            info = await self._lookup_steam_info(card.title)
            if info:
                app_id, pct, cnt, txt = info
                card.steam_app_id = app_id
                card.rating_pct = pct
                card.rating_count = cnt
                card.rating_text = txt

                # Always drop poorly reviewed shovelware
                min_pct = 65 if holiday else 75
                if cnt >= 100 and pct < min_pct:
                    log.info("Skipping low-rated Epic freebie %s (%s%%, %s)", card.title, pct, cnt)
                    continue

                # Outside holiday season: skip small indie giveaways unless massively acclaimed
                if not holiday:
                    if cnt < config.STEAM_FREE_MIN_REVIEWS and card.original_cents < 2499:
                        log.info("Skipping low-volume Epic freebie %s (%s reviews)", card.title, cnt)
                        continue
                    if (
                        app_id
                        and cnt < config.INDIE_EXCEPTION_MIN_REVIEWS
                        and await self._is_steam_indie(app_id)
                    ):
                        log.info("Skipping small indie Epic freebie %s (%s reviews)", card.title, cnt)
                        continue
            curated.append(card)
        return curated, upcoming

    async def fetch_steam_curated(self) -> tuple[list[FeedCard], list[FeedCard]]:
        http = await self._http()
        raw: list[dict] = []
        try:
            async with http.get(
                CHEAPSHARK_DEALS_URL,
                params={"storeID": "1", "upperPrice": "0", "pageSize": "15"},
            ) as resp:
                if resp.status == 200:
                    raw.extend(await resp.json())
        except Exception as exc:
            log.warning("CheapShark Steam free fetch failed: %s", exc)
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

        holiday = is_holiday_season()
        free_cards, deal_cards = filter_steam_deals(raw, holiday=holiday)

        # Outside holiday season, filter out small indies from Steam freebies
        if not holiday and free_cards:
            kept: list[FeedCard] = []
            for c in free_cards:
                if (
                    c.steam_app_id
                    and (c.rating_count or 0) < config.INDIE_EXCEPTION_MIN_REVIEWS
                    and await self._is_steam_indie(c.steam_app_id)
                ):
                    continue
                kept.append(c)
            free_cards = kept

        return free_cards, deal_cards

    def _tmdb_auth(self) -> tuple[dict[str, str], dict[str, str]] | None:
        if config.TMDB_READ_TOKEN:
            return {"Authorization": f"Bearer {config.TMDB_READ_TOKEN}"}, {}
        if config.TMDB_API_KEY:
            return {}, {"api_key": config.TMDB_API_KEY}
        return None

    async def fetch_curated_movies(
        self, genre_id: int | None = None, limit: int = 8
    ) -> list[FeedCard]:
        auth = self._tmdb_auth()
        if not auth:
            return []
        headers, base_params = auth
        http = await self._http()
        since = (datetime.now(timezone.utc) - timedelta(days=120)).strftime("%Y-%m-%d")
        params: dict[str, str] = {
            **base_params,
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
            async with http.get(
                f"{TMDB_API_BASE}/discover/movie", params=params, headers=headers
            ) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json()
        except Exception as exc:
            log.warning("TMDB discover failed: %s", exc)
            return []

        cards: list[FeedCard] = []
        for m in (data.get("results") or [])[:limit]:
            trailer_url = (
                await self._fetch_tmdb_trailer(int(m["id"])) if m.get("id") else None
            )
            card = build_movie_card(m, trailer_url=trailer_url)
            if card:
                cards.append(card)
        return cards

    async def _fetch_tmdb_trailer(self, movie_id: int) -> str | None:
        auth = self._tmdb_auth()
        if not auth:
            return None
        headers, base_params = auth
        http = await self._http()
        try:
            async with http.get(
                f"{TMDB_API_BASE}/movie/{movie_id}/videos",
                params={**base_params, "language": "en-US"},
                headers=headers,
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

    # --- Forum / Text posting & 15-day auto-cleanup ---

    async def _resolve_feed_tag(
        self, forum: discord.ForumChannel, kind: str
    ) -> list[discord.ForumTag]:
        want_name, want_emoji = FEED_TAG_SPECS.get(kind, ("Feed", "📰"))
        want_cf = want_name.casefold()
        for t in forum.available_tags:
            bare = re.sub(r"^[\W_]+", "", t.name).casefold()
            if t.name.casefold() == want_cf or bare == want_cf or want_cf in t.name.casefold():
                return [t]
        try:
            created = await forum.create_tag(
                name=want_name,
                emoji=want_emoji,
                reason="Community Feed category tag",
            )
            return [created]
        except discord.HTTPException:
            return []

    async def _is_already_live(
        self,
        guild: discord.Guild,
        channel: discord.abc.GuildChannel,
        item_key: str,
    ) -> bool:
        """Return True if posted and still live (or already expired & auto-deleted)."""
        row = self.bot.db.get_community_feed_post(guild.id, item_key)
        if not row:
            return False
        if row.get("deleted_at"):
            # Auto-deleted after 15 days — don't repost expired promos
            return True
        tid = row.get("thread_id")
        if tid and isinstance(channel, discord.ForumChannel):
            if guild.get_thread(int(tid)) is not None:
                return True
            try:
                await self.bot.fetch_channel(int(tid))
                return True
            except discord.NotFound:
                self.bot.db.unmark_community_feed_posted(guild.id, item_key)
                return False
            except discord.HTTPException:
                return True
        return True

    async def _send_showcase(
        self,
        channel: discord.abc.GuildChannel,
        kind: str,
        thread_title: str,
        content: str | None,
        embeds: list[discord.Embed],
        view: discord.ui.View,
    ) -> tuple[bool, int | None]:
        try:
            if isinstance(channel, discord.ForumChannel):
                tags = await self._resolve_feed_tag(channel, kind)
                kwargs: dict = {
                    "name": thread_title[:100],
                    "embeds": embeds[:10],
                    "view": view,
                }
                if content:
                    kwargs["content"] = content
                if tags:
                    kwargs["applied_tags"] = tags
                created = await channel.create_thread(**kwargs)
                thread = getattr(created, "thread", created)
                return True, int(thread.id) if thread else None
            if isinstance(channel, discord.TextChannel):
                msg = await channel.send(content=content, embeds=embeds[:10], view=view)
                return True, int(msg.id)
        except Exception as exc:
            log.warning("Failed to post community feed showcase %s: %s", thread_title, exc)
        return False, None

    async def run_feed_for_guild(
        self, guild_id: int, channel_id: int, only_kind: str = "all"
    ) -> int:
        guild = self.bot.get_guild(guild_id)
        if not guild:
            return 0
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
            return 0

        emojis = await self._ensure_store_emojis()
        posted = 0
        db = self.bot.db
        now = datetime.now(timezone.utc)

        # 1) Free Games (Epic Games primary + Steam free-to-keep) — auto-deletes after 15d (and after promo ends)
        if only_kind in ("all", "free"):
            epic_free, upcoming = await self.fetch_epic_free()
            steam_free, _ = await self.fetch_steam_curated()
            new_free: list[FeedCard] = []
            for c in epic_free + steam_free:
                if not await self._is_already_live(guild, channel, c.item_key):
                    new_free.append(c)
            if new_free:
                shown = new_free[:5]
                title, content, embeds, view = build_showcase_list_post(
                    shown, kind="free", upcoming=upcoming, store_emojis=emojis
                )
                ok, tid = await self._send_showcase(channel, "free", title, content, embeds, view)
                if ok:
                    del_at = compute_free_delete_at(now, [c.ends_ts for c in shown]).isoformat()
                    for c in shown:
                        db.mark_community_feed_posted(
                            guild_id,
                            c.item_key,
                            c.kind,
                            c.title,
                            thread_id=tid,
                            channel_id=channel.id,
                            delete_after_at=del_at,
                        )
                    posted += len(shown)

        # 2) Standout Steam Deals — up to 5 picks cleanly in one showcase
        if only_kind in ("all", "deals"):
            recent_deals = db.count_community_feed_recent(guild_id, "deal", hours=24)
            if recent_deals < config.STEAM_DEAL_MAX_PER_DAY or only_kind == "deals":
                _, steam_deals = await self.fetch_steam_curated()
                new_deals: list[FeedCard] = []
                for c in steam_deals:
                    if not await self._is_already_live(guild, channel, c.item_key):
                        new_deals.append(c)
                    if len(new_deals) >= 5:
                        break
                if new_deals:
                    title, content, embeds, view = build_showcase_list_post(
                        new_deals, kind="deal", store_emojis=emojis
                    )
                    ok, tid = await self._send_showcase(
                        channel, "deal", title, content, embeds, view
                    )
                    if ok:
                        for c in new_deals:
                            db.mark_community_feed_posted(
                                guild_id,
                                c.item_key,
                                c.kind,
                                c.title,
                                thread_id=tid,
                                channel_id=channel.id,
                            )
                        posted += len(new_deals)

        # 3) Curated Movie Pick (TMDB)
        if only_kind in ("all", "movies") and self._tmdb_auth():
            interval_hours = config.MOVIE_POST_INTERVAL_DAYS * 24
            recent_movies = db.count_community_feed_recent(
                guild_id, "movie", hours=interval_hours
            )
            if recent_movies == 0 or only_kind == "movies":
                movies = await self.fetch_curated_movies()
                for card in movies:
                    if await self._is_already_live(guild, channel, card.item_key):
                        continue
                    title, content, embeds, view = build_single_post(card, store_emojis=emojis)
                    ok, tid = await self._send_showcase(
                        channel, "movie", title, content, embeds, view
                    )
                    if ok:
                        db.mark_community_feed_posted(
                            guild_id,
                            card.item_key,
                            card.kind,
                            card.title,
                            thread_id=tid,
                            channel_id=channel.id,
                        )
                        posted += 1
                        break

        return posted

    @tasks.loop(hours=4)
    async def feed_loop(self) -> None:
        await self.bot.wait_until_ready()
        for guild_id, channel_id in self.bot.db.list_community_feed_guilds():
            try:
                await self.run_feed_for_guild(guild_id, channel_id)
            except Exception as exc:
                log.warning("Community feed error for guild %s: %s", guild_id, exc)

    @tasks.loop(minutes=30)
    async def cleanup_loop(self) -> None:
        """Delete expired Free Game posts after 15 days (persisted across restarts)."""
        await self.bot.wait_until_ready()
        now_iso = datetime.now(timezone.utc).isoformat()
        due = self.bot.db.list_community_feed_due_to_delete(now_iso)
        for row in due:
            guild_id = int(row["guild_id"])
            tid = int(row["thread_id"])
            cid = row.get("channel_id")
            deleted = False
            try:
                guild = self.bot.get_guild(guild_id)
                target = guild.get_thread(tid) if guild else None
                if target is None:
                    try:
                        target = await self.bot.fetch_channel(tid)
                    except discord.NotFound:
                        deleted = True
                if isinstance(target, discord.Thread):
                    await target.delete()
                    deleted = True
                elif not deleted and cid and guild:
                    ch = guild.get_channel(int(cid))
                    if isinstance(ch, discord.TextChannel):
                        try:
                            msg = await ch.fetch_message(tid)
                            await msg.delete()
                        except discord.NotFound:
                            pass
                        deleted = True
            except discord.Forbidden:
                log.warning("Missing permissions to delete expired feed post %s", tid)
                deleted = True
            except Exception as exc:
                log.warning("Error cleaning up expired feed post %s: %s", tid, exc)
            if deleted:
                self.bot.db.mark_community_feed_thread_deleted(guild_id, tid, now_iso)

    # --- Slash Commands ---

    @feed_group.command(
        name="channel",
        description="Set the forum or text channel for curated free games, deals, and movies",
    )
    @app_commands.describe(channel="Forum or Text channel to post curated picks into")
    async def feed_channel(
        self,
        interaction: discord.Interaction,
        channel: discord.ForumChannel | discord.TextChannel,
    ) -> None:
        if not interaction.guild:
            return
        self.bot.db.set_community_feed_channel(interaction.guild.id, channel.id)
        tmdb_note = (
            "Movies: **enabled** (TMDB)."
            if self._tmdb_auth()
            else "Movies: add `TMDB_API_KEY` or `TMDB_READ_TOKEN` to `.env`."
        )
        await interaction.response.send_message(
            f"Curated feed channel set to {channel.mention}.\n"
            f"Monitors **Epic Games** & **Steam** every **{config.COMMUNITY_FEED_CHECK_HOURS}h** · "
            f"Free game posts auto-delete after **{config.FREE_GAME_DELETE_DAYS} days**.\n"
            f"{tmdb_note}",
            ephemeral=True,
        )

    @feed_group.command(name="off", description="Disable automatic curated feed posting")
    async def feed_off(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        self.bot.db.set_community_feed_channel(interaction.guild.id, None)
        await interaction.response.send_message(
            "Curated feed disabled for this server.", ephemeral=True
        )

    @feed_group.command(name="status", description="Show curated feed configuration")
    async def feed_status(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        ch_id = self.bot.db.get_community_feed_channel(interaction.guild.id)
        ch_txt = f"<#{ch_id}>" if ch_id else "Not configured (use `/panel` or `/feed channel`)"
        tmdb_txt = "Configured" if self._tmdb_auth() else "Missing `TMDB_API_KEY` / `TMDB_READ_TOKEN`"
        season_txt = "Holiday Season (indie filter relaxed)" if is_holiday_season() else "Normal (strict anti-indie filter active)"
        await interaction.response.send_message(
            f"**Community Feed Status**\n"
            f"- Channel: {ch_txt}\n"
            f"- Filter mode: **{season_txt}**\n"
            f"- Auto-delete freebies: **{config.FREE_GAME_DELETE_DAYS} days** (never while still in shop)\n"
            f"- Movies (TMDB): {tmdb_txt} (≥{config.MOVIE_MIN_RATING}/10, ≥{config.MOVIE_MIN_VOTES} votes)",
            ephemeral=True,
        )

    @feed_group.command(name="now", description="Immediately check and post any new curated picks")
    @app_commands.choices(
        kind=[
            app_commands.Choice(name="All", value="all"),
            app_commands.Choice(name="Free Games (Epic + Steam)", value="free"),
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
                "Set a channel first in `/panel` → **Community Feed** or `/feed channel`.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        count = await self.run_feed_for_guild(interaction.guild.id, ch_id, only_kind=kind)
        await interaction.followup.send(
            f"Posted **{count}** new curated item(s) to <#{ch_id}>."
            if count
            else "No new items cleared the quality bar right now (or they were already posted).",
            ephemeral=True,
        )

    @app_commands.command(
        name="deals",
        description="Show the best curated free games (Epic & Steam) & standout deals right now",
    )
    async def deals_cmd(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        emojis = await self._ensure_store_emojis()
        epic_free, upcoming = await self.fetch_epic_free()
        steam_free, steam_deals = await self.fetch_steam_curated()
        free_all = epic_free + steam_free
        if free_all:
            _, content, embeds, view = build_showcase_list_post(
                free_all[:5], kind="free", upcoming=upcoming, store_emojis=emojis
            )
            await interaction.followup.send(content=content, embeds=embeds, view=view)
            return
        if steam_deals:
            _, content, embeds, view = build_showcase_list_post(
                steam_deals[:5], kind="deal", store_emojis=emojis
            )
            await interaction.followup.send(content=content, embeds=embeds, view=view)
            return
        await interaction.followup.send(
            "Nothing currently clears the quality bar for freebies or standout Steam deals — check back soon!"
        )

    @app_commands.command(
        name="movie", description="Get a curated high-rated recent movie recommendation"
    )
    @app_commands.choices(
        genre=[app_commands.Choice(name=k.title(), value=k) for k in TMDB_GENRES]
    )
    async def movie_cmd(
        self, interaction: discord.Interaction, genre: str | None = None
    ) -> None:
        if not self._tmdb_auth():
            await interaction.response.send_message(
                "Movie recommendations need `TMDB_API_KEY` or `TMDB_READ_TOKEN` set in `.env`.",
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
        _, content, embeds, view = build_single_post(pick)
        await interaction.followup.send(content=content, embeds=embeds, view=view)
