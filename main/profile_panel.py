"""Data and Discord embeds for the interactive League profile."""
import asyncio
from collections import Counter, defaultdict
from datetime import datetime, timezone
from itertools import zip_longest

import aiohttp
import discord

from card_generator import TIERS, ranked_record, render_form
from emoji_dict import get_champion_emoji, get_rank_emoji
from player_card import icon_base, optional
from riot_api import CHAMPION_ID_TO_NAME

QUEUES = {
    "all": "All queues", "soloq": "Solo / Duo", "flex": "Flex",
    "normals": "Normals", "aram": "ARAM", "other": "Other modes",
}
QUEUE_IDS = {420: "soloq", 440: "flex", 400: "normals", 430: "normals",
             490: "normals", 450: "aram"}
PAGE_SIZE = 5
BATCH_SIZE = 20
MAX_MATCHES = 80


def tag(account):
    name = discord.utils.escape_markdown(account["riot_id_game_name"])
    return f"{name}#{account['riot_id_tagline']}"


def rank_line(rank):
    if not rank:
        return "No rank data"
    tier = rank["tier"]
    division = "" if tier in ("MASTER", "GRANDMASTER", "CHALLENGER") else " " + rank.get("rank", "")
    wins, losses, _, wr = ranked_record(rank)
    return (f"{get_rank_emoji(tier)} **{tier.title()}{division}** · {rank.get('leaguePoints', 0)} LP"
            f"\n{wins}W / {losses}L · {wr}")


def match_row(match, account):
    info = (match or {}).get("info") or {}
    player = next((p for p in info.get("participants", []) if p.get("puuid") == account["puuid"]), None)
    if not player or not isinstance(player.get("win"), bool):
        return None
    duration = info.get("gameDuration") or 0
    if duration > 10000:
        duration /= 1000
    queue = QUEUE_IDS.get(info.get("queueId"), "other")
    return dict(match=match, player=player, puuid=account["puuid"], account=account,
                timestamp=info.get("gameCreation") or 0, queue=queue, seconds=int(duration))


def score(rows):
    if not rows:
        return "No games"
    wins = sum(r["player"]["win"] for r in rows)
    return f"{wins}W / {len(rows)-wins}L · **{wins/len(rows):.1%} WR**"


def kda(player):
    return " / ".join(str(player.get(key, 0)) for key in ("kills", "deaths", "assists"))


def champion(player):
    name = player.get("championName") or CHAMPION_ID_TO_NAME.get(player.get("championId"), "Unknown")
    return f"{get_champion_emoji(name)} {name}".strip()


def metrics(rows):
    totals = Counter()
    for row in rows:
        p = row["player"]
        for key in ("kills", "deaths", "assists", "totalDamageDealtToChampions", "visionScore",
                    "goldEarned", "magicDamageDealtToChampions", "physicalDamageDealtToChampions",
                    "trueDamageDealtToChampions", "damageDealtToObjectives", "turretKills",
                    "dragonKills", "baronKills", "pentaKills", "quadraKills"):
            totals[key] += p.get(key, 0)
        if row["seconds"]:
            totals["seconds"] += row["seconds"]
            totals["cs"] += p.get("totalMinionsKilled", 0) + p.get("neutralMinionsKilled", 0)
        totals["team_kills"] += sum(
            other.get("kills", 0) for other in row["match"]["info"]["participants"]
            if other.get("teamId") == p.get("teamId")
        )
    involved = totals["kills"] + totals["assists"]
    totals["kda"] = f"{involved/totals['deaths']:.2f}" if totals["deaths"] else "Perfect"
    totals["kp"] = f"{involved/totals['team_kills']:.0%}" if totals["team_kills"] else "—"
    totals["csm"] = f"{60*totals['cs']/totals['seconds']:.1f}" if totals["seconds"] else "—"
    return totals


