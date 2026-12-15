"""
Stats Commands Module
/stats, /points, /compare
"""

import discord
from discord import app_commands
from discord.ext import commands
from typing import Optional
import asyncio
import logging

from database import get_db
from riot_api import RiotAPI, CHAMPION_ID_TO_NAME
from emoji_dict import get_champion_emoji, get_mastery_emoji
from objective_icons import get_objective_icon

logger = logging.getLogger('stats_commands')

QUEUE_IDS = {"all": None, "soloq": 420, "flex": 440, "aram": 450}
QUEUE_LABELS = {"all": "All queues", "soloq": "SoloQ", "flex": "Flex", "aram": "ARAM", "ranked": "All Ranked"}


def find_champion_id(champion_name: str) -> Optional[tuple]:
    """Find champion by name (case insensitive, partial match)"""
    champion_lower = champion_name.lower()
    
    matching = [
        (champ_id, champ_name) 
        for champ_id, champ_name in CHAMPION_ID_TO_NAME.items() 
        if champion_lower in champ_name.lower()
    ]
    
    if not matching:
        return None
    
    if len(matching) > 1:
        # Try exact match
        exact = [(cid, cn) for cid, cn in matching if cn.lower() == champion_lower]
        if exact:
            return exact[0]
        return None  # Multiple matches, need to be more specific
    
    return matching[0]

