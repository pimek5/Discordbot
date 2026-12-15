"""Discord player cards. Rendering runs off the bot's event loop."""
from functools import lru_cache
from io import BytesIO
from pathlib import Path
import random
from zipfile import ZipFile, BadZipFile

from matplotlib import get_data_path
from PIL import Image, ImageDraw, ImageFont, ImageOps

WIDTH, HEIGHT = 1440, 880
INK, PANEL, EDGE = "#090e1b", "#111b2e", "#253550"
WHITE, MUTED = "#f4f7ff", "#a2b3ce"
WIN, LOSS = "#57ebbf", "#ff8e9e"
TIERS = {
    "IRON": "#d2ab9b", "BRONZE": "#ffac73", "SILVER": "#c5d6e8",
    "GOLD": "#ffcf74", "PLATINUM": "#62e1dd", "EMERALD": "#43efab",
    "DIAMOND": "#85b8ff", "MASTER": "#dc94ff", "GRANDMASTER": "#ff7189",
    "CHALLENGER": "#ffda88",
}


@lru_cache(maxsize=64)
def font(size, bold=True):
    filename = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    return ImageFont.truetype(str(Path(get_data_path()) / "fonts" / "ttf" / filename), size)


@lru_cache(maxsize=64)
def icon(key):
    try:
        with ZipFile(Path(__file__).with_name("card_icons.zip")) as archive:
            data = archive.read(key.lower() + ".webp")
        return Image.open(BytesIO(data)).convert("RGBA")
    except (OSError, KeyError, BadZipFile):
        return None