class ProfileData:
    """Hold only visible, verified accounts and this panel's match sample."""

    def __init__(self, accounts):
        self.accounts = accounts
        self.main = accounts[0]
        self.ranks = {}
        self.mastery = []
        self.rows = []
        self.pending = []
        self.missing = 0
        self.active_game = None
        self.icon = None
        self.level = self.main.get("summoner_level")

    async def load(self, api):
        slots = asyncio.Semaphore(4)

        async def fetch(method, account, **kwargs):
            async with slots:
                return await optional(method(account["puuid"], account["region"], **kwargs))

        async def details(account):
            return await asyncio.gather(
                fetch(api.get_ranked_stats_by_puuid, account),
                fetch(api.get_champion_mastery, account, count=200),
                fetch(api.get_match_history, account, count=MAX_MATCHES),
                fetch(api.get_active_game, account),
            )

        summoner, *profiles = await asyncio.gather(
            fetch(api.get_summoner_by_puuid, self.main), *(details(a) for a in self.accounts)
        )
        self.level = (summoner or {}).get("summonerLevel") or self.level
        icon_id = (summoner or {}).get("profileIconId", self.main.get("profile_icon_id"))
        if icon_id is not None:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2)) as session:
                self.icon = f"{await icon_base(session)}/img/profileicon/{int(icon_id)}.png"

        mastery = defaultdict(lambda: {"points": 0, "level": 0})
        histories = []
        for account, (ranks, champions, ids, game) in zip(self.accounts, profiles):
            self.ranks[account["puuid"]] = {r["queueType"]: r for r in ranks or [] if r.get("queueType")}
            if game and not self.active_game:
                self.active_game = {"account": account, "game": game}
            for entry in champions or []:
                item = mastery[entry["championId"]]
                item["points"] += entry.get("championPoints", 0)
                item["level"] = max(item["level"], entry.get("championLevel", 0))
            histories.append([(mid, account) for mid in ids or []])
        self.mastery = sorted(mastery.items(), key=lambda item: item[1]["points"], reverse=True)
        # Interleave histories so a large primary account cannot crowd out the others.
        self.pending = [pair for group in zip_longest(*histories) for pair in group if pair][:MAX_MATCHES]

    async def more(self, api):
        batch = self.pending[:BATCH_SIZE]
        slots = asyncio.Semaphore(3)

        async def fetch(mid, account):
            async with slots:
                match = await optional(api.get_match_details(mid, account["region"]), timeout=5)
                return match_row(match, account)

        results = await asyncio.gather(*(fetch(*pair) for pair in batch))
        self.pending = self.pending[len(batch):]
        self.missing += results.count(None)
        self.rows.extend(row for row in results if row)
        self.rows.sort(key=lambda row: row["timestamp"], reverse=True)

    def filtered(self, queue):
        return [r for r in self.rows if queue == "all" or r["queue"] == queue]

    def queues(self, account):
        ranks = self.ranks.get(account["puuid"], {})
        return ranks.get("RANKED_SOLO_5x5"), ranks.get("RANKED_FLEX_SR")

    def base(self, title, target, queue=None):
        solo, flex = self.queues(self.main)
        accent = TIERS.get((solo or flex or {}).get("tier"), "#76deed")
        embed = discord.Embed(title=title, color=int(accent[1:], 16))
        embed.set_author(name=f"{target.display_name}   /   League of Legends", icon_url=target.display_avatar.url)
        if self.icon:
            embed.set_thumbnail(url=self.icon)
        footer = f"{len(self.accounts)} visible account{'s' if len(self.accounts) != 1 else ''}"
        if queue:
            footer += f"  •  {QUEUES[queue]}  •  {len(self.filtered(queue))} of {len(self.rows)} loaded games"
            if self.missing:
                footer += f"  •  {self.missing} unavailable"
        embed.set_footer(text=footer)
        return embed

    async def form_image(self, queue):
        players = [row["player"] for row in self.filtered(queue)[:10]]
        if not players:
            return None
        return discord.File(await asyncio.to_thread(render_form, players), filename="profile-form.png")

    def overview(self, target, queue):
        main = self.main
        embed = self.base(tag(main), target, queue)
        embed.description = f"`{main['region'].upper()}`   ·   Level **{self.level or '—'}**"
        solo, flex = self.queues(main)
        for label, rank in (("Solo / Duo", solo), ("Flex", flex)):
            embed.add_field(name=label, value=rank_line(rank))
        rows = self.filtered(queue)[:10]
        if rows:
            stats = metrics(rows)
            form = (f"{score(rows)}   ·   **{stats['kda']}** KDA   ·   "
                    f"**{stats['csm']}** CS/min")
        else:
            form = "Loading recent matches…" if self.pending and not self.rows and not self.missing else (
                "No matching games loaded. Try another queue or load more games."
            )
        embed.add_field(name=f"{QUEUES[queue]}  ·  Recent form ({len(rows)})", value=form, inline=False)
        lines = []
        for cid, item in self.mastery[:3]:
            name = CHAMPION_ID_TO_NAME.get(cid, f"Champion {cid}")
            lines.append(f"{get_champion_emoji(name)} **{name}** · Lv. {item['level']} · {item['points']:,} pts")
        if lines:
            total = sum(item["points"] for _, item in self.mastery)
            embed.add_field(name=f"Top mastery  ·  {total:,} total points", value="\n".join(lines), inline=False)
        if rows:
            latest = rows[0]
            p = latest["player"]
            embed.add_field(name="Last match", inline=False, value=(
                f"{'Win' if p['win'] else 'Loss'}  ·  {champion(p)}  ·  `{kda(p)}`  ·  "
                f"<t:{latest['timestamp']//1000}:R>"
            ))
        return embed


    def statistics(self, target, queue):
        rows = self.filtered(queue)
        embed = self.base(f"Statistics  /  {QUEUES[queue]}", target, queue)
        n = len(rows)
        if not n:
            embed.description = "No matching games loaded. Try another queue or load more games."
            return embed
        t = metrics(rows)
        embed.description = f"**{n} games**   ·   {score(rows)}   ·   **{t['kda']}** KDA"
        averages = " / ".join(f"{t[key]/n:.1f}" for key in ("kills", "deaths", "assists"))
        embed.add_field(name="Combat", value=f"`{averages}`\n{t['kp']} kill participation")
        embed.add_field(name="Economy", value=f"{t['csm']} CS/min\n{t['goldEarned']/n:,.0f} gold/game")
        embed.add_field(name="Map", value=f"{t['visionScore']/n:.1f} vision/game\n{t['seconds']/n/60:.1f} min/game")
        champs = defaultdict(list)
        modes = defaultdict(list)
        roles = Counter()
        for row in rows:
            p = row["player"]
            champs[champion(p)].append(row)
            modes[QUEUES[row["queue"]]].append(row)
            if p.get("teamPosition"):
                roles[p["teamPosition"]] += 1
        for label, groups in ((f"Most played  ·  {len(champs)} champions", champs), ("Queues", modes)):
            lines = [f"{name}  ·  {score(games)}" for name, games in
                     sorted(groups.items(), key=lambda pair: -len(pair[1]))[:5]]
            embed.add_field(name=label, value="\n".join(lines), inline=False)
        if roles:
            embed.add_field(name="Roles", inline=False, value="   ·   ".join(
                f"{role.title()} {count/sum(roles.values()):.0%}" for role, count in roles.most_common(3)
            ))
        damage = "   ·   ".join(
            f"{kind.title()} {t[kind+'DamageDealtToChampions']/n:,.0f}"
            for kind in ("physical", "magic", "true")
        )
        embed.add_field(name=f"Damage per game  ·  {t['totalDamageDealtToChampions']/n:,.0f}", value=damage, inline=False)
        embed.add_field(name="Objectives", inline=False, value=(
            f"{t['damageDealtToObjectives']/n:,.0f} dmg/game   ·   {t['turretKills']} towers   ·   "
            f"{t['dragonKills']} dragons   ·   {t['baronKills']} barons"
        ))
        if n >= 10:
            embed.add_field(name="Win rate trend", inline=False, value=(
                f"Last five  {score(rows[:5])}\nPrevious five  {score(rows[5:10])}"
            ))
        if t["quadraKills"] or t["pentaKills"]:
            embed.add_field(name="Highlights", value=f"{t['quadraKills']} quadras  ·  {t['pentaKills']} pentas")
        return embed

    def matches(self, target, queue, page):
        rows = self.filtered(queue)
        embed = self.base(f"Matches  /  {QUEUES[queue]}", target, queue)
        embed.description = score(rows) if rows else "No matching games loaded. Try another queue or load more games."
        for row in rows[page*PAGE_SIZE:(page+1)*PAGE_SIZE]:
            p = row["player"]
            minutes, seconds = divmod(row["seconds"], 60)
            cs = p.get("totalMinionsKilled", 0) + p.get("neutralMinionsKilled", 0)
            who = f" · {tag(row['account'])}" if len(self.accounts) > 1 else ""
            damage = p.get("totalDamageDealtToChampions", 0)
            mode = QUEUES[row["queue"]]
            if row["queue"] == "other":
                mode = row["match"]["info"].get("gameMode") or mode
            embed.add_field(
                name=f"{'🟢 Win' if p['win'] else '🔴 Loss'}   ·   {champion(p)}   ·   {mode}",
                value=(f"`{kda(p)}`  ·  {cs} CS  ·  {damage:,} dmg  ·  {p.get('visionScore', 0)} vision\n"
                       f"{minutes}:{seconds:02d}  ·  <t:{row['timestamp']//1000}:R>{who}"),
                inline=False,
            )
        return embed

    def ranked(self, target, page):
        embed = self.base("Ranks  /  All visible accounts", target)
        for account in self.accounts[page*PAGE_SIZE:(page+1)*PAGE_SIZE]:
            solo, flex = self.queues(account)
            embed.add_field(name=f"{tag(account)}  ·  {account['region'].upper()}", inline=False, value=(
                f"Solo / Duo   {rank_line(solo)}\nFlex   {rank_line(flex)}"
            ))
        return embed

    def lp(self, target, queue):
        embed = self.base("Ranked LP  /  Today (UTC)", target)
        start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        rows = [r for r in self.filtered(queue) if r["queue"] in ("soloq", "flex")
                and r["timestamp"] >= start.timestamp()*1000]
        embed.description = "Estimated from loaded games using +20 LP per win and −16 per loss."
        for mode in ("soloq", "flex"):
            if queue not in ("all", mode):
                continue
            games = [r for r in rows if r["queue"] == mode]
            delta = sum(20 if r["player"]["win"] else -16 for r in games)
            summary = f"**{delta:+} LP**   ·   {score(games)}" if games else "No games loaded for today."
            embed.add_field(name=QUEUES[mode], value=summary, inline=False)
        for row in rows[:5]:
            p = row["player"]
            embed.add_field(name=f"{'+20' if p['win'] else '−16'} LP  ·  {champion(p)}",
                            value=f"{QUEUES[row['queue']]}  ·  `{kda(p)}`  ·  {tag(row['account'])}", inline=False)
        return embed
