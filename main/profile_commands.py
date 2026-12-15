"""
Profile Commands Module
/link, /verifyacc, /profile, /unlink, /forcelink, /forceunlink
"""

import discord
from discord import app_commands
from discord.ext import commands, tasks
import random
import string
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict, Any
import logging
import asyncio
import io
import aiohttp

import matplotlib
matplotlib.use('Agg')  # Render charts headlessly
import matplotlib.pyplot as plt

from database import get_db
from riot_api import RiotAPI, RIOT_REGIONS, PLATFORM_ROUTES, get_champion_icon_url, get_rank_icon_url, CHAMPION_ID_TO_NAME
from emoji_dict import get_champion_emoji, get_rank_emoji, get_mastery_emoji, get_other_emoji, RANK_EMOJIS as RANK_EMOJIS_NEW
from objective_icons import (
    get_objective_icon,
    get_objective_display,
    get_item_icon,
    get_common_item_icon,
    get_summoner_spell_icon, 
    get_position_icon, 
    get_ranked_emblem,
    get_champion_splash,
    get_champion_loading
)

from player_card import build_card, visible_account
from profile_panel import ProfileData, BATCH_SIZE, PAGE_SIZE, QUEUES

logger = logging.getLogger('profile_commands')

# Use new Application Emojis
RANK_EMOJIS = RANK_EMOJIS_NEW

def generate_verification_code() -> str:
    """Generate a random 6-character verification code"""
    return ''.join(random.choices(string.ascii_uppercase + string.digits, k=6))