def landscape(accent):
    """Layer a star field, lunar halo and jagged ridgelines behind the Riot ID."""
    rng = random.Random(37)
    sky = Image.new("RGB", (WIDTH, 260), "#101932")
    glow = ImageOps.colorize(Image.radial_gradient("L"), accent, "#101932")
    sky.paste(glow.resize((1320, 920)), (466, -300))
    draw = ImageDraw.Draw(sky)
    for _ in range(160):
        x, y = rng.randrange(WIDTH), rng.randrange(200)
        r = rng.choice([0, 0, 1])
        draw.ellipse((x-r, y-r, x+r+1, y+r+1), fill="#c8ddfa")
    for radius in (88, 98, 148):
        draw.ellipse((1126-radius, 150-radius, 1126+radius, 150+radius), outline="#c9dbfb")
    draw.ellipse((1052, 76, 1200, 224), fill="#fff5dc")
    for color, peaks in [
        ("#354975", [(0,180),(720,148),(844,72),(955,142),(1032,99),(1130,170),(1310,48),(1440,125)]),
        ("#213455", [(0,205),(690,173),(805,119),(964,198),(1040,165),(1130,208),(1280,104),(1332,124),(1440,70)]),
        ("#13223c", [(0,222),(720,196),(870,155),(1070,232),(1210,180),(1314,163),(1440,108)]),
        (INK, [(0,245),(680,219),(774,198),(1032,246),(1250,211),(1440,160)]),
    ]:
        ridge = peaks
        for amplitude in (13, 9, 6, 4, 3, 2):
            line = [ridge[0]]
            for (x,y), (u,v) in zip(ridge, ridge[1:]):
                line.extend([((x+u)//2, (y+v)//2+rng.randint(-amplitude, amplitude)), (u,v)])
            ridge = line
        draw.polygon(ridge + [(WIDTH,260),(0,260)], fill=color)
    shade = Image.linear_gradient("L").rotate(90).resize(sky.size)
    shade = shade.point(lambda n: max(0, min(255, (n-105)*4)))
    return Image.composite(sky, Image.new("RGB", sky.size, INK), shade)


def ranked_record(*queues):
    wins = sum(q.get("wins", 0) for q in queues if q)
    losses = sum(q.get("losses", 0) for q in queues if q)
    total = wins + losses
    return wins, losses, total, f"{wins / total:.1%} WR" if total else "—"


class PlayerCard:
    def __init__(self, accent):
        self.image = Image.new("RGB", (WIDTH, HEIGHT), INK)
        self.image.paste(landscape(accent))
        self.draw = ImageDraw.Draw(self.image)
        self.accent = accent

    def text(self, x, y, value, size, color=WHITE, *, right=False, limit=None, bold=True):
        value = str(value)
        face = font(size, bold)
        if limit:
            while size > 16 and face.getlength(value) > limit:
                size -= 2
                face = font(size, bold)
            if face.getlength(value) > limit:
                while value and face.getlength(value + "…") > limit:
                    value = value[:-1]
                value += "…"
        self.draw.text((x, y), value, font=face, fill=color, anchor="rm" if right else "lm")

    def box(self, bounds, fill=PANEL, outline=EDGE, radius=22):
        self.draw.rounded_rectangle(bounds, radius=radius, fill=fill, outline=outline, width=2)

    def portrait(self, x, y, size, image, fallback, circle=False):
        radius = size//2 if circle else 12
        self.box((x,y,x+size,y+size), "#20304c", self.accent if circle else EDGE, radius)
        if image is None:
            self.text(x+size//4, y+size//2, fallback[:1].upper(), size//2, self.accent)
            return
        side = size-8 if circle else size-2
        mask = Image.new("L", (side*3, side*3))
        ImageDraw.Draw(mask).rounded_rectangle((0,0,side*3-1,side*3-1), radius*3, fill=255)
        crop = ImageOps.fit(image.convert("RGB"), (side,side), method=Image.Resampling.LANCZOS)
        offset = (size-side)//2
        self.image.paste(crop, (x+offset,y+offset), mask.resize(crop.size, Image.Resampling.LANCZOS))

    def header(self, account, avatar, solo, flex):
        name = account["riot_id_game_name"]
        self.portrait(52, 48, 154, avatar, name, circle=True)
        self.text(238, 65, "HEXRTBRXEN   /   LEAGUE OF LEGENDS", 18, self.accent)
        self.text(234, 123, name, 56, limit=628)
        tag = account["riot_id_tagline"]
        region = account["region"].upper()
        level = account.get("summoner_level") or "—"
        self.box((64, 181, 194, 221), INK, self.accent, 18)
        self.draw.text((129, 201), f"LVL {level}", font=font(19), fill=WHITE, anchor="mm")
        self.text(238, 176, f"#{tag}    /    {region}", 23, MUTED, limit=580)
        _, _, total, wr = ranked_record(solo, flex)
        if total:
            self.text(238, 216, f"{total:,} ranked games   ·   {wr}   ·   Solo + Flex", 20, WHITE, limit=595)

    def rank(self, x, label, rank, available):
        self.box((x,260,x+664,488))
        tier = (rank or {}).get("tier", "")
        accent = TIERS.get(tier, MUTED)
        emblem = icon("rank_" + tier) if tier else None
        if emblem:
            badge = ImageOps.contain(emblem, (182,182), Image.Resampling.LANCZOS)
            self.image.paste(badge, (x+111-badge.width//2,374-badge.height//2), badge)
        else:
            for r in (62,49,22):
                self.draw.regular_polygon((x+111,374,r), 4, rotation=45, outline=accent, width=3)
        self.text(x+222, 302, label, 19, accent)
        if not tier:
            self.text(x+222, 365, "No rank data" if available else "Unavailable", 34)
            return
        division = "" if tier in ("MASTER","GRANDMASTER","CHALLENGER") else " " + rank.get("rank","")
        self.text(x+220, 351, tier.title()+division, 38, limit=278)
        self.text(x+632, 353, f"{rank.get('leaguePoints',0)} LP", 24, accent, right=True, limit=122)
        wins, losses, total, wr = ranked_record(rank)
        self.text(x+222, 410, f"{total:,} games   ·   {wins}W / {losses}L", 20, MUTED, limit=278)
        self.text(x+632, 410, wr, 21, right=True)
        self.box((x+222,444,x+632,452), EDGE, None, 4)
        if total and wins:
            self.box((x+222,444,x+222+max(1,round(410*wins/total)),452), accent, None, 4)

    def recent(self, stats):
        self.box((44,512,812,836))
        self.text(80, 558, "LAST 10 GAMES", 20, self.accent)
        if not stats:
            self.text(80, 660, "No recent match data", 28, MUTED)
            return
        results = stats["results"]
        played = len(results) - results.count(None)
        wins = results.count(True)
        self.text(776,558,f"{wins}W  /  {played-wins}L    ·    {wins/played:.1%} WR",22,right=True)
        for i in range(10):
            x = 80+i*70
            result = results[i] if i < len(results) else None
            color = MUTED if result is None else WIN if result else LOSS
            self.box((x,596,x+62,648), "#1a273e" if result is None else "#163c3e" if result else "#422537", None, 10)
            letter = "—" if result is None else "W" if result else "L"
            self.draw.text((x+31, 622), letter, font=font(25), fill=color, anchor="mm")
        caption = f"{played} games   /   All queues   /   Newest first"
        if played < len(results):
            caption += "   /   — Missing data"
        self.text(80, 679, caption, 18, MUTED, bold=False)
        self.draw.line((80,708,776,708), EDGE, 2)
        for x,label,value in [(80,"KDA",stats["kda"]),(317,"CS / MIN",stats["cs"]),(553,"AVG DAMAGE",stats["damage"])]:
            self.text(x,746,label,17,MUTED)
            self.text(x,792,value,35,limit=210)

    def mastery(self, champions):
        self.box((836,512,1396,836))
        self.text(872,558,"TOP 3 MASTERY",20,self.accent)
        self.text(1360,558,"POINTS",17,MUTED,right=True)
        if not champions:
            self.text(872,660,"No mastery data",28,MUTED)
        for i, champ in enumerate(champions[:3]):
            y = 624 + i*74
            name = champ["name"]
            self.portrait(872, y-29, 58, champion_portrait(name), name)
            self.text(948,y-12,"Wukong" if name == "MonkeyKing" else name,23,limit=232)
            self.text(948,y+15,f"Level {champ['level']}",17,MUTED,bold=False)
            self.text(1360,y,f"{champ['score']:,}",23,right=True,limit=170)


def render_card(account, ranks, champions, stats, avatar_bytes=None):
    queues = {r["queueType"]: r for r in ranks or [] if r.get("queueType")}
    solo, flex = queues.get("RANKED_SOLO_5x5"), queues.get("RANKED_FLEX_SR")
    accent = TIERS.get((solo or flex or {}).get("tier"), "#76deed")
    avatar = None
    if avatar_bytes:
        try:
            avatar = Image.open(BytesIO(avatar_bytes)).convert("RGB")
        except (OSError, ValueError):
            pass
    card = PlayerCard(accent)
    card.header(account, avatar, solo, flex)
    card.rank(44,"RANKED SOLO / DUO",solo,ranks is not None)
    card.rank(732,"RANKED FLEX",flex,ranks is not None)
    card.recent(stats)
    card.mastery(champions)
    output = BytesIO()
    card.image.save(output,"PNG",compress_level=4)
    output.seek(0)
    return output


def champion_portrait(name):
    key = "".join(c for c in name.lower() if c.isalnum())
    key = {"monkeyking": "wukong", "nunuandwillump": "nunu"}.get(key, key)
    return icon("champ_" + key)


def render_form(players):
    """Five columns keep the individual results legible in a Discord embed."""
    image = Image.new("RGB", (1100, 174 if len(players) <= 5 else 298), INK)
    draw = ImageDraw.Draw(image)
    draw.text((20, 26), "MATCH HISTORY", font=font(21), fill=WHITE, anchor="lm")
    draw.text((1080, 26), "NEWEST FIRST", font=font(19), fill=MUTED, anchor="rm")
    mask = Image.new("L", (80, 80))
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, 79, 79), 12, fill=255)
    for i, player in enumerate(players[:10]):
        x, y = 16 + i % 5 * 216, 52 + i // 5 * 124
        color = WIN if player["win"] else LOSS
        name = player.get("championName") or "?"
        draw.rounded_rectangle((x, y, x + 204, y + 108), 15, fill=PANEL)
        portrait = champion_portrait(name)
        if portrait:
            image.paste(ImageOps.fit(portrait, mask.size), (x + 12, y + 14), mask)
        else:
            draw.text((x + 52, y + 54), name[:3], font=font(25), fill=MUTED, anchor="mm")
        draw.text((x + 148, y + 35), "WIN" if player["win"] else "LOSS",
                  font=font(23), fill=color, anchor="mm")
        line = "/".join(str(player.get(key, 0)) for key in ("kills", "deaths", "assists"))
        draw.text((x + 148, y + 73), line, font=font(20 if len(line) < 8 else 17), fill=WHITE, anchor="mm")
    buffer = BytesIO()
    image.save(buffer, "PNG")
    buffer.seek(0)
    return buffer
