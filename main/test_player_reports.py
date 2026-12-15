"""Offline command tests. Run unittest discovery from main/."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from leaderboard_commands import RankPersistentView, RankTopView, personal_position
from stats_commands import StatsCommands


class PlayerReports(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.api = AsyncMock()
        self.cog = StatsCommands(None, self.api, 1)
        self.account = dict(puuid="p", region="euw", riot_id_game_name="Test",
                            riot_id_tagline="EU", verified=True)
        self.user = SimpleNamespace(id=11, name="Test", display_name="Test")
        self.interaction = SimpleNamespace(user=self.user, response=AsyncMock(),
                                           followup=AsyncMock(), guild=SimpleNamespace(id=1))
        db = patch("stats_commands.get_db").start().return_value
        self.addCleanup(patch.stopall)
        db.get_user_by_discord_id.return_value = {"id": 1}
        db.get_user_accounts.return_value = [self.account]
        self.api.get_match_history.return_value = [420, 440, 450]
        self.api.get_ranked_stats_by_puuid.return_value = []
        self.api.get_match_details.side_effect = self.match

    @staticmethod
    def match(queue, region):
        player = dict(puuid="p", teamId=100, championName="Ashe", championId=22,
                      kills=2, assists=3, deaths=0, win=queue == 440, totalMinionsKilled=150)
        return {"info": dict(queueId=queue, gameDuration=1800, participants=[
            player, dict(teamId=100, kills=8), dict(teamId=200, kills=20)
        ])}

    async def test_stats_queues(self):
        for key, queue in [("soloq", 420), ("flex", 440), ("aram", 450), ("all", None)]:
            await self.cog.stats.callback(self.cog, self.interaction, games=5, queue=key)
            self.api.get_match_history.assert_awaited_with("p", "euw", count=5, queue=queue)
            embed = self.interaction.followup.send.await_args.kwargs["embed"]
            self.assertIn("1/5" if queue else "3/5", embed.description)
            self.assertIn("5.00", embed.fields[1].value)
            self.assertIn("5.0/min", embed.fields[2].value)
            self.assertIn("Ashe", embed.fields[4].value)
        self.api.get_ranked_stats_by_puuid.assert_not_awaited()

    async def test_compare_flex_and_kill_participation(self):
        other = SimpleNamespace(id=2, display_name="Other")
        await self.cog.compare.callback(self.cog, self.interaction, other, queue="flex")
        embed = self.interaction.followup.send.await_args.kwargs["embed"]
        self.assertIn("1W 0L", embed.fields[1].value)
        self.assertIn("KP%: **50.0%**", embed.fields[4].value)

    async def test_ranked_excludes_aram(self):
        snap = await self.cog._collect_player_snapshot(self.account, 5, "ranked")
        self.assertEqual((snap["games"], snap["streak"]), (2, ["L", "W"]))

    async def test_missing_player(self):
        self.account["puuid"] = "missing"
        self.assertIsNone(await self.cog._collect_player_snapshot(self.account, 5, "all"))

    async def test_rank_buttons_are_private(self):
        members = [{"member": SimpleNamespace(id=i)} for i in range(1, 12)]
        self.assertIn("Page 1", personal_position(members, 10, None))
        self.assertIn("aren't listed", personal_position(members, 12, None))
        cog = Mock()
        cog._get_persistent_rank_region.return_value = "euw"
        cog._get_or_refresh_persistent_rank_data = AsyncMock(return_value=(members, None, 0))
        view = RankTopView(cog, self.interaction.guild, members, "euw", "Test")
        await view.my_position.callback(self.interaction)
        self.assertEqual(view.current_page, 1)
        persistent = RankPersistentView(cog)
        await persistent.my_position.callback(self.interaction)
        for sender in (self.interaction.response.send_message, self.interaction.followup.send):
            self.assertTrue(sender.await_args.kwargs["ephemeral"])
            self.assertIn("EUW", sender.await_args.args[0])
            self.assertIn("#11", sender.await_args.args[0])
            self.assertIn("Page 2", sender.await_args.args[0])