class StatsCommands(commands.Cog):
    def __init__(self, bot: commands.Bot, riot_api: RiotAPI, guild_id: int):
        self.bot = bot
        self.riot_api = riot_api
        self.guild = discord.Object(id=guild_id)

    def _pick_primary_account(self, accounts: list) -> Optional[dict]:
        """Return first verified account (prefer the one marked primary)."""
        primary = None
        for acc in accounts:
            if not acc.get('verified'):
                continue
            if acc.get('primary_account'):
                return acc
            if not primary:
                primary = acc
        return primary

    def _format_rank(self, ranked_entries: list, queue: str) -> str:
        """Format rank string for a given queue type."""
        entry = None
        for r in ranked_entries or []:
            if r.get('queueType') == queue:
                entry = r
                break
        if not entry:
            return "Unranked"
        tier = entry.get('tier', '').title()
        division = entry.get('rank', '')
        lp = entry.get('leaguePoints', 0)
        wins = entry.get('wins', 0)
        losses = entry.get('losses', 0)
        wr = f"{(wins / max(wins + losses, 1) * 100):.1f}%" if (wins + losses) else "--"
        return f"{tier} {division} {lp} LP ({wr})"

    def _format_toplist(self, data: dict, limit: int, label: str) -> str:
        """Format top roles or champions for embeds."""
        if not data:
            return "brak danych"
        sorted_items = sorted(data.items(), key=lambda kv: kv[1]['games'] if isinstance(kv[1], dict) else kv[1], reverse=True)
        lines = []
        for idx, (key, val) in enumerate(sorted_items[:limit]):
            if isinstance(val, dict):
                games = val.get('games', 0)
                wins = val.get('wins', 0)
                wr = f"{(wins / max(games, 1) * 100):.0f}%" if games else "--"
                lines.append(f"{label} {idx+1}: {key} ({games} gier, {wr} WR)")
            else:
                lines.append(f"{label} {idx+1}: {key} ({val})")
        return "\n".join(lines)

    async def _collect_player_snapshot(self, account: dict, games: int, queue_filter: str, *, include_rank: bool = True) -> Optional[dict]:
        """Fetch recent games and aggregate performance metrics for one player."""
        puuid = account['puuid']
        region = account['region']
        tag = f"{account['riot_id_game_name']}#{account['riot_id_tagline']}"

        queue_id = QUEUE_IDS.get(queue_filter)
        count = min(100, games * 2) if queue_filter == "ranked" else games
        match_ids = await self.riot_api.get_match_history(puuid, region, count=count, queue=queue_id)
        if not match_ids:
            return None

        stats_list = []
        recent_champs = []
        roles: dict = {}
        champs: dict = {}
        streak = []

        for mid in match_ids:
            if len(stats_list) >= games:
                break
            match = await self.riot_api.get_match_details(mid, region)
            info = (match or {}).get("info") or {}
            if queue_id is not None and info.get("queueId") != queue_id:
                continue
            if queue_filter == "ranked" and info.get("queueId") not in (420, 440):
                continue
            participant = None
            for p in info.get('participants', []):
                if p.get('puuid') == puuid:
                    participant = p
                    break
            if not participant:
                continue

            duration = info.get('gameDuration', 0)
            if duration > 10000:
                duration = duration / 1000
            duration_minutes = max(duration / 60, 1)

            team_kills = sum(pp.get('kills', 0) for pp in info.get('participants', []) if pp.get('teamId') == participant.get('teamId'))
            kp = (participant.get('kills', 0) + participant.get('assists', 0)) / team_kills if team_kills > 0 else 0

            stats_list.append({
                'win': participant.get('win', False),
                'kills': participant.get('kills', 0),
                'deaths': participant.get('deaths', 0),
                'assists': participant.get('assists', 0),
                'damage': participant.get('totalDamageDealtToChampions', 0),
                'cs': participant.get('totalMinionsKilled', 0) + participant.get('neutralMinionsKilled', 0),
                'vision': participant.get('visionScore', 0),
                'kp': kp,
                'duration_min': duration_minutes,
                'champion_id': participant.get('championId'),
                'role': participant.get('teamPosition') or 'UNKNOWN'
            })

            # Track recents (based on filtered order, likely newest-first)
            cname_recent = participant.get('championName') or CHAMPION_ID_TO_NAME.get(participant.get('championId'))
            if cname_recent:
                recent_champs.append(cname_recent)

            role = stats_list[-1]['role']
            if role not in roles:
                roles[role] = {'games': 0, 'wins': 0}
            roles[role]['games'] += 1
            if stats_list[-1]['win']:
                roles[role]['wins'] += 1

            cid = stats_list[-1]['champion_id']
            cname = cname_recent or f"Champ {cid}"
            if cname not in champs:
                champs[cname] = {'games': 0, 'wins': 0}
            champs[cname]['games'] += 1
            if stats_list[-1]['win']:
                champs[cname]['wins'] += 1

            streak.append('W' if stats_list[-1]['win'] else 'L')

        if not stats_list:
            return None
        total_games = len(stats_list)
        wins = sum(1 for s in stats_list if s['win'])
        losses = total_games - wins
        winrate = wins / total_games * 100 if total_games else 0

        avg_kills = sum(s['kills'] for s in stats_list) / total_games
        avg_deaths = sum(s['deaths'] for s in stats_list) / total_games
        avg_assists = sum(s['assists'] for s in stats_list) / total_games
        avg_kda = (avg_kills + avg_assists) / avg_deaths if avg_deaths > 0 else (avg_kills + avg_assists)
        avg_damage = sum(s['damage'] for s in stats_list) / total_games
        avg_cs = sum(s['cs'] for s in stats_list) / total_games
        avg_vision = sum(s['vision'] for s in stats_list) / total_games
        avg_cs_per_min = sum(s['cs'] / s['duration_min'] for s in stats_list) / total_games
        avg_kp = sum(s['kp'] for s in stats_list) / total_games if total_games else 0

        ranked_entries = []
        if include_rank:
            ranked_entries = await self.riot_api.get_ranked_stats_by_puuid(puuid, region) or []

        return {
            'tag': tag,
            'region': region,
            'games': total_games,
            'wins': wins,
            'losses': losses,
            'winrate': winrate,
            'avg_kills': avg_kills,
            'avg_deaths': avg_deaths,
            'avg_assists': avg_assists,
            'avg_kda': avg_kda,
            'avg_damage': avg_damage,
            'avg_cs': avg_cs,
            'avg_cs_per_min': avg_cs_per_min,
            'avg_vision': avg_vision,
            'avg_kp': avg_kp,
            'roles': roles,
            'champs': champs,
            'streak': streak[:8],
            'recent_champs': recent_champs[:5],
            'ranked': ranked_entries,
        }
    
    @app_commands.command(name="stats", description="View your recent match statistics and performance")
    @app_commands.describe(
        user="The user to check (defaults to yourself)",
        games="Number of games to analyze (5-100, default: 60)",
        queue="Limit the report to a queue (default: all)"
    )
    @app_commands.choices(queue=[
        app_commands.Choice(name=QUEUE_LABELS[key], value=key) for key in QUEUE_IDS
    ])
    async def stats(self, interaction: discord.Interaction, user: Optional[discord.Member] = None,
                    games: app_commands.Range[int, 5, 100] = 60, queue: str = "all"):
        """Show recent form and performance for a verified account."""
        await interaction.response.defer()
        target = user or interaction.user
        try:
            db = get_db()
            db_user = db.get_user_by_discord_id(target.id)
            accounts = db.get_user_accounts(db_user["id"]) if db_user else []
            account = self._pick_primary_account(accounts)
            if not account:
                await interaction.followup.send(
                    f"❌ {target.mention} needs a verified account. Use /link and /verifyacc.", ephemeral=True
                )
                return

            snap = await self._collect_player_snapshot(account, games, queue, include_rank=False)
            if not snap:
                await interaction.followup.send("❌ No match data available for this queue.", ephemeral=True)
                return

            embed = discord.Embed(
                title="📊 Recent Match Statistics",
                description=f"**{snap['tag']}** • {QUEUE_LABELS[queue]} • {snap['games']}/{games} games analyzed",
                color=0x2ECC71 if snap['winrate'] >= 50 else 0xE74C3C,
            )
            embed.set_thumbnail(url=get_objective_icon('kills'))
            embed.add_field(name="🎮 Win Rate", value=(
                f"**{snap['wins']}**W **{snap['losses']}**L\n**{snap['winrate']:.1f}%**"
            ))
            embed.add_field(name="⚔️ Average KDA", value=(
                f"{snap['avg_kills']:.1f} / {snap['avg_deaths']:.1f} / {snap['avg_assists']:.1f}\n"
                f"**{snap['avg_kda']:.2f}** KDA"
            ))
            embed.add_field(name="📈 Performance", value=(
                f"{snap['avg_damage']:,.0f} dmg • {snap['avg_kp']:.0%} KP\n"
                f"{snap['avg_cs']:.0f} CS ({snap['avg_cs_per_min']:.1f}/min) • {snap['avg_vision']:.0f} vision"
            ))
            form = " ".join("🟢" if result == "W" else "🔴" for result in snap["streak"])
            embed.add_field(name="Recent form · newest first", value=form, inline=False)
            top = sorted(snap["champs"].items(), key=lambda item: item[1]["games"], reverse=True)[:3]
            embed.add_field(name="🎭 Most Played", inline=False, value="\n".join(
                f"**{name}** • {data['games']} games • {data['wins']/data['games']:.0%} WR"
                for name, data in top
            ))
            embed.set_footer(text=f"Requested by {interaction.user.name} • Use /profile → Graphs for charts")
            message = await interaction.followup.send(embed=embed, wait=True)
            await message.delete(delay=60)
        except Exception:
            logger.exception("Error in /stats")
            await interaction.followup.send("❌ Could not load match statistics. Please try again later.", ephemeral=True)

    @app_commands.command(name="points", description="Show your TOP 10 champion masteries")
    @app_commands.describe(
        user="The user to check (defaults to yourself)"
    )
    async def points(self, interaction: discord.Interaction, user: Optional[discord.Member] = None):
        """Show TOP 10 champion masteries - sums across all linked accounts"""
        await interaction.response.defer()
        
        target = user or interaction.user
        db = get_db()
        
        # Get user
        db_user = db.get_user_by_discord_id(target.id)
        if not db_user:
            await interaction.followup.send(
                f"❌ {target.mention} has not linked a Riot account!",
                ephemeral=True
            )
            return

        # Use only visible + verified accounts (same source scope as /profile)
        visible_accounts = db.get_visible_user_accounts(db_user['id'])
        verified_visible_accounts = [a for a in visible_accounts if a.get('verified')]

        if not verified_visible_accounts:
            await interaction.followup.send(
                f"❌ {target.mention} has no visible verified League account!",
                ephemeral=True
            )
            return

        # Fetch fresh mastery for each visible verified account and aggregate
        aggregated = {}
        for acc in verified_visible_accounts:
            try:
                mastery_data = await self.riot_api.get_champion_mastery(acc['puuid'], acc['region'], 200)
                if not mastery_data:
                    continue

                for champ in mastery_data:
                    champion_id = champ.get('championId')
                    if champion_id is None:
                        continue

                    if champion_id not in aggregated:
                        aggregated[champion_id] = {
                            'total_points': 0,
                            'max_level': 0,
                            'chests_earned': 0,
                        }

                    aggregated[champion_id]['total_points'] += champ.get('championPoints', 0)
                    aggregated[champion_id]['max_level'] = max(
                        aggregated[champion_id]['max_level'],
                        champ.get('championLevel', 0)
                    )
                    if champ.get('chestGranted', False):
                        aggregated[champion_id]['chests_earned'] += 1
            except Exception as fetch_err:
                logger.warning("⚠️ Live mastery fetch failed for %s: %s", acc.get('puuid'), fetch_err)

        masteries = [
            (champion_id, data['total_points'], data['max_level'], data['chests_earned'])
            for champion_id, data in aggregated.items()
        ]
        masteries.sort(key=lambda m: m[1], reverse=True)
        masteries = masteries[:10]
        
        if not masteries:
            embed = discord.Embed(
                title=f"📊 {target.display_name}'s TOP 10 Masteries",
                description="No mastery data found!",
                color=0x808080
            )
            message = await interaction.followup.send(embed=embed)
            
            # Auto-delete after 60 seconds
            await asyncio.sleep(60)
            try:
                await message.delete()
            except:
                pass
            return
        
        # Build embed
        embed = discord.Embed(
            title=f"📊 {target.display_name}'s TOP 10 Masteries",
            description=f"Combined mastery across all visible linked accounts ({len(verified_visible_accounts)} account{'s' if len(verified_visible_accounts) != 1 else ''})",
            color=0x00D4FF
        )
        
        medal_emojis = ["🥇", "🥈", "🥉"] + [""] * 7
        
        for idx, (champion_id, total_points, max_level, chests_earned) in enumerate(masteries):
            champion_name = CHAMPION_ID_TO_NAME.get(champion_id, f"Champion {champion_id}")
            champ_emoji = get_champion_emoji(champion_name)
            
            # Mastery level emoji (fallback to text if missing)
            level_emoji = get_mastery_emoji(max_level) or f"Lvl {max_level}"
            
            # Chest icon
            chest_icon = "📦" if chests_earned > 0 else ""
            
            medal = medal_emojis[idx]
            embed.add_field(
                name=f"{medal} #{idx + 1} {champ_emoji} {champion_name}",
                value=f"{level_emoji} • {total_points:,} points {chest_icon}",
                inline=False
            )
        
        embed.set_footer(text=f"Requested by {interaction.user.name}")
        message = await interaction.followup.send(embed=embed)
        
        # Auto-delete after 60 seconds
        await asyncio.sleep(60)
        try:
            await message.delete()
        except:
            pass
    
    @app_commands.command(name="compare", description="Compare two players: form, KDA, ranks, roles, and champs (SoloQ, Flex or both)")
    @app_commands.describe(
        user1="First player",
        user2="Second player (defaults to you)",
        games="Number of recent games to analyze (5-20)",
        queue="Queue filter",
        compact="Compact view (less spam)",
        private="Send only to you"
    )
    @app_commands.choices(queue=[
        app_commands.Choice(name="SoloQ", value="soloq"),
        app_commands.Choice(name="Flex", value="flex"),
        app_commands.Choice(name="All Ranked", value="ranked"),
    ])
    async def compare(self, interaction: discord.Interaction, user1: discord.Member, 
                     user2: Optional[discord.Member] = None, games: int = 10,
                     queue: str = "soloq", compact: bool = True, private: bool = True):
        """Player vs player using recent games (winrate, KDA, KP, CS/min, roles, top champs)."""
        await interaction.response.defer(ephemeral=private)

        user2 = user2 or interaction.user
        queue_filter = queue
        games = max(5, min(games, 20))

        db = get_db()
        db_user1 = db.get_user_by_discord_id(user1.id)
        db_user2 = db.get_user_by_discord_id(user2.id)

        if not db_user1:
            await interaction.followup.send(f"❌ {user1.mention} has not linked a Riot account!", ephemeral=True)
            return
        if not db_user2:
            await interaction.followup.send(f"❌ {user2.mention} has not linked a Riot account!", ephemeral=True)
            return

        acc1 = self._pick_primary_account(db.get_user_accounts(db_user1['id']))
        acc2 = self._pick_primary_account(db.get_user_accounts(db_user2['id']))

        if not acc1:
            await interaction.followup.send(f"❌ {user1.mention} has no verified account!", ephemeral=True)
            return
        if not acc2:
            await interaction.followup.send(f"❌ {user2.mention} has no verified account!", ephemeral=True)
            return

        snapshot1 = await self._collect_player_snapshot(acc1, games, queue_filter)
        snapshot2 = await self._collect_player_snapshot(acc2, games, queue_filter)

        if not snapshot1:
            await interaction.followup.send(f"❌ No matches found for {user1.mention} with this filter.", ephemeral=True)
            return
        if not snapshot2:
            await interaction.followup.send(f"❌ No matches found for {user2.mention} with this filter.", ephemeral=True)
            return

        solo1 = self._format_rank(snapshot1['ranked'], 'RANKED_SOLO_5x5')
        solo2 = self._format_rank(snapshot2['ranked'], 'RANKED_SOLO_5x5')
        flex1 = self._format_rank(snapshot1['ranked'], 'RANKED_FLEX_SR')
        flex2 = self._format_rank(snapshot2['ranked'], 'RANKED_FLEX_SR')

        def _role_pretty(role_code: str) -> str:
            # Custom lane emojis provided by user
            lane_emojis = {
                'JUNGLE': discord.PartialEmoji(name='Jungle', id=1451180910132334652),
                'TOP': discord.PartialEmoji(name='Toplane', id=1451180878783971520),
                'UTILITY': discord.PartialEmoji(name='Support', id=1451180843988160574),
                'MIDDLE': discord.PartialEmoji(name='Midlane', id=1451180808705671228),
                'BOTTOM': discord.PartialEmoji(name='Bottom', id=1451180746814521364),
            }
            label_map = {
                'TOP': 'Top',
                'JUNGLE': 'Jungle',
                'MIDDLE': 'Mid',
                'BOTTOM': 'ADC',
                'UTILITY': 'Support',
            }
            emoji = lane_emojis.get(role_code)
            label = label_map.get(role_code, role_code.title())
            return f"{emoji} {label}" if emoji else label

        def _format_roles(roles: dict, total_games: int) -> str:
            if not roles:
                return "—"
            items = sorted(roles.items(), key=lambda kv: kv[1]['games'], reverse=True)[:3]
            parts = []
            for code, data in items:
                pct = (data['games'] / max(total_games, 1) * 100)
                parts.append(f"{_role_pretty(code)} ({pct:.0f}% | {data['games']}g)")
            return " • ".join(parts)

        def _format_champs(champs: dict) -> str:
            if not champs:
                return "—"
            items = sorted(champs.items(), key=lambda kv: kv[1]['games'], reverse=True)[:3]
            parts = []
            for cname, data in items:
                champ_emoji = get_champion_emoji(cname)
                wr = (data['wins'] / max(data['games'], 1) * 100)
                parts.append(f"{champ_emoji} {cname} ({data['games']}g • {wr:.0f}% WR)")
            return " \u2022 ".join(parts)

        def format_player_block(user: discord.Member, snap: dict) -> str:
            streak = " ".join("✅" if s == 'W' else "❌" for s in snap['streak'][:8])
            solo_txt = solo1 if user == user1 else solo2
            flex_txt = flex1 if user == user1 else flex2
            last5 = "".join([str(get_champion_emoji(cn)) for cn in snap.get('recent_champs', [])]) or "—"
            return (
                f"🪪 **{snap['tag']}** `{snap['region'].upper()}`\n"
                f"🏆 SoloQ: {solo_txt}\n"
                f"👥 Flex: {flex_txt}\n"
                f"🎮 {snap['games']} games • {snap['wins']}W {snap['losses']}L\n"
                f"🔥 Newest first: {streak}\n"
                f"🧩 Last 5: {last5}\n"
            )

        categories = [
            ("Winrate", snapshot1['winrate'], snapshot2['winrate']),
            ("KDA", snapshot1['avg_kda'], snapshot2['avg_kda']),
            ("KP%", snapshot1['avg_kp']*100, snapshot2['avg_kp']*100),
            ("CS/min", snapshot1['avg_cs_per_min'], snapshot2['avg_cs_per_min']),
            ("Vision", snapshot1['avg_vision'], snapshot2['avg_vision']),
            ("DMG", snapshot1['avg_damage'], snapshot2['avg_damage']),
        ]

        def edge_line(name: str, a: float, b: float) -> str:
            if abs(a - b) < 0.01:
                return f"➖ {name}: tie"
            winner = user1 if a > b else user2
            medal = "🏆" if winner == user1 else "🥇"
            return f"{medal} {name}: {winner.display_name} ({a:.2f} vs {b:.2f})"

        edges = "\n".join(edge_line(n, a, b) for n, a, b in categories)

        queue_label = QUEUE_LABELS[queue_filter]

        category_scores = []
        for name, a, b in categories:
            if abs(a - b) < 0.01:
                category_scores.append((name, 0))
            elif a > b:
                category_scores.append((name, 1))
            else:
                category_scores.append((name, -1))

        p1_points = sum(1 for _, s in category_scores if s == 1)
        p2_points = sum(1 for _, s in category_scores if s == -1)
        ties = sum(1 for _, s in category_scores if s == 0)

        if p1_points > p2_points:
            duel_winner = user1.display_name
            duel_emoji = "🏆"
        elif p2_points > p1_points:
            duel_winner = user2.display_name
            duel_emoji = "🥇"
        else:
            duel_winner = "Tie"
            duel_emoji = "➖"

        embed = discord.Embed(
            title=f"⚔️ Player Comparison",
            description=f"{queue_label} • up to {games} games per player",
            color=0x1F8EFA
        )

        embed.add_field(
            name="🎯 Duel Score",
            value=(
                f"{duel_emoji} **Winner:** {duel_winner}\n"
                f"**{user1.display_name}:** {p1_points} • **{user2.display_name}:** {p2_points} • **Ties:** {ties}"
            ),
            inline=False,
        )

        # Header blocks for each player (side by side)
        embed.add_field(name=f"👤 {user1.display_name}", value=format_player_block(user1, snapshot1), inline=True)
        embed.add_field(name=f"👤 {user2.display_name}", value=format_player_block(user2, snapshot2), inline=True)
        # spacer
        embed.add_field(name="\u200b", value="\u200b", inline=False)

        # Performance table in a code block for readability
        def _fmt(v, kind="num"):
            if kind == "pct":
                return f"{v:5.1f}%"
            if kind == "num":
                return f"{v:5.2f}"
            if kind == "int":
                return f"{int(v):5d}"
            return str(v)

        if compact:
            compact_lines = []
            for n, a, b in categories:
                if n in ("Winrate", "KP%"):
                    compact_lines.append(f"{n}: **{a:.1f}%** vs **{b:.1f}%**")
                elif n == "DMG":
                    compact_lines.append(f"{n}: **{a:,.0f}** vs **{b:,.0f}**")
                else:
                    compact_lines.append(f"{n}: **{a:.2f}** vs **{b:.2f}**")
            embed.add_field(name="📈 Performance", value="\n".join(compact_lines), inline=False)
        else:
            perf_rows = []
            perf_rows.append(f"{'Metric':<10} | {user1.display_name:<14} | {user2.display_name:<14} | Win")
            perf_rows.append("-" * 50)
            perf_rows.append(f"{'WR':<10} | {_fmt(snapshot1['winrate'],'pct'):<14} | {_fmt(snapshot2['winrate'],'pct'):<14} | {'◀' if snapshot1['winrate']>snapshot2['winrate'] else '▶' if snapshot2['winrate']>snapshot1['winrate'] else '–'}")
            perf_rows.append(f"{'KDA':<10} | {_fmt(snapshot1['avg_kda']):<14} | {_fmt(snapshot2['avg_kda']):<14} | {'◀' if snapshot1['avg_kda']>snapshot2['avg_kda'] else '▶' if snapshot2['avg_kda']>snapshot1['avg_kda'] else '–'}")
            perf_rows.append(f"{'KP':<10} | {_fmt(snapshot1['avg_kp']*100,'pct'):<14} | {_fmt(snapshot2['avg_kp']*100,'pct'):<14} | {'◀' if snapshot1['avg_kp']>snapshot2['avg_kp'] else '▶' if snapshot2['avg_kp']>snapshot1['avg_kp'] else '–'}")
            perf_rows.append(f"{'CS/min':<10} | {_fmt(snapshot1['avg_cs_per_min']):<14} | {_fmt(snapshot2['avg_cs_per_min']):<14} | {'◀' if snapshot1['avg_cs_per_min']>snapshot2['avg_cs_per_min'] else '▶' if snapshot2['avg_cs_per_min']>snapshot1['avg_cs_per_min'] else '–'}")
            perf_rows.append(f"{'Vision':<10} | {_fmt(snapshot1['avg_vision']):<14} | {_fmt(snapshot2['avg_vision']):<14} | {'◀' if snapshot1['avg_vision']>snapshot2['avg_vision'] else '▶' if snapshot2['avg_vision']>snapshot1['avg_vision'] else '–'}")
            perf_rows.append(f"{'DMG':<10} | {snapshot1['avg_damage']:>10,.0f}     | {snapshot2['avg_damage']:>10,.0f}     | {'◀' if snapshot1['avg_damage']>snapshot2['avg_damage'] else '▶' if snapshot2['avg_damage']>snapshot1['avg_damage'] else '–'}")
            table = "\n".join(perf_rows)
            embed.add_field(name="📈 Performance", value=f"```\n{table}\n```", inline=False)

        # Top roles/champs
        embed.add_field(name="🧭 Top Roles", value=_format_roles(snapshot1['roles'], snapshot1['games']), inline=True)
        embed.add_field(name="🧭 Top Roles", value=_format_roles(snapshot2['roles'], snapshot2['games']), inline=True)
        embed.add_field(name="\u200b", value="\u200b", inline=False)
        embed.add_field(name="🏆 Top Champs", value=_format_champs(snapshot1['champs']), inline=True)
        embed.add_field(name="🏆 Top Champs", value=_format_champs(snapshot2['champs']), inline=True)
        embed.add_field(name="\u200b", value="\u200b", inline=False)

        # Mini LP comparison (estimated) - SoloQ only
        if queue_filter == 'soloq':
            lp1 = snapshot1['wins'] * 20 - (snapshot1['games'] - snapshot1['wins']) * 16
            lp2 = snapshot2['wins'] * 20 - (snapshot2['games'] - snapshot2['wins']) * 16
            arrow = '◀' if lp1 > lp2 else '▶' if lp2 > lp1 else '–'
            lp_table = [
                f"{'LP est.':<10} | {('+'+str(lp1)) if lp1>0 else str(lp1):<14} | {('+'+str(lp2)) if lp2>0 else str(lp2):<14} | {arrow}"
            ]
            embed.add_field(name="💠 LP (estimated)", value=f"```\n{lp_table[0]}\n```", inline=False)

        embed.add_field(name="🏅 Edges", value=edges, inline=False)
        embed.set_footer(text=f"Requested by {interaction.user.name}")

        message = await interaction.followup.send(embed=embed, ephemeral=private)

        if not private:
            await asyncio.sleep(90 if compact else 120)
            try:
                await message.delete()
            except:
                pass

async def setup(bot: commands.Bot, riot_api: RiotAPI, guild_id: int):
    """Setup stats commands"""
    cog = StatsCommands(bot, riot_api, guild_id)
    await bot.add_cog(cog)
    
    logger.info("✅ Stats commands loaded")
