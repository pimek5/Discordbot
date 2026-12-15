"""Run with python -m unittest discover -s main -p 'test_*.py'."""
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from profile_commands import ProfileCommands, ProfileView
from profile_panel import ProfileData, match_row


def account(name):
    return dict(puuid=name, verified=True, region="euw", riot_id_game_name=name,
                riot_id_tagline="EU", summoner_level=87)


def match(mid, region="euw"):
    name, number = mid.split("-")
    solo = int(number) % 2 == 0
    player = dict(puuid=name, win=solo, championName="Ahri", kills=4, deaths=2,
                  assists=6, teamId=100, totalMinionsKilled=210, visionScore=12,
                  totalDamageDealtToChampions=12500, teamPosition="MIDDLE")
    return {"info": {"gameCreation": 1700000000000 - int(number) * 1000000,
                     "queueId": 420 if solo else 450, "gameDuration": 1800,
                     "participants": [player, dict(teamId=100, kills=16)]}}


class ProfilePanelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.target = SimpleNamespace(id=1, display_name="Test", display_avatar=SimpleNamespace(url="https://example.org/a.png"))
        self.interaction = SimpleNamespace(user=self.target, response=AsyncMock(), followup=AsyncMock(),
                                           edit_original_response=AsyncMock())
        api = self.api = AsyncMock()
        api.get_summoner_by_puuid.return_value = {"summonerLevel": 88}
        api.get_active_game.return_value = None
        api.get_champion_mastery.return_value = [dict(championId=103, championPoints=123, championLevel=5)]
        api.get_ranked_stats_by_puuid.return_value = [
            dict(queueType="RANKED_SOLO_5x5", tier="DIAMOND", rank="II", wins=4, losses=1),
            dict(queueType="RANKED_FLEX_SR", tier="EMERALD", rank="I", wins=7, losses=3),
        ]
        api.get_match_history.side_effect = lambda name, region, count: [f"{name}-{i}" for i in range(count)]
        api.get_match_details.side_effect = match
        self.cog = SimpleNamespace(riot_api=api)
        self.data = ProfileData([account("a"), account("b")])

    async def open_panel(self):
        await self.data.load(self.api)
        await self.data.more(self.api)
        return ProfileView(self.cog, self.target, 1, self.data)

    async def test_command_ignores_hidden_and_unverified(self):
        with patch("profile_commands.get_db") as factory:
            db = factory.return_value
            db.get_user_by_discord_id.return_value = {"id": 99}
            db.get_visible_user_accounts.return_value = [
                dict(account("hidden"), show_in_profile=False), dict(account("pending"), verified=False), account("a")
            ]
            await ProfileCommands.profile.callback(self.cog, self.interaction)
        self.api.get_summoner_by_puuid.assert_awaited_once_with("a", "euw")
        calls = self.interaction.edit_original_response.await_args_list
        self.assertIn("Loading", calls[0].kwargs["embed"].fields[2].value)
        view = calls[-1].kwargs["view"]
        self.assertEqual(len(view.data.rows), 20)
        self.assertEqual(view.data.main["puuid"], "a")
        self.assertNotIn("hidden", str(calls[-1].kwargs["embed"].to_dict()))

    async def test_queue_navigation_and_paging(self):
        view = await self.open_panel()
        self.assertEqual(len(self.data.pending), 60)
        self.assertEqual(self.data.mastery[0][1]["points"], 246)
        self.assertEqual([r["puuid"] for r in self.data.rows[:2]], ["a", "b"])
        self.assertNotIn(view.previous_button, view.children)
        await view.navigate(self.interaction, queue="aram")
        await view.stats_button.callback(self.interaction)
        embed, _ = await view.render()
        self.assertIn("0W / 10L", embed.description)
        self.assertIn("50%", embed.fields[0].value)
        await view.matches_button.callback(self.interaction)
        self.assertIn("30:00", (await view.render())[0].fields[0].value)
        self.assertEqual(view.page_indicator.label, "1 / 2")
        await view.next_button.callback(self.interaction)
        self.assertTrue(view.next_button.disabled)
        self.assertEqual(view.page, 1)
        await view.more_button.callback(self.interaction)
        self.assertEqual(len(self.data.rows), 40)
        self.assertEqual(view.page_indicator.label, "3 / 4")
        await view.lp_button.callback(self.interaction)
        self.assertEqual(view.queue_filter, "all")
        self.assertEqual(len(view.queue_select.options), 3)
        await view.ranks_button.callback(self.interaction)
        ranks, _ = await view.render()
        self.assertIn("Diamond", ranks.fields[0].value)
        self.assertIn("Emerald", ranks.fields[0].value)
        self.assertNotIn(view.queue_select, view.children)
        self.interaction.followup.send.assert_not_awaited()

    async def test_empty_profile_and_permissions(self):
        view = ProfileView(self.cog, self.target, 2, self.data)
        self.assertFalse(await view.interaction_check(self.interaction))
        self.assertNotIn(view.livegame_button, view.children)
        self.assertNotIn(view.more_button, view.children)
        self.assertIsNone(match_row(match("missing-1"), self.data.main))
        for tab in ("profile", "matches", "stats", "ranks", "lp"):
            view.current_view = tab
            view.update_navigation_buttons()
            embed, files = await view.render()
            self.assertLess(len(embed), 6000)
            self.assertFalse(files)
            self.assertLessEqual(len(view.to_components()), 5)

    async def test_graph_uses_filtered_sample_and_clears_on_exit(self):
        view = await self.open_panel()
        self.cog._build_graphs_chart = Mock(side_effect=lambda rows: ProfileCommands._build_graphs_chart(self.cog, rows))
        await view.navigate(self.interaction, tab="graphs", queue="soloq")
        sample = self.cog._build_graphs_chart.call_args.args[0]
        self.assertEqual(len(sample), 10)
        self.assertTrue(all(r["queue"] == "soloq" for r in sample))
        self.assertEqual(len(self.interaction.edit_original_response.await_args.kwargs["attachments"]), 1)
        await view.profile_button.callback(self.interaction)
        attachments = self.interaction.edit_original_response.await_args.kwargs["attachments"]
        self.assertEqual([file.filename for file in attachments], ["profile-form.png"])
        await view.stats_button.callback(self.interaction)
        self.assertEqual(self.interaction.edit_original_response.await_args.kwargs["attachments"], [])

    async def test_live_and_complete_history(self):
        self.api.get_active_game.return_value = {
            "gameLength": 1200, "gameQueueConfigId": 420,
            "participants": [dict(puuid="a", championName="Ahri", championId=103, teamId=100)],
        }
        view = await self.open_panel()
        self.assertIn(view.livegame_button, view.children)
        await view.livegame_button.callback(self.interaction)
        embed, _ = await view.render()
        self.assertIn("Ahri", embed.description)
        self.assertNotIn(view.queue_select, view.children)
        await view.matches_button.callback(self.interaction)
        for _ in range(3):
            await view.more_button.callback(self.interaction)
        self.assertEqual(len(view.data.rows), 80)
        self.assertNotIn(view.more_button, view.children)
        self.assertEqual(view.page_indicator.label, "13 / 16")
        self.interaction.followup.send.assert_not_awaited()
