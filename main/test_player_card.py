"""Offline tests for both Discord entry points and the PNG payload."""
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image

from card_generator import icon, ranked_record, render_card
from player_card import build_card, recent_stats, visible_account
from profile_commands import ProfileCommands, ProfileView


def account(**properties):
    return dict(riot_id_game_name="ŻółtyŁowcaŚwiatła", riot_id_tagline="EUW",
                region="euw", puuid="player", **properties)


class CardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        db_patch = patch("player_card.get_db")
        self.addCleanup(db_patch.stop)
        self.db = db_patch.start().return_value
        self.db.get_user_by_discord_id.return_value = {"id": 123}
        self.db.get_visible_user_accounts.return_value = [account(verified=True)]
        self.target = SimpleNamespace(id=42, display_avatar=Mock())
        self.interaction = SimpleNamespace(user=self.target, response=AsyncMock(),
                                           edit_original_response=AsyncMock())

    def test_select_first_visible_verified(self):
        accounts = [account(verified=True, show_in_profile=False), account(verified=False),
                    account(verified=True), account(verified=True)]
        self.db.get_visible_user_accounts.return_value = accounts
        self.assertIs(visible_account(42), accounts[2])
        self.db.get_user_accounts.assert_not_called()

    async def test_no_visible_accounts_blocks_riot_requests(self):
        self.db.get_visible_user_accounts.return_value = []
        cog = SimpleNamespace(riot_api=AsyncMock())
        await ProfileCommands.send_card(cog, self.interaction, self.target)
        self.assertFalse(cog.riot_api.mock_calls)
        self.assertIn("/accounts", self.interaction.edit_original_response.await_args.kwargs["content"])

    def test_recent_stats_ignore_missing_participants(self):
        def match(win, duration):
            player = dict(puuid="player", win=win, kills=4, deaths=2, assists=3,
                          totalMinionsKilled=140, neutralMinionsKilled=10,
                          totalDamageDealtToChampions=24500)
            return {"info": {"gameDuration": duration, "participants": [player]}}
        matches = [None, match(True, 1800), {"info": {}}, match(False, 1200000)]
        self.assertEqual(recent_stats(matches, "player"), {
            "results": [None, True, None, False], "kda": "3.50", "cs": "6.0", "damage": "24,500"
        })
        self.assertIsNone(recent_stats(matches, "other"))

    def test_weighted_ranked_record(self):
        solo = dict(wins=144, losses=107)
        flex = dict(wins=38, losses=32)
        self.assertEqual(ranked_record(solo, flex), (182, 139, 321, "56.7% WR"))
        self.assertEqual(ranked_record(solo, None), (144, 107, 251, "57.4% WR"))
        self.assertEqual(ranked_record(None, None), (0, 0, 0, "—"))

    async def test_live_icon_level_mastery_and_recent_games(self):
        api = AsyncMock()
        api.get_summoner_by_puuid.return_value = {"summonerLevel": 487, "profileIconId": 588}
        api.get_ranked_stats_by_puuid.return_value = []
        api.get_champion_mastery.return_value = [
            dict(championId=i, championLevel=10, championPoints=i * 100) for i in [1, 3, 2]
        ]
        api.get_match_history.return_value = list(range(12))

        async def detail(mid, region):
            return {"info": {"participants": [{"puuid": "player", "win": mid < 7}]}}

        api.get_match_details.side_effect = detail
        with patch("player_card.avatar_bytes", return_value=b"icon") as download, patch("player_card.render_card") as render:
            await build_card(api, account(summoner_level=12, profile_icon_id=1))
        download.assert_awaited_once_with(588)
        player, _, champs, stats, avatar = render.call_args.args
        self.assertEqual(player["summoner_level"], 487)
        self.assertEqual(avatar, b"icon")
        self.assertEqual([c["score"] for c in champs], [300, 200, 100])
        self.assertEqual(stats["results"], [True] * 7 + [False] * 3)

    def test_assets_and_fallbacks(self):
        self.assertIsNotNone(icon("rank_diamond"))
        self.assertIsNotNone(icon("champ_ahri"))
        for ranks in (None, [], [dict(queueType="RANKED_SOLO_5x5", tier="GRANDMASTER",
                                      leaguePoints=1428, wins=0, losses=0)]):
            png = render_card(account(), ranks, [], None, b"invalid")
            with Image.open(png) as result:
                self.assertEqual(result.size, (1440, 880))
                result.verify()

    async def test_slash_and_profile_button_use_same_target(self):
        cog = SimpleNamespace(send_card=AsyncMock())
        other = SimpleNamespace(id=101)
        await ProfileCommands.card.callback(cog, self.interaction, other)
        view = SimpleNamespace(cog=cog, target_user=other)
        await ProfileView.card_button(view, self.interaction, None)
        self.assertEqual(cog.send_card.await_count, 2)
        for args in cog.send_card.await_args_list:
            self.assertEqual(args.args, (self.interaction, other))

    async def test_send_png_when_mastery_times_out(self):
        api = AsyncMock()
        api.get_summoner_by_puuid.return_value = {"summonerLevel": 123}
        api.get_ranked_stats_by_puuid.return_value = []
        api.get_champion_mastery.side_effect = asyncio.TimeoutError()
        api.get_match_history.return_value = ["m1"]
        api.get_match_details.return_value = {"info": {"participants": [
            {"puuid": "player", "win": True, "kills": 5, "deaths": 0}
        ]}}
        sent = []

        async def capture(*, attachments):
            file, = attachments
            sent.append((file.filename, file.fp.read(8)))

        self.interaction.edit_original_response.side_effect = capture
        await ProfileCommands.send_card(SimpleNamespace(riot_api=api), self.interaction, self.target)
        api.get_match_history.assert_awaited_once_with("player", "euw", count=10)
        self.assertEqual(sent, [("hexrtbrxen-card.png", bytes.fromhex("89504e470d0a1a0a"))])
