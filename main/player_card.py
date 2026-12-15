"""Collect data for one verified, visible Riot account for either card entry point."""
import asyncio
import logging
import time

import aiohttp

from card_generator import render_card
from database import get_db
from riot_api import CHAMPION_ID_TO_NAME, DDRAGON_BASE

logger = logging.getLogger(__name__)


def visible_account(discord_id):
    db = get_db()
    user = db.get_user_by_discord_id(discord_id)
    if not user:
        return None
    # The database sorts the primary account first, then by creation time.
    return next((a for a in db.get_visible_user_accounts(user["id"])
                 if a.get("verified") and a.get("show_in_profile", True)), None)


def recent_stats(matches, puuid):
    results = []
    kills = deaths = assists = damage = cs = seconds = 0
    for match in matches:
        info = (match or {}).get("info") or {}
        player = next((p for p in info.get("participants", []) if p.get("puuid") == puuid), None)
        if not player or not isinstance(player.get("win"), bool):
            results.append(None)
            continue
        results.append(player["win"])
        kills += player.get("kills", 0)
        deaths += player.get("deaths", 0)
        assists += player.get("assists", 0)
        damage += player.get("totalDamageDealtToChampions", 0)
        duration = info.get("gameDuration") or 0
        if duration > 0:
            seconds += duration / 1000 if duration > 10000 else duration
            cs += player.get("totalMinionsKilled", 0) + player.get("neutralMinionsKilled", 0)
    played = len(results) - results.count(None)
    if not played:
        return None
    return {
        "results": results,
        "kda": f"{(kills + assists) / deaths:.2f}" if deaths else "Perfect",
        "cs": f"{cs * 60 / seconds:.1f}" if seconds else "—",
        "damage": f"{damage / played:,.0f}",
    }


async def optional(request, timeout=7):
    """Keep the other sections usable if one endpoint fails."""
    try:
        return await asyncio.wait_for(request, timeout)
    except (TimeoutError, aiohttp.ClientError):
        return None
    except Exception:
        logger.exception("Could not load a player card section")
        return None


_cdn_base = DDRAGON_BASE
_refresh_at = 0.0


async def icon_base(session):
    """Refresh the Data Dragon version every six hours, retaining the last good one."""
    global _cdn_base, _refresh_at
    if time.monotonic() >= _refresh_at:
        _refresh_at = time.monotonic() + 60
        try:
            async with session.get("https://ddragon.leagueoflegends.com/api/versions.json") as response:
                if response.status == 200:
                    versions = await response.json(content_type=None)
                    if versions and isinstance(versions, list) and isinstance(versions[0], str):
                        _cdn_base = f"https://ddragon.leagueoflegends.com/cdn/{versions[0]}"
                        _refresh_at = time.monotonic() + 6 * 3600
        except (aiohttp.ClientError, TimeoutError, ValueError):
            pass
    return _cdn_base


async def avatar_bytes(icon_id):
    if icon_id is None:
        return None
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as session:
        base = await icon_base(session)
        url = f"{base}/img/profileicon/{int(icon_id)}.png"
        async with session.get(url) as response:
            if response.status == 200 and response.content_type.startswith("image/"):
                return await response.read()
    return None


async def build_card(api, account):
    puuid, region = account["puuid"], account["region"]
    summoner, ranks, mastery, ids = await asyncio.gather(
        optional(api.get_summoner_by_puuid(puuid, region)),
        optional(api.get_ranked_stats_by_puuid(puuid, region)),
        optional(api.get_champion_mastery(puuid, region, count=3)),
        optional(api.get_match_history(puuid, region, count=10)),
    )
    summoner = summoner or {}
    account = {**account, "summoner_level": summoner.get("summonerLevel", account.get("summoner_level"))}
    icon_id = summoner.get("profileIconId", account.get("profile_icon_id"))
    champions = [
        {"name": CHAMPION_ID_TO_NAME.get(m["championId"], f"Champion {m['championId']}"),
         "level": m.get("championLevel", 0), "score": m.get("championPoints", 0)}
        for m in sorted(mastery or [], key=lambda entry: entry.get("championPoints", 0), reverse=True)
        if m.get("championId")
    ][:3]

    # Cap parallel match requests and retain Riot's newest-first order.
    slots = asyncio.Semaphore(3)

    async def detail(match_id):
        async with slots:
            return await optional(api.get_match_details(match_id, region), timeout=5)

    avatar, *matches = await asyncio.gather(
        optional(avatar_bytes(icon_id)), *(detail(mid) for mid in (ids or [])[:10])
    )
    stats = recent_stats(matches, puuid)
    return await asyncio.to_thread(render_card, account, ranks, champions, stats, avatar)
