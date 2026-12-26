"""Curated Community Feed — Free Games (Epic & Steam in UAH), Standout Deals,
Activity-Aware Co-op Deals, Steam Free Weekends, Hidden-Gem Movies, Mini-Series, & In Theaters.

Zero-AI, Forum-first design with Ukrainian (UAH ₴) Steam/Epic pricing & UA streaming providers.
"""

from __future__ import annotations

import logging
import random
import re
import ssl
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import aiohttp
import certifi
import discord
from discord import app_commands
from discord.ext import commands, tasks

import config

log = logging.getLogger("dream_team.community_feed")

USER_AGENT = "DreamTeamBot/1.0 (+discord; community feed)"
_SSL_CTX = ssl.create_default_context(cafile=certifi.where())

# Ukrainian regional endpoints (native UAH ₴ pricing)
EPIC_FREE_URL = (
    "https://store-site-backend-static-ipv4.ak.epicgames.com/freeGamesPromotions"
    "?locale=en-US&country=UA&allowCountries=UA"
)
CHEAPSHARK_DEALS_URL = "https://www.cheapshark.com/api/1.0/deals"
STEAM_APPDETAILS_URL = "https://store.steampowered.com/api/appdetails"
STEAM_FEATURED_URL = "https://store.steampowered.com/api/featuredcategories?cc=ua&l=english"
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

# Block platformers / 2D side-scrollers from Steam Deals & Co-op Deal recommendations
_PLATFORMER_RE = re.compile(
    r"\b(platformer|platforming|2d\s+platform|side[- ]scroll\w*|metroidvania|jump[- ]and[- ]run|battleblock\s+theater)\b",
    re.I,
)

_ABBREV_RE = re.compile(r"\b(?:U\.S|U\.K|U\.N|Mr|Mrs|Ms|Dr|Prof|Sr|Jr|St|vs|etc)\.$", re.I)

# Mega-franchise & Wattpad teen-romance fluff to skip in auto "Hidden Gem" posts
# (still searchable via /movie vibe:blockbuster or explicit genre)
_MAINSTREAM_FRANCHISE_RE = re.compile(
    r"\b(avengers|spider-?man|iron\s+man|thor\b|captain\s+america|guardians\s+of\s+the\s+galaxy|black\s+panther|doctor\s+strange|ant-?man|deadpool|batman|superman|joker\b|star\s+wars|fast\s+&\s+furious|fast\s+x|jurassic|transformers|avatar\b|minions|despicable\s+me|frozen\b|toy\s+story|harry\s+potter|lord\s+of\s+the\s+rings|kissing\s+booth|gabriel's\s+inferno|after\s+we|purple\s+hearts|culpa\s+m|through\s+my\s+window|my\s+fault)\b",
    re.I,
)

FEED_TAG_SPECS: dict[str, tuple[str, str]] = {
    "free": ("Free Games", "🎁"),
    "deal": ("Steam Deals", "🔥"),
    "coop": ("Co-op Deal", "⚡"),
    "weekend": ("Free Weekend", "🆓"),
    "movie": ("Watch at Home", "🍿"),
    "series": ("Mini-Series", "📺"),
    "theater": ("In Theaters", "🎟️"),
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

TMDB_TV_GENRES: dict[str, int] = {
    "action": 10759,
    "comedy": 35,
    "crime": 80,
    "documentary": 99,
    "drama": 18,
    "mystery": 9648,
    "sci-fi": 10765,
}

REACT_SPECS: dict[str, tuple[str, str]] = {
    "claim": ("✋", "Claimed"),
    "play": ("🎮", "Down to play"),
    "watch": ("🍿", "Want to watch"),
    "worth": ("👍", "Worth it"),
}


@dataclass
class FeedCard:
    item_key: str
    kind: str  # "free" | "deal" | "coop" | "weekend" | "movie" | "series" | "theater"
    title: str
    subtitle: str
    description: str
    url: str
    store: str = ""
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
    play_mode: str = ""
    genre_label: str = ""
    tagline: str = ""
    runtime_min: int | None = None
    episodes_label: str = ""  # e.g. "1 season · 8 eps"
    director: str = ""
    streaming: list[str] = field(default_factory=list)
    rating_ten: float | None = None
    release_year: str = ""
    server_note: str = ""  # e.g. "Nobody on the server has played this yet"
    cta_label: str = "Claim"
    extra_url: str | None = None
    extra_label: str | None = None


@dataclass
class UpcomingFreebie:
    title: str
    starts_ts: int


def is_junk_title(title: str) -> bool:
    return bool(_JUNK_TITLE_RE.search(title or ""))


def is_mainstream_franchise(title: str) -> bool:
    return bool(_MAINSTREAM_FRANCHISE_RE.search(title or ""))


def _norm_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (title or "").lower())


def _first_sentence(text: str, title: str = "", max_chars: int = 180) -> str:
    """Return 1 clean, natural sentence (never splitting on 'U.S.'/'Dr.' or repeating the title)."""
    cleaned = re.sub(r"<[^>]+>", "", text or "")
    cleaned = " ".join(cleaned.split()).strip()
    if not cleaned or len(cleaned) < 12:
        return ""
    if title and _norm_title(cleaned) == _norm_title(title):
        return ""
    # Split on sentence boundaries while preserving abbreviations like U.S., Dr., Mr.
    raw_parts = re.split(r"(?<=[.!?])\s+", cleaned)
    parts: list[str] = []
    for p in raw_parts:
        if parts and _ABBREV_RE.search(parts[-1]):
            parts[-1] = f"{parts[-1]} {p}"
        else:
            parts.append(p)
    out = parts[0]
    if len(out) < 75 and len(parts) > 1 and len(out) + 1 + len(parts[1]) <= max_chars:
        out = f"{out} {parts[1]}"
    if len(out) > max_chars:
        cut = out[: max_chars - 1].rsplit(" ", 1)[0].rstrip(",;:-")
        out = cut + "…"
    return out