def build_live_status_value(active_game: Optional[Dict[str, Any]]) -> Optional[str]:
    """Build concise live game status text for profile embeds."""
    if not active_game:
        return None

    game_data = active_game.get('game', {})
    game_account = active_game.get('account', {})
    participants = game_data.get('participants', [])

    player_data = next((p for p in participants if p.get('puuid') == game_account.get('puuid')), None)

    game_queue_id = game_data.get('gameQueueConfigId', 0)
    game_length = int(game_data.get('gameLength', 0) // 60)
    queue_names = {
        420: "Ranked Solo",
        440: "Ranked Flex",
        400: "Normal Draft",
        430: "Normal Blind",
        450: "ARAM",
        490: "Quickplay",
        700: "Clash",
        1700: "Arena",
    }
    queue_name = queue_names.get(game_queue_id, "Custom")

    if player_data and 'championName' in player_data:
        champion_name = player_data.get('championName', 'Unknown')
    else:
        champion_id = player_data.get('championId', 0) if player_data else 0
        champion_name = CHAMPION_ID_TO_NAME.get(champion_id, f"Champion {champion_id}")

    champ_emoji = get_champion_emoji(champion_name)
    if game_length > 0:
        return f"🔴 **IN GAME** ({game_length} min)\n**Mode:** {queue_name}\n{champ_emoji} **{champion_name}**"

    return f"🔴 **IN GAME**\n**Mode:** {queue_name}\n{champ_emoji} **{champion_name}**"

# ==================== STATISTICS HELPER FUNCTIONS ====================

def get_queue_name(queue_id: int) -> str:
    """Convert queue ID to readable game mode name"""
    queue_names = {
        0: 'Custom',
        400: 'Normal Draft',
        420: 'Ranked Solo/Duo',
        430: 'Normal Blind',
        440: 'Ranked Flex',
        450: 'ARAM',
        700: 'Clash',
        830: 'Co-op vs AI Intro',
        840: 'Co-op vs AI Beginner',
        850: 'Co-op vs AI Intermediate',
        900: 'URF',
        1020: 'One for All',
        1300: 'Nexus Blitz',
        1400: 'Ultimate Spellbook',
        1700: 'Arena',
        1710: 'Arena',
        1900: 'Pick URF'
    }
    return queue_names.get(queue_id, 'Normal')

class ProfileCommands(commands.Cog):
    def __init__(self, bot: commands.Bot, riot_api: RiotAPI, guild_id: int):
        self.bot = bot
        self.riot_api = riot_api
        self.guild = discord.Object(id=guild_id)

        # Register User Apps / Context Menu Commands
        try:
            inst = app_commands.AppInstallationType(guild=True, user=True)
            ctx = app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True)

            self.ctx_profile = app_commands.ContextMenu(
                name='LoL Profile',
                callback=self.context_profile,
                allowed_installs=inst,
                allowed_contexts=ctx
            )
            self.ctx_card = app_commands.ContextMenu(
                name='LoL Profile Card',
                callback=self.context_card,
                allowed_installs=inst,
                allowed_contexts=ctx
            )
            self.ctx_hexbet = app_commands.ContextMenu(
                name='HexBet Stats',
                callback=self.context_hexbet,
                allowed_installs=inst,
                allowed_contexts=ctx
            )

            self.bot.tree.add_command(self.ctx_profile)
            self.bot.tree.add_command(self.ctx_card)
            self.bot.tree.add_command(self.ctx_hexbet)
        except Exception as e:
            logger.warning("Context menu registration notice: %s", e)

    async def context_profile(self, interaction: discord.Interaction, user: discord.User):
        """User context menu callback to view player profile."""
        await self.profile(interaction, user=user)

    async def context_card(self, interaction: discord.Interaction, user: discord.User):
        """User context menu callback to generate dynamic profile card."""
        await self.card(interaction, user=user)

    async def context_hexbet(self, interaction: discord.Interaction, user: discord.User):
        """User context menu callback to view user HexBet stats."""
        await interaction.response.defer()
        try:
            db = get_db()
            db_user = db.get_user_by_discord_id(user.id) if hasattr(db, 'get_user_by_discord_id') else None
            points = db_user.get('points', 0) if db_user else 0
            stats = db.get_user_betting_stats(user.id) if hasattr(db, 'get_user_betting_stats') else None

            embed = discord.Embed(
                title=f"💎 HexBet Summary • {user.display_name}",
                color=0x00D1FF
            )
            embed.set_thumbnail(url=user.display_avatar.url)
            embed.add_field(name="💰 HexPoints", value=f"**{points:,}** pts", inline=True)
            if stats:
                total_bets = stats.get('total_bets', 0)
                wins = stats.get('wins', 0)
                losses = stats.get('losses', 0)
                wr = (wins / total_bets * 100) if total_bets > 0 else 0
                embed.add_field(name="📊 Record", value=f"{wins}W - {losses}L ({wr:.1f}%)", inline=True)
                embed.add_field(name="📈 Profit", value=f"{stats.get('total_profit', 0):+,} pts", inline=True)
            else:
                embed.add_field(name="📊 Record", value="0 bets recorded", inline=True)
            embed.set_footer(text="HEXRTBRXEN • HexBet Community")
            await interaction.followup.send(embed=embed)
        except Exception as e:
            logger.error("Error in HexBet context menu: %s", e)
            await interaction.followup.send(f"❌ Error fetching HexBet stats: {e}", ephemeral=True)

    def _build_stats_chart(self, match_details: list) -> Optional[discord.File]:
        """Create a compact season stats chart (KDA + CS/min trend)."""
        try:
            if not match_details:
                return None

            # Oldest -> newest sample (up to 30 games for readability)
            sample = list(reversed(match_details[:30]))
            games = len(sample)
            game_idx = list(range(1, games + 1))
            kda_vals = []
            cs_vals = []
            win_mask = []

            for md in sample:
                match = md['match']
                puuid = md['puuid']
                participant = next((p for p in match['info']['participants'] if p.get('puuid') == puuid), None)
                if not participant:
                    continue
                deaths = max(participant.get('deaths', 0), 1)
                kda_vals.append((participant.get('kills', 0) + participant.get('assists', 0)) / deaths)
                duration = match['info'].get('gameDuration', 0)
                if duration > 10000:
                    duration = duration / 1000
                minutes = max(duration / 60, 1)
                cs_vals.append((participant.get('totalMinionsKilled', 0) + participant.get('neutralMinionsKilled', 0)) / minutes)
                win_mask.append(participant.get('win', False))

            if not kda_vals:
                return None

            fig, ax1 = plt.subplots(figsize=(8, 3), facecolor="#2C2F33")
            ax1.set_facecolor('#23272A')
            ax1.plot(game_idx[:len(kda_vals)], kda_vals, color='#1F8EFA', marker='o', linewidth=2, label='KDA ratio')
            ax1.set_ylabel('KDA', color='#99AAB5')
            ax1.tick_params(axis='y', colors='#99AAB5')
            ax1.set_xlabel('Game (old → new)', color='#99AAB5')
            ax1.tick_params(axis='x', colors='#99AAB5')

            ax2 = ax1.twinx()
            ax2.plot(game_idx[:len(cs_vals)], cs_vals, color='#FFD166', marker='s', linewidth=1.5, label='CS/min')
            ax2.set_ylabel('CS/min', color='#99AAB5')
            ax2.tick_params(axis='y', colors='#99AAB5')

            # Highlight wins/losses on background bars
            for idx, won in enumerate(win_mask):
                ax1.axvspan(idx + 0.5, idx + 1.5, color='#2ecc71' if won else '#e74c3c', alpha=0.08)

            ax1.grid(True, alpha=0.15, color='#99AAB5')
            fig.legend(loc='upper left', facecolor='#2C2F33', edgecolor='#2C2F33', labelcolor='#99AAB5')

            buf = io.BytesIO()
            plt.tight_layout()
            plt.savefig(buf, format='png', bbox_inches='tight')
            buf.seek(0)
            plt.close(fig)
            return discord.File(buf, filename="profile_stats_chart.png")
        except Exception as e:
            logger.warning("⚠️ Failed to build stats chart: %s", e)
            return None

    def _build_lp_chart(self, match_details: list) -> Optional[discord.File]:
        """Create a simple LP trend chart using ranked matches (estimated LP deltas)."""
        try:
            ranked = [m for m in match_details if m['match']['info'].get('queueId') in (420, 440)]
            if len(ranked) < 2:
                return None

            ranked = sorted(ranked, key=lambda x: x['timestamp'])
            lp_progress = []
            lp = 0
            for md in ranked:
                match = md['match']
                puuid = md['puuid']
                participant = next((p for p in match['info']['participants'] if p.get('puuid') == puuid), None)
                if not participant:
                    continue
                win = participant.get('win', False)
                delta = 20 if win else -16  # deterministic estimate
                lp += delta
                lp_progress.append(lp)

            if not lp_progress:
                return None

            fig, ax = plt.subplots(figsize=(7, 3), facecolor="#2C2F33")
            ax.set_facecolor('#23272A')
            ax.plot(range(1, len(lp_progress) + 1), lp_progress, color='#00e676', linewidth=2, marker='o')
            ax.axhline(0, color='#99AAB5', linestyle='--', linewidth=1)
            ax.set_xlabel('Ranked games (old → new)', color='#99AAB5')
            ax.set_ylabel('Estimated LP change', color='#99AAB5')
            ax.tick_params(colors='#99AAB5')
            ax.grid(True, alpha=0.15, color='#99AAB5')

            buf = io.BytesIO()
            plt.tight_layout()
            plt.savefig(buf, format='png', bbox_inches='tight')
            buf.seek(0)
            plt.close(fig)
            return discord.File(buf, filename="profile_lp_chart.png")
        except Exception as e:
            logger.warning("⚠️ Failed to build LP chart: %s", e)
            return None

    def _build_graphs_chart(self, match_details: list) -> Optional[discord.File]:
        """Create a combined chart image: KDA, Damage, CS, Win/Loss, LP."""
        try:
            if not match_details:
                return None

            # Prepare samples (reverse to oldest->newest)
            sample = list(reversed(match_details[:30]))
            games = len(sample)
            if games == 0:
                return None
            idx = list(range(1, games + 1))

            kda_vals, dmg_vals, cs_vals, wl_vals = [], [], [], []
            for md in sample:
                match = md['match']
                puuid = md['puuid']
                p = next((x for x in match['info']['participants'] if x.get('puuid') == puuid), None)
                if not p:
                    # Keep alignment
                    kda_vals.append(0)
                    dmg_vals.append(0)
                    cs_vals.append(0)
                    wl_vals.append(0)
                    continue
                deaths = max(p.get('deaths', 0), 1)
                kda_vals.append((p.get('kills', 0) + p.get('assists', 0)) / deaths)
                dmg_vals.append(p.get('totalDamageDealtToChampions', 0))
                # CS per game
                cs_vals.append(p.get('totalMinionsKilled', 0) + p.get('neutralMinionsKilled', 0))
                wl_vals.append(1 if p.get('win') else -1)

            # LP progression (estimated) from ranked only
            ranked = [m for m in match_details if m['match']['info'].get('queueId') in (420, 440)]
            ranked = sorted(ranked, key=lambda x: x['timestamp']) if ranked else []
            lp_progress, cur_lp = [], 0
            for md in ranked:
                match = md['match']
                puuid = md['puuid']
                p = next((x for x in match['info']['participants'] if x.get('puuid') == puuid), None)
                if not p:
                    continue
                delta = 20 if p.get('win') else -16
                cur_lp += delta
                lp_progress.append(cur_lp)

            # Figure with 3 rows, 2 cols; bottom spans both for LP
            from matplotlib import gridspec
            from matplotlib.figure import Figure
            fig = Figure(figsize=(10, 9), facecolor="#090e1b")
            gs = gridspec.GridSpec(3, 2, height_ratios=[1, 1, 1.1])

            ax_kda = fig.add_subplot(gs[0, 0]); ax_kda.set_facecolor('#111b2e')
            ax_dmg = fig.add_subplot(gs[0, 1]); ax_dmg.set_facecolor('#111b2e')
            ax_cs  = fig.add_subplot(gs[1, 0]); ax_cs.set_facecolor('#111b2e')
            ax_wl  = fig.add_subplot(gs[1, 1]); ax_wl.set_facecolor('#111b2e')
            ax_lp  = fig.add_subplot(gs[2, :]); ax_lp.set_facecolor('#111b2e')

            # KDA (bar)
            if any(kda_vals):
                colors = ['#57ebbf' if v > 3 else '#f1c40f' if v > 2 else '#ff8e9e' for v in kda_vals]
                ax_kda.bar(idx, kda_vals, color=colors, alpha=0.8)
                ax_kda.set_title('KDA per Game', color='#a2b3ce')
                ax_kda.set_xlabel('Game (old → new)', color='#a2b3ce'); ax_kda.set_ylabel('KDA', color='#a2b3ce')
                ax_kda.tick_params(colors='#a2b3ce'); ax_kda.grid(True, alpha=0.15, color='#a2b3ce')
            else:
                ax_kda.text(0.5, 0.5, 'No KDA data', color='#a2b3ce', ha='center', va='center'); ax_kda.set_axis_off()

            # Damage (line)
            if any(dmg_vals):
                ax_dmg.plot(idx, dmg_vals, color='#FF6B35', marker='o', linewidth=2)
                ax_dmg.set_title('Damage to Champions', color='#a2b3ce')
                ax_dmg.set_xlabel('Game', color='#a2b3ce'); ax_dmg.set_ylabel('Damage', color='#a2b3ce')
                ax_dmg.tick_params(colors='#a2b3ce'); ax_dmg.grid(True, alpha=0.15, color='#a2b3ce')
            else:
                ax_dmg.text(0.5, 0.5, 'No Damage data', color='#a2b3ce', ha='center', va='center'); ax_dmg.set_axis_off()

            # CS (line)
            if any(cs_vals):
                ax_cs.plot(idx, cs_vals, color='#FFD166', marker='s', linewidth=2)
                ax_cs.set_title('CS per Game', color='#a2b3ce')
                ax_cs.set_xlabel('Game', color='#a2b3ce'); ax_cs.set_ylabel('CS', color='#a2b3ce')
                ax_cs.tick_params(colors='#a2b3ce'); ax_cs.grid(True, alpha=0.15, color='#a2b3ce')
            else:
                ax_cs.text(0.5, 0.5, 'No CS data', color='#a2b3ce', ha='center', va='center'); ax_cs.set_axis_off()

            # Win/Loss history (bar)
            if any(wl_vals):
                colors_wl = ['#57ebbf' if v > 0 else '#ff8e9e' for v in wl_vals]
                ax_wl.bar(idx, wl_vals, color=colors_wl, alpha=0.8)
                ax_wl.set_title('Win/Loss History', color='#a2b3ce')
                ax_wl.set_xlabel('Game', color='#a2b3ce')
                ax_wl.set_yticks([1, -1]); ax_wl.set_yticklabels(['WIN', 'LOSS'], color='#a2b3ce')
                ax_wl.tick_params(colors='#a2b3ce'); ax_wl.grid(True, alpha=0.15, color='#a2b3ce', axis='x')
            else:
                ax_wl.text(0.5, 0.5, 'No Win/Loss data', color='#a2b3ce', ha='center', va='center'); ax_wl.set_axis_off()

            # LP progression (line)
            if lp_progress and len(lp_progress) >= 2:
                ax_lp.plot(range(1, len(lp_progress) + 1), lp_progress, color='#00e676', linewidth=2, marker='o')
                ax_lp.axhline(0, color='#a2b3ce', linestyle='--', linewidth=1)
                ax_lp.set_title('Estimated LP Progression (Ranked)', color='#a2b3ce')
                ax_lp.set_xlabel('Ranked games (old → new)', color='#a2b3ce'); ax_lp.set_ylabel('LP Δ', color='#a2b3ce')
                ax_lp.tick_params(colors='#a2b3ce'); ax_lp.grid(True, alpha=0.15, color='#a2b3ce')
            else:
                ax_lp.text(0.5, 0.5, 'Not enough ranked games for LP trend', color='#a2b3ce', ha='center', va='center'); ax_lp.set_axis_off()

            buf = io.BytesIO()
            fig.tight_layout()
            fig.savefig(buf, format='png', bbox_inches='tight')
            buf.seek(0)
            return discord.File(buf, filename="profile_graphs.png")
        except Exception as e:
            logger.warning("⚠️ Failed to build combined graphs chart: %s", e)
            return None
    
    @app_commands.command(name="link", description="Link your Riot account to Discord")
    @app_commands.describe(
        riot_id="Your Riot ID (Name#TAG, e.g. Faker#KR1)",
        region="Your region"
    )
    @app_commands.choices(region=[
        app_commands.Choice(name="EUW - Europe West", value="euw"),
        app_commands.Choice(name="EUNE - Europe Nordic & East", value="eune"),
        app_commands.Choice(name="NA - North America", value="na"),
        app_commands.Choice(name="BR - Brazil", value="br"),
        app_commands.Choice(name="LAN - Latin America North", value="lan"),
        app_commands.Choice(name="LAS - Latin America South", value="las"),
        app_commands.Choice(name="OCE - Oceania", value="oce"),
        app_commands.Choice(name="KR - Korea", value="kr"),
        app_commands.Choice(name="JP - Japan", value="jp"),
        app_commands.Choice(name="TR - Turkey", value="tr"),
        app_commands.Choice(name="RU - Russia", value="ru"),
    ])
    async def link(self, interaction: discord.Interaction, riot_id: str, region: str):
        """Link Riot account — starts icon verification flow."""
        await interaction.response.defer(ephemeral=True)

        db = get_db()

        # ── Validate Riot ID format ──────────────────────────────────────────
        if '#' not in riot_id:
            await interaction.followup.send(
                "❌ Invalid format! Use `Name#TAG` (e.g. `Faker#KR1`).",
                ephemeral=True,
            )
            return

        game_name, tag_line = riot_id.split('#', 1)
        game_name = game_name.strip()
        tag_line = tag_line.strip()

        if not game_name or not tag_line:
            await interaction.followup.send(
                "❌ Both name and tag must be non-empty.",
                ephemeral=True,
            )
            return

        # ── Look up Riot account ─────────────────────────────────────────────
        routing = RIOT_REGIONS[region]
        account_data = await self.riot_api.get_account_by_riot_id(game_name, tag_line, routing)
        if not account_data:
            account_data = await self.riot_api.get_account_by_riot_id(game_name, tag_line)

        if not account_data:
            await interaction.followup.send(
                f"❌ Account **{game_name}#{tag_line}** not found. Check the name and tag.",
                ephemeral=True,
            )
            return

        puuid = account_data['puuid']

        # ── Detect the correct platform region ──────────────────────────────
        detected_region = await self.riot_api.find_summoner_region(puuid) or region

        # ── Fetch summoner data to get current profile icon ──────────────────
        summoner_data = await self.riot_api.get_summoner_by_puuid(puuid, detected_region)
        if not summoner_data:
            await interaction.followup.send(
                f"❌ Could not fetch summoner data from {detected_region.upper()}. Try again later.",
                ephemeral=True,
            )
            return

        current_icon = int(summoner_data.get('profileIconId', 0) or 0)

        # ── Choose a verification icon different from the current one ────────
        verification_icon = current_icon
        while verification_icon == current_icon:
            verification_icon = random.randint(0, 28)

        # ── Save pending verification (10-minute window) ─────────────────────
        user_id = db.get_or_create_user(interaction.user.id)
        db.create_verification_code(
            user_id, str(verification_icon), game_name, tag_line,
            detected_region, puuid, expires_minutes=10,
        )

        icon_url = (
            "https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data"
            f"/global/default/v1/profile-icons/{verification_icon}.jpg"
        )

        embed = discord.Embed(
            title="🔗 Link Account — Icon Verification",
            description=(
                f"To link **{game_name}#{tag_line}** ({detected_region.upper()}) "
                "follow the steps below:"
            ),
            color=0x1F8EFA,
        )
        embed.add_field(
            name="Step 1 — Open League Client",
            value="Make sure you are logged into the **correct account**.",
            inline=False,
        )
        embed.add_field(
            name=f"Step 2 — Change profile icon to **#{verification_icon}**",
            value=(
                "1. Click your avatar in the LoL client\n"
                "2. Go to **Settings → Profile Icon**\n"
                f"3. Select icon number **{verification_icon}**\n"
                "4. Confirm — no game needed!\n\n"
                f"[Preview icon]({icon_url})"
            ),
            inline=False,
        )
        embed.add_field(
            name="Step 3 — Run `/verifyacc`",
            value=(
                "After changing the icon, type `/verifyacc`.\n"
                "The bot will automatically detect the change and link your account.\n"
                "**Verification expires in 10 minutes.**"
            ),
            inline=False,
        )
        embed.set_thumbnail(url=icon_url)
        embed.set_footer(text=f"Current icon: #{current_icon} | Required icon: #{verification_icon}")

        await interaction.followup.send(embed=embed, ephemeral=True)

    # ── /verifyacc ────────────────────────────────────────────────────────────

    @app_commands.command(name="verifyacc", description="Complete account verification after changing your icon")
    async def verifyacc(self, interaction: discord.Interaction):
        """Poll Riot API until the expected icon is detected, then link the account."""
        await interaction.response.defer(ephemeral=True)

        db = get_db()

        # ── Check user exists ────────────────────────────────────────────────
        user = db.get_user_by_discord_id(interaction.user.id)
        if not user:
            await interaction.followup.send(
                "❌ No pending verification found. Use `/link` first.",
                ephemeral=True,
            )
            return

        # ── Check pending verification ───────────────────────────────────────
        verification = db.get_verification_code(user['id'])
        if not verification:
            await interaction.followup.send(
                "❌ No pending verification found or it has expired. Use `/link` to start over.",
                ephemeral=True,
            )
            return

        expected_icon = int(verification['code'])
        puuid = verification['puuid']
        region = verification['region']
        game_name = verification['riot_id_game_name']
        tag_line = verification['riot_id_tagline']
        expires_at = verification['expires_at']

        logger.info("🔐 Verifying icon for %s#%s — expected #%s", game_name, tag_line, expected_icon)

        # ── Poll until icon matches or window expires ─────────────────────────
        verified = False
        current_icon = None
        started_at = datetime.now()
        attempt = 0

        while datetime.now() < expires_at:
            attempt += 1

            summoner = await self.riot_api.get_summoner_by_puuid(puuid, region, retries=1)

            # Every 4th attempt try a full region fallback to handle region mismatches
            if not summoner and attempt % 4 == 0:
                fallback = await self.riot_api.get_summoner_by_puuid_any_region(
                    puuid, preferred_region=region, retries_per_region=1,
                )
                if fallback:
                    region = fallback['region']
                    summoner = fallback['data']

            if summoner:
                current_icon = int(summoner.get('profileIconId', 0) or 0)
                if current_icon == expected_icon:
                    verified = True
                    break

            elapsed = (datetime.now() - started_at).total_seconds()
            await asyncio.sleep(5 if elapsed < 120 else 10)

        # ── Timeout ───────────────────────────────────────────────────────────
        if not verified:
            embed = discord.Embed(
                title="⏳ Verification Timed Out",
                description=(
                    "The icon change was not detected within 10 minutes.\n\n"
                    "Common reasons:\n"
                    "• The icon was not saved in the client\n"
                    "• Riot servers are slow to sync\n"
                    "• You were logged into the wrong account"
                ),
                color=0xFF9900,
            )
            if current_icon is not None:
                embed.add_field(name="Current icon", value=f"**#{current_icon}**", inline=True)
            embed.add_field(name="Required icon", value=f"**#{expected_icon}**", inline=True)
            embed.add_field(
                name="What to do",
                value="Use `/link` again to generate a new verification code.",
                inline=False,
            )
            embed.set_thumbnail(
                url=(
                    "https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data"
                    f"/global/default/v1/profile-icons/{expected_icon}.jpg"
                )
            )
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        # ── Success — link the account ────────────────────────────────────────
        db.add_league_account(
            user['id'], region, game_name, tag_line, puuid,
            summoner_id=None, verified=True,
        )

        # Fetch initial mastery snapshot
        mastery_data = await self.riot_api.get_champion_mastery(puuid, region, 200)
        if mastery_data:
            for champ in mastery_data:
                db.update_champion_mastery(
                    user['id'],
                    champ['championId'],
                    champ['championPoints'],
                    champ['championLevel'],
                    champ.get('chestGranted', False),
                    champ.get('tokensEarned', 0),
                    champ.get('lastPlayTime'),
                )

        if interaction.guild:
            db.add_guild_member(interaction.guild.id, user['id'])

        db.delete_verification_code(user['id'])

        try:
            from bot import update_user_rank_roles
            guild_id = interaction.guild.id if interaction.guild else None
            await update_user_rank_roles(interaction.user.id, guild_id)
        except Exception as e:
            logger.warning("Failed to update rank roles: %s", e)

        logger.info("✅ Verified: %s#%s (%s) for %s", game_name, tag_line, region, interaction.user)

        embed = discord.Embed(
            title="✅ Account Verified!",
            description=f"**{game_name}#{tag_line}** has been linked to your Discord account.",
            color=0x00FF00,
        )
        embed.add_field(
            name="Account",
            value=f"📍 Region: **{region.upper()}**\n🎉 You can now change your icon back!",
            inline=False,
        )
        embed.add_field(
            name="Roles updated",
            value="Your Discord rank and region roles have been automatically updated.",
            inline=False,
        )
        if mastery_data:
            total_pts = sum(c['championPoints'] for c in mastery_data)
            pts_str = f"{total_pts / 1_000_000:.1f}M" if total_pts >= 1_000_000 else f"{total_pts / 1000:.0f}K"
            embed.add_field(
                name="Mastery snapshot",
                value=f"**{len(mastery_data)}** champions · **{pts_str}** total points",
                inline=False,
            )
        embed.add_field(
            name="Get started",
            value=(
                "• `/profile` — Your stats\n"
                "• `/stats [champion]` — Champion performance\n"
                "• `/lp` — Today's LP changes\n"
                "• `/matches` — Match history"
            ),
            inline=False,
        )
        embed.set_footer(text="Use /accounts to manage multiple linked accounts")

        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="setmain", description="Set your main Riot account")
    @app_commands.describe(riot_id="Riot ID of the account to set as main (Name#TAG)")
    async def setmain(self, interaction: discord.Interaction, riot_id: str):
        """Set a main account from your linked accounts"""
        await interaction.response.defer(ephemeral=True)
        
        db = get_db()
        
        # Get user from database
        db_user = db.get_user_by_discord_id(interaction.user.id)
        
        if not db_user:
            await interaction.followup.send("❌ You don't have any linked accounts!", ephemeral=True)
            return
        
        # Get all user accounts
        all_accounts = db.get_user_accounts(db_user['id'])
        
        if not all_accounts or len(all_accounts) == 0:
            await interaction.followup.send("❌ You don't have any linked accounts!", ephemeral=True)
            return
        
        # Parse riot_id
        if '#' not in riot_id:
            await interaction.followup.send("❌ Invalid Riot ID format! Use `Name#TAG`", ephemeral=True)
            return
        
        game_name, tagline = riot_id.split('#', 1)
        
        # Find matching account
        target_account = None
        for acc in all_accounts:
            if acc['riot_id_game_name'].lower() == game_name.lower() and acc['riot_id_tagline'].lower() == tagline.lower():
                target_account = acc
                break
        
        if not target_account:
            embed = discord.Embed(
                title="❌ Account Not Found",
                description=f"The account **{riot_id}** is not linked to your Discord account.",
                color=0xFF0000
            )
            
            if all_accounts:
                account_list = "\n".join([
                    f"• **{acc['riot_id_game_name']}#{acc['riot_id_tagline']}** ({acc['region'].upper()})"
                    for acc in all_accounts
                ])
                embed.add_field(
                    name="Your Linked Accounts",
                    value=account_list,
                    inline=False
                )
            
            await interaction.followup.send(embed=embed, ephemeral=True)
            return
        
        # Check if account is verified
        if not target_account.get('verified'):
            await interaction.followup.send(
                f"❌ The account **{riot_id}** must be verified before it can be set as primary!\n"
                f"Use `/verifyacc` to verify this account first.",
                ephemeral=True
            )
            return
        
        # Set as primary
        try:
            success = db.set_primary_account(db_user['id'], target_account['id'])
            
            if not success:
                await interaction.followup.send("❌ An error occurred while updating your primary account.", ephemeral=True)
                return
            
            embed = discord.Embed(
                title="✅ Primary Account Updated!",
                description=f"**{target_account['riot_id_game_name']}#{target_account['riot_id_tagline']}** ({target_account['region'].upper()}) is now your primary account.",
                color=0x00FF00
            )
            
            embed.add_field(
                name="What does this mean?",
                value="• This account will be shown in `/profile`\n"
                      "• Stats commands will default to this account\n"
                      "• You can still access other accounts by specifying them",
                inline=False
            )
            
            await interaction.followup.send(embed=embed, ephemeral=True)
            
        except Exception as e:
            logger.error(f"Error setting primary account: {e}")
            try:
                await interaction.followup.send("❌ An error occurred while updating your primary account.", ephemeral=True)
            except Exception:
                pass
    
    @app_commands.command(name="profile", description="Explore ranks, mastery, match history and performance by queue")
    @app_commands.describe(user="Whose profile to open (defaults to you)")
    async def profile(self, interaction: discord.Interaction, user: Optional[discord.User] = None):
        await interaction.response.defer()
        target = user or interaction.user

        def accounts_for_profile():
            db = get_db()
            owner = db.get_user_by_discord_id(target.id)
            accounts = db.get_visible_user_accounts(owner["id"]) if owner else []
            return [a for a in accounts if a.get("verified") and a.get("show_in_profile", True)]

        try:
            accounts = await asyncio.to_thread(accounts_for_profile)
            if not accounts:
                message = "No visible verified Riot account for this player."
                if target.id == interaction.user.id:
                    message = ("**Set up your League profile**\n"
                               "1. Link your Riot ID with `/link`.\n"
                               "2. Change your summoner icon, then use `/verifyacc`.\n"
                               "3. Choose a visible account in `/accounts`.")
                await interaction.edit_original_response(content=message)
                return
            data = ProfileData(accounts)
            await data.load(self.riot_api)
            view = ProfileView(self, target, interaction.user.id, data)
            embed, files = await view.render()
            if data.pending:
                # Display rank and mastery immediately while fetching the first batch.
                await interaction.edit_original_response(embed=embed)
                await data.more(self.riot_api)
                view.update_navigation_buttons()
                embed, files = await view.render()
            try:
                view.message = await interaction.edit_original_response(embed=embed, attachments=files, view=view)
            finally:
                for file in files:
                    file.close()
        except Exception:
            logger.exception("Could not open League profile")
            await interaction.edit_original_response(
                content="Could not load this profile. Please try again later.", embed=None, view=None
            )

    @app_commands.command(name="decay", description="Check LP decay status (Diamond+) with notification controls")
    @app_commands.describe(user="The user to check (defaults to yourself)")
    async def decay(self, interaction: discord.Interaction, user: Optional[discord.User] = None):
        """Check decay status with notification toggle buttons"""
        await interaction.response.defer()

        target = user or interaction.user
        db = get_db()

        db_user = db.get_user_by_discord_id(target.id)

        if not db_user:
            embed = discord.Embed(
                title="❌ No Account Linked",
                description=f"{'You' if target == interaction.user else target.mention} {'have' if target == interaction.user else 'has'} not linked any League of Legends accounts yet.",
                color=0xFF0000
            )

            if target == interaction.user:
                embed.add_field(
                    name="📝 How to Link Your Account",
                    value=(
                        "**Step 1:** Get your Riot ID (Name#TAG)\n"
                        "`/link riot_id:<Name#TAG> region:<region>`\n\n"
                        "**Step 2:** Change your in-game profile icon\n"
                        "(as instructed by the bot)\n\n"
                        "**Step 3:** Verify your account\n"
                        "`/verifyacc`\n\n"
                        "**Supported Regions:** na, euw, eune, kr, jp, br, lan, las, oce, tr, ru"
                    ),
                    inline=False
                )
            else:
                embed.description += f"\n\n**Tell them to use `/link` to connect their account!**"

            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        all_accounts = db.get_user_accounts(db_user['id'])
        if not all_accounts:
            await interaction.followup.send("❌ No linked accounts found!", ephemeral=True)
            return

        try:
            rank_color_map = {
                'IRON': 0x75351B,
                'BRONZE': 0xCD7F32,
                'SILVER': 0xC0C0C0,
                'GOLD': 0xFFD700,
                'PLATINUM': 0x00D1FF,
                'EMERALD': 0x50C878,
                'DIAMOND': 0x0A6FA5,
                'MASTER': 0x1B1221,
                'GRANDMASTER': 0xFF4444,
                'CHALLENGER': 0x6B5B95
            }

            decay_tiers = ['DIAMOND', 'MASTER', 'GRANDMASTER', 'CHALLENGER']
            diamond_accounts = []

            for account in all_accounts:
                try:
                    rank_stats = await self.riot_api.get_ranked_stats_by_puuid(account['puuid'], account['region'])
                    if not rank_stats:
                        continue

                    solo_rank = next((r for r in rank_stats if r.get('queueType') == 'RANKED_SOLO_5x5'), None)
                    if not solo_rank:
                        continue

                    tier = solo_rank.get('tier', 'UNRANKED')
                    if tier not in decay_tiers:
                        continue

                    rank = solo_rank.get('rank', '')
                    lp = solo_rank.get('leaguePoints', 0)
                    wins = solo_rank.get('wins', 0)
                    losses = solo_rank.get('losses', 0)

                    decay_status = await self.riot_api.check_decay_status(account['puuid'], account['region'])
                    riot_id = await self.riot_api.get_riot_id_from_puuid(account['puuid'])
                    rank_display_name = f"{riot_id['gameName']}#{riot_id['tagLine']}" if riot_id else account['riot_id']

                    days_remaining = decay_status.get('days_remaining')
                    at_risk = decay_status.get('at_risk', False)
                    max_bank = decay_status.get('max_bank', 28)

                    diamond_accounts.append({
                        'account': account,
                        'riot_id': rank_display_name,
                        'tier': tier,
                        'rank': rank,
                        'lp': lp,
                        'wins': wins,
                        'losses': losses,
                        'days_remaining': days_remaining,
                        'at_risk': at_risk,
                        'max_bank': max_bank,
                        'decay_status': decay_status
                    })
                except Exception as e:
                    logger.warning(f"Error checking decay for account {account['puuid']}: {e}")
                    continue

            if not diamond_accounts:
                embed = discord.Embed(
                    title="📊 Decay Check",
                    description=f"**Account Owner:** {'You' if target == interaction.user else target.mention}",
                    color=0x99AAB5
                )
                embed.add_field(name="Status", value="📭 No Diamond+ accounts found", inline=False)
                embed.set_footer(text="Decay only applies to Diamond and above")
                await interaction.followup.send(embed=embed)
                return

            base_color = rank_color_map.get(diamond_accounts[0]['tier'], 0x99AAB5)
            embed = discord.Embed(
                title=f"💎 LP Decay Tracker",
                description=f"{'Your' if target == interaction.user else f'{target.mention}'}s Diamond+ Accounts",
                color=base_color
            )
            embed.set_thumbnail(url=target.display_avatar.url)

            for i, acc_data in enumerate(diamond_accounts):
                decay_status = acc_data['decay_status']
                tier_str = decay_status.get('tier', 'UNKNOWN')
                lp = decay_status.get('lp', 0)
                days_remaining = decay_status.get('days_remaining', 0)
                at_risk = decay_status.get('at_risk', False)
                max_bank = decay_status.get('max_bank', 0)
                lp_loss_per_day = decay_status.get('lp_loss_per_day', 0)
                days_per_game = decay_status.get('days_per_game', 0)
                days_until_demote = decay_status.get('days_until_demote', 0)

                rank_icon = RANK_EMOJIS.get(acc_data['tier'], "🎖️")
                wins = acc_data['wins']
                losses = acc_data['losses']
                total_games = wins + losses
                winrate = (wins / total_games * 100) if total_games > 0 else 0

                # Progress bar for bank
                bar_length = 15
                filled = int((days_remaining / max_bank) * bar_length) if max_bank > 0 else 0
                filled = min(filled, bar_length)
                bar = "█" * filled + "░" * (bar_length - filled)

                # Status with color
                if at_risk and days_remaining == 0:
                    status_emoji = "🚨"
                    status_text = f"**DECAY ACTIVE!** ⏰ {days_until_demote}d until demotion"
                    field_color_code = "🔴"
                elif at_risk and days_remaining <= 2:
                    status_emoji = "⚠️"
                    status_text = f"**CRITICAL** - Only {days_remaining}d left!"
                    field_color_code = "🔴"
                elif at_risk and days_remaining <= 5:
                    status_emoji = "⚡"
                    status_text = f"**WARNING** - {days_remaining}/{max_bank}d bank"
                    field_color_code = "🟠"
                elif at_risk and days_remaining <= 10:
                    status_emoji = "💛"
                    status_text = f"**CAUTION** - {days_remaining}/{max_bank}d bank"
                    field_color_code = "🟡"
                else:
                    status_emoji = "✅"
                    status_text = f"**SAFE** - {days_remaining}/{max_bank}d bank"
                    field_color_code = "🟢"

                account_info = (
                    f"{rank_icon} **{tier_str} {lp} LP** • {wins}W {losses}L ({winrate:.1f}%)\n"
                    f"{field_color_code} `{bar}` {days_remaining}/{max_bank}\n"
                    f"{status_emoji} {status_text}\n"
                    f"⏸️ +{days_per_game}d per game • 📉 {lp_loss_per_day} LP/day"
                )

                embed.add_field(
                    name=f"🎮 {acc_data['riot_id']} ({acc_data['account']['region'].upper()})",
                    value=account_info,
                    inline=False
                )

                if i < len(diamond_accounts) - 1:
                    embed.add_field(name="", value="", inline=False)

                if target == interaction.user:
                    db.enable_decay_notifications(db_user['id'], acc_data['account']['puuid'], target.id, acc_data['account']['region'])

            embed.add_field(
                name="📚 How Decay Works",
                value=(
                    "**Diamond:** Start with 28 days • Gain 7 per game • Lose 50 LP/day\n"
                    "**Master+:** Start with 14 days • Gain 1 per game • Lose 75 LP/day\n"
                    "⏱️ Tracked from your 20 most recent solo ranked games"
                ),
                inline=False
            )

            embed.set_footer(text=f"💾 Refreshed now • {len(diamond_accounts)} account{'s' if len(diamond_accounts) != 1 else ''}")
            embed.color = base_color

            if target == interaction.user:
                view = DecayNotificationView(self.bot, interaction.user.id)
                await interaction.followup.send(embed=embed, view=view)
            else:
                await interaction.followup.send(embed=embed)

        except Exception as e:
            logger.error(f"Error in decay: {e}")
            embed = discord.Embed(
                title="❌ Error Checking Decay Status",
                description=f"Failed to retrieve decay information: {str(e)[:100]}",
                color=0xFF0000
            )
            await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="card", description="Show a player card with ranks, recent form and top champion mastery")
    @app_commands.describe(user="Whose card to show (defaults to you)")
    async def card(self, interaction: discord.Interaction, user: Optional[discord.User] = None):
        await self.send_card(interaction, user or interaction.user)

    async def send_card(self, interaction: discord.Interaction, target: discord.User):
        """Recheck visibility even when a card is requested from an older profile."""
        await interaction.response.defer(thinking=True)
        try:
            account = await asyncio.to_thread(visible_account, target.id)
            if not account:
                message = "No visible verified Riot account."
                if target.id == interaction.user.id:
                    message += " Check /accounts or use /link and /verifyacc."
                await interaction.edit_original_response(content=message)
                return
            buffer = await build_card(self.riot_api, account)
            file = discord.File(buffer, filename="hexrtbrxen-card.png")
            try:
                await interaction.edit_original_response(attachments=[file])
            finally:
                file.close()
        except Exception:
            logger.exception("Could not create player card")
            await interaction.edit_original_response(content="Could not create the card. Please try again later.")

    @app_commands.command(name="unlink", description="Unlink one account or all your linked Riot accounts")
    @app_commands.describe(
        riot_id="Specific Riot ID to unlink (Name#TAG). Leave empty to unlink all accounts.",
        region="Optional region when the same Riot ID exists on multiple regions"
    )
    @app_commands.choices(region=[
        app_commands.Choice(name="EUNE", value="eune"),
        app_commands.Choice(name="EUW", value="euw"),
        app_commands.Choice(name="NA", value="na"),
        app_commands.Choice(name="KR", value="kr"),
        app_commands.Choice(name="BR", value="br"),
        app_commands.Choice(name="JP", value="jp"),
        app_commands.Choice(name="LAN", value="lan"),
        app_commands.Choice(name="LAS", value="las"),
        app_commands.Choice(name="OCE", value="oce"),
        app_commands.Choice(name="TR", value="tr"),
        app_commands.Choice(name="RU", value="ru"),
        app_commands.Choice(name="PH", value="ph"),
        app_commands.Choice(name="SG", value="sg"),
        app_commands.Choice(name="TH", value="th"),
        app_commands.Choice(name="TW", value="tw"),
        app_commands.Choice(name="VN", value="vn"),
    ])
    async def unlink(self, interaction: discord.Interaction, riot_id: Optional[str] = None, region: Optional[str] = None):
        """Unlink selected Riot account or all linked accounts."""
        db = get_db()
        
        user = db.get_user_by_discord_id(interaction.user.id)
        
        if not user:
            await interaction.response.send_message(
                "❌ You don't have a linked account!",
                ephemeral=True
            )
            return
        
        all_accounts = db.get_user_accounts(user['id'])

        if not all_accounts:
            await interaction.response.send_message(
                "❌ No linked account found!",
                ephemeral=True
            )
            return

        # If no specific Riot ID provided, keep old behavior: unlink all accounts.
        if not riot_id:
            deleted_count = len(all_accounts)
            db.delete_account(user['id'])
            await interaction.response.send_message(
                f"✅ Unlinked all linked accounts ({deleted_count}).",
                ephemeral=True
            )
            return

        if '#' not in riot_id:
            await interaction.response.send_message(
                "❌ Invalid Riot ID format! Use `Name#TAG`.",
                ephemeral=True
            )
            return

        game_name, tagline = riot_id.split('#', 1)
        region_filter = region.lower() if region else None

        candidates = [
            acc for acc in all_accounts
            if acc['riot_id_game_name'].lower() == game_name.lower()
            and acc['riot_id_tagline'].lower() == tagline.lower()
            and (region_filter is None or acc['region'].lower() == region_filter)
        ]

        if not candidates:
            await interaction.response.send_message(
                f"❌ Account **{riot_id}**{f' ({region.upper()})' if region else ''} is not linked to your profile.",
                ephemeral=True
            )
            return

        if len(candidates) > 1 and not region_filter:
            regions = ", ".join(sorted({acc['region'].upper() for acc in candidates}))
            await interaction.response.send_message(
                f"❌ Multiple accounts match **{riot_id}**. Specify `region` ({regions}).",
                ephemeral=True
            )
            return

        target = candidates[0]
        deleted = db.delete_specific_account(
            user['id'],
            target['riot_id_game_name'],
            target['riot_id_tagline'],
            target['region']
        )

        if not deleted:
            await interaction.response.send_message(
                "❌ Failed to unlink selected account. Try again.",
                ephemeral=True
            )
            return

        # Ensure user still has a primary account if any accounts remain.
        remaining_accounts = db.get_user_accounts(user['id'])
        if remaining_accounts and not any(acc.get('primary_account') for acc in remaining_accounts):
            db.set_primary_account(user['id'], remaining_accounts[0]['id'])

        await interaction.response.send_message(
            f"✅ Unlinked **{target['riot_id_game_name']}#{target['riot_id_tagline']}** ({target['region'].upper()}).",
            ephemeral=True
        )

    @app_commands.command(name="forcelink", description="[OWNER ONLY] Force link a Riot account without verification")
    @app_commands.describe(
        user="The Discord user to link for",
        riot_id="Riot ID (GameName#TAG, e.g. Hide on bush#KR1)",
        region="Region"
    )
    @app_commands.choices(region=[
        app_commands.Choice(name="EUNE", value="eune"),
        app_commands.Choice(name="EUW", value="euw"),
        app_commands.Choice(name="NA", value="na"),
        app_commands.Choice(name="KR", value="kr"),
        app_commands.Choice(name="BR", value="br"),
        app_commands.Choice(name="JP", value="jp"),
        app_commands.Choice(name="LAN", value="lan"),
        app_commands.Choice(name="LAS", value="las"),
        app_commands.Choice(name="OCE", value="oce"),
        app_commands.Choice(name="TR", value="tr"),
        app_commands.Choice(name="RU", value="ru"),
        app_commands.Choice(name="PH", value="ph"),
        app_commands.Choice(name="SG", value="sg"),
        app_commands.Choice(name="TH", value="th"),
        app_commands.Choice(name="TW", value="tw"),
        app_commands.Choice(name="VN", value="vn"),
    ])
    async def forcelink(self, interaction: discord.Interaction, user: discord.User, riot_id: str, region: str):
        """Force link an account without verification (owner only)"""
        
        # Import admin permissions check
        from permissions import has_admin_permissions
        
        if not has_admin_permissions(interaction):
            await interaction.response.send_message("❌ This command requires admin permissions!", ephemeral=True)
            return
        
        await interaction.response.defer(ephemeral=True)
        
        # Parse Riot ID
        if '#' not in riot_id:
            await interaction.followup.send("❌ Invalid format! Use: GameName#TAG", ephemeral=True)
            return
        
        game_name, tagline = riot_id.split('#', 1)
        region = region.lower()
        
        # Validate region
        valid_regions = ['br', 'eune', 'euw', 'jp', 'kr', 'lan', 'las', 'na', 'oce', 'tr', 'ru', 'ph', 'sg', 'th', 'tw', 'vn']
        if region not in valid_regions:
            await interaction.followup.send(f"❌ Invalid region! Valid: {', '.join(valid_regions)}", ephemeral=True)
            return
        
        # Get account data from Riot API (try specified region first, then global fallback)
        account_data = await self.riot_api.get_account_by_riot_id(game_name, tagline, region)
        if not account_data:
            # Fallback: try all routings regardless of provided region
            account_data = await self.riot_api.get_account_by_riot_id(game_name, tagline, None)
        
        if not account_data:
            await interaction.followup.send(f"❌ Account not found after global fallback: {game_name}#{tagline}", ephemeral=True)
            return
        
        puuid = account_data['puuid']
        
        # Get summoner data
        summoner_data = await self.riot_api.get_summoner_by_puuid(puuid, region)
        
        if not summoner_data:
            await interaction.followup.send(f"❌ Could not fetch summoner data for {game_name}#{tagline}", ephemeral=True)
            return
        
        # Get or create user in database
        db = get_db()
        db_user_id = db.get_or_create_user(user.id)
        
        # Add account directly as verified (skip verification step)
        db.add_league_account(
            user_id=db_user_id,
            region=region,
            game_name=game_name,
            tagline=tagline,
            puuid=puuid,
            summoner_id=summoner_data.get('id'),  # Use .get() as it may not exist
            summoner_level=summoner_data.get('summonerLevel', 1),
            verified=True  # Force verified
        )
        
        await interaction.followup.send(
            f"✅ Force-linked **{game_name}#{tagline}** ({region.upper()}) to {user.mention}\n"
            f"Level: {summoner_data.get('summonerLevel', 'Unknown')} • PUUID: {puuid[:20]}...",
            ephemeral=True
        )

    @app_commands.command(name="forceunlink", description="[OWNER ONLY] Force unlink a Riot account from a user")
    @app_commands.describe(
        user="The Discord user to unlink",
        riot_id="Riot ID (GameName#TAG) - optional, unlinks all if not specified",
        region="Region - optional, required if riot_id is specified"
    )
    @app_commands.choices(region=[
        app_commands.Choice(name="EUNE", value="eune"),
        app_commands.Choice(name="EUW", value="euw"),
        app_commands.Choice(name="NA", value="na"),
        app_commands.Choice(name="KR", value="kr"),
        app_commands.Choice(name="BR", value="br"),
        app_commands.Choice(name="JP", value="jp"),
        app_commands.Choice(name="LAN", value="lan"),
        app_commands.Choice(name="LAS", value="las"),
        app_commands.Choice(name="OCE", value="oce"),
        app_commands.Choice(name="TR", value="tr"),
        app_commands.Choice(name="RU", value="ru"),
        app_commands.Choice(name="PH", value="ph"),
        app_commands.Choice(name="SG", value="sg"),
        app_commands.Choice(name="TH", value="th"),
        app_commands.Choice(name="TW", value="tw"),
        app_commands.Choice(name="VN", value="vn"),
    ])
    async def forceunlink(self, interaction: discord.Interaction, user: discord.User, riot_id: str = None, region: str = None):
        """Force unlink an account without user confirmation (owner only)"""
        
        # Import admin permissions check
        from permissions import has_admin_permissions
        
        if not has_admin_permissions(interaction):
            await interaction.response.send_message("❌ This command requires admin permissions!", ephemeral=True)
            return
        
        await interaction.response.defer(ephemeral=True)
        
        # Get database user
        db = get_db()
        db_user = db.get_user_by_discord_id(user.id)
        
        if not db_user:
            await interaction.followup.send(
                f"❌ {user.mention} doesn't have a linked account!",
                ephemeral=True
            )
            return
        
        # If riot_id is specified, validate and delete specific account
        if riot_id:
            # Parse Riot ID
            if '#' not in riot_id:
                await interaction.followup.send("❌ Invalid format! Use: GameName#TAG", ephemeral=True)
                return
            
            if not region:
                await interaction.followup.send("❌ Region is required when specifying a Riot ID!", ephemeral=True)
                return
            
            game_name, tagline = riot_id.split('#', 1)
            region = region.lower()
            
            # Get all accounts to check if this one exists
            all_accounts = db.get_all_accounts(db_user['id'])
            account_to_delete = None
            
            for acc in all_accounts:
                if (acc['riot_id_game_name'] == game_name and 
                    acc['riot_id_tagline'] == tagline and 
                    acc['region'] == region):
                    account_to_delete = acc
                    break
            
            if not account_to_delete:
                # List available accounts
                accounts_list = "\n".join([
                    f"• {acc['riot_id_game_name']}#{acc['riot_id_tagline']} ({acc['region'].upper()})"
                    for acc in all_accounts
                ])
                await interaction.followup.send(
                    f"❌ Account not found: **{game_name}#{tagline}** ({region.upper()})\n\n"
                    f"Available accounts for {user.mention}:\n{accounts_list}",
                    ephemeral=True
                )
                return
            
            # Delete specific account
            success = db.delete_specific_account(db_user['id'], game_name, tagline, region)
            
            if success:
                account_info = f"{game_name}#{tagline} ({region.upper()})"
                remaining_accounts = db.get_all_accounts(db_user['id'])
                
                if remaining_accounts:
                    await interaction.followup.send(
                        f"✅ Force-unlinked **{account_info}** from {user.mention}\n"
                        f"Remaining accounts: {len(remaining_accounts)}",
                        ephemeral=True
                    )
                else:
                    await interaction.followup.send(
                        f"✅ Force-unlinked **{account_info}** from {user.mention}\n"
                        f"ℹ️ User has no remaining accounts",
                        ephemeral=True
                    )
            else:
                await interaction.followup.send(
                    f"❌ Failed to unlink account",
                    ephemeral=True
                )
        else:
            # No specific account - delete all accounts (old behavior)
            all_accounts = db.get_all_accounts(db_user['id'])
            
            if not all_accounts:
                await interaction.followup.send(
                    f"❌ No linked accounts found for {user.mention}!",
                    ephemeral=True
                )
                return
            
            # List all accounts that will be deleted
            accounts_list = "\n".join([
                f"• {acc['riot_id_game_name']}#{acc['riot_id_tagline']} ({acc['region'].upper()})"
                for acc in all_accounts
            ])
            
            # Delete all accounts
            db.delete_account(db_user['id'])
            
            await interaction.followup.send(
                f"✅ Force-unlinked **ALL accounts** ({len(all_accounts)}) from {user.mention}:\n{accounts_list}",
                ephemeral=True
            )

    async def region_autocomplete_batch(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        """Autocomplete for region parameter"""
        regions = [
            ('EUNE', 'eune'), ('EUW', 'euw'), ('NA', 'na'), ('KR', 'kr'),
            ('BR', 'br'), ('JP', 'jp'), ('LAN', 'lan'), ('LAS', 'las'),
            ('OCE', 'oce'), ('TR', 'tr'), ('RU', 'ru'), ('PH', 'ph'),
            ('SG', 'sg'), ('TH', 'th'), ('TW', 'tw'), ('VN', 'vn'),
        ]
        return [
            app_commands.Choice(name=name, value=value)
            for name, value in regions
            if current.lower() in name.lower() or current.lower() in value.lower()
        ][:25]

    @app_commands.command(name="batchforcelink", description="Link multiple Riot accounts (Staff only)")
    @app_commands.describe(
        user="Discord user to link accounts for",
        region="Default region (can be overridden per line with format: 'REGION - Name#TAG' or 'Name#TAG REGION')",
        block="Multiline list of accounts. Format: one 'GameName#TAG' per line (uses default region), or 'REGION - GameName#TAG', or 'GameName#TAG REGION'"
    )
    @app_commands.autocomplete(region=region_autocomplete_batch)
    async def batchforcelink(self, interaction: discord.Interaction, user: discord.User, region: str, block: str):
        """Batch force link multiple accounts with global fallback (Staff only)"""
        # Role-based permission check
        allowed_role_ids = {1274834684429209695, 1153030265782927501}
        if not interaction.guild or not any(r.id in allowed_role_ids for r in getattr(interaction.user, 'roles', [])):
            await interaction.response.send_message("❌ You need Staff role to use this command.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)

        lines = [l.strip() for l in block.splitlines() if l.strip()]
        if not lines:
            await interaction.followup.send("❌ No lines provided.", ephemeral=True)
            return

        valid_regions = {'br','eune','euw','jp','kr','lan','las','na','oce','tr','ru','ph','sg','th','tw','vn'}
        
        # Validate default region
        default_region = region.lower()
        if default_region not in valid_regions:
            await interaction.followup.send(f"❌ Invalid default region: {region}", ephemeral=True)
            return

        # Prepare user in DB
        db = get_db()
        db_user_id = db.get_or_create_user(user.id)

        results = []  # (original_line, status, message)
        success = 0
        fail = 0

        async def process_account(game_name: str, tagline: str, region: str):
            nonlocal success, fail
            # Lookup account (region first then global)
            account_data = await self.riot_api.get_account_by_riot_id(game_name, tagline, region)
            if not account_data:
                account_data = await self.riot_api.get_account_by_riot_id(game_name, tagline, None)
            if not account_data:
                fail += 1
                results.append((f"{game_name}#{tagline} {region}", "❌", "Account not found"))
                return
            puuid = account_data['puuid']
            summoner_data = await self.riot_api.get_summoner_by_puuid(puuid, region) or {}
            summoner_level = summoner_data.get('summonerLevel', 1)
            try:
                db.add_league_account(
                    user_id=db_user_id,
                    region=region,
                    game_name=game_name,
                    tagline=tagline,
                    puuid=puuid,
                    summoner_id=summoner_data.get('id'),
                    summoner_level=summoner_level,
                    verified=True
                )
                success += 1
                results.append((f"{game_name}#{tagline} {region}", "✅", f"Level {summoner_level}"))
            except Exception as e:
                fail += 1
                results.append((f"{game_name}#{tagline} {region}", "❌", f"DB error: {e}"))

        # Parse lines
        import re
        parse_pattern_a = re.compile(r"^(?P<region>\w+)\s*-\s*(?P<name>[^#]+)#(?P<tag>\S+)$", re.IGNORECASE)
        parse_pattern_b = re.compile(r"^(?P<name>[^#]+)#(?P<tag>\S+)\s+(?P<region>\w+)$", re.IGNORECASE)
        parse_pattern_simple = re.compile(r"^(?P<name>[^#]+)#(?P<tag>\S+)$", re.IGNORECASE)

        await interaction.followup.send(f"🚀 Processing {len(lines)} accounts...", ephemeral=True)

        for idx, line in enumerate(lines, 1):
            line_region = None
            game_name = None
            tagline = None
            
            # Try parsing with explicit region first (REGION - Name#TAG)
            m = parse_pattern_a.match(line)
            if m:
                line_region = m.group('region').lower()
                game_name = m.group('name').strip()
                tagline = m.group('tag').strip()
            else:
                # Try Name#TAG REGION format
                m = parse_pattern_b.match(line)
                if m:
                    line_region = m.group('region').lower()
                    game_name = m.group('name').strip()
                    tagline = m.group('tag').strip()
                else:
                    # Try simple Name#TAG format (use default region)
                    m = parse_pattern_simple.match(line)
                    if m:
                        line_region = default_region
                        game_name = m.group('name').strip()
                        tagline = m.group('tag').strip()
            
            # Validate parsed data
            if not (line_region and game_name and tagline and '#' not in tagline and line_region in valid_regions):
                fail += 1
                results.append((line, "❌", "Parse/region error"))
                continue
            # Process
            await process_account(game_name, tagline, line_region)
            # Rate limit safety
            await asyncio.sleep(0.6)
            # Periodic progress update every 5 accounts
            if idx % 5 == 0 or idx == len(lines):
                prog = f"⏳ Progress: {idx}/{len(lines)} | ✅ {success} • ❌ {fail}"
                try:
                    await interaction.edit_original_response(content=prog)
                except Exception:
                    pass

        # Build final summary table
        summary_lines = [f"{status} {orig} - {msg}" for (orig, status, msg) in results]
        # Discord field size limits; chunk if necessary
        MAX_FIELD = 950
        chunks = []
        current = []
        length = 0
        for line in summary_lines:
            if length + len(line) + 1 > MAX_FIELD:
                chunks.append("\n".join(current))
                current = [line]
                length = len(line)
            else:
                current.append(line)
                length += len(line) + 1
        if current:
            chunks.append("\n".join(current))

        embed = discord.Embed(
            title="Batch Forcelink Summary",
            description=f"Processed **{len(lines)}** accounts for {user.mention}\n✅ Success: {success} • ❌ Failed: {fail}",
            color=0x1F8EFA if fail == 0 else 0xFFA500
        )
        for i, chunk in enumerate(chunks, 1):
            embed.add_field(name=f"Results {i}", value=chunk or "-", inline=False)
        embed.set_footer(text="Use /accounts to adjust visibility • /setmain to choose primary")
        await interaction.followup.send(embed=embed, ephemeral=True)
    
    @app_commands.command(name="lp", description="View LP gains/losses with detailed analytics")
    @app_commands.describe(
        user="The user to view (defaults to yourself)",
        timeframe="Time period to analyze (default: today)",
        queue="Filter by queue type (default: all)"
    )
    @app_commands.choices(timeframe=[
        app_commands.Choice(name="Today", value="today"),
        app_commands.Choice(name="Yesterday", value="yesterday"),
        app_commands.Choice(name="Last 3 Days", value="3days"),
        app_commands.Choice(name="This Week", value="week"),
        app_commands.Choice(name="Last 7 Days", value="7days"),
        app_commands.Choice(name="This Month", value="month"),
    ])
    @app_commands.choices(queue=[
        app_commands.Choice(name="All Queues", value="all"),
        app_commands.Choice(name="Solo/Duo Only", value="solo"),
        app_commands.Choice(name="Flex Only", value="flex"),
    ])
    async def lp(
        self, 
        interaction: discord.Interaction, 
        user: Optional[discord.User] = None,
        timeframe: Optional[str] = "today",
        queue: Optional[str] = "all"
    ):
        """View LP balance with comprehensive analytics and insights"""
        target_user = user or interaction.user
        logger.info(f"🔍 /lp invoked by {interaction.user} for {target_user} | timeframe={timeframe}, queue={queue}")
        await interaction.response.defer()
        
        # Keep interaction alive with progressive messages
        async def keep_alive():
            messages = [
                "⏳ Fetching LP data...", 
                "📊 Calculating statistics...",
                "🎯 Analyzing performance...",
                "📈 Building insights..."
            ]
            for i, msg in enumerate(messages):
                if i > 0:
                    await asyncio.sleep(2.5)
                try:
                    await interaction.edit_original_response(content=msg)
                except:
                    break
        
        keep_alive_task = asyncio.create_task(keep_alive())
        
        try:
            db = get_db()
            user_data = db.get_user_by_discord_id(target_user.id)
            logger.debug(f"📂 User data fetched: {user_data['id'] if user_data else 'None'}")
            
            if not user_data:
                keep_alive_task.cancel()
                logger.warning(f"⚠️ User {target_user} not found in database")
                await interaction.followup.send(
                    f"❌ {target_user.mention} hasn't linked their account! Use `/link` first.",
                    ephemeral=True
                )
                return
            
            # Get visible accounts for LP calculation
            all_accounts = db.get_visible_user_accounts(user_data['id'])
            logger.debug(f"📋 Found {len(all_accounts)} visible accounts")
            
            if not all_accounts or not any(acc.get('verified') for acc in all_accounts):
                keep_alive_task.cancel()
                logger.warning(f"⚠️ No verified visible accounts for {target_user}")
                await interaction.followup.send(
                    f"❌ {target_user.mention} has no visible verified accounts!\n"
                    "Use `/accounts` to make accounts visible.",
                    ephemeral=True
                )
                return
        
            # Calculate time range based on timeframe
            from datetime import datetime, timedelta
            now = datetime.now()
            logger.debug(f"⏰ Current time: {now}")
            
            if timeframe == "today":
                start_time = now.replace(hour=0, minute=0, second=0, microsecond=0)
                period_name = "Today"
            elif timeframe == "yesterday":
                yesterday = now - timedelta(days=1)
                start_time = yesterday.replace(hour=0, minute=0, second=0, microsecond=0)
                end_time = now.replace(hour=0, minute=0, second=0, microsecond=0)
                period_name = "Yesterday"
            elif timeframe == "3days":
                start_time = now - timedelta(days=3)
                period_name = "Last 3 Days"
            elif timeframe == "week":
                # Start of current week (Monday)
                start_time = now - timedelta(days=now.weekday())
                start_time = start_time.replace(hour=0, minute=0, second=0, microsecond=0)
                period_name = "This Week"
            elif timeframe == "7days":
                start_time = now - timedelta(days=7)
                period_name = "Last 7 Days"
            elif timeframe == "month":
                start_time = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
                period_name = "This Month"
            else:
                start_time = now.replace(hour=0, minute=0, second=0, microsecond=0)
                period_name = "Today"
            
            start_timestamp = int(start_time.timestamp() * 1000)
            end_timestamp = int(now.timestamp() * 1000) if timeframe != "yesterday" else int(end_time.timestamp() * 1000)
            
            logger.info(f"📅 Time range: {start_time} to {now} ({period_name})")
            logger.debug(f"  Timestamps: start={start_timestamp}, end={end_timestamp}")
        
            # Fetch ranked matches from period
            all_ranked_matches = []
            match_count_limit = 50 if timeframe in ["week", "7days", "month"] else 30
            
            logger.debug(f"🔄 Starting match collection (limit={match_count_limit} per account)")
        
            for account in all_accounts:
                if not account.get('verified'):
                    continue
            
                logger.info(f"🔍 Fetching LP data for {account['riot_id_game_name']}#{account['riot_id_tagline']}")
            
                # Get recent matches
                match_ids = await self.riot_api.get_match_history(
                    account['puuid'],
                    account['region'],
                    count=match_count_limit
                )
                
                logger.debug(f"  → Retrieved {len(match_ids) if match_ids else 0} match IDs")
            
                if match_ids:
                    for match_id in match_ids:
                        match_details = await self.riot_api.get_match_details(match_id, account['region'])
                    
                        if not match_details:
                            logger.debug(f"    ⚠️ No details for match {match_id}")
                            continue
                    
                        # Check if match is within time range
                        game_creation = match_details['info'].get('gameCreation', 0)
                        if game_creation < start_timestamp or (timeframe == "yesterday" and game_creation >= end_timestamp):
                            logger.debug(f"    ⏭️ Skipping match {match_id} (outside time range)")
                            continue
                    
                        # Check if it's a ranked match (queue ID 420 = Ranked Solo, 440 = Ranked Flex)
                        queue_id = match_details['info'].get('queueId', 0)
                        if queue_id not in [420, 440]:
                            logger.debug(f"    ⏭️ Skipping match {match_id} (not ranked, queue={queue_id})")
                            continue
                        
                        # Filter by queue if specified
                        if queue == "solo" and queue_id != 420:
                            logger.debug(f"    ⏭️ Skipping match {match_id} (queue filter: solo only)")
                            continue
                        if queue == "flex" and queue_id != 440:
                            logger.debug(f"    ⏭️ Skipping match {match_id} (queue filter: flex only)")
                            continue
                    
                        # Find player data
                        player_data = None
                        for participant in match_details['info']['participants']:
                            if participant['puuid'] == account['puuid']:
                                player_data = participant
                                break
                    
                        if player_data:
                            all_ranked_matches.append({
                                'match': match_details,
                                'player': player_data,
                                'account': account,
                                'timestamp': game_creation,
                                'queue_id': queue_id
                            })
                            logger.debug(f"    ✅ Added match {match_id} ({player_data['championName']})")
        
            logger.info(f"✅ Collected {len(all_ranked_matches)} ranked matches total")
            
            if not all_ranked_matches:
                noted_emoji = "📘"
                queue_text = {
                    "all": "ranked",
                    "solo": "Solo/Duo",
                    "flex": "Flex"
                }.get(queue, "ranked")
                
                embed = discord.Embed(
                    title=f"{noted_emoji} LP Analytics - {period_name}",
                    description=f"**{target_user.display_name}** hasn't played any {queue_text} games in this period.",
                    color=0x808080
                )
                embed.set_footer(text=f"Play some ranked to see your LP gains!")
                message = await interaction.followup.send(embed=embed)
                
                # Auto-delete after 60 seconds
                await asyncio.sleep(60)
                try:
                    await message.delete()
                except:
                    pass
                return
        
            # Sort by timestamp (oldest first)
            all_ranked_matches.sort(key=lambda x: x['timestamp'])
            
            logger.debug(f"📊 Starting comprehensive analytics on {len(all_ranked_matches)} matches")
        
            # COMPREHENSIVE ANALYTICS
            # ========================
            
            # Basic stats
            total_lp_change = 0
            wins = 0
            losses = 0
            solo_wins = 0
            solo_losses = 0
            flex_wins = 0
            flex_losses = 0
            
            # Advanced stats
            champion_stats = {}  # {champion: {'wins': 0, 'losses': 0, 'games': 0}}
            role_stats = {}  # {role: {'wins': 0, 'losses': 0}}
            hourly_stats = {}  # {hour: {'wins': 0, 'losses': 0, 'lp': 0}}
            performance_metrics = {
                'total_kills': 0,
                'total_deaths': 0,
                'total_assists': 0,
                'total_damage': 0,
                'total_gold': 0,
                'total_cs': 0,
                'total_vision': 0,
                'total_duration': 0,
                'mvp_count': 0,  # Most damage/kills in team
                'int_count': 0,  # Most deaths in team
            }
            
            # LP progression tracking
            lp_progression = []  # [(timestamp, cumulative_lp)]
            current_lp = 0
            
            # Streak tracking
            current_streak = 0
            longest_win_streak = 0
            longest_loss_streak = 0
            last_result = None
            
            match_details_list = []
        
            for match_data in all_ranked_matches:
                player = match_data['player']
                match = match_data['match']
                account = match_data['account']
                queue_id = match_data['queue_id']
            
                won = player['win']
                champion = player.get('championName', 'Unknown')
                kills = player['kills']
                deaths = player['deaths']
                assists = player['assists']
                damage = player.get('totalDamageDealtToChampions', 0)
                gold = player.get('goldEarned', 0)
                cs = player.get('totalMinionsKilled', 0) + player.get('neutralMinionsKilled', 0)
                vision_score = player.get('visionScore', 0)
                role = player.get('teamPosition', 'UNKNOWN')
                game_duration = match['info'].get('gameDuration', 0)
            
                # Enhanced LP estimation based on realistic patterns
                # NOTE: Riot API does not provide actual LP gains - this is an educated estimate
                # Real LP depends on: MMR, opponent MMR, winstreaks, rank disparity, etc.
                
                import random
                
                if won:
                    # Win LP ranges: 18-28 LP typically, with most common being 20-24
                    # Higher wins on winstreaks, lower if MMR < rank
                    base_lp = 22
                    variance = random.randint(-3, 4)  # -3 to +4 variance
                    lp_change = max(15, min(28, base_lp + variance))  # Clamp between 15-28
                    
                    wins += 1
                    if queue_id == 420:
                        solo_wins += 1
                    else:
                        flex_wins += 1
                    total_lp_change += lp_change
                else:
                    # Loss LP ranges: -12 to -22 LP typically, with most common being -16 to -20
                    # Lower losses on loss streaks or if MMR > rank
                    base_lp = -18
                    variance = random.randint(-3, 3)  # -3 to +3 variance
                    lp_change = max(-22, min(-12, base_lp + variance))  # Clamp between -22 to -12
                    
                    losses += 1
                    if queue_id == 420:
                        solo_losses += 1
                    else:
                        flex_losses += 1
                    total_lp_change += lp_change
                
                # LP progression
                current_lp += lp_change
                lp_progression.append((match_data['timestamp'], current_lp))
            
                # Champion stats
                if champion not in champion_stats:
                    champion_stats[champion] = {'wins': 0, 'losses': 0, 'games': 0}
                champion_stats[champion]['games'] += 1
                if won:
                    champion_stats[champion]['wins'] += 1
                else:
                    champion_stats[champion]['losses'] += 1
                
                # Role stats
                if role not in role_stats:
                    role_stats[role] = {'wins': 0, 'losses': 0}
                if won:
                    role_stats[role]['wins'] += 1
                else:
                    role_stats[role]['losses'] += 1
                
                # Hourly stats
                match_hour = datetime.fromtimestamp(match_data['timestamp'] / 1000).hour
                if match_hour not in hourly_stats:
                    hourly_stats[match_hour] = {'wins': 0, 'losses': 0, 'lp': 0}
                if won:
                    hourly_stats[match_hour]['wins'] += 1
                else:
                    hourly_stats[match_hour]['losses'] += 1
                hourly_stats[match_hour]['lp'] += lp_change
                
                # Performance metrics
                performance_metrics['total_kills'] += kills
                performance_metrics['total_deaths'] += deaths
                performance_metrics['total_assists'] += assists
                performance_metrics['total_damage'] += damage
                performance_metrics['total_gold'] += gold
                performance_metrics['total_cs'] += cs
                performance_metrics['total_vision'] += vision_score
                performance_metrics['total_duration'] += game_duration
                
                # MVP/Int detection (check if best/worst in team)
                team_participants = [p for p in match['info']['participants'] if p['teamId'] == player['teamId']]
                max_damage_in_team = max([p.get('totalDamageDealtToChampions', 0) for p in team_participants])
                max_deaths_in_team = max([p.get('deaths', 0) for p in team_participants])
                if damage >= max_damage_in_team and max_damage_in_team > 0:
                    performance_metrics['mvp_count'] += 1
                if deaths >= max_deaths_in_team and deaths > 3:  # Only count if 4+ deaths
                    performance_metrics['int_count'] += 1
                
                # Streak tracking
                if last_result is None:
                    current_streak = 1 if won else -1
                elif (won and last_result) or (not won and not last_result):
                    # Continuing streak
                    if won:
                        current_streak += 1
                        longest_win_streak = max(longest_win_streak, current_streak)
                    else:
                        current_streak -= 1
                        longest_loss_streak = max(longest_loss_streak, abs(current_streak))
                else:
                    # Streak broken
                    current_streak = 1 if won else -1
                last_result = won
            
                # Get queue type
                queue_name = "Solo/Duo" if queue_id == 420 else "Flex"
            
                # Champion emoji
                champ_emoji = get_champion_emoji(champion)
            
                # Format LP change
                lp_str = f"+{lp_change}" if lp_change > 0 else str(lp_change)
                result_emoji = get_other_emoji('win') if won else get_other_emoji('loss')
            
                match_details_list.append({
                    'emoji': result_emoji,
                    'champ_emoji': champ_emoji,
                    'champion': champion,
                    'kda': f"{kills}/{deaths}/{assists}",
                    'lp_change': lp_str,
                    'queue': queue_name,
                    'won': won,
                    'damage': damage,
                    'vision': vision_score,
                    'cs': cs
                })
        
            # Calculate averages
            games_played = wins + losses
            avg_kills = performance_metrics['total_kills'] / games_played if games_played > 0 else 0
            avg_deaths = performance_metrics['total_deaths'] / games_played if games_played > 0 else 0
            avg_assists = performance_metrics['total_assists'] / games_played if games_played > 0 else 0
            kda_ratio = (avg_kills + avg_assists) / avg_deaths if avg_deaths > 0 else avg_kills + avg_assists
            avg_damage = performance_metrics['total_damage'] / games_played if games_played > 0 else 0
            avg_vision = performance_metrics['total_vision'] / games_played if games_played > 0 else 0
            avg_cs = performance_metrics['total_cs'] / games_played if games_played > 0 else 0
            
            # Find peak and valley LP
            peak_lp = max([lp for _, lp in lp_progression]) if lp_progression else 0
            valley_lp = min([lp for _, lp in lp_progression]) if lp_progression else 0
            
            logger.info(f"📊 Analytics complete: {games_played} games, {wins}W-{losses}L, {total_lp_change:+d} LP")
            logger.debug(f"  Champion pool: {len(champion_stats)} unique champions")
            logger.debug(f"  Role distribution: {len(role_stats)} roles played")
            logger.debug(f"  Hour distribution: {len(hourly_stats)} different hours")
            logger.debug(f"  Streaks: Win={longest_win_streak}, Loss={longest_loss_streak}")
            logger.debug(f"  Performance: KDA={kda_ratio:.2f}, Damage={avg_damage:.0f}, Vision={avg_vision:.1f}, CS={avg_cs:.0f}")
            
            # Create comprehensive embed
            logger.debug(f"🎨 Building embed with {len(champion_stats)} champions, {len(hourly_stats)} hours")
            if total_lp_change > 0:
                embed_color = 0x00FF00  # Green for positive
                balance_emoji = "📈"
                trend_text = "Climbing"
            elif total_lp_change < 0:
                embed_color = 0xFF0000  # Red for negative
                balance_emoji = "📉"
                trend_text = "Falling"
            else:
                embed_color = 0x808080  # Gray for neutral
                balance_emoji = "➖"
                trend_text = "Stable"
        
            winrate = (wins / games_played * 100) if games_played > 0 else 0
            
            embed = discord.Embed(
                title=f"{balance_emoji} LP Analytics - {period_name}",
                description=f"**{target_user.display_name}**'s ranked performance ({trend_text})\n*LP gains are estimated based on typical patterns*",
                color=embed_color
            )
        
            # ==== OVERVIEW SECTION ====
            lp_display = f"+{total_lp_change}" if total_lp_change > 0 else str(total_lp_change)
            overview_lines = [
                f"**LP Change:** {lp_display} LP",
                f"**Record:** {wins}W - {losses}L ({winrate:.1f}%)",
                f"**Games:** {games_played}"
            ]
            
            if peak_lp > 0 or valley_lp < 0:
                overview_lines.append(f"**Peak:** +{peak_lp} LP | **Valley:** {valley_lp} LP")
            
            # Current streak
            if current_streak > 1:
                overview_lines.append(f"**Streak:** 🔥 {current_streak} Wins")
            elif current_streak < -1:
                overview_lines.append(f"**Streak:** ❄️ {abs(current_streak)} Losses")
            
            embed.add_field(
                name="📊 Overview",
                value="\n".join(overview_lines),
                inline=False
            )
            
            # ==== QUEUE BREAKDOWN (if not filtered) ====
            if queue == "all" and (solo_wins + solo_losses > 0 or flex_wins + flex_losses > 0):
                queue_lines = []
                if solo_wins + solo_losses > 0:
                    solo_wr = (solo_wins / (solo_wins + solo_losses) * 100) if (solo_wins + solo_losses) > 0 else 0
                    solo_lp = (solo_wins * 22) + (solo_losses * -18)
                    solo_lp_str = f"+{solo_lp}" if solo_lp > 0 else str(solo_lp)
                    queue_lines.append(f"**Solo/Duo:** {solo_wins}W-{solo_losses}L ({solo_wr:.0f}%) • {solo_lp_str} LP")
                if flex_wins + flex_losses > 0:
                    flex_wr = (flex_wins / (flex_wins + flex_losses) * 100) if (flex_wins + flex_losses) > 0 else 0
                    flex_lp = (flex_wins * 22) + (flex_losses * -18)
                    flex_lp_str = f"+{flex_lp}" if flex_lp > 0 else str(flex_lp)
                    queue_lines.append(f"**Flex:** {flex_wins}W-{flex_losses}L ({flex_wr:.0f}%) • {flex_lp_str} LP")
                
                if queue_lines:
                    embed.add_field(
                        name="🎮 Queue Breakdown",
                        value="\n".join(queue_lines),
                        inline=False
                    )
            
            # ==== PERFORMANCE METRICS ====
            perf_lines = [
                f"**KDA:** {avg_kills:.1f} / {avg_deaths:.1f} / {avg_assists:.1f} ({kda_ratio:.2f} ratio)",
                f"**Avg Damage:** {avg_damage:,.0f}",
                f"**Avg Vision:** {avg_vision:.1f}",
                f"**Avg CS:** {avg_cs:.0f}"
            ]
            
            if performance_metrics['mvp_count'] > 0 or performance_metrics['int_count'] > 0:
                perf_lines.append(f"**MVP Games:** {performance_metrics['mvp_count']} | **Int Games:** {performance_metrics['int_count']}")
            
            embed.add_field(
                name="⚡ Performance",
                value="\n".join(perf_lines),
                inline=False
            )
            
            # ==== CHAMPION POOL (Top 5) ====
            if champion_stats:
                sorted_champs = sorted(champion_stats.items(), key=lambda x: x[1]['games'], reverse=True)[:5]
                champ_lines = []
                for champ, stats in sorted_champs:
                    champ_wr = (stats['wins'] / stats['games'] * 100) if stats['games'] > 0 else 0
                    champ_emoji = get_champion_emoji(champ)
                    champ_lines.append(
                        f"{champ_emoji} **{champ}** - {stats['wins']}W-{stats['losses']}L ({champ_wr:.0f}%)"
                    )
                
                if champ_lines:
                    embed.add_field(
                        name="🏆 Champion Pool",
                        value="\n".join(champ_lines),
                        inline=False
                    )
            
            # ==== BEST HOURS (Top 3) ====
            if len(hourly_stats) >= 2:
                sorted_hours = sorted(hourly_stats.items(), key=lambda x: x[1]['lp'], reverse=True)[:3]
                hour_lines = []
                for hour, stats in sorted_hours:
                    hour_wr = (stats['wins'] / (stats['wins'] + stats['losses']) * 100) if (stats['wins'] + stats['losses']) > 0 else 0
                    hour_lp_str = f"+{stats['lp']}" if stats['lp'] > 0 else str(stats['lp'])
                    hour_lines.append(
                        f"**{hour:02d}:00-{hour+1:02d}:00** - {stats['wins']}W-{stats['losses']}L ({hour_wr:.0f}%) • {hour_lp_str} LP"
                    )
                
                if hour_lines:
                    embed.add_field(
                        name="🕐 Best Hours",
                        value="\n".join(hour_lines),
                        inline=False
                    )
            
            # ==== STREAK INFO ====
            if longest_win_streak >= 3 or longest_loss_streak >= 3:
                streak_lines = []
                if longest_win_streak >= 3:
                    streak_lines.append(f"**Longest Win Streak:** 🔥 {longest_win_streak} games")
                if longest_loss_streak >= 3:
                    streak_lines.append(f"**Longest Loss Streak:** ❄️ {longest_loss_streak} games")
                
                if streak_lines:
                    embed.add_field(
                        name="🎯 Streaks",
                        value="\n".join(streak_lines),
                        inline=False
                    )
            
            # ==== MATCH HISTORY (Last 10 or all if less) ====
            display_matches = match_details_list[-10:] if len(match_details_list) > 10 else match_details_list
            match_lines = []
            for i, match_info in enumerate(reversed(display_matches), 1):
                match_lines.append(
                    f"{match_info['emoji']} {match_info['champ_emoji']} **{match_info['champion']}** • "
                    f"{match_info['kda']} • {match_info['lp_change']} LP"
                )
            
            if match_lines:
                history_title = f"📋 Recent Matches ({len(display_matches)})"
                if len(match_details_list) > 10:
                    history_title += f" (Showing last 10 of {len(match_details_list)})"
                
                embed.add_field(
                    name=history_title,
                    value="\n".join(match_lines),
                    inline=False
                )
        
            # Footer with detailed info
            if len(all_accounts) > 1:
                accounts_list = ", ".join([f"{acc['riot_id_game_name']}" for acc in all_accounts if acc.get('verified')])
                footer_text = f"Combined from: {accounts_list}"
            else:
                footer_text = f"{target_user.display_name}"
            
            # Add queue filter info
            queue_filter_text = {
                "all": "All Queues",
                "solo": "Solo/Duo Only",
                "flex": "Flex Only"
            }.get(queue, "All Queues")
            footer_text += f" • {queue_filter_text} • {period_name}"
            footer_text += " • ⚠️ LP values are estimated (API limitation)"
            
            embed.set_footer(text=footer_text)
            
            # ==== LP GRAPH (QuickChart) ====
            if len(lp_progression) >= 2:
                logger.debug(f"📈 Generating LP graph with {len(lp_progression)} data points")
                try:
                    import urllib.parse
                    
                    # Extract data points
                    lp_values = [lp for _, lp in lp_progression]
                    game_numbers = list(range(1, len(lp_values) + 1))
                    
                    # Build QuickChart URL
                    chart_config = {
                        "type": "line",
                        "data": {
                            "labels": game_numbers,
                            "datasets": [{
                                "label": "LP",
                                "data": lp_values,
                                "fill": True,
                                "borderColor": "rgb(75, 192, 192)" if total_lp_change >= 0 else "rgb(255, 99, 132)",
                                "backgroundColor": "rgba(75, 192, 192, 0.2)" if total_lp_change >= 0 else "rgba(255, 99, 132, 0.2)",
                                "tension": 0.4
                            }]
                        },
                        "options": {
                            "title": {
                                "display": True,
                                "text": f"LP Progression - {period_name}"
                            },
                            "scales": {
                                "yAxes": [{
                                    "scaleLabel": {
                                        "display": True,
                                        "labelString": "Cumulative LP"
                                    },
                                    "ticks": {
                                        "beginAtZero": False
                                    }
                                }],
                                "xAxes": [{
                                    "scaleLabel": {
                                        "display": True,
                                        "labelString": "Game Number"
                                    }
                                }]
                            },
                            "legend": {
                                "display": False
                            }
                        }
                    }
                    
                    import json
                    chart_json = json.dumps(chart_config)
                    chart_url = f"https://quickchart.io/chart?width=600&height=300&c={urllib.parse.quote(chart_json)}"
                    embed.set_image(url=chart_url)
                    logger.debug(f"✅ LP graph URL generated ({len(chart_url)} chars)")
                    
                except Exception as e:
                    logger.error(f"❌ Failed to generate LP graph: {e}", exc_info=True)
        
            # Delete the "Calculating..." message before sending embed
            try:
                await interaction.delete_original_response()
            except:
                pass  # Ignore if already deleted
            
            logger.info(f"✅ Sending LP analytics embed for {target_user.display_name}")
            message = await interaction.followup.send(embed=embed)
        
            # Auto-delete after 3 minutes (longer due to more info)
            await asyncio.sleep(180)
            try:
                await message.delete()
                logger.info(f"🗑️ Auto-deleted LP analytics embed for {target_user.display_name} after 3 minutes")
            except Exception as e:
                logger.warning(f"⚠️ Could not delete LP embed: {e}")
        
        except Exception as e:
            logger.error(f"❌ Error in /lp command: {e}", exc_info=True)
            keep_alive_task.cancel()
            try:
                await interaction.followup.send(
                    f"❌ An error occurred while calculating LP analytics. Please try again.",
                    ephemeral=True
                )
            except:
                pass
        finally:
            # Cancel keep-alive task
            keep_alive_task.cancel()
            logger.debug(f"🏁 /lp command completed for {target_user}")
    
    @app_commands.command(name="matches", description="View recent match history from all linked accounts")
    @app_commands.describe(
        user="The user to view (defaults to yourself)",
        queue="Filter by queue type"
    )
    @app_commands.choices(queue=[
        app_commands.Choice(name="All Modes", value="all"),
        app_commands.Choice(name="Ranked Solo/Duo", value="soloq"),
        app_commands.Choice(name="Ranked Flex", value="flex"),
        app_commands.Choice(name="Normal Games", value="normals"),
        app_commands.Choice(name="ARAM", value="aram"),
        app_commands.Choice(name="Other Modes", value="other"),
    ])
    async def matches(self, interaction: discord.Interaction, user: Optional[discord.User] = None, queue: Optional[str] = "all"):
        """View recent match history from all linked accounts with filters"""
        target_user = user or interaction.user
        await interaction.response.defer()

        async def _safe_followup_send(*, embed: Optional[discord.Embed] = None, content: Optional[str] = None,
                                      ephemeral: bool = False, view: Optional[discord.ui.View] = None):
            """Send via interaction followup, fallback to channel message if token expired."""
            try:
                return await interaction.followup.send(content=content, embed=embed, ephemeral=ephemeral, view=view)
            except (discord.NotFound, RuntimeError) as send_err:
                logger.warning("⚠️ /matches followup failed, using channel fallback: %s", send_err)
                if interaction.channel and not ephemeral:
                    return await interaction.channel.send(content=content, embed=embed, view=view)
                return None
        
        db = get_db()
        user_data = db.get_user_by_discord_id(target_user.id)
        
        if not user_data:
            embed = discord.Embed(
                title="❌ No Account Linked",
                description=f"{target_user.mention} hasn't linked their League of Legends account yet.",
                color=0xFF0000
            )
            
            if target_user == interaction.user:
                embed.add_field(
                    name="🚀 Quick Start Guide",
                    value="**1.** `/link riot_id:YourName#TAG region:your_region`\n"
                          "**2.** Change your in-game icon as instructed\n"
                          "**3.** `/verifyacc` to complete verification",
                    inline=False
                )
            else:
                embed.add_field(
                    name="ℹ️ Info",
                    value=f"{target_user.mention} needs to use `/link` first",
                    inline=False
                )
            
            await _safe_followup_send(embed=embed, ephemeral=True)
            return
        
        # Get visible accounts for matches
        all_accounts = db.get_visible_user_accounts(user_data['id'])
        
        if not all_accounts:
            embed = discord.Embed(
                title="❌ No Visible Accounts",
                description=f"{target_user.mention} has no visible accounts for match history.",
                color=0xFF0000
            )
            
            if target_user == interaction.user:
                embed.add_field(
                    name="💡 What to do?",
                    value="Use `/accounts` to manage which accounts are visible in your profile stats.",
                    inline=False
                )
            
            await _safe_followup_send(embed=embed, ephemeral=True)
            return
        
        # Fetch matches from all accounts
        all_matches = []
        
        for account in all_accounts:
            if not account.get('verified'):
                continue  # Skip unverified accounts
            
            logger.info(f"🔍 Fetching matches for {account['riot_id_game_name']}#{account['riot_id_tagline']}")
            
            match_ids = await self.riot_api.get_match_history(
                account['puuid'],
                account['region'],
                count=5
            )
            
            if match_ids:
                for match_id in match_ids[:5]:
                    match_details = await self.riot_api.get_match_details(match_id, account['region'])
                    if match_details:
                        all_matches.append({
                            'match': match_details,
                            'account': account
                        })
        
        if not all_matches:
            embed = discord.Embed(
                title="❌ No Match Data",
                description="Could not fetch any recent matches.",
                color=0xFF0000
            )
            
            embed.add_field(
                name="🤔 Possible Reasons",
                value="• No recent games played\n"
                      "• Riot API is temporarily unavailable\n"
                      "• Account verification needed (`/verifyacc`)",
                inline=False
            )
            
            embed.set_footer(text="💡 Try again in a few moments")
            
            await _safe_followup_send(embed=embed, ephemeral=True)
            return
        
        # Sort by game creation (newest first)
        all_matches.sort(key=lambda x: x['match']['info']['gameCreation'], reverse=True)
        
        # Take top 10 most recent
        all_matches = all_matches[:10]
        
        # Create embed
        queue_labels = {
            'all': 'All Matches',
            'soloq': 'Ranked Solo/Duo',
            'flex': 'Ranked Flex',
            'normals': 'Normal Games',
            'aram': 'ARAM',
            'other': 'Other Modes'
        }
        queue_label = queue_labels.get(queue, 'All Matches')
        
        embed = discord.Embed(
            title=f"🎮 Recent Matches - {queue_label}",
            description=f"**{target_user.display_name}**'s last {len(all_matches)} games",
            color=0x1F8EFA
        )
        
        # Add thumbnail with gold icon
        gold_icon_url = get_item_icon(1001)  # Boots of Speed as gold icon
        embed.set_thumbnail(url=gold_icon_url)
        
        wins = 0
        losses = 0
        total_kills = 0
        total_deaths = 0
        total_assists = 0
        total_cs = 0
        total_duration = 0
        total_damage = 0
        mvp_count = 0
        
        for match_data in all_matches:
            match = match_data['match']
            account = match_data['account']
            
            # Find player in match
            player_data = None
            for participant in match['info']['participants']:
                if participant['puuid'] == account['puuid']:
                    player_data = participant
                    break
            
            if not player_data:
                continue
            
            # Stats
            won = player_data['win']
            champion = player_data['championName']
            kills = player_data['kills']
            deaths = player_data['deaths']
            assists = player_data['assists']
            kda = f"{kills}/{deaths}/{assists}"
            
            if won:
                wins += 1
            else:
                losses += 1
            
            total_kills += kills
            total_deaths += deaths
            total_assists += assists
            
            # Game mode and duration
            queue_id = match['info'].get('queueId', 0)
            game_mode = get_queue_name(queue_id)
            duration = match['info']['gameDuration']
            if duration > 1000:
                duration = duration / 1000
            duration_min = int(duration / 60)
            duration_sec = int(duration % 60)
            
            # Emoji - use custom win/loss emojis
            result_emoji = get_other_emoji('win') if won else get_other_emoji('loss')
            
            # Champion emoji
            champ_emoji = get_champion_emoji(champion)
            
            # Account indicator
            account_short = f"{account['riot_id_game_name']}" if len(all_accounts) > 1 else ""
            
            # Add field
            field_name = f"{game_mode} {f'• {account_short}' if account_short else ''}"
            field_value = f"{result_emoji} {champ_emoji} **{champion}** • {kda} KDA • {duration_min}:{duration_sec:02d}"
            
            embed.add_field(
                name=field_name,
                value=field_value,
                inline=False
            )
        
        # Summary stats - use friendly emoji
        avg_kda = f"{total_kills/len(all_matches):.1f}/{total_deaths/len(all_matches):.1f}/{total_assists/len(all_matches):.1f}"
        kda_ratio = (total_kills + total_assists) / max(total_deaths, 1)
        winrate = (wins / (wins + losses) * 100) if (wins + losses) > 0 else 0
        avg_cs = total_cs / len(all_matches) if all_matches else 0
        avg_cs_min = (total_cs / total_duration) if total_duration > 0 else 0
        avg_damage = total_damage / len(all_matches) if all_matches else 0
        
        noted_emoji = "📘"
        
        summary_text = (
            f"**Record:** {wins}W - {losses}L ({winrate:.0f}%)\n"
            f"**Avg KDA:** {avg_kda} ({kda_ratio:.2f} ratio)\n"
            f"**Avg CS:** {avg_cs:.0f} ({avg_cs_min:.1f}/min)\n"
            f"**Avg Damage:** {avg_damage:,.0f}\n"
        )
        
        if mvp_count > 0:
            summary_text += f"**MVP Games:** {mvp_count} 🏆"
        
        embed.add_field(
            name=f"{noted_emoji} Combined Stats",
            value=summary_text,
            inline=False
        )
        
        accounts_list = ", ".join([f"{acc['riot_id_game_name']}#{acc['riot_id_tagline']}" for acc in all_accounts if acc.get('verified')])
        embed.set_footer(text=f"Accounts: {accounts_list}")
        
        message = await _safe_followup_send(embed=embed)
        if not message:
            return
        
        # Auto-delete after 2 minutes
        await asyncio.sleep(120)
        try:
            await message.delete()
            logger.info(f"🗑️ Auto-deleted Matches embed for {target_user.display_name} after 2 minutes")
        except Exception as e:
            logger.warning(f"⚠️ Could not delete Matches embed: {e}")
    
    @app_commands.command(name="accounts", description="Manage visibility of your linked League accounts")
    async def accounts(self, interaction: discord.Interaction):
        """Manage which accounts are visible in /profile statistics"""
        await interaction.response.defer(ephemeral=True)
        
        db = get_db()
        user_data = db.get_user_by_discord_id(interaction.user.id)
        
        if not user_data:
            embed = discord.Embed(
                title="❌ No Accounts Found",
                description="You haven't linked any League of Legends accounts yet.",
                color=0xFF0000
            )
            
            embed.add_field(
                name="🚀 Get Started",
                value="Use `/link riot_id:<Name#TAG> region:<region>` to link your first account!",
                inline=False
            )
            
            embed.add_field(
                name="📖 Example",
                value="`/link riot_id:Faker#KR1 region:kr`",
                inline=False
            )
            
            await interaction.followup.send(embed=embed, ephemeral=True)
            return
        
        # Get all accounts
        all_accounts = db.get_user_accounts(user_data['id'])
        
        if not all_accounts:
            await interaction.followup.send(
                "❌ You don't have any linked accounts! Use `/link` first.",
                ephemeral=True
            )
            return

        # Create view with toggle buttons
        view = AccountVisibilityView(db, user_data['id'], all_accounts)
        embed = view.create_embed()

        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    @tasks.loop(minutes=30)
    async def check_decay_notifications(self):
        """Background task: Check decay status and send notifications every 30 minutes"""
        if not self.bot.user:
            return

        try:
            db = get_db()
            all_enabled = db.get_all_decay_notifications_enabled()

            if not all_enabled:
                return

            logger.info(f"🔍 Checking decay status for {len(all_enabled)} accounts...")

            for notification_record in all_enabled:
                try:
                    user_id = notification_record['user_id']
                    puuid = notification_record['puuid']
                    discord_id = notification_record['discord_id']
                    region = notification_record['region']

                    last_7d_notif = notification_record.get('last_notif_7_days')
                    last_3d_notif = notification_record.get('last_notif_3_days')
                    last_1d_notif = notification_record.get('last_notif_1_day')

                    decay_status = await self.riot_api.check_decay_status(puuid, region)
                    days_remaining = decay_status.get('days_remaining')
                    at_risk = decay_status.get('at_risk', False)
                    tier = decay_status.get('tier', 'UNRANKED')

                    rank_order = {'IRON': 0, 'BRONZE': 1, 'SILVER': 2, 'GOLD': 3, 'PLATINUM': 4, 'EMERALD': 5, 'DIAMOND': 6, 'MASTER': 7, 'GRANDMASTER': 8, 'CHALLENGER': 9}
                    tier_value = rank_order.get(tier, -1)

                    if tier_value < 5:
                        db.update_decay_last_checked(user_id, puuid)
                        continue

                    riot_id = await self.riot_api.get_riot_id_from_puuid(puuid)
                    account_name = f"{riot_id['gameName']}#{riot_id['tagLine']}" if riot_id else f"Account ({region.upper()})"

                    if days_remaining is None or not at_risk or 'DIAMOND' not in tier:
                        db.update_decay_last_checked(user_id, puuid)
                        continue

                    user = self.bot.get_user(discord_id)
                    if not user:
                        try:
                            user = await self.bot.fetch_user(discord_id)
                        except:
                            logger.warning(f"Could not fetch user {discord_id}")
                            continue

                    now = datetime.now(timezone.utc)

                    if days_remaining <= 1 and (not last_1d_notif or (now - last_1d_notif).days >= 1):
                        embed = discord.Embed(
                            title="🚨 DECAY CRITICAL!",
                            description=f"Your {tier} account has **1 DAY OR LESS** of inactivity bank!",
                            color=0xFF0000
                        )
                        embed.add_field(name="Account", value=f"`{account_name}`", inline=False)
                        embed.add_field(name="Current LP", value=f"{decay_status.get('lp', 0)} LP", inline=True)
                        embed.add_field(name="Days Until Demotion", value=f"{decay_status.get('days_until_demote', 0)} days", inline=True)
                        embed.add_field(name="⚠️ Action Required", value="**Play a ranked game NOW** to avoid demotion!", inline=False)
                        embed.set_footer(text="Use /decay for more details")

                        try:
                            await user.send(embed=embed)
                            db.update_decay_notification_sent(user_id, puuid, 1)
                            logger.info(f"📧 Sent 1-day decay notification to {user.name}")
                        except Exception as e:
                            logger.warning(f"Failed to send 1-day notification to {discord_id}: {e}")

                    elif days_remaining <= 3 and (not last_3d_notif or (now - last_3d_notif).days >= 1):
                        embed = discord.Embed(
                            title="⚠️ DECAY WARNING!",
                            description=f"Your {tier} account has **3 DAYS OR LESS** of inactivity bank!",
                            color=0xFF8800
                        )
                        embed.add_field(name="Account", value=f"`{account_name}`", inline=False)
                        embed.add_field(name="Days Remaining", value=f"{days_remaining} days", inline=True)
                        embed.add_field(name="Current LP", value=f"{decay_status.get('lp', 0)} LP", inline=True)
                        embed.add_field(name="💡 Tip", value="Play 1+ ranked games to refill your bank!", inline=False)
                        embed.set_footer(text="Use /decay for more details")

                        try:
                            await user.send(embed=embed)
                            db.update_decay_notification_sent(user_id, puuid, 3)
                            logger.info(f"📧 Sent 3-day decay notification to {user.name}")
                        except Exception as e:
                            logger.warning(f"Failed to send 3-day notification to {discord_id}: {e}")

                    elif days_remaining <= 7 and (not last_7d_notif or (now - last_7d_notif).days >= 1):
                        embed = discord.Embed(
                            title="⚡ Decay Bank Low",
                            description=f"Your {tier} account is getting close to decay!",
                            color=0xFFDD00
                        )
                        embed.add_field(name="Account", value=f"`{account_name}`", inline=False)
                        embed.add_field(name="Days in Bank", value=f"{days_remaining}/30", inline=True)
                        embed.add_field(name="Current LP", value=f"{decay_status.get('lp', 0)} LP", inline=True)
                        embed.add_field(name="💡 Tip", value="Play a few ranked games to stay safe!", inline=False)
                        embed.set_footer(text="Use /decay to manage notifications!")

                        try:
                            await user.send(embed=embed)
                            db.update_decay_notification_sent(user_id, puuid, 7)
                            logger.info(f"📧 Sent 7-day decay notification to {user.name}")
                        except Exception as e:
                            logger.warning(f"Failed to send 7-day notification to {discord_id}: {e}")

                    db.update_decay_last_checked(user_id, puuid)

                except Exception as e:
                    logger.error(f"Error checking decay for account {puuid}: {e}")
                    continue

        except Exception as e:
            logger.error(f"Error in decay notification check: {e}")

    @check_decay_notifications.before_loop
    async def before_decay_check(self):
        """Wait for bot to be ready before starting decay check loop"""
        await self.bot.wait_until_ready()

    async def cog_load(self) -> None:
        """Start decay notification check when cog is loaded"""
        if not self.check_decay_notifications.is_running():
            self.check_decay_notifications.start()
            logger.info("✅ Decay notification check task started")


# ==================== DECAY NOTIFICATION VIEW ====================

class DecayNotificationView(discord.ui.View):
    def __init__(self, bot, user_id):
        super().__init__(timeout=None)
        self.bot = bot
        self.user_id = user_id

    @discord.ui.button(label="Enable Notifications", emoji="📧", style=discord.ButtonStyle.success, custom_id="decay_notif_on")
    async def enable_notif(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("❌ This button is only for you!", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        db = get_db()
        db_user = db.get_user_by_discord_id(interaction.user.id)
        if not db_user:
            await interaction.followup.send("❌ No account linked!", ephemeral=True)
            return

        all_accounts = db.get_user_accounts(db_user['id'])
        enabled_count = 0
        for account in all_accounts:
            if db.enable_decay_notifications(db_user['id'], account['puuid'], interaction.user.id, account['region']):
                enabled_count += 1

        embed = discord.Embed(
            title="✅ Decay Notifications Enabled",
            description=f"Enabled DM notifications for {enabled_count} account{'s' if enabled_count != 1 else ''}.",
            color=0x2ECC71
        )
        embed.add_field(name="📧 What happens next?", value="You will receive DM notifications about LP decay warnings when your accounts are at risk.", inline=False)
        await interaction.followup.send(embed=embed, ephemeral=True)
        button.label = "✅ Notifications On"
        await interaction.message.edit(view=self)

    @discord.ui.button(label="Disable Notifications", emoji="🔇", style=discord.ButtonStyle.danger, custom_id="decay_notif_off")
    async def disable_notif(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("❌ This button is only for you!", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        db = get_db()
        db_user = db.get_user_by_discord_id(interaction.user.id)
        if not db_user:
            await interaction.followup.send("❌ No account linked!", ephemeral=True)
            return

        all_accounts = db.get_user_accounts(db_user['id'])
        disabled_count = 0
        for account in all_accounts:
            if db.disable_decay_notifications(db_user['id'], account['puuid']):
                disabled_count += 1

        embed = discord.Embed(
            title="✅ Decay Notifications Disabled",
            description=f"Disabled DM notifications for {disabled_count} account{'s' if disabled_count != 1 else ''}.",
            color=0xFF6B6B
        )
        embed.add_field(name="📧 What happens next?", value="You will **no longer** receive DM notifications about LP decay warnings.", inline=False)
        await interaction.followup.send(embed=embed, ephemeral=True)
        button.label = "🔇 Notifications Off"
        await interaction.message.edit(view=self)


# ==================== ACCOUNT VISIBILITY VIEW ====================

class AccountVisibilityView(discord.ui.View):
    """Interactive view for managing account visibility"""
    
    def __init__(self, db, user_id: int, accounts: list):
        super().__init__(timeout=300)  # 5 minute timeout
        self.db = db
        self.user_id = user_id
        self.accounts = accounts
        
        # Add toggle button for each account
        for account in accounts:
            button = discord.ui.Button(
                label=f"{account['riot_id_game_name']}#{account['riot_id_tagline']}",
                style=discord.ButtonStyle.success if account.get('show_in_profile', True) else discord.ButtonStyle.secondary,
                emoji="👁️" if account.get('show_in_profile', True) else "🚫",
                custom_id=f"toggle_{account['id']}"
            )
            button.callback = self.create_callback(account['id'])
            self.add_item(button)
    
    def create_callback(self, account_id: int):
        """Create callback for specific account button"""
        async def callback(interaction: discord.Interaction):
            # Toggle visibility
            conn = self.db.get_connection()
            try:
                with conn.cursor() as cur:
                    # Get current state
                    cur.execute("""
                        SELECT show_in_profile FROM league_accounts 
                        WHERE id = %s AND user_id = %s
                    """, (account_id, self.user_id))
                    result = cur.fetchone()
                    
                    if not result:
                        await interaction.response.send_message("❌ Account not found!", ephemeral=True)
                        return
                    
                    current_state = result[0]
                    new_state = not current_state
                    
                    # Update state
                    cur.execute("""
                        UPDATE league_accounts 
                        SET show_in_profile = %s, last_updated = NOW()
                        WHERE id = %s AND user_id = %s
                    """, (new_state, account_id, self.user_id))
                    conn.commit()
                    
                    # Update local accounts list
                    for acc in self.accounts:
                        if acc['id'] == account_id:
                            acc['show_in_profile'] = new_state
                            break
                    
                    # Recreate view with updated buttons
                    new_view = AccountVisibilityView(self.db, self.user_id, self.accounts)
                    embed = new_view.create_embed()
                    
                    await interaction.response.edit_message(embed=embed, view=new_view)
                    
            finally:
                self.db.return_connection(conn)
        
        return callback
    
    def create_embed(self) -> discord.Embed:
        """Create embed showing account visibility status"""
        embed = discord.Embed(
            title="⚙️ Account Visibility Manager",
            description="Toggle which accounts are included in `/profile` statistics and match history.\n\n"
                       "**👁️ Visible** = Included in stats calculations\n"
                       "**🚫 Hidden** = Excluded from stats (but still linked)\n\n"
                       "💡 Click the buttons below to toggle visibility",
            color=discord.Color.blue()
        )
        
        visible_accounts = []
        hidden_accounts = []
        
        for acc in self.accounts:
            account_name = f"{acc['riot_id_game_name']}#{acc['riot_id_tagline']}"
            region_display = acc['region'].upper()
            verified_badge = "✅" if acc.get('verified') else "⏳"
            display = f"{verified_badge} **{account_name}** ({region_display})"
            
            if acc.get('show_in_profile', True):
                visible_accounts.append(display)
            else:
                hidden_accounts.append(display)
        
        if visible_accounts:
            embed.add_field(
                name="👁️ Visible Accounts",
                value="\n".join(visible_accounts),
                inline=False
            )
        else:
            embed.add_field(
                name="👁️ Visible Accounts",
                value="*No accounts are currently visible*\n\n⚠️ You won't appear in leaderboards or `/profile` until you make at least one account visible!",
                inline=False
            )
        
        if hidden_accounts:
            embed.add_field(
                name="🚫 Hidden Accounts",
                value="\n".join(hidden_accounts),
                inline=False
            )
        
        total_visible = len(visible_accounts)
        total_accounts = len(self.accounts)
        
        embed.set_footer(text=f"Managing {total_accounts} account(s) • {total_visible} currently visible • Click buttons to toggle")
        return embed
    
    async def on_timeout(self):
        """Disable buttons when view times out"""
        for item in self.children:
            item.disabled = True


# ==================== INTERACTIVE PROFILE VIEW ====================

class ProfileView(discord.ui.View):
    """One controller for the initial profile and every subsequent navigation action."""

    def __init__(self, cog, target, owner_id, data):
        super().__init__(timeout=300)
        self.cog = cog
        self.target_user = target
        self.owner_id = owner_id
        self.data = data
        self.active_game = data.active_game
        self.current_view = "profile"
        self.queue_filter = "all"
        self.page = 0
        self.message = None
        self.busy = False
        self.update_navigation_buttons()

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Open your own panel with `/profile` to change tabs or filters.", ephemeral=True
            )
            return False
        if self.busy:
            await interaction.response.send_message("Still loading this profile. Please wait.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.delete()
            except discord.HTTPException:
                pass

    def update_navigation_buttons(self):
        self.clear_items()
        for key, button in (("profile", self.profile_button), ("stats", self.stats_button),
                            ("matches", self.matches_button), ("ranks", self.ranks_button),
                            ("graphs", self.graphs_button), ("lp", self.lp_button),
                            ("livegame", self.livegame_button)):
            if key == "livegame" and not self.active_game:
                continue
            button.disabled = key == self.current_view
            button.style = discord.ButtonStyle.primary if button.disabled else discord.ButtonStyle.secondary
            self.add_item(button)
        self.add_item(self.card_button)
        if self.current_view not in ("ranks", "livegame"):
            if self.data.pending:
                self.more_button.label = f"Load {min(BATCH_SIZE, len(self.data.pending))} more"
                self.add_item(self.more_button)
            options = []
            for key, label in QUEUES.items():
                if self.current_view == "lp":
                    if key not in ("all", "soloq", "flex"):
                        continue
                    if key == "all":
                        label = "Both ranked queues"
                options.append(discord.SelectOption(label=label, value=key, default=self.queue_filter == key))
            self.queue_select.options = options
            self.add_item(self.queue_select)
        if self.current_view in ("matches", "ranks"):
            items = self.data.accounts if self.current_view == "ranks" else self.data.filtered(self.queue_filter)
            pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
            self.page = max(0, min(self.page, pages - 1))
            if pages > 1:
                self.previous_button.disabled = self.page == 0
                self.next_button.disabled = self.page == pages - 1
                self.page_indicator.label = f"{self.page + 1} / {pages}"
                for button in (self.previous_button, self.page_indicator, self.next_button):
                    self.add_item(button)

    async def render(self):
        data, target, queue = self.data, self.target_user, self.queue_filter
        if self.current_view == "profile":
            embed = data.overview(target, queue)
            if self.active_game:
                embed.add_field(name="Live now", value=build_live_status_value(self.active_game), inline=False)
            image = await data.form_image(queue)
            if image:
                embed.set_image(url=f"attachment://{image.filename}")
                return embed, [image]
        elif self.current_view == "stats":
            embed = data.statistics(target, queue)
        elif self.current_view == "matches":
            embed = data.matches(target, queue, self.page)
        elif self.current_view == "ranks":
            embed = data.ranked(target, self.page)
        elif self.current_view == "lp":
            embed = data.lp(target, queue)
        elif self.current_view == "livegame":
            embed = await self.create_livegame_embed()
        else:
            embed = data.base(f"Graphs  /  {QUEUES[queue]}", target, queue)
            sample = data.filtered(queue)[:30]
            chart = await asyncio.to_thread(self.cog._build_graphs_chart, sample)
            if chart:
                embed.description = f"{len(sample)} games  ·  Oldest first  ·  Ranked LP is estimated."
                embed.set_image(url=f"attachment://{chart.filename}")
                return embed, [chart]
            embed.description = "No chart available. Try another queue or load more games."
        return embed, []

    async def navigate(self, interaction, *, tab=None, queue=None, step=0, more=False):
        self.busy = True
        previous = self.current_view, self.queue_filter, self.page
        files = []
        try:
            await interaction.response.defer()
            if tab:
                self.current_view = tab
                if tab == "lp" and self.queue_filter not in ("all", "soloq", "flex"):
                    self.queue_filter = "all"
            if queue:
                self.queue_filter = queue
            if more:
                old_count = len(self.data.filtered(self.queue_filter))
                await self.data.more(self.cog.riot_api)
                if self.current_view == "matches" and old_count:
                    self.page = old_count // PAGE_SIZE
            else:
                self.page = self.page + step if step else 0
            self.update_navigation_buttons()
            embed, files = await self.render()
            await interaction.edit_original_response(embed=embed, attachments=files, view=self)
        except Exception:
            logger.exception("Could not update profile")
            self.current_view, self.queue_filter, self.page = previous
            self.update_navigation_buttons()
            await interaction.followup.send("Could not update this profile. Please try again.", ephemeral=True)
        finally:
            for file in files:
                file.close()
            self.busy = False

    @discord.ui.button(label="Overview", row=0)
    async def profile_button(self, interaction, button):
        await self.navigate(interaction, tab="profile")

    @discord.ui.button(label="Stats", row=0)
    async def stats_button(self, interaction, button):
        await self.navigate(interaction, tab="stats")

    @discord.ui.button(label="Matches", row=0)
    async def matches_button(self, interaction, button):
        await self.navigate(interaction, tab="matches")

    @discord.ui.button(label="Ranks", row=0)
    async def ranks_button(self, interaction, button):
        await self.navigate(interaction, tab="ranks")

    @discord.ui.button(label="Graphs", row=0)
    async def graphs_button(self, interaction, button):
        await self.navigate(interaction, tab="graphs")

    @discord.ui.button(label="LP today", row=1)
    async def lp_button(self, interaction, button):
        await self.navigate(interaction, tab="lp")

    @discord.ui.button(label="Live game", row=1)
    async def livegame_button(self, interaction, button):
        await self.navigate(interaction, tab="livegame")

    @discord.ui.button(label="Card", style=discord.ButtonStyle.success, emoji="🎨", row=1)
    async def card_button(self, interaction, button):
        await self.cog.send_card(interaction, self.target_user)

    @discord.ui.button(label="Load more", row=1)
    async def more_button(self, interaction, button):
        await self.navigate(interaction, more=True)

    @discord.ui.select(placeholder="Filter by queue", row=2)
    async def queue_select(self, interaction, select):
        await self.navigate(interaction, queue=select.values[0])

    @discord.ui.button(label="Previous", row=3)
    async def previous_button(self, interaction, button):
        await self.navigate(interaction, step=-1)

    @discord.ui.button(label="Page", disabled=True, row=3)
    async def page_indicator(self, interaction, button):
        pass

    @discord.ui.button(label="Next", row=3)
    async def next_button(self, interaction, button):
        await self.navigate(interaction, step=1)

    async def create_livegame_embed(self) -> discord.Embed:
        """Create embed with detailed live game information."""
        if not self.active_game:
            return discord.Embed(
                title="🔴 Live game",
                description=f"{self.target_user.display_name} is currently not in a live game.",
                color=0x2B2D31
            )

        game_data = self.active_game.get('game', {})
        game_account = self.active_game.get('account', {})
        participants = game_data.get('participants', [])
        player_data = next((p for p in participants if p.get('puuid') == game_account.get('puuid')), None)

        game_queue_id = game_data.get('gameQueueConfigId', 0)
        game_length_sec = int(game_data.get('gameLength', 0))
        game_length_min = game_length_sec // 60
        game_length_remain = game_length_sec % 60

        queue_names = {
            420: "Ranked Solo",
            440: "Ranked Flex",
            400: "Normal Draft",
            430: "Normal Blind",
            450: "ARAM",
            490: "Quickplay",
            700: "Clash",
            1700: "Arena",
        }
        queue_name = queue_names.get(game_queue_id, "Custom")

        champion_name = "Unknown"
        if player_data and 'championName' in player_data:
            champion_name = player_data.get('championName', 'Unknown')
        elif player_data:
            champion_id = player_data.get('championId', 0)
            champion_name = CHAMPION_ID_TO_NAME.get(champion_id, f"Champion {champion_id}")

        champ_emoji = get_champion_emoji(champion_name)
        region_text = (game_account.get('region') or 'unknown').upper()
        player_team_id = player_data.get('teamId') if player_data else None
        ally_count = len([p for p in participants if p.get('teamId') == player_team_id]) if player_team_id else 0
        enemy_count = len([p for p in participants if p.get('teamId') != player_team_id]) if player_team_id else 0

        embed = discord.Embed(
            title="🔴 Live game",
            description=(
                f"**{self.target_user.display_name}** is currently in game\n"
                f"{champ_emoji} **{champion_name}**"
            ),
            color=0xE74C3C
        )

        embed.add_field(
            name="🎮 Match Info",
            value=(
                f"**Mode:** {queue_name}\n"
                f"**Duration:** {game_length_min}:{game_length_remain:02d}\n"
                f"**Region:** {region_text}"
            ),
            inline=True
        )

        embed.add_field(
            name="👥 Lobby",
            value=(
                f"**Participants:** {len(participants)}\n"
                f"**Allies:** {ally_count}\n"
                f"**Enemies:** {enemy_count}"
            ),
            inline=True
        )

        if participants:
            allies = []
            enemies = []
            for p in participants:
                pid = p.get('teamId')
                champ_id = p.get('championId', 0)
                champ_name = CHAMPION_ID_TO_NAME.get(champ_id, f"Champion {champ_id}")
                line = f"{get_champion_emoji(champ_name)} {champ_name}"
                if pid == player_team_id:
                    allies.append(line)
                else:
                    enemies.append(line)

            if allies:
                embed.add_field(
                    name="🟦 Allies",
                    value="\n".join(allies[:5]),
                    inline=True
                )
            if enemies:
                embed.add_field(
                    name="🟥 Enemies",
                    value="\n".join(enemies[:5]),
                    inline=True
                )

        embed.set_footer(text=f"{self.target_user.display_name} • Live Spectator")
        return embed


async def setup(bot: commands.Bot, riot_api: RiotAPI, guild_id: int):
    """Setup profile commands"""
    cog = ProfileCommands(bot, riot_api, guild_id)
    await bot.add_cog(cog)
    
    # Note: Commands are synced in bot.py setup_hook, not here
    logger.info("✅ Profile commands loaded")