def _fmt_runtime(minutes: int | None) -> str:
    if not minutes or minutes <= 0:
        return ""
    h, m = divmod(int(minutes), 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


def _fmt_uah(price_str: str) -> str:
    """Normalize Steam/Epic UAH formatting to crisp '299₴' style."""
    s = (price_str or "").strip()
    if not s:
        return ""
    # Steam UA returns e.g. '699₴' or '699,00₴' or 'UAH 699.00'
    m = re.search(r"(\d[\d\s]*)(?:[.,](\d{2}))?", s)
    if "₴" in s or "UAH" in s.upper():
        if m:
            whole = re.sub(r"\s+", "", m.group(1))
            cents = m.group(2)
            if cents and cents != "00":
                return f"{whole}.{cents}₴"
            return f"{whole}₴"
    return s


def is_holiday_season(now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    m, d = now.month, now.day
    if (m == 12 and d >= 15) or (m == 1 and d <= 5):
        return True
    if (m == 5 and d >= 15) or (m == 6 and d <= 15):
        return True
    if (m == 10 and d >= 25) or (m == 11 and d <= 2):
        return True
    return False


def is_movie_night_window(
    now_utc: datetime | None = None, tz_name: str | None = None
) -> bool:
    """Friday evening (17:00+) or Saturday catch-up in server local time."""
    now_utc = now_utc or datetime.now(timezone.utc)
    local = now_utc.astimezone(ZoneInfo(tz_name or config.BIRTHDAY_TIMEZONE))
    return (local.weekday() == 4 and local.hour >= 17) or local.weekday() == 5


def is_weekend_deals_window(
    now_utc: datetime | None = None, tz_name: str | None = None
) -> bool:
    """Saturday (12:00+) or Sunday catch-up for the weekly Steam/Co-op deals drop."""
    now_utc = now_utc or datetime.now(timezone.utc)
    local = now_utc.astimezone(ZoneInfo(tz_name or config.BIRTHDAY_TIMEZONE))
    return (local.weekday() == 5 and local.hour >= 12) or local.weekday() == 6


def is_series_week(now_utc: datetime | None = None) -> bool:
    """Alternate Friday Weekend Watch: even ISO weeks = Hidden Gem Movie, odd = Mini-Series."""
    now_utc = now_utc or datetime.now(timezone.utc)
    return (now_utc.isocalendar().week % 2) == 1


def _editorial_hook(card: FeedCard, now: datetime | None = None) -> str:
    """Zero-AI, data-driven kicker that explains why this pick is worth checking out."""
    now = now or datetime.now(timezone.utc)
    g = (card.genre_label or "").lower()

    if card.kind == "theater":
        return "🎟️ Big-Screen Pick · Now in Theaters"

    if card.kind == "series":
        m = re.search(r"(\d+)\s*eps", card.episodes_label or "")
        eps = int(m.group(1)) if m else 0
        if 0 < eps <= 10:
            return f"📺 1-Weekend Binge · Just {eps} episodes"
        if eps > 0:
            return f"📺 Tight Mini-Series · {eps} episodes"
        return "📺 Short Binge-Worthy Series"

    if card.kind == "movie":
        if now.month == 12 and ("comedy" in g or "drama" in g):
            return "🎄 Cozy Winter Watch · Smart Pick"
        if now.month == 10 and ("horror" in g or "thriller" in g or "mystery" in g):
            return "🎃 October Watch · Sharp Thriller"
        if "comedy" in g and "romance" in g:
            return "❤️ Feel-Good Rom-Com · Easy Weekend Watch"
        if "comedy" in g and ("crime" in g or "mystery" in g):
            return "🕵️ Smart Comedy-Mystery · Fun Watch"
        if "comedy" in g:
            return "😂 Smart Comedy · Easy Weekend Watch"
        if "mystery" in g or "thriller" in g:
            return "🧠 Clever Thriller · Worth Going In Blind"
        if "crime" in g:
            return "🎬 Sharp Crime Pick · Hidden Gem"
        return "💎 Hidden Gem · Worth Your Evening"

    return ""


def _diversify_deals(cards: list[FeedCard], limit: int = 5) -> list[FeedCard]:
    """Favor fun, approachable genres (Co-op/Action/RPG/Adventure) and cap pure Sim/Strategy to max 1."""
    def score(c: FeedCard) -> tuple[int, int, int]:
        g = (c.genre_label or "").lower()
        fun_bonus = 0
        if "Co-op" in c.play_mode or "Multiplayer" in c.play_mode:
            fun_bonus += 3
        if any(k in g for k in ("action", "adventure", "rpg", "casual")):
            fun_bonus += 2
        if any(k in g for k in ("simulation", "strategy")) and not any(
            k in g for k in ("action", "adventure", "rpg")
        ):
            fun_bonus -= 2
        return (fun_bonus, c.rating_pct or 0, c.discount_pct)

    ranked = sorted(cards, key=score, reverse=True)
    picked: list[FeedCard] = []
    sim_strat_count = 0
    for c in ranked:
        g = (c.genre_label or "").lower()
        is_pure_sim = any(k in g for k in ("simulation", "strategy")) and not any(
            k in g for k in ("action", "adventure", "rpg")
        )
        if is_pure_sim and sim_strat_count >= 1:
            continue
        if is_pure_sim:
            sim_strat_count += 1
        picked.append(c)
        if len(picked) >= limit:
            break
    return picked


def compute_free_delete_at(
    posted_at: datetime, ends_timestamps: list[int | None]
) -> datetime:
    base = posted_at + timedelta(days=config.FREE_GAME_DELETE_DAYS)
    valid_ends = [ts for ts in ends_timestamps if ts]
    if not valid_ends:
        return base
    safe = datetime.fromtimestamp(max(valid_ends), tz=timezone.utc) + timedelta(hours=24)
    return max(base, safe)


def _react_button_label(action: str, count: int) -> str:
    _, base = REACT_SPECS.get(action, ("✨", action.title()))
    return f"{base} ({count})" if count > 0 else base


class FeedReactButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"cfeed:(?P<action>claim|play|watch|worth):(?P<key>.+)",
):
    """Persistent live-counter toggle button for Free Games, Deals, Movies, & Series."""

    def __init__(self, action: str, item_key: str, count: int = 0) -> None:
        emoji, _ = REACT_SPECS.get(action, ("✨", action))
        safe_key = item_key[:78]
        super().__init__(
            discord.ui.Button(
                label=_react_button_label(action, count),
                emoji=emoji,
                style=discord.ButtonStyle.secondary,
                custom_id=f"cfeed:{action}:{safe_key}",
            )
        )
        self.action = action
        self.item_key = safe_key

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> FeedReactButton:
        return cls(match.group("action"), match.group("key"))

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        db = getattr(interaction.client, "db", None)
        if not db:
            return
        added, total = db.toggle_community_feed_reaction(
            interaction.guild.id, self.item_key, self.action, interaction.user.id
        )
        self.item.label = _react_button_label(self.action, total)
        self.item.style = (
            discord.ButtonStyle.success if total > 0 else discord.ButtonStyle.secondary
        )
        if interaction.message:
            view = discord.ui.View.from_message(interaction.message)
            for child in view.children:
                if (
                    isinstance(child, discord.ui.Button)
                    and child.custom_id == self.item.custom_id
                ):
                    child.label = self.item.label
                    child.style = self.item.style
            try:
                await interaction.response.edit_message(view=view)
                return
            except discord.HTTPException:
                pass
        verb = "Added" if added else "Removed"
        _, label = REACT_SPECS.get(self.action, ("✨", self.action))
        await interaction.response.send_message(
            f"{verb} your **{label}** ({total} total).", ephemeral=True
        )


def parse_epic_free_games(
    payload: dict, now: datetime | None = None
) -> tuple[list[FeedCard], list[UpcomingFreebie]]:
    """Extract currently active 100%-free full games AND upcoming teasers from Epic UA catalog."""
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
        desc = _first_sentence(item.get("description") or "", title=title, max_chars=165)
        orig_fmt = ""
        if orig_price > 0:
            raw_fmt = price_info.get("fmtPrice", {}).get("originalPrice") or ""
            orig_fmt = _fmt_uah(raw_fmt) if raw_fmt else f"{orig_price // 100}₴"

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


def _extract_ua_streaming(payload: dict) -> list[str]:
    """Prefer Ukrainian streaming providers (UA), falling back gracefully if listed."""
    results = (payload.get("watch/providers") or {}).get("results") or {}
    streaming: list[str] = []
    region_data = results.get("UA") or {}
    for bucket in ("flatrate", "free", "ads", "rent"):
        for p in region_data.get(bucket) or []:
            pname = (p.get("provider_name") or "").strip()
            if pname and pname not in streaming:
                streaming.append(pname)
        if streaming and bucket in ("flatrate", "free"):
            break
    return streaming[:3]


def build_movie_card(
    movie: dict,
    trailer_url: str | None = None,
    *,
    theater: bool = False,
    hidden_gem: bool = False,
) -> FeedCard | None:
    """Build a natural, editorial movie card from TMDB (Hidden Gem / Watch at Home / In Theaters)."""
    movie_id = movie.get("id")
    title = (movie.get("title") or "").strip()
    if not movie_id or not title:
        return None
    if hidden_gem and is_mainstream_franchise(title):
        return None
    rating = float(movie.get("vote_average") or 0)
    votes = int(movie.get("vote_count") or 0)
    min_rating = (
        7.3
        if hidden_gem
        else max(6.8, config.MOVIE_MIN_RATING - 0.2)
        if theater
        else config.MOVIE_MIN_RATING
    )
    min_votes = min(150, config.MOVIE_MIN_VOTES) if theater else config.MOVIE_MIN_VOTES
    if rating < min_rating or votes < min_votes:
        return None

    overview = _first_sentence(movie.get("overview") or "", title=title, max_chars=220)
    if not overview:
        return None

    release_date = (movie.get("release_date") or "").strip()
    year = release_date[:4] if len(release_date) >= 4 else ""
    poster = movie.get("backdrop_path") or movie.get("poster_path")
    image_url = f"{TMDB_IMG_BASE}{poster}" if poster else None
    url = f"https://www.themoviedb.org/movie/{movie_id}"

    tagline = (movie.get("tagline") or "").strip().strip('"“”')
    runtime = movie.get("runtime")
    runtime_min = int(runtime) if isinstance(runtime, (int, float)) and runtime > 0 else None

    genres = movie.get("genres") or []
    gnames = [g.get("name", "") for g in genres if isinstance(g, dict) and g.get("name")]

    director = ""
    crew = (movie.get("credits") or {}).get("crew") or []
    for member in crew:
        if member.get("job") == "Director" and member.get("name"):
            director = member["name"]
            break

    streaming = [] if theater else _extract_ua_streaming(movie)

    if not trailer_url:
        for v in (movie.get("videos") or {}).get("results") or []:
            if v.get("site") == "YouTube" and v.get("type") == "Trailer" and v.get("key"):
                trailer_url = f"https://www.youtube.com/watch?v={v['key']}"
                break

    kind = "theater" if theater else "movie"
    return FeedCard(
        item_key=f"tmdb-{kind}:{movie_id}",
        kind=kind,
        title=f"{title} ({year})" if year else title,
        subtitle="In Theaters" if theater else ("Hidden Gem" if hidden_gem else "Watch at Home"),
        description=overview,
        url=url,
        rating_ten=rating,
        rating_count=votes,
        release_year=year,
        tagline=tagline,
        runtime_min=runtime_min,
        genre_label=" · ".join(gnames[:3]),
        director=director,
        streaming=streaming,
        image_url=image_url,
        color=0xA855F7 if theater else 0xF59E0B,
        tag_name="In Theaters" if theater else "Watch at Home",
        cta_label="Details",
        extra_url=trailer_url,
        extra_label="Trailer" if trailer_url else None,
    )


def build_series_card(show: dict, trailer_url: str | None = None) -> FeedCard | None:
    """Build a short bingeable Mini-Series card (1–2 seasons, ≤24 episodes, ≥7.8 rating, no anime)."""
    show_id = show.get("id")
    title = (show.get("name") or "").strip()
    if not show_id or not title:
        return None
    rating = float(show.get("vote_average") or 0)
    votes = int(show.get("vote_count") or 0)
    if rating < 7.8 or votes < 200:
        return None

    seasons = show.get("number_of_seasons")
    episodes = show.get("number_of_episodes")
    if isinstance(seasons, int) and seasons > 2:
        return None
    if isinstance(episodes, int) and episodes > 24:
        return None

    overview = _first_sentence(show.get("overview") or "", title=title, max_chars=220)
    if not overview:
        return None

    first_air = (show.get("first_air_date") or "").strip()
    year = first_air[:4] if len(first_air) >= 4 else ""
    poster = show.get("backdrop_path") or show.get("poster_path")
    image_url = f"{TMDB_IMG_BASE}{poster}" if poster else None
    url = f"https://www.themoviedb.org/tv/{show_id}"

    tagline = (show.get("tagline") or "").strip().strip('"“”')
    genres = show.get("genres") or []
    gnames = [g.get("name", "") for g in genres if isinstance(g, dict) and g.get("name")]

    ep_bits: list[str] = []
    if isinstance(seasons, int) and seasons > 0:
        ep_bits.append(f"{seasons} season{'s' if seasons != 1 else ''}")
    if isinstance(episodes, int) and episodes > 0:
        ep_bits.append(f"{episodes} eps")
    ep_label = " · ".join(ep_bits)

    streaming = _extract_ua_streaming(show)
    if not trailer_url:
        for v in (show.get("videos") or {}).get("results") or []:
            if v.get("site") == "YouTube" and v.get("type") == "Trailer" and v.get("key"):
                trailer_url = f"https://www.youtube.com/watch?v={v['key']}"
                break

    return FeedCard(
        item_key=f"tmdb-series:{show_id}",
        kind="series",
        title=f"{title} ({year})" if year else title,
        subtitle="Mini-Series",
        description=overview,
        url=url,
        rating_ten=rating,
        rating_count=votes,
        release_year=year,
        tagline=tagline,
        episodes_label=ep_label,
        genre_label=" · ".join(gnames[:3]),
        streaming=streaming,
        image_url=image_url,
        color=0x14B8A6,
        tag_name="Mini-Series",
        cta_label="Details",
        extra_url=trailer_url,
        extra_label="Trailer" if trailer_url else None,
    )


def _store_emoji_str(
    store: str, store_emojis: dict[str, discord.Emoji] | None
) -> tuple[str, discord.Emoji | None]:
    key = (
        "epic"
        if "epic" in (store or "").lower()
        else "steam"
        if "steam" in (store or "").lower()
        else ""
    )
    em = (store_emojis or {}).get(key)
    if em is not None:
        return str(em), em
    return ("🛒" if key == "epic" else "🎮" if key == "steam" else ""), None


def _clean_meta_line(
    card: FeedCard, store_emojis: dict[str, discord.Emoji] | None = None
) -> str:
    em_str, _ = _store_emoji_str(card.store, store_emojis)
    parts: list[str] = []

    if card.kind in ("free", "weekend"):
        if em_str and card.original_price:
            parts.append(f"{em_str} ~~{card.original_price}~~")
        elif em_str:
            parts.append(em_str)
        elif card.original_price:
            parts.append(f"~~{card.original_price}~~")
        if card.kind == "weekend":
            parts.append("**Free Weekend**")
        if card.rating_pct and card.rating_count:
            parts.append(f"★ **{card.rating_pct}%** *({card.rating_count:,})*")
        elif card.rating_pct:
            parts.append(f"★ **{card.rating_pct}%**")
        if card.play_mode:
            parts.append(card.play_mode)
        if card.genre_label:
            parts.append(card.genre_label)
        if card.ends_ts:
            parts.append(f"Ends <t:{card.ends_ts}:R>")
    else:
        price_seg = f"~~{card.original_price}~~ **{card.sale_price}** (-{card.discount_pct}%)"
        parts.append(f"{em_str} {price_seg}".strip())
        if card.rating_pct and card.rating_count:
            parts.append(f"★ **{card.rating_pct}%** *({card.rating_count:,})*")
        elif card.rating_pct:
            parts.append(f"★ **{card.rating_pct}%**")
        if card.play_mode:
            parts.append(card.play_mode)
        if card.genre_label:
            parts.append(card.genre_label)

    return "  ·  ".join(p for p in parts if p)


def _format_media_embed(card: FeedCard) -> discord.Embed:
    lines: list[str] = []
    if card.tagline:
        lines.append(f'*"{card.tagline}"*')
    if card.description:
        lines.append(card.description)

    stat_bits: list[str] = []
    if card.rating_ten:
        stat_bits.append(f"⭐ **{card.rating_ten:.1f}/10**")
    if card.episodes_label:
        stat_bits.append(card.episodes_label)
    else:
        rt = _fmt_runtime(card.runtime_min)
        if rt:
            stat_bits.append(rt)
    if card.genre_label:
        stat_bits.append(card.genre_label)
    if stat_bits:
        lines.append("  ·  ".join(stat_bits))

    extra_bits: list[str] = []
    if card.kind == "theater":
        extra_bits.append("🎟️ **Now in Theaters**")
    elif card.subtitle == "Hidden Gem":
        extra_bits.append("💎 **Hidden Gem**")
    if card.director:
        extra_bits.append(f"Dir. **{card.director}**")
    if card.streaming:
        extra_bits.append("Watch (UA): **" + ", ".join(card.streaming) + "**")
    if extra_bits:
        lines.append("  ·  ".join(extra_bits))

    body = "\n\n".join(lines[:2]) + (
        "\n\n" + "\n".join(lines[2:]) if len(lines) > 2 else ""
    )
    embed = discord.Embed(
        title=card.title,
        description=body,
        url=card.url,
        color=card.color,
    )
    hook = _editorial_hook(card)
    if hook:
        embed.set_author(name=hook)
    if card.image_url:
        embed.set_image(url=card.image_url)
    return embed


def build_single_post(
    card: FeedCard,
    upcoming: list[UpcomingFreebie] | None = None,
    store_emojis: dict[str, discord.Emoji] | None = None,
    include_reacts: bool = True,
) -> tuple[str, str | None, list[discord.Embed], discord.ui.View]:
    """Build a natural, engaging single-item post with only essential buttons."""
    if card.kind in ("movie", "series", "theater"):
        embed = _format_media_embed(card)
    else:
        meta = _clean_meta_line(card, store_emojis)
        blocks = [meta]
        if card.server_note:
            blocks.append(f"⚡ {card.server_note}")
        if card.description:
            blocks.append(card.description)
        embed = discord.Embed(
            title=card.title,
            description="\n\n".join(blocks),
            url=card.url,
            color=card.color,
        )
        if card.image_url:
            embed.set_image(url=card.image_url)

    if card.kind == "free" and upcoming:
        named = [u for u in upcoming if "mystery game" not in u.title.lower()]
        if named:
            embed.set_footer(text=f"Next on Epic: {named[0].title}")

    _, em_obj = _store_emoji_str(card.store, store_emojis)
    view = discord.ui.View(timeout=None)

    if card.kind in ("movie", "series", "theater"):
        if card.extra_url and card.extra_label:
            view.add_item(
                discord.ui.Button(
                    label=card.extra_label, url=card.extra_url, style=discord.ButtonStyle.link
                )
            )
        if include_reacts:
            view.add_item(FeedReactButton("watch", card.item_key))
            view.add_item(FeedReactButton("worth", card.item_key))
    elif card.kind == "free":
        view.add_item(
            discord.ui.Button(
                label="Claim", url=card.url, emoji=em_obj, style=discord.ButtonStyle.link
            )
        )
        if include_reacts:
            view.add_item(FeedReactButton("claim", card.item_key))
            if "Co-op" in card.play_mode or "Multiplayer" in card.play_mode:
                view.add_item(FeedReactButton("play", card.item_key))
    elif card.kind == "weekend":
        view.add_item(
            discord.ui.Button(
                label="Play Free", url=card.url, emoji=em_obj, style=discord.ButtonStyle.link
            )
        )
        if include_reacts:
            view.add_item(FeedReactButton("play", card.item_key))
    else:
        # Deal / Co-op Deal: title is already clickable, keep ONLY essential reaction buttons!
        if include_reacts:
            view.add_item(FeedReactButton("worth", card.item_key))
            if card.kind == "coop" or "Co-op" in card.play_mode or "Multiplayer" in card.play_mode:
                view.add_item(FeedReactButton("play", card.item_key))

    if card.kind in ("deal", "coop"):
        thread_title = f"{card.title} ({card.sale_price} · -{card.discount_pct}%)"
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
    """Clean multi-game showcase: 1 visual card per game (titles are clickable), ONLY essential buttons."""
    if len(cards) == 1:
        return build_single_post(cards[0], upcoming=upcoming, store_emojis=store_emojis)

    now = now or datetime.now(timezone.utc)
    date_lbl = now.strftime("%b %d")
    shown = cards[:5]
    is_free = kind == "free"
    color = 0x22C55E if is_free else 0x38BDF8

    embeds: list[discord.Embed] = []
    for c in shown:
        meta = _clean_meta_line(c, store_emojis)
        desc = f"{meta}\n\n{c.description}" if c.description else meta
        card_embed = discord.Embed(
            title=c.title,
            description=desc,
            url=c.url,
            color=color,
        )
        if c.image_url:
            card_embed.set_image(url=c.image_url)
        embeds.append(card_embed)

    # No redundant per-game link buttons (titles already link to Steam/Epic!) — essential buttons only
    view = discord.ui.View(timeout=None)
    bundle_key = f"bundle:{kind}:{shown[0].item_key}"
    if is_free:
        view.add_item(FeedReactButton("claim", bundle_key))
    else:
        view.add_item(FeedReactButton("worth", bundle_key))
    if any("Co-op" in c.play_mode or "Multiplayer" in c.play_mode for c in shown):
        view.add_item(FeedReactButton("play", bundle_key))

    if is_free:
        if len(shown) == 2 and len(shown[0].title) + len(shown[1].title) <= 60:
            thread_title = f"{shown[0].title} & {shown[1].title}"
        else:
            thread_title = f"Free Games · {date_lbl} ({len(shown)} Games)"
    else:
        thread_title = f"Steam Deals · {date_lbl} ({len(shown)} Picks)"

    return thread_title[:100], None, embeds, view


def build_media_list_post(
    cards: list[FeedCard],
    kind: str,  # "movie" (weekly Watchlist with optional Mini-Series bonus) | "theater" (monthly list)
    now: datetime | None = None,
) -> tuple[str, str | None, list[discord.Embed], discord.ui.View]:
    """Build a clean multi-card Forum post for Weekly Watchlist (4 movies + 1 mini-series) or Monthly In Theaters."""
    if len(cards) == 1:
        return build_single_post(cards[0])

    now = now or datetime.now(timezone.utc)
    shown = cards[:5]
    embeds = [_format_media_embed(c) for c in shown]

    view = discord.ui.View(timeout=None)
    bundle_key = f"bundle:{kind}:{shown[0].item_key}"
    view.add_item(FeedReactButton("watch", bundle_key))
    view.add_item(FeedReactButton("worth", bundle_key))

    if kind == "theater":
        month_lbl = now.strftime("%B")
        thread_title = f"In Theaters · {month_lbl} ({len(shown)} Movies)"
    else:
        date_lbl = now.strftime("%b %d")
        has_series = any(c.kind == "series" for c in shown)
        suffix = "Movies & Series" if has_series else "Movies"
        thread_title = f"Weekend Watchlist · {date_lbl} ({len(shown)} {suffix})"

    return thread_title[:100], None, embeds, view


class MediaRollView(discord.ui.View):
    """Interactive /movie or /series reply with 'Another pick' reroll + persistent reaction buttons."""

    def __init__(self, items: list[FeedCard], idx: int = 0) -> None:
        super().__init__(timeout=600)
        self.items = items
        self.idx = idx
        self._build_items()

    def _build_items(self) -> None:
        self.clear_items()
        card = self.items[self.idx]
        if card.extra_url and card.extra_label:
            self.add_item(
                discord.ui.Button(
                    label=card.extra_label, url=card.extra_url, style=discord.ButtonStyle.link
                )
            )
        self.add_item(FeedReactButton("watch", card.item_key))
        self.add_item(FeedReactButton("worth", card.item_key))
        if len(self.items) > 1:
            reroll = discord.ui.Button(
                label="Another pick",
                emoji="🎲",
                style=discord.ButtonStyle.primary,
                row=1,
            )

            async def on_reroll(inter: discord.Interaction) -> None:
                self.idx = (self.idx + 1) % len(self.items)
                self._build_items()
                await inter.response.edit_message(
                    embed=_format_media_embed(self.items[self.idx]),
                    view=self,
                )

            reroll.callback = on_reroll
            self.add_item(reroll)


class CommunityFeedCog(commands.Cog):
    """Curated Free Games, UAH Steam Deals, Activity-Aware Co-op Deals, Free Weekends, Movies & Mini-Series."""

    feed_group = app_commands.Group(
        name="feed",
        description="Configure the curated Free Games, Deals, Movies & Series feed",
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

    # --- Steam UA metadata + UAH pricing ---

    async def _fetch_steam_meta(self, app_id: str) -> dict:
        """Fetch Steam genres, Co-op/Multiplayer categories, short_description, AND real UAH (cc=ua) prices."""
        http = await self._http()
        try:
            async with http.get(
                STEAM_APPDETAILS_URL,
                params={"appids": app_id, "cc": "ua", "l": "english"},
            ) as resp:
                if resp.status != 200:
                    return {}
                data = await resp.json()
            info = (data.get(str(app_id)) or {}).get("data") or {}
            genres = [
                (g.get("description") or "").strip()
                for g in (info.get("genres") or [])
                if g.get("description")
            ]
            cats = {
                (c.get("description") or "").lower()
                for c in (info.get("categories") or [])
            }
            if any("co-op" in c for c in cats):
                mode = "👥 Co-op"
            elif any("multi-player" in c or "pvp" in c for c in cats):
                mode = "⚔️ Multiplayer"
            elif any("single-player" in c for c in cats):
                mode = "🎮 Solo"
            else:
                mode = ""
            non_indie_genres = [g for g in genres if g.lower() != "indie"]
            po = info.get("price_overview") or {}
            blob = " ".join(
                [
                    info.get("name") or "",
                    info.get("short_description") or "",
                    info.get("about_the_game") or "",
                    " ".join(genres),
                ]
            )
            return {
                "is_indie": any(g.lower() == "indie" for g in genres),
                "is_platformer": bool(_PLATFORMER_RE.search(blob)),
                "genre_label": ", ".join((non_indie_genres or genres)[:2]),
                "play_mode": mode,
                "short_description": info.get("short_description") or "",
                "uah_initial": _fmt_uah(po.get("initial_formatted") or ""),
                "uah_final": _fmt_uah(po.get("final_formatted") or ""),
                "uah_discount": int(po.get("discount_percent") or 0),
                "is_free": bool(info.get("is_free")),
            }
        except Exception:
            return {}

    async def _lookup_steam_info(self, title: str) -> tuple[str | None, int, int, str] | None:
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

    async def _enrich_game_card(self, card: FeedCard) -> dict:
        if not card.steam_app_id:
            return {}
        meta = await self._fetch_steam_meta(card.steam_app_id)
        if meta.get("play_mode"):
            card.play_mode = meta["play_mode"]
        if meta.get("genre_label"):
            card.genre_label = meta["genre_label"]
        if not card.description and meta.get("short_description"):
            card.description = _first_sentence(
                meta["short_description"], title=card.title, max_chars=160
            )
        # Apply real Ukrainian UAH (₴) pricing from Steam UA!
        if card.store == "Steam":
            if meta.get("uah_initial"):
                card.original_price = meta["uah_initial"]
            elif meta.get("uah_final") and card.kind in ("free", "weekend"):
                card.original_price = meta["uah_final"]
            if card.kind in ("deal", "coop") and meta.get("uah_final"):
                card.sale_price = meta["uah_final"]
            if card.kind in ("deal", "coop") and meta.get("uah_discount"):
                card.discount_pct = meta["uah_discount"]
        return meta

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

                min_pct = 65 if holiday else 75
                if cnt >= 100 and pct < min_pct:
                    continue

                meta = await self._enrich_game_card(card)
                if not holiday:
                    if cnt < config.STEAM_FREE_MIN_REVIEWS and card.original_cents < 2499:
                        continue
                    if (
                        meta.get("is_indie")
                        and cnt < config.INDIE_EXCEPTION_MIN_REVIEWS
                    ):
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
                    "pageSize": "35",
                },
            ) as resp:
                if resp.status == 200:
                    raw.extend(await resp.json())
        except Exception as exc:
            log.warning("CheapShark Steam deals fetch failed: %s", exc)

        holiday = is_holiday_season()
        free_cards, deal_cards = filter_steam_deals(raw, holiday=holiday)

        kept_free: list[FeedCard] = []
        for c in free_cards:
            meta = await self._enrich_game_card(c)
            if (
                not holiday
                and meta.get("is_indie")
                and (c.rating_count or 0) < config.INDIE_EXCEPTION_MIN_REVIEWS
            ):
                continue
            kept_free.append(c)

        top_deals: list[FeedCard] = []
        for c in deal_cards[:18]:
            meta = await self._enrich_game_card(c)
            if meta.get("is_platformer") or _PLATFORMER_RE.search(c.title):
                continue
            top_deals.append(c)

        return kept_free, _diversify_deals(top_deals, limit=8)

    async def fetch_activity_aware_coop_deals(
        self, guild: discord.Guild
    ) -> list[FeedCard]:
        """Find standout Steam Co-op/Multiplayer deals in UAH where 0–2 server members have played it."""
        _, deals = await self.fetch_steam_curated()
        picks: list[FeedCard] = []
        for c in deals:
            if "Co-op" not in c.play_mode and "Multiplayer" not in c.play_mode:
                continue
            player_ids = self.bot.db.list_guild_players_for_game(guild.id, c.title)
            if len(player_ids) >= 3:
                # Server already owns/plays this game — skip!
                continue
            coop_card = FeedCard(
                item_key=f"coop-deal:{c.steam_app_id}:{c.sale_price}",
                kind="coop",
                title=c.title,
                subtitle="Co-op Deal",
                description=c.description,
                url=c.url,
                store="Steam",
                steam_app_id=c.steam_app_id,
                original_price=c.original_price,
                sale_price=c.sale_price,
                discount_pct=c.discount_pct,
                rating_pct=c.rating_pct,
                rating_count=c.rating_count,
                rating_text=c.rating_text,
                image_url=c.image_url,
                color=0xEAB308,
                tag_name="Co-op Deal",
                play_mode=c.play_mode,
                genre_label=c.genre_label,
                cta_label="View",
            )
            if len(player_ids) == 0:
                coop_card.server_note = "Nobody on the server has played this yet — fresh squad pick!"
            else:
                names = []
                for uid in player_ids[:2]:
                    m = guild.get_member(uid)
                    names.append(m.display_name if m else "1 friend")
                who = " & ".join(names)
                coop_card.server_note = f"Only **{who}** played this — grab it and squad up!"
            picks.append(coop_card)
        return picks

    async def fetch_steam_free_weekends(self) -> list[FeedCard]:
        """Detect active Steam Free Weekends from Steam's featured spotlights (UA store)."""
        http = await self._http()
        try:
            async with http.get(STEAM_FEATURED_URL) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json()
        except Exception as exc:
            log.warning("Steam featured fetch failed: %s", exc)
            return []

        cards: list[FeedCard] = []
        seen: set[str] = set()
        for bucket in data.values():
            if not isinstance(bucket, dict):
                continue
            for item in bucket.get("items") or []:
                if not isinstance(item, dict):
                    continue
                name = (item.get("name") or "").strip()
                body = (item.get("body") or "").lower()
                header = (item.get("header_image") or "").strip()
                url = (item.get("url") or "").strip()
                if "free weekend" not in body and "play for free" not in body and "free to play until" not in body:
                    continue
                m = re.search(r"/app/(\d+)", url)
                app_id = m.group(1) if m else str(item.get("id") or "")
                if not app_id or app_id in seen or not name:
                    continue
                seen.add(app_id)
                card = FeedCard(
                    item_key=f"steam-weekend:{app_id}:{datetime.now(timezone.utc).strftime('%Y-%W')}",
                    kind="weekend",
                    title=name,
                    subtitle="Steam Free Weekend",
                    description="",
                    url=f"https://store.steampowered.com/app/{app_id}/",
                    store="Steam",
                    steam_app_id=app_id,
                    image_url=header or f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{app_id}/header.jpg",
                    color=0x06B6D4,
                    tag_name="Free Weekend",
                    cta_label="Play Free",
                )
                await self._enrich_game_card(card)
                cards.append(card)
        return cards

    # --- TMDB Movies (Hidden Gems / Vibes / Like / In Theaters) & Mini-Series ---

    def _tmdb_auth(self) -> tuple[dict[str, str], dict[str, str]] | None:
        if config.TMDB_READ_TOKEN:
            return {"Authorization": f"Bearer {config.TMDB_READ_TOKEN}"}, {}
        if config.TMDB_API_KEY:
            return {}, {"api_key": config.TMDB_API_KEY}
        return None

    async def _fetch_tmdb_details(self, media_type: str, item_id: int) -> dict | None:
        auth = self._tmdb_auth()
        if not auth:
            return None
        headers, base_params = auth
        http = await self._http()
        try:
            async with http.get(
                f"{TMDB_API_BASE}/{media_type}/{item_id}",
                params={
                    **base_params,
                    "language": "en-US",
                    "append_to_response": "videos,credits,watch/providers",
                },
                headers=headers,
            ) as resp:
                if resp.status != 200:
                    return None
                return await resp.json()
        except Exception:
            return None

    async def fetch_movies_like(self, query: str, limit: int = 10) -> tuple[str | None, list[FeedCard]]:
        """Find high-rated similar movies via TMDB search + /recommendations."""
        auth = self._tmdb_auth()
        if not auth:
            return None, []
        headers, base_params = auth
        http = await self._http()
        try:
            async with http.get(
                f"{TMDB_API_BASE}/search/movie",
                params={**base_params, "language": "en-US", "query": query, "include_adult": "false"},
                headers=headers,
            ) as resp:
                if resp.status != 200:
                    return None, []
                sdata = await resp.json()
            hits = sdata.get("results") or []
            if not hits:
                return None, []
            seed = hits[0]
            seed_id = int(seed["id"])
            seed_title = (seed.get("title") or query).strip()
            async with http.get(
                f"{TMDB_API_BASE}/movie/{seed_id}/recommendations",
                params={**base_params, "language": "en-US", "page": "1"},
                headers=headers,
            ) as resp:
                if resp.status != 200:
                    return seed_title, []
                rdata = await resp.json()
        except Exception as exc:
            log.warning("TMDB recommendations failed for %s: %s", query, exc)
            return None, []

        cards: list[FeedCard] = []
        for m in (rdata.get("results") or [])[: limit + 6]:
            if len(cards) >= limit:
                break
            mid = m.get("id")
            full = await self._fetch_tmdb_details("movie", int(mid)) if mid else None
            card = build_movie_card(full or m, hidden_gem=False)
            if card:
                cards.append(card)
        return seed_title, cards

    async def fetch_curated_movies(
        self,
        genre_id: int | None = None,
        limit: int = 8,
        *,
        vibe: str = "gem",
    ) -> list[FeedCard]:
        """Fetch curated movies by vibe: gem | classic | mindbender | recent | theater | blockbuster."""
        auth = self._tmdb_auth()
        if not auth:
            return []
        headers, base_params = auth
        http = await self._http()
        now = datetime.now(timezone.utc)
        is_theater = vibe == "theater"
        is_gem = vibe in ("gem", "classic", "mindbender")

        page = str(random.randint(1, 2)) if is_gem else "1"
        params: dict[str, str] = {
            **base_params,
            "language": "en-US",
            "include_adult": "false",
            # Exclude Animation (16), Documentary (99), Music/Concerts (10402), TV Movie (10770) unless explicitly asked
            "without_genres": "16,99,10402,10770",
            "with_runtime.gte": "85",
            "page": page,
        }
        if genre_id:
            params["with_genres"] = str(genre_id)
            if genre_id in (16, 99):
                params["without_genres"] = "10402,10770"

        if vibe == "theater":
            if not genre_id:
                params["without_genres"] = "16,99,10402,10770,10751,18"
            params.update({
                "region": "UA",
                "sort_by": "popularity.desc",
                "with_release_type": "3",
                "primary_release_date.gte": (now - timedelta(days=90)).strftime("%Y-%m-%d"),
                "primary_release_date.lte": now.strftime("%Y-%m-%d"),
                "vote_count.gte": "120",
                "vote_average.gte": "6.8",
            })
        elif vibe == "gem":
            # Fun, interesting, hangout-worthy picks: Comedy, Action, Adventure, Mystery, Sci-Fi, Crime, Rom-Com
            # Explicitly excludes Drama (18), Kids/Family (10751), Docs (99), Animation (16) unless searched!
            if not genre_id:
                params["without_genres"] = "16,99,10402,10770,10751,18"
                if now.month == 10 and random.random() < 0.35:
                    params["with_genres"] = "27|53|9648"
                else:
                    # Strong Comedy priority + fun Action/Adventure/Mystery/Sci-Fi/Crime
                    params["with_genres"] = "35" if random.random() < 0.65 else "35|28|12|9648|878|80|53"
            params.update({
                "sort_by": "popularity.desc",
                "with_original_language": "en",
                "primary_release_date.gte": "2016-01-01",
                "primary_release_date.lte": (now - timedelta(days=30)).strftime("%Y-%m-%d"),
                "vote_count.gte": "350",
                "vote_count.lte": "14000",
                "vote_average.gte": "7.2",
            })
        elif vibe == "classic":
            # Forgotten greats (1992–2015, ≥7.6, 800–7500 votes)
            params.update({
                "sort_by": "popularity.desc",
                "with_original_language": "en",
                "primary_release_date.gte": "1992-01-01",
                "primary_release_date.lte": "2015-12-31",
                "vote_count.gte": "800",
                "vote_count.lte": "7500",
                "vote_average.gte": "7.6",
            })
        elif vibe == "mindbender":
            params.update({
                "sort_by": "popularity.desc",
                "with_original_language": "en",
                "with_genres": str(genre_id or "9648|53|878"),
                "primary_release_date.gte": "2000-01-01",
                "vote_count.gte": "500",
                "vote_count.lte": "9000",
                "vote_average.gte": "7.4",
            })
        elif vibe == "recent":
            params.update({
                "sort_by": "popularity.desc",
                "primary_release_date.gte": (now - timedelta(days=365)).strftime("%Y-%m-%d"),
                "primary_release_date.lte": (now - timedelta(days=45)).strftime("%Y-%m-%d"),
                "vote_count.gte": "300",
                "vote_average.gte": "7.2",
            })
        else:  # blockbuster
            params.update({
                "sort_by": "popularity.desc",
                "vote_count.gte": "3000",
                "vote_average.gte": "7.2",
            })

        try:
            async with http.get(
                f"{TMDB_API_BASE}/discover/movie", params=params, headers=headers
            ) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json()
            # If random page > 1 was past total_pages, fall back cleanly to page 1
            if not (data.get("results") or []) and params.get("page") != "1":
                params["page"] = "1"
                async with http.get(
                    f"{TMDB_API_BASE}/discover/movie", params=params, headers=headers
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json()
        except Exception as exc:
            log.warning("TMDB discover (%s) failed: %s", vibe, exc)
            return []

        results = list(data.get("results") or [])
        if is_gem:
            random.shuffle(results)
        cards: list[FeedCard] = []
        for m in results[: limit + 6]:
            if len(cards) >= limit:
                break
            mid = m.get("id")
            full = await self._fetch_tmdb_details("movie", int(mid)) if mid else None
            card = build_movie_card(full or m, theater=is_theater, hidden_gem=is_gem)
            if card:
                cards.append(card)
        return cards

    async def fetch_curated_series(
        self, genre_id: int | None = None, limit: int = 8
    ) -> list[FeedCard]:
        """Fetch tight, bingeable 1–2 season Mini-Series (≥7.8 rating, no anime)."""
        auth = self._tmdb_auth()
        if not auth:
            return []
        headers, base_params = auth
        http = await self._http()
        params: dict[str, str] = {
            **base_params,
            "language": "en-US",
            "with_original_language": "en",
            "sort_by": "popularity.desc",
            # Exclude Drama (18), Family (10751), anime, docs, kids, news, reality, soap, talk unless explicitly searched
            "without_genres": "16,99,10751,10762,10763,10764,10766,10767" if genre_id == 18 else "18,16,99,10751,10762,10763,10764,10766,10767",
            "vote_count.gte": "300",
            "vote_average.gte": "7.7",
            "first_air_date.gte": "2016-01-01",
            "page": str(random.randint(1, 2)),
        }
        if genre_id:
            params["with_genres"] = str(genre_id)
        else:
            params["with_genres"] = "35|9648|80|10765|10759"
        try:
            async with http.get(
                f"{TMDB_API_BASE}/discover/tv", params=params, headers=headers
            ) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json()
            if not (data.get("results") or []) and params.get("page") != "1":
                params["page"] = "1"
                async with http.get(
                    f"{TMDB_API_BASE}/discover/tv", params=params, headers=headers
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json()
        except Exception as exc:
            log.warning("TMDB discover tv failed: %s", exc)
            return []

        results = list(data.get("results") or [])
        random.shuffle(results)
        cards: list[FeedCard] = []
        for s in results:
            if len(cards) >= limit:
                break
            sid = s.get("id")
            full = await self._fetch_tmdb_details("tv", int(sid)) if sid else None
            card = build_series_card(full or s)
            if card:
                cards.append(card)
        return cards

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
        row = self.bot.db.get_community_feed_post(guild.id, item_key)
        if not row:
            return False
        if row.get("deleted_at"):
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
        self,
        guild_id: int,
        channel_id: int,
        only_kind: str = "all",
        *,
        manual: bool = False,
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

        # 1) Free Games (Epic + Steam in UAH) — auto-deletes after 15d (never while claimable)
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

        # 2) Standout Steam Deals (auto: Saturday weekend drop, manual: anytime)
        if only_kind in ("all", "deals"):
            recent_deals = db.count_community_feed_recent(guild_id, "deal", hours=6 * 24)
            if manual or only_kind == "deals" or (is_weekend_deals_window(now) and recent_deals == 0):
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

        # 3) Activity-Aware Co-op Deal Spotlight (auto: Saturday weekend drop, manual: anytime)
        if only_kind in ("all", "coop"):
            recent_coop = db.count_community_feed_recent(guild_id, "coop", hours=6 * 24)
            if manual or only_kind == "coop" or (is_weekend_deals_window(now) and recent_coop == 0):
                coop_picks = await self.fetch_activity_aware_coop_deals(guild)
                for card in coop_picks:
                    if await self._is_already_live(guild, channel, card.item_key):
                        continue
                    title, content, embeds, view = build_single_post(card, store_emojis=emojis)
                    ok, tid = await self._send_showcase(
                        channel, "coop", title, content, embeds, view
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

        # 4) Steam Free Weekends (instant whenever active)
        if only_kind in ("all", "weekend"):
            weekends = await self.fetch_steam_free_weekends()
            for card in weekends:
                if await self._is_already_live(guild, channel, card.item_key):
                    continue
                title, content, embeds, view = build_single_post(card, store_emojis=emojis)
                ok, tid = await self._send_showcase(
                    channel, "weekend", title, content, embeds, view
                )
                if ok:
                    del_at = (now + timedelta(days=5)).isoformat()
                    db.mark_community_feed_posted(
                        guild_id,
                        card.item_key,
                        card.kind,
                        card.title,
                        thread_id=tid,
                        channel_id=channel.id,
                        delete_after_at=del_at,
                    )
                    posted += 1

        # 5) Weekly Watchlist: 1 bundled post of 4 fun Movies + 1 bonus Mini-Series (zero feed flooding!)
        if only_kind in ("all", "movies") and self._tmdb_auth():
            allow_auto = is_movie_night_window(now)
            recent_movies = db.count_community_feed_recent(guild_id, "movie", hours=6 * 24)
            if manual or only_kind == "movies" or (allow_auto and recent_movies == 0):
                movies = await self.fetch_curated_movies(limit=12, vibe="gem")
                fresh_movies: list[FeedCard] = []
                for card in movies:
                    if not await self._is_already_live(guild, channel, card.item_key):
                        fresh_movies.append(card)
                    if len(fresh_movies) >= 4:
                        break
                # Include 1 fun Mini-Series right inside the weekly watchlist
                shows = await self.fetch_curated_series(limit=8)
                bonus_series: list[FeedCard] = []
                for s in shows:
                    if not await self._is_already_live(guild, channel, s.item_key):
                        bonus_series.append(s)
                        break
                bundle = fresh_movies + bonus_series
                if bundle:
                    title, content, embeds, view = build_media_list_post(
                        bundle, kind="movie", now=now
                    )
                    ok, tid = await self._send_showcase(
                        channel, "movie", title, content, embeds, view
                    )
                    if ok:
                        for card in bundle:
                            db.mark_community_feed_posted(
                                guild_id,
                                card.item_key,
                                card.kind,
                                card.title,
                                thread_id=tid,
                                channel_id=channel.id,
                            )
                        posted += len(bundle)

        # 6) Monthly In Theaters List: up to 5 cool new theatrical movies in ONE post (once per 30 days)
        if only_kind in ("all", "theater") and self._tmdb_auth():
            allow_auto = is_movie_night_window(now)
            recent_theater = db.count_community_feed_recent(
                guild_id, "theater", hours=28 * 24
            )
            if manual or only_kind == "theater" or (allow_auto and recent_theater == 0):
                theater_movies = await self.fetch_curated_movies(limit=12, vibe="theater")
                fresh_theater: list[FeedCard] = []
                for card in theater_movies:
                    if not await self._is_already_live(guild, channel, card.item_key):
                        fresh_theater.append(card)
                    if len(fresh_theater) >= 5:
                        break
                if fresh_theater:
                    title, content, embeds, view = build_media_list_post(
                        fresh_theater, kind="theater", now=now
                    )
                    ok, tid = await self._send_showcase(
                        channel, "theater", title, content, embeds, view
                    )
                    if ok:
                        for card in fresh_theater:
                            db.mark_community_feed_posted(
                                guild_id,
                                card.item_key,
                                card.kind,
                                card.title,
                                thread_id=tid,
                                channel_id=channel.id,
                            )
                        posted += len(fresh_theater)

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
        """Delete expired Free Game & Free Weekend posts (persisted across restarts)."""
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
                deleted = True
            except Exception as exc:
                log.warning("Error cleaning up expired feed post %s: %s", tid, exc)
            if deleted:
                self.bot.db.mark_community_feed_thread_deleted(guild_id, tid, now_iso)

    # --- Slash Commands ---

    @feed_group.command(
        name="channel",
        description="Set the forum or text channel for curated free games, deals, movies & series",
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
        await interaction.response.send_message(
            f"Curated feed channel set to {channel.mention} (UAH ₴ pricing, UA streaming).",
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
        tmdb_txt = "Configured (UA region)" if self._tmdb_auth() else "Missing `TMDB_API_KEY` / `TMDB_READ_TOKEN`"
        season_txt = (
            "Holiday Season (indie filter relaxed)"
            if is_holiday_season()
            else "Normal (strict anti-indie filter active)"
        )
        await interaction.response.send_message(
            f"**Community Feed Status**\n"
            f"- Channel: {ch_txt}\n"
            f"- Pricing & Streaming: **Ukraine (UAH ₴ / UA)**\n"
            f"- Filter mode: **{season_txt}**\n"
            f"- Auto-delete freebies: **{config.FREE_GAME_DELETE_DAYS} days** (never while still in shop)\n"
            f"- Movies & Mini-Series (TMDB): {tmdb_txt}",
            ephemeral=True,
        )

    @feed_group.command(name="now", description="Immediately check and post any new curated picks")
    @app_commands.choices(
        kind=[
            app_commands.Choice(name="All categories", value="all"),
            app_commands.Choice(name="Free Games (Epic + Steam)", value="free"),
            app_commands.Choice(name="Steam Deals (UAH)", value="deals"),
            app_commands.Choice(name="Co-op Deal Spotlight", value="coop"),
            app_commands.Choice(name="Steam Free Weekend", value="weekend"),
            app_commands.Choice(name="Hidden Gem Movie", value="movies"),
            app_commands.Choice(name="Mini-Series Pick", value="series"),
            app_commands.Choice(name="In Theaters Movie", value="theater"),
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
        count = await self.run_feed_for_guild(
            interaction.guild.id, ch_id, only_kind=kind, manual=True
        )
        await interaction.followup.send(
            f"Posted **{count}** new curated item(s) to <#{ch_id}>."
            if count
            else "No new items cleared the quality bar right now (or they were already posted).",
            ephemeral=True,
        )

    @app_commands.command(
        name="deals",
        description="Show curated Free Games & standout Steam Deals in UAH right now",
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
        name="movie",
        description="Find a hidden gem, forgotten classic, theater release, or movie like one you loved",
    )
    @app_commands.describe(
        vibe="Pick a vibe (defaults to Hidden Gems you probably haven't seen)",
        genre="Optional genre filter",
        like="Optional: type a movie you loved (e.g. 'Interstellar' or 'Parasite')",
    )
    @app_commands.choices(
        vibe=[
            app_commands.Choice(name="💎 Hidden Gem (underrated)", value="gem"),
            app_commands.Choice(name="🕰️ Forgotten Classic (1992–2015)", value="classic"),
            app_commands.Choice(name="🧠 Mind-Bender / Thriller", value="mindbender"),
            app_commands.Choice(name="🔥 Recent Release", value="recent"),
            app_commands.Choice(name="🎟️ In Theaters Now", value="theater"),
            app_commands.Choice(name="💥 Popcorn / Blockbuster", value="blockbuster"),
        ],
        genre=[app_commands.Choice(name=k.title(), value=k) for k in TMDB_GENRES],
    )
    async def movie_cmd(
        self,
        interaction: discord.Interaction,
        vibe: str = "gem",
        genre: str | None = None,
        like: str | None = None,
    ) -> None:
        if not self._tmdb_auth():
            await interaction.response.send_message(
                "Movie recommendations need `TMDB_API_KEY` or `TMDB_READ_TOKEN` set in `.env`.",
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        header: str | None = None
        if like and like.strip():
            seed_title, movies = await self.fetch_movies_like(like.strip(), limit=12)
            if not movies:
                await interaction.followup.send(
                    f"Couldn't find high-rated recommendations similar to **{like.strip()}**."
                )
                return
            header = f"🎬 Because you liked **{seed_title}**:"
        else:
            genre_id = TMDB_GENRES.get(genre) if genre else None
            movies = await self.fetch_curated_movies(
                genre_id=genre_id, limit=12, vibe=vibe
            )
            if not movies:
                await interaction.followup.send(
                    "Couldn't find a movie matching that filter right now."
                )
                return
            random.shuffle(movies)
        view = MediaRollView(movies, idx=0)
        await interaction.followup.send(
            content=header, embed=_format_media_embed(movies[0]), view=view
        )

    @app_commands.command(
        name="series",
        description="Get a high-rated short bingeable Mini-Series recommendation (1–2 seasons)",
    )
    @app_commands.choices(
        genre=[app_commands.Choice(name=k.title(), value=k) for k in TMDB_TV_GENRES]
    )
    async def series_cmd(
        self, interaction: discord.Interaction, genre: str | None = None
    ) -> None:
        if not self._tmdb_auth():
            await interaction.response.send_message(
                "Mini-Series recommendations need `TMDB_API_KEY` or `TMDB_READ_TOKEN` set in `.env`.",
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        genre_id = TMDB_TV_GENRES.get(genre) if genre else None
        shows = await self.fetch_curated_series(genre_id=genre_id, limit=12)
        if not shows:
            await interaction.followup.send(
                "Couldn't find a short high-rated mini-series matching that filter right now."
            )
            return
        random.shuffle(shows)
        view = MediaRollView(shows, idx=0)
        await interaction.followup.send(embed=_format_media_embed(shows[0]), view=view)
