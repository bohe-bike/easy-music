from __future__ import annotations

import asyncio
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

import httpx

from app.core.auth import get_setting_value, set_setting_value
from app.core.database import AsyncSessionLocal
from app.services.plex_sync import (
    _delete_and_confirm_plex_playlist,
    _plex_get_json,
    _plex_headers,
    _try_cleanup_temp_playlist,
    _verify_plex_playlist_items,
    load_plex_config,
)

STYLE_PLAYLIST_NAMES: tuple[str, ...] = (
    "ACG",
    "R&B",
    "Rap",
    "华语",
    "史诗配乐",
    "国风",
    "影视原声",
    "日语流行",
    "欧美流行",
    "流行/摇滚",
    "电子",
    "轻音乐",
    "韩流",
    "自动·未标注",
)

UNLABELED_PLAYLIST = "自动·未标注"

_NOISE_GENRES = {"kuwo", "unknown", "other", "misc", "va", "various"}

_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_HANGUL_RE = re.compile(r"[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_CYRILLIC_RE = re.compile(r"[\u0400-\u04ff]")
_VIET_RE = re.compile(r"[ăâđêôơưĂÂĐÊÔƠƯảãạắằẳẵặấầẩẫậẻẽẹếềểễệỉĩịỏõọốồổỗộớờởỡợủũụứừửữựỳỷỹỵ]")
_WORD_BOUNDARY_FMT = r"(?:^|[^a-z0-9]){kw}(?:$|[^a-z0-9])"


def _has_kw(text: str, keywords: tuple[str, ...]) -> bool:
    tl = (text or "").lower()
    for kw in keywords:
        # Use strict word boundaries for short ASCII tokens to avoid hits like "bach" in "Ofenbach" or "cello" in "Licellow"
        if len(kw) <= 5 and kw.isascii() and all(c.isalpha() or c == " " for c in kw):
            stripped = kw.strip()
            if stripped and re.search(_WORD_BOUNDARY_FMT.format(kw=re.escape(stripped)), tl):
                return True
        elif kw in tl:
            return True
    return False


# ---- Curated deterministic dictionaries ----
_EPIC_ARTISTS = (
    "two steps from hell",
    "thomas bergersen",
    "audiomachine",
    "immediate music",
    "future world music",
    "epic score",
    "x-ray dog",
    "really slow motion",
    "ivan torrent",
    "brand x music",
    "mark petrie",
    "twisted jukebox",
    "position music",
    "boris nonte",
    "silver screen",
    "raffael gruber",
    "405okced",
    "peter mcisaac",
    "colossal trailer",
    "hi-finesse",
    "nick phoenix",
    "zack hemsey",
    "audio machine",
    "es posthumus",
    "globus",
    "pfeifer broz",
    "grotesk",
    "trailerhead",
    "mathias fritsche",
    "capo productions",
    "beatbrothers",
)
_EPIC_KWS = (
    "epic hollywood trailer",
    "epic orchestra",
    "orchestral version",
    "trailerhead",
    "big beat orchestra",
    "dramatic openings",
    "no choir",
    "orchestra & choir",
    "below the horizon",
    "oblivion rise",
    "music sculptor",
    "battlecry",
    "archangel",
    "empyrean",
)

_KPOP_ARTISTS = (
    "bigbang",
    "blackpink",
    "t-ara",
    "t‐ara",
    "twice",
    "aoa",
    "kara",
    "exid",
    "hyuna",
    "exo",
    "newjeans",
    "new jeans",
    "bts",
    "apink",
    "girls’ generation",
    "girls' generation",
    "snsd",
    "momoland",
    "wjsn",
    "after school",
    "ailee",
    "brown eyed girls",
    "dal★shabet",
    "trouble maker",
    "chae yeon",
    "脸红的思春期",
    "金艺林",
    "任昌丁",
    "宣美",
    "智妍",
    "李宝蓝",
    "金建模",
    "chanyeol",
    "dj doc",
    "psy",
    "red velvet",
    "g-dragon",
    "taeyang",
    "zico",
    "sunmi",
    "jiyeon",
    "sistar",
    "4minute",
    "miss a",
    "2ne1",
    "f(x)",
    "shinee",
    "super junior",
    "tvxq",
    "gfriend",
    "mamamoo",
    "itzy",
    "aespa",
    "ive",
    "le sserafim",
    "stray kids",
    "seventeen",
    "nct",
    "bol4",
    "heize",
    "punch",
    "lee hi",
    "jay park",
    "crushed",
    "crush",
    "dean",
    "epitone project",
    "yoon mirae",
    "davichi",
    "baekhyun",
    "taeyeon",
    "jennie",
    "lisa",
    "jisoo",
    "jung kook",
    "jungkook",
    "jimin",
    "suga",
    "lim chang jung",
    "kim gun mo",
    "july",
    "단비",
    "휘성",
    "2pm",
    "wonder girls",
    "aziatix",
    "freestyle",
    "i‐dle",
    "i-dle",
    "everglow",
    "pristin",
    "oh my girl",
    "sonamoo",
    "anyband",
    "beast",
    "fifty fifty",
    "myname",
    "shaun",
    "rainbow",
)
_KPOP_EXACT_ARTISTS = {"iu", "v", "rain", "ans", "secret", "rosé", "rose", "crushed", "crush", "mina"}
_KPOP_EXCEPT_NON_KPOP = ("little apple", "小苹果")

_JPOP_ARTISTS = (
    "kenshi yonezu",
    "米津玄师",
    "米津玄師",
    "yoasobi",
    "aimer",
    "lisa",
    "hikaru utada",
    "宇多田",
    "sawano",
    "澤野弘之",
    "泽野弘之",
    "reol",
    "miwa",
    "one ok rock",
    "radwimps",
    "yuuri",
    "ado",
    "daoko",
    "mili",
    "mami kawada",
    "ayumi miyazaki",
    "linked horizon",
    "sid",
    "rsp",
    "seven oops",
    "rei yasuda",
    "sakanaction",
    "beni",
    "humbert humbert",
    "tatsuya kitani",
    "キタニタツヤ",
    "v6",
    "crystal king",
    "ai otsuka",
    "大塚愛",
    "aoi teshima",
    "手嶌葵",
    "thelma aoyama",
    "青山テルマ",
    "yama",
    "eve",
    "vaundy",
    "official hige dandism",
    "king gnu",
    "yorushika",
    "zutomayo",
    "mrs. green apple",
    "back number",
    "gen hoshino",
    "fujii kaze",
    "aimyon",
    "konomi suzuki",
    "claris",
    "egao",
    "kalafina",
    "fictionjunction",
    "yuki kajiura",
    "梶浦由記",
    "satoru kōsaki",
    "神前暁",
    "hiromi mizutani",
    "makoto miyazaki",
    "masahiro aoki",
    "joe hisaishi",
    "久石譲",
    "dj okawari",
    "fox capture plan",
    "cliff edge",
    "diggy‐mo’",
    "diggy-mo",
    "9lana",
    "aimee blackschleger",
    "mizuki",
    "瑞葵",
    "小林未郁",
    "mpi",
    "cagnet",
    "荒木毬菜",
    "sound horizon",
    "takako",
    "t-ara",
    "yui",
    "kana-boon",
    "spyair",
    "uverworld",
    "aqua timez",
    "asian kung-fu generation",
    "bump of chicken",
    "supercell",
    "egoist",
    "Garnidelia",
    "tk from ling tosite sigure",
    "fripside",
    "man with a mission",
    "myth & roid",
    "kanako itō",
    "kotoko",
    "chihiro yonekura",
    "hiroko moriguchi",
    "ayumi hamasaki",
    "koda kumi",
    "namie amuro",
    "arashi",
    "spitz",
    "mr.children",
    "b'z",
    "glay",
    "l'arc",
    "x japan",
    "majiko",
    "花澤香菜",
    "香菜",
    "佐藤康夫",
    "may'n",
    "nano",
    "yanaginagi",
    "nagi yanagi",
    "nanase",
    "kaminogi",
    "foxtail-grass",
    "minami",
    "ikimono",
    "kajiura",
    "hino",
    "mizuki nana",
    "水樹奈々",
    "宮野真守",
    "gackt",
    "hyde",
    "lisa",
    "riho",
    "milet",
    "lilac",
    "syudou",
    "kanaria",
    "deco*27",
    "pinocchiop",
    "wowaka",
    "ryo",
    "nujabes",
    "blazo",
    "kondor",
    "emily bindiger",
    "lopus",
    "当山瞳",
    "sakurako",
    "kana",
    "tanaki alison",
    "sachi&nika",
    "ir is",
    "takeo ischi",
    "西川貴教",
    "西川贵教",
    "t.m.revolution",
    "rookies is punk'd",
    "altima",
    "cinnamons",
    "asca",
    "moumoon",
    "mayumi morinaga",
    "my first story",
    "world order",
    "sennarin",
    "ohno katsuo",
    "falcom sound team jdk",
    "atarayo",
    "k2 sound",
    "yui makino",
    "otokaze",
    "vivienne",
    "k.williams",
    "rie fu",
    "vivid",
    "yōko takahashi",
    "高桥洋子",
    "高橋洋子",
)
_JPOP_EXACT_ARTISTS = {"angela", "flow", "lisa", "eve", "sid", "ado", "yama", "ryo", "yui", "nano"}
_JPOP_FORCE_EXCLUDE = ("blackpink",)  # allow JP album tracks via album heuristic

_ACG_KWS = (
    "anime",
    "ani-song",
    "アニメ",
    "bleach",
    "naruto",
    "火影",
    "死神",
    "海贼王",
    "one piece",
    "进击的巨人",
    "進撃の巨人",
    "attack on titan",
    "fate",
    "evangelion",
    "eva",
    "gundam",
    "高达",
    "cyberpunk 2077",
    "赛博朋克",
    "deemo",
    "cytus",
    "street fighter",
    "league of legends",
    "英雄联盟",
    "riot games",
    "genshin",
    "原神",
    "honkai",
    "崩坏",
    "星穹铁道",
    "touhou",
    "東方",
    "东方",
    "幻想郷",
    "幻想乡",
    "阴阳师",
    "陰陽師",
    "斗破苍穹",
    "仙剑",
    "罗小黑",
    "迪迦",
    "奥特曼",
    "re:creators",
    "罪恶王冠",
    "甲铁城",
    "vocaloid",
    "初音",
    "miku",
    "洛天依",
    "aliez",
    "aldnoah",
    "七つの大罪",
    "initial d",
    "空の境界",
    "xenosaga",
    "steins;gate",
    "unravel",
    "only my railgun",
    "guilty crown",
    "sacra music",
    "foxtail-grass",
    "kaminogi works",
    "euterpe",
    "ninelie",
    "ref:rain",
    "βίος",
    "mid-season invitational",
    "动画",
    "动漫",
    "游戏",
    "ed ",
    "op ",
    "a/z|aliez",
    "layers",
    "barricades",
    "bauklotze",
    "call of silence",
    "wings of piano",
    "reflection(mirror night)",
    "mirac",
    "brave heart",
    "butter-fly",
    "butterfly",
    "digimon",
    "数码宝贝",
    "名侦探柯南",
    "conan",
    "龙珠",
    "dragon ball",
    "鬼灭",
    "demon slayer",
    "咒术回战",
    "jujutsu kaisen",
    "铃芽",
    "你的名字",
    "天气之子",
    "间谍过家家",
    "孤独摇滚",
    "电锯人",
    "刀剑神域",
    "sao",
    "re:zero",
    "夏目友人帐",
    "未闻花名",
    "clannad",
    "angel beats",
    "your lie in april",
    "四月是你的谎言",
    "紫罗兰永恒花园",
    "千与千寻",
    "龙猫",
    "哈尔的移动城堡",
    "コクリコ坂から",
    "新世纪福音战士",
    "某科学的超电磁炮",
    "约会大作战",
    "妖精的尾巴",
    "银魂",
    "gintama",
    "全职猎人",
    "jojo",
    "东京喰种",
    "tokyo ghoul",
    "psycho-pass",
    "k-on",
    "lovelive",
    "bang dream",
    "arknights",
    "明日方舟",
    "碧蓝航线",
    "王者",
    "honor of kings",
    "minecraft",
    "undertale",
    "nier",
    "尼尔",
    "final fantasy",
    "最终幻想",
    "kingdom hearts",
    "persona",
    "dark souls",
    "elden ring",
    "witcher",
    "magic",
    "gods(登神)",
    "登神(gods)",
    "rise -",
    "k/da",
    "heartsteel",
    "arcane",
    "双城之战",
    "super smash",
    "sound horizon",
    "mili",
    "kajiura",
    "hiroyuki sawano",
    "sawano",
    "satoru kōsaki",
    "hiromi mizutani",
    "makoto miyazaki",
    "v.k克",
    "masahiro aoki",
    "riot games music team",
    "bleach best",
    "flying fantastica",
    "durarara",
    "名探偵コナン",
    "falcom sound team",
    "senbonzakura",
    "千本樱",
    "黑神话",
    "悟空",
    "秦时明月",
    "轩辕剑",
    "nega fragments",
    "k2 sound",
    "unreleased work",
    "未闻花名",
    "monster siren",
    "塞壬唱片",
    "kirby",
    "進撃の軌跡",
    "紅蓮の弓矢",
    "残響散歌",
    "廻廻奇譚",
    "光るなら",
    "secret base",
    "乱舞のメロディ",
    "ただ声一つ",
    "fairy tail",
    "遊戯王",
    "エウレカセブン",
    "クドわふたー",
    "ゼロの使い魔",
    "魔女の宅急便",
    "猫の恩返し",
    "テイルズ オブ",
    "bandai namco",
    "jubeat",
    "best of soundtrack",
    "天ノ弱",
    "阿吽のビーツ",
    "幼女幻奏",
    "残酷な天使のテーゼ",
    "愛をとりもどせ",
    "前前前世",
    "rapport",
    "螺旋",
    "オリジナルサウンドトラック",
    "オリジナル・サウンドトラック",
    "サントラ",
    "soundtrack",
)

_GUOFENG_ARTISTS = (
    "银临",
    "yin lin",
    "河图",
    "he tu",
    "双笙",
    "陈元汐",
    "排骨教主",
    "音阙诗听",
    "等什么君",
    "邓寓君",
    "刘珂矣",
    "liu keyi",
    "黄诗扶",
    "huang shifu",
    "critty",
    "麦振鸿",
    "变奏的梦想",
    "winky诗",
    "贰婶",
    "小魂",
    "奇然",
    "沈谧仁",
    "云の泣",
    "玄觞",
    "泠鸢",
    "小时姑娘",
    "叶里",
    "蒋雪儿",
    "七叔",
    "董贞",
    "慕寒",
    "音频怪物",
    "晃儿",
    "东篱",
    "司夏",
    "HITA",
    "hita",
    "墨明棋妙",
    "汐音社",
    "满汉全席",
    "dj初檬",
    "少司命",
    "安九",
    "清弄",
    "五色石南叶",
    "西瓜jun",
    "kbshinya",
    "佑可猫",
    "祈inory",
    "陈致逸",
    "不举萌栗",
    "曹雨航",
    "胡歌",
    "hu ge",
    "aza微唱团",
    "马里奥",
    "李玉刚",
    "胡偉立",
    "胡伟立",
    "黃英華",
    "黄英华",
    "胡彦斌",
    "王梓钰",
    "花粥",
    "祖娅纳惜",
    "xu ze",
    "三块木头",
    "阿里郎",
    "村西",
    "王馨悦",
    "云汐",
    "张德伊玲",
    "锦零",
    "石玺彤",
    "闫东炜",
    "林斜阳",
    "李常超",
    "lao乾妈",
    "根小八",
    "戴荃",
    "清漪",
    "ye luo luo",
    "护花使者",
    "一颗狼星",
    "魏玉慧",
    "阿yueyue",
    "五音jw",
    "不萝",
    "薄彩生",
    "青鸟飞鱼",
    "周深",
    "yuan",
    "徐梦圆",
)
_GUOFENG_KWS = (
    "古风",
    "国风",
    "仙侠",
    "仙剑",
    "china-",
    "china ",
    "敦煌",
    "琵琶",
    "古筝",
    "二胡",
    "笛子",
    "江湖",
    "仗剑",
    "长安",
    "赤伶",
    "芒种",
    "人间惊鸿客",
    "莫问归期",
    "莫失莫忘",
    "千年泪",
    "半壶纱",
    "清明上河图",
    "青花瓷",
    "兰亭序",
    "烟花易冷",
    "发如雪",
    "千里之外",
    "东风破",
    "红尘客栈",
    "霍元甲",
    "菊花台",
    "天涯过客",
    "青丝",
    "红颜",
    "醉赤壁",
    "江南",
    "美人鱼",
    "锦鲤抄",
    "牵丝戏",
    "九九八十一",
    "吹灭小山河",
    "踏山河",
    "辞九门回忆",
    "伯虎说",
    "探窗",
    "游京",
    "广寒宫",
    "故梦",
    "倾尽天下",
    "棠梨煎雪",
    "庐州月",
    "清明雨上",
    "断桥残雪",
    "山水之间",
    "有何不可",
    "天下",
    "偏爱",
    "生生世世爱",
    "此生不换",
    "六月的雨",
    "逍遥叹",
    "杀破狼",
    "终于等到你",
    "凉凉",
    "大鱼",
    "平安奇妙物语",
    "从别后",
    "斗破苍穹",
    "阴阳师",
    "陰陽師",
    "夜明",
    "三生三世",
    "繁花",
    "陈情令",
    "无羁",
    "庆余年",
    "青鸟",
    "落花情",
    "风筝误",
    "春庭雪",
    "千古",
    "归去来兮",
    "浮生未歇",
    "不谓侠",
    "叙世",
    "离人愁",
    "惊鸿",
    "烟雨",
    "归期",
    "明月",
    "画心",
    "画情",
    "浮光",
    "武侠",
    "秦时明月",
    "轩辕剑",
    "一吻天荒",
    "踏歌行",
    "少年泪",
    "盗将行",
    "魔童哪吒",
    "下山",
    "不死之身",
    "曹操",
    "浮生若梦",
    "兰花指",
    "戒网",
    "黑神话",
    "离人赋",
    "只若初见",
    "空山新雨后",
    "剑心",
    "解相思",
    "大浪淘沙",
    "长生诀",
    "山外小楼夜听雨",
    "风屿",
    "风花雪月",
    "扇子舞",
    "悟空",
    "日暮归途",
    "月牙湾",
    "忆江南",
    "浪人琵琶",
    "知我",
    "剑来",
    "散落飘零",
    "相思遥",
    "故里逢春",
    "明月天涯",
    "念无痕",
    "吹梦到西洲",
    "赤黑断龙",
    "师弟",
    "藏",
)

_OST_ARTISTS = (
    "hans zimmer",
    "ramin djawadi",
    "joe hisaishi",
    "久石譲",
    "yann tiersen",
    "raphaël beau",
    "howard shore",
    "john williams",
    "james horner",
    "ludovico einaudi",
    "max richter",
    "hiroyuki sawano",
    "澤野弘之",
    "泽野弘之",
    "麦振鸿",
    "klaus badelt",
    "alan silvestri",
    "brian tyler",
    "michael giacchino",
    "steve jablonsky",
    "alexandre desplat",
    "thomas newman",
    "ennio morricone",
    "cagnet",
    "kokowääh",
)
_OST_KWS = (
    "soundtrack",
    "ost",
    "original motion picture",
    "motion picture",
    "film score",
    "television",
    "原声",
    "电影",
    "电视",
    "主题曲",
    "片头曲",
    "片尾曲",
    "插曲",
    "动画",
    "动漫",
    "サウンドトラック",
    "劇場版",
    "アニメ",
    "미니시리즈",
    "tv size",
    "movie ver",
    "theme song",
    "from \"",
    "from '",
    "the movies",
    "pirates of the caribbean",
    "furious 7",
    "battle of the year",
    "lemon",
    "光年之外",
    "这世界那么多人",
    "shape of my heart",
    "let you down",
    "new divide",
    "love me like you do",
    "we are the light",
    "here we are again",
    "see you again",
    "my heart will go on",
    "a thousand years",
    "centuries",
    "immortals",
    "lose my mind",
    "生生世世爱",
    "仙剑",
    "斗破苍穹",
    "罗小黑",
    "迪迦",
    "コクリコ坂から",
    "フルハウス",
    "풀 하우스",
    "show场",
    "维多利亚的秘密",
    "real×eyez",
    "he's a pirate",
)

_MANDOPOP_ARTISTS = (
    "jay chou",
    "周杰伦",
    "周杰倫",
    "jj lin",
    "林俊杰",
    "g.e.m.",
    "邓紫棋",
    "鄧紫棋",
    "jolin tsai",
    "蔡依林",
    "mayday",
    "五月天",
    "eason chan",
    "陈奕迅",
    "accusefive",
    "告五人",
    "kary ng",
    "吴雨霏",
    "karen mok",
    "莫文蔚",
    "hu ge",
    "胡歌",
    "jason zhang",
    "张杰",
    "diamond zhang",
    "张碧晨",
    "f.i.r.",
    "飞儿乐团",
    "liu huan",
    "刘欢",
    "ren ran",
    "任然",
    "hu 66",
    "胡66",
    "xia xiaozhou",
    "mai xiaodou",
    "买小豆",
    "许嵩",
    "vae",
    "薛之谦",
    "毛不易",
    "王力宏",
    "陶喆",
    "李荣浩",
    "汪苏泷",
    "陈粒",
    "周深",
    "张靓颖",
    "孙燕姿",
    "梁静茹",
    "王菲",
    "张信哲",
    "张学友",
    "刘德华",
    "陈小春",
    "光良",
    "张韶涵",
    "田馥甄",
    "s.h.e",
    "徐佳莹",
    "林宥嘉",
    "华晨宇",
    "李宇春",
    "朴树",
    "许巍",
    "汪峰",
    "赵雷",
    "李健",
    "崔健",
    "beyond",
    "王心凌",
    "杨丞琳",
    "潘玮柏",
    "吴克群",
    "陈旭",
    "chen xu",
    "马也",
    "将小昵",
    "蔣小呢",
    "蒋小呢",
    "李安健",
    "曹雨航",
    "庄东茹",
    "豆芽鱼",
    "晚晚安",
    "玖叔",
    "不举萌栗",
    "许哲",
    "马里奥",
    "aza微唱团",
    "满汉全席",
    "张馨",
    "烟(许佳豪)",
    "蒋雪儿",
    "叶里",
    "七叔",
    "双笙",
    "排骨教主",
    "银临",
    "河图",
    "黄诗扶",
    "刘珂矣",
    "变奏的梦想",
    "麦振鸿",
    "critty",
    "dj初檬",
    "yuan",
    "徐梦圆",
    "v.k克",
    "四季音色",
    "文武贝",
    "陈致逸",
    "毛华锋",
    "艾索",
    "weihao gu",
    "pgl",
    "shayla ye",
    "noicybino",
    "传奇乐坊",
    "阿铭",
    "欧翠峰",
    "高至豪",
    "shi jin",
    "新乐尘符",
    "唐汉霄",
    "jam hsiao",
    "萧敬腾",
    "郑润泽",
    "tsai chin",
    "蔡琴",
    "claire kuo",
    "郭静",
    "cheryl xi",
    "习谱予",
    "corsak",
    "胡梦周",
    "马吟吟",
    "snigellin",
    "壹伍壹捌",
)

_CHINESE_COVER_OF_FOREIGN = (
    "满汉全席",
    "平安奇妙物语",
    "小苹果",
)

_LIGHT_ARTISTS = (
    "dj okawari",
    "july",
    "noicybino",
    "bandari",
    "班得瑞",
    "yiruma",
    "李闰珉",
    "kevin kern",
    "david garrett",
    "andré rieu",
    "andre rieu",
    "maksim",
    "josh vietti",
    "herbert von karajan",
    "mozart",
    "beethoven",
    "chopin",
    "brahms",
    "johannes brahms",
    "debussy",
    "bach",
    "vivaldi",
    "tchaikovsky",
    "schubert",
    "liszt",
    "rachmaninoff",
    "joe hisaishi",
    "yann tiersen",
    "ludovico einaudi",
    "max richter",
    "v.k克",
    "文武贝",
    "四季音色",
    "craig duncan",
    "diana boncheva",
    "foxtail-grass studio",
    "alex fox",
    "richard clayderman",
    "kenny g",
    "yanni",
    "secret garden",
    "sarah brightman",
    "enya",
    "blazo",
    "kondor",
    "nujabes",
    "fox capture plan",
    "orianne chaput",
    "painless destiny",
    "pm artist sessions",
    "raphaël beau",
    "satoru kōsaki",
    "hiromi mizutani",
    "keegan",
    "weihao gu",
    "shi jin",
    "石进",
    "pianoboy",
    "高至豪",
    "lindsey stirling",
    "valentin",
    "tom day",
    "nicholas cheung",
    "nicolas errèra",
    "sappheiros",
    "october",
    "otokaze",
    "proleter",
    "purebells",
    "silent partner",
    "seraphine",
    "mibytcnm",
    "papa tin",
    "daniel padim",
    "kenji kawai",
    "jun ichikawa",
    "ryosuke nakanishi",
    "toshio masuda",
    "shinkichi mitsumune",
    "paul reeves",
    "欧翠峰",
    "传奇乐坊",
    "阿铭",
    "armik",
    "juncarryahn",
    "k.williams",
    "yuki kajiura",
    "jacques offenbach",
    "padre antonio soler",
    "jean‐claude borelly",
    "jean-claude borelly",
    "ballycastle",
    "joakim karud",
    "benji",
    "cymophane",
    "dexter britain",
    "florian bur",
    "joohyun lim",
)
_LIGHT_KWS = (
    "piano",
    "violin",
    "cello",
    "guitar",
    "harp",
    "flute",
    "saxophone",
    "acoustic",
    "music box",
    "nocturne",
    "sonata",
    "symphony",
    "canon",
    "纯音乐",
    "钢琴",
    "轻音乐",
    "小提琴",
    "大提琴",
    "八音盒",
    "交响",
    "吉他",
    "lullaby",
    "introducing mellow",
    "peace of body",
    "just look at melodies",
    "free cycling",
    "asian crossing",
    "guitar on fire",
    "modern symphony",
    "libyus music",
    "a cup of coffee",
    "romantic classics",
    "una mattina",
    "insturmental",
    "forrest gump suite",
    "zigeunerweisen",
    "夜的钢琴曲",
    "水边的阿狄丽娜",
    "菊次郎的夏天",
    "匈牙利舞曲",
    "river flows in you",
    "scarborough fair",
    "komorebi",
    "summer - ",
    "spring in my step",
    "pianobeat",
    "bagpipes",
    "dolannes melody",
    "la lambada",
    "orchestral version",
)
# Hard exclusions to prevent hip-hop/rock/vocal-EDM tracks from slipping into 轻音乐
_LIGHT_EXCLUDE_ARTISTS = (
    "alan walker",
    "blue stahli",
    "snoop dogg",
    "dr. dre",
    "eminem",
    "nanase",
    "marshmello",
    "skrillex",
    "deadmau5",
    "avicii",
    "david guetta",
    "martin garrix",
    "calvin harris",
    "zedd",
    "vicetone",
    "g3ox_em",
    "kshmr",
    "hardwell",
    "tiësto",
    "armin van buuren",
)
_LIGHT_EXCLUDE_KWS = (
    "hiphop",
    "hip-hop",
    "hip hop",
    "meets hiphop",
    "rap",
    "dubstep",
    "phonk",
    "hardstyle",
    "trap",
    "shotgun senorita",
    "sing me to sleep",
    "the next episode",
    "慢摇",
    "酒吧",
)

_EDM_ARTISTS = (
    "vicetone",
    "alan walker",
    "marshmello",
    "avicii",
    "david guetta",
    "calvin harris",
    "martin garrix",
    "zedd",
    "dj snake",
    "tobu",
    "thefatrat",
    "rameses b",
    "kshmr",
    "tiësto",
    "tiesto",
    "armin van buuren",
    "dash berlin",
    "illenium",
    "gryffin",
    "porter robinson",
    "madeon",
    "skrillex",
    "deadmau5",
    "daft punk",
    "kygo",
    "jonas blue",
    "lost frequencies",
    "robin schulz",
    "sigala",
    "galantis",
    "alesso",
    "hardwell",
    "nicky romero",
    "oliver heldens",
    "ummet ozcan",
    "ofenbach",
    "spektrum",
    "g3ox_em",
    "flysbr",
    "veysigz",
    "j lisk",
    "rain and foam",
    "dj doc",
    "dabeull",
    "crazy frog",
    "sunstroke project",
    "havana brown",
    "akcent",
    "djmuchy",
    "tiên vương",
    "fewz",
    "richz",
    "kate havnevik",
    "sweetbox",
    "kate linn",
    "faydee",
    "luvbug",
    "chris thrace",
    "activ",
    "befour",
    "modern talking",
    "yuan",
    "徐梦圆",
    "blue stahli",
    "adaro",
    "indian boi",
    "flume",
    "major lazer",
    "diplo",
    "steve aoki",
    "dimitri vegas",
    "like mike",
    "w&w",
    "r3hab",
    "don diablo",
    "sam feldt",
    "felix jaehn",
    "cheat codes",
    "clean bandit",
    "rudimental",
    "disclosure",
    "chainsmokers",
    "the chainsmokers",
    "mello",
    "krewella",
    "cash cash",
    "slushii",
    "san holo",
    "slander",
    "seven lions",
    "said the sky",
    "dabin",
    "nurko",
    "tritonal",
    "above & beyond",
    "gareth emery",
    "ferry corsten",
    "paul van dyk",
    "scooter",
    "cascada",
    "basshunter",
    "vengaboys",
    "eiffel 65",
    "lmfao",
    "pitbull",
    "flo rida",
    "taio cruz",
    "mike posner",
    "macklemore",
    "ellie goulding",
    "naughty boy",
    "swedish house mafia",
    "axwell",
    "ingrosso",
    "kaskade",
    "eric prydz",
    "boris brejcha",
    "charlotte de witte",
    "fisher",
    "peggy gou",
    "fred again",
    "bicep",
    "odesza",
    "rufus du sol",
    "zeds dead",
    "subtronics",
    "excision",
    "svdden death",
    "rexx",
    "rexx life raj",
    "dj初檬",
    "soundroll",
    "omfg",
    "ahrix",
    "vexento",
    "warriyo",
    "wisp x",
    "waterflame",
    "robin hustin",
    "project 46",
    "vanotek",
    "mkj",
    "ovsky",
    "zabo",
    "zerky",
    "rnbstylerz",
    "neilio",
    "nalyro",
    "mokoa",
    "my!lane",
    "we rabbitz",
    "mukul",
    "metrognome",
    "thimlife",
    "starlyte",
    "will armex",
    "zwette",
    "nyte",
    "natio",
    "sakuzyo",
    "yooh",
    "zsflovexl",
    "vodke",
    "zeraphym",
    "yuuuioo",
    "lensko",
    "elektronomia",
    "culture code",
    "dripice",
    "drop tower",
    "l3v3ls",
    "klave",
    "bernis",
    "lhou",
    "madeye",
    "smile.dk",
    "clément bcx",
    "daniwellp",
    "sappheiros",
    "whzim",
    "djxh",
    "defrix",
    "naiveous",
    "kesha",
    "edward maya",
    "paperman",
    "7cean",
    "sevenop",
    "8d tunes",
    "acreix",
    "altègo",
    "altégo",
    "anna yvette",
    "aspyer",
    "axero",
    "baksap",
    "calvo",
    "chasing stars",
    "corsak",
    "gnehhhc",
    "hensonn",
    "a himitsu",
    "alex skrindo",
    "hoàng thùy linh",
    "hshk",
    "interupt",
    "jiaye",
    "kastra",
    "king caan",
    "kiso",
    "kordhell",
    "lizot",
    "lost sky",
    "lulleaux",
    "lunako",
    "matteo",
    "max oazo",
    "mvrt",
    "nueki",
    "brothers",
    "alwone",
    "bemax",
    "chasjam",
    "freakpass",
    "junona boys",
    "deamn",
    "deep chills",
    "doctor vox",
    "crazy donkey",
    "cruzo",
    "danko",
    "dflv",
    "dogena",
    "feint",
    "env",
)
_EDM_KWS = (
    "remix",
    "dubstep",
    "phonk",
    "iphonk",
    "jumpstyle",
    "house",
    "techno",
    "trance",
    "edm",
    "ncs release",
    "ncs:",
    "[ncs",
    "monstercat",
    "ninety9lives",
    "armada miami",
    "year mix",
    "club mix",
    "original mix",
    "orginal mix",
    "prog mix",
    "radio edit",
    "radio version",
    "extended mix",
    "vip mix",
    "bootleg",
    "reboot",
    "mashup",
    "speed up",
    "8d audio",
    "bass boosted",
    "electro",
    "synthwave",
    "future bass",
    "melodic bass",
    "hardstyle",
    "slowed",
    "nightcore",
    "电音",
    "慢摇",
    "酒吧",
    "dj高燃",
    "鬼畜",
    "disco",
    "dance hitlist",
    "dj ",
    "non-stop",
    "megamix",
    "original karaoke",
    "tình bạn diệu kỳ",
    "ơ sao bé không lak",
    "see tình",
    "stereo love",
    "nrj music awards",
    "eurodancer",
    "8-bit",
    "chiptune",
    "memory reboot",
    "fade",
    "montagem",
    "smash the house",
)

_RAP_ARTISTS = (
    "eminem",
    "dr. dre",
    "snoop dogg",
    "lil nas x",
    "flo rida",
    "fort minor",
    "don toliver",
    "50 cent",
    "kanye west",
    "kendrick lamar",
    "drake",
    "nicki minaj",
    "travis scott",
    "wiz khalifa",
    "macklemore",
    "tyga",
    "pitbull",
    "daddy yankee",
    "ice cube",
    "2pac",
    "tupac",
    "biggie",
    "xxxtentacion",
    "juice wrld",
    "post malone",
    "future",
    "lil uzi vert",
    "lil wayne",
    "jay-z",
    "nas",
    "j. cole",
    "logic",
    "nf",
    "mgk",
    "machine gun kelly",
    "migos",
    "cardi b",
    "megan thee stallion",
    "doja cat",
    "playboi carti",
    "21 savage",
    "metro boomin",
    "jack harlow",
    "central cee",
    "babo&sereno&maher",
    "jessy matador",
    "tragédie",
    "m. pokora",
    "massari",
    "manafest",
    "jj weeks band",
    "chen xu",
    "dazi",
    "jamillions",
    "hyuna",
    "dj doc",
    "deep side",
)
_RAP_KWS = (
    "hip-hop",
    "hiphop",
    "hip hop",
    "rap",
    "freestyle",
    "cypher",
    "diss",
    "说唱",
    "饶舌",
    "feat. tedashii",
    "the next episode",
    "payphone",
    "price tag",
    "faint",
    "worth it",
    "see you again",
)

_RNB_ARTISTS = (
    "beyoncé",
    "beyonce",
    "bruno mars",
    "the weeknd",
    "charlie puth",
    "usher",
    "chris brown",
    "alicia keys",
    "rihanna",
    "frank ocean",
    "sza",
    "khalid",
    "lauv",
    "alessia cara",
    "stevie hoang",
    "craig david",
    "ne-yo",
    "neyo",
    "akon",
    "shayne ward",
    "justin timberlake",
    "sam smith",
    "john legend",
    "daniel caesar",
    "giveon",
    "summer walker",
    "brent faiyaz",
    "kehlani",
    "tinashe",
    "jhené aiko",
    "miguel",
    "trey songz",
    "jeremih",
    "omarion",
    "boyz ii men",
    "backstreet boys",
    "westlife",
    "deep side",
    "astronomyy",
    "overground",
    "naughty boy",
    "freestyle",
    "jamillions",
    "leon else",
    "nana",
    "emilia",
    "billie",
    "justin bieber",
    "mariah carey",
    "whitney houston",
    "celine dion",
    "toni braxton",
    "destiny's child",
    "pussycat dolls",
    "maroon 5",
    "tsuki",
    "shiloh dynasty",
)
_RNB_EXACT_ARTISTS = {"blue"}

_WESTERN_POP_ARTISTS = (
    "maroon 5",
    "justin bieber",
    "taylor swift",
    "ed sheeran",
    "katy perry",
    "lady gaga",
    "adele",
    "dua lipa",
    "ariana grande",
    "billie eilish",
    "shawn mendes",
    "camila cabello",
    "selena gomez",
    "demi lovato",
    "miley cyrus",
    "britney spears",
    "rihanna",
    "beyoncé",
    "bruno mars",
    "charlie puth",
    "the weeknd",
    "sam smith",
    "sia",
    "imagine dragons",
    "onerepublic",
    "coldplay",
    "linkin park",
    "fall out boy",
    "green day",
    "panic! at the disco",
    "twenty one pilots",
    "avril lavigne",
    "kelly clarkson",
    "p!nk",
    "pink",
    "kesha",
    "ellie goulding",
    "jessie j",
    "fifth harmony",
    "little mix",
    "one direction",
    "harry styles",
    "zayn",
    "niall horan",
    "olivia rodrigo",
    "sabrina carpenter",
    "troye sivan",
    "halsey",
    "bebe rexha",
    "anne-marie",
    "rita ora",
    "charli xcx",
    "lorde",
    "lana del rey",
    "florence",
    "bastille",
    "kodaline",
    "lewis capaldi",
    "james arthur",
    "john legend",
    "alessia cara",
    "lauv",
    "bazzi",
    "khalid",
    "post malone",
    "lenka",
    "sting",
    "eagles",
    "queen",
    "michael jackson",
    "madonna",
    "abba",
    "backstreet boys",
    "westlife",
    "nsync",
    "blue",
    "walk off the earth",
    "anthem lights",
    "adam christopher",
    "em beihold",
    "phildel",
    "christian",
    "christina perri",
    "jason mraz",
    "bruno",
    "carly rae jepsen",
    "meghan trainor",
    "tove lo",
    "zara larsson",
    "mabel",
    "becky g",
    "camila",
    "sofia jannok",
    "alex ferrari",
    "loituma",
    "zeus",
    "rauf & faik",
    "cadence",
    "capox",
    "edeema",
    "fadi",
    "nick fury",
    "seredris",
    "verse9",
    "cam kelley",
    "candy",
    "ross tallanma",
    "dawid podsiadło",
    "just one last dance",
    "answer the phone",
    "aspen",
    "babi",
    "white cherry",
    "yellow lockdown",
    "sarah connor",
    "élizabeth vidal",
    "ana alcaide",
    "the real group",
    "i monelli",
    "paralyzed veterans",
    "xwdit",
    "tiffany alvord",
    "mocca",
    "monogem",
    "plug in stereo",
    "reynard silva",
    "stewart mac",
    "tayler buono",
    "tysm",
    "trine uthaug",
    "uness",
    "pixie paris",
    "steven heart",
    "sofia shkidchenko",
    "carpenters",
    "robin skouteris",
    "sami sasha",
    "playded",
    "planet in limbo",
    "rei brown",
    "schnuffel",
    "cody fry",
    "martin jensen",
    "tep no",
    "jewel",
    "danny mccarthy",
    "rentz",
    "sapientdream",
    "senpai",
    "amerie",
    "c.c. catch",
    "shaun",
    "just one last dance",
    "chris james",
    "madilyn",
    "hailey rowe",
    "henry young",
    "jonathan steingard",
    "jori king",
    "lovestoned",
    "bailey baker",
    "joy gruttmann",
    "capitol kids",
    "adrian gaxha",
    "azis",
    "giulia",
    "lola",
    "served",
    "cassandra",
    "andrei ursu",
    "freeg",
    "mdp",
    "network music ensemble",
    "mega ran",
)

_POP_ROCK_EXCLUDE_ONLY_LIGHT = (
    "instrumental",
    "piano version",
    "music box",
    "纯音乐",
)


def _extract_effective_artist_and_text(track: dict[str, Any]) -> tuple[str, str, str, str, str]:
    """Extract artist (falling back to filename when Various Artists), title, album, file stem, and path context."""
    title = str(track.get("title") or "").strip()
    artist = str(track.get("artist") or "").strip()
    album = str(track.get("album") or "").strip()
    fp = str(track.get("file") or "").replace("\\", "/")
    parts = [p for p in fp.split("/") if p]
    fname = parts[-1] if parts else ""
    fstem = re.sub(r"\.[^.]+$", "", fname)

    # Extract meaningful parent folders (e.g. /data/link/music/西川貴教/BLEACH BEST TRAX/...)
    dir_parts = []
    for seg in parts[:-1]:
        low = seg.lower()
        if low in ("data", "link", "music", "various artists", "unknown artist", "[unknown album]"):
            continue
        dir_parts.append(seg)
    path_context = " | ".join(dir_parts[-2:])

    eff_artist = artist
    if not eff_artist or eff_artist.lower() in ("various artists", "unknown artist", "music", "群星"):
        if " - " in fstem:
            left, right = fstem.split(" - ", 1)
            if title and left.strip().lower() == title.lower():
                eff_artist = right.strip()
            elif title and right.strip().lower() == title.lower():
                eff_artist = left.strip()
            else:
                eff_artist = left.strip()
        elif dir_parts:
            eff_artist = dir_parts[-2] if len(dir_parts) >= 2 else dir_parts[-1]
    return eff_artist, title, album, fstem, path_context


def classify_track(
    track: dict[str, Any],
    album_genres: Optional[dict[str, list[str]]] = None,
    artist_genres: Optional[dict[str, list[str]]] = None,
) -> list[str]:
    """
    Strictly rule-based multi-label classifier mapping a Plex track into the 14 managed style playlists.
    Always returns at least one style (falls back to `自动·未标注` if nothing matches).
    """
    eff_artist, title, album, fstem, path_context = _extract_effective_artist_and_text(track)
    raw_artist = str(track.get("artist") or "").strip()
    pk = str(track.get("pk") or "")
    gk = str(track.get("gk") or "")

    t_genres = list(track.get("genres") or [])
    a_genres = list((album_genres or {}).get(pk) or track.get("album_genres") or [])
    ar_genres = list((artist_genres or {}).get(gk) or track.get("artist_genres") or [])

    clean_genres = {
        g.strip().lower()
        for g in (t_genres + a_genres + ar_genres)
        if g and g.strip().lower() not in _NOISE_GENRES
    }

    combined = f"{raw_artist} | {eff_artist} | {title} | {album} | {fstem} | {path_context}"
    combined_l = combined.lower()
    # Keep artist_l strictly to artist tokens (never album/folder names to avoid collisions like album "V" -> BTS "V"!)
    artist_l = f"{raw_artist} {eff_artist}".lower()
    title_l = f"{title} {fstem}".lower()
    album_l = f"{album} {path_context}".lower()
    artist_exact_tokens = {
        tok.strip().lower()
        for tok in re.split(r"(?:[,&/×]|\bfeat\.?\s+)+", f"{raw_artist},{eff_artist}", flags=re.IGNORECASE)
        if tok.strip()
    }

    styles: set[str] = set()

    has_hangul = bool(_HANGUL_RE.search(f"{eff_artist} {title} {album} {fstem}"))
    has_kana = bool(_KANA_RE.search(f"{eff_artist} {title} {album} {fstem} {path_context}"))
    has_cjk_title_or_artist = bool(_CJK_RE.search(f"{eff_artist} {title}"))
    has_cyrillic = bool(_CYRILLIC_RE.search(combined))
    has_viet = bool(_VIET_RE.search(combined))

    # Special case: "云の泣" / "平安奇妙物语" use single decorative `の` inside Chinese songs
    is_chinese_cover = _has_kw(combined_l, _CHINESE_COVER_OF_FOREIGN)
    only_decorative_no = False
    if has_kana and has_cjk_title_or_artist:
        kana_chars = set(_KANA_RE.findall(f"{eff_artist} {title} {fstem} {path_context}"))
        if kana_chars <= {"の"} and (is_chinese_cover or _has_kw(artist_l, _MANDOPOP_ARTISTS + _GUOFENG_ARTISTS)):
            only_decorative_no = True
    effective_has_kana = has_kana and not only_decorative_no

    # 1. 史诗配乐 (Epic / Trailer Music)
    is_epic = _has_kw(artist_l, _EPIC_ARTISTS) or _has_kw(combined_l, _EPIC_KWS)
    if is_epic:
        styles.add("史诗配乐")

    # 2. 韩流 (K-Pop)
    is_kpop_artist = _has_kw(artist_l, _KPOP_ARTISTS) or bool(artist_exact_tokens & _KPOP_EXACT_ARTISTS)
    is_kpop = (
        ("k-pop" in clean_genres)
        or has_hangul
        or _has_kw(title_l, ("new jeans", "wonder girls"))
        or (is_kpop_artist and not (_has_kw(combined_l, _KPOP_EXCEPT_NON_KPOP) and has_cjk_title_or_artist and not has_hangul))
    )
    if not has_hangul and "k-pop" not in clean_genres:
        if "t-ara" in artist_l or "t‐ara" in artist_l:
            is_kpop = True
        elif eff_artist.lower() == "july" and "k-pop" not in clean_genres:
            is_kpop = has_hangul
        elif "secret garden" in artist_l:
            is_kpop = False
        elif eff_artist.lower() == "rainbow" and (not title_l.strip() or title_l.strip().split()[0] != "a"):
            is_kpop = False
    if is_kpop:
        styles.add("韩流")

    # 3. 日语流行 (J-Pop)
    is_jpop_artist = (
        (_has_kw(artist_l, _JPOP_ARTISTS) or bool(artist_exact_tokens & _JPOP_EXACT_ARTISTS))
        and not _has_kw(artist_l, _JPOP_FORCE_EXCLUDE)
    )
    # Guard: "Angela Chang" (张韶涵) / "dance flow" (台湾) must never hit JPOP via "angela"/"flow"/"lisa"
    if _has_kw(artist_l, ("angela chang", "dance flow", "张韶涵")):
        is_jpop_artist = False
    is_jp_album_of_kpop = _has_kw(artist_l, ("blackpink", "t-ara", "t‐ara", "girls’ generation", "girls' generation")) and any(
        k in album_l for k in ("in your area", "japanese", "jp ver", "queen of pops", "mr.taxi", "sexy love")
    )
    is_jpop = (
        effective_has_kana
        or is_jp_album_of_kpop
        or ("j-pop" in clean_genres)
        or (is_jpop_artist and not has_hangul and not _has_kw(artist_l, ("blazo", "kondor", "nujabes", "dj okawari", "joe hisaishi", "yann tiersen", "emily bindiger", "takeo ischi", "satoru kōsaki", "hiromi mizutani", "makoto miyazaki", "k.williams")))
    )
    if eff_artist.lower() in ("foxtail-grass studio", "kaminogi works", "otokaze") and not effective_has_kana:
        is_jpop = False
    if is_jpop:
        styles.add("日语流行")

    # 4. ACG (Anime / Games / Vocaloid) — exclude live-action Korean/Western movie soundtracks unless game/anime
    is_acg = ("anime" in clean_genres) or _has_kw(combined_l, _ACG_KWS)
    if is_acg and _has_kw(combined_l, ("furious 7", "풀 하우스", "kbs 미니시리즈", "battle of the year", "pirates of the caribbean", "kokowääh", "fifty shades", "twilight", "ドラマ")):
        if not _has_kw(combined_l, ("anime", "アニメ", "game", "touhou", "東方", "vocaloid", "deemo", "bleach", "naruto")):
            is_acg = False
    if is_acg:
        styles.add("ACG")

    # 5. 国风 (Guofeng / Chinese Traditional Fusion)
    is_guofeng = _has_kw(artist_l, _GUOFENG_ARTISTS) and _has_kw(combined_l, _GUOFENG_KWS)
    if _has_kw(combined_l, (
        "china-x", "china-o", "china-p", "china-e", "china-a",
        "古风", "国风", "仙侠", "仙剑", "武侠", "秦时明月", "轩辕剑", "黑神话",
        "芒种", "千年泪", "人间惊鸿客", "莫问归期", "莫失莫忘", "赤伶",
        "青花瓷", "兰亭序", "烟花易冷", "发如雪", "千里之外", "东风破",
        "红尘客栈", "霍元甲", "半壶纱", "锦鲤抄", "牵丝戏", "吹灭小山河",
        "踏山河", "辞九门回忆", "伯虎说", "探窗", "游京", "广寒宫", "故梦",
        "倾尽天下", "棠梨煎雪", "庐州月", "清明雨上", "断桥残雪", "山水之间",
        "平安奇妙物语", "从别后", "偏爱", "生生世世爱", "此生不换", "六月的雨",
        "逍遥叹", "杀破狼", "凉凉", "大鱼", "无羁", "落花情", "风筝误", "春庭雪",
        "浮生未歇", "不谓侠", "离人愁", "清明上河图", "浮光", "一吻天荒", "踏歌行",
        "少年泪", "盗将行", "魔童哪吒", "下山", "不死之身", "浮生若梦", "兰花指",
        "戒网", "离人赋", "只若初见", "空山新雨后", "剑心", "解相思", "大浪淘沙",
        "长生诀", "山外小楼夜听雨", "风屿", "风花雪月", "扇子舞", "悟空", "日暮归途",
        "月牙湾", "忆江南", "浪人琵琶", "散落飘零", "相思遥", "故里逢春", "明月天涯",
        "念无痕", "吹梦到西洲", "赤黑断龙", "剑来", "市集",
    )):
        is_guofeng = True
    if _has_kw(artist_l, ("银临", "yin lin", "河图", "he tu", "双笙", "陈元汐", "排骨教主", "音阙诗听", "等什么君", "邓寓君", "刘珂矣", "liu keyi", "黄诗扶", "huang shifu", "critty", "麦振鸿", "变奏的梦想", "dj初檬", "墨明棋妙", "汐音社", "winky诗", "音频怪物", "小魂", "胡偉立", "胡伟立", "黃英華", "黄英华", "五音jw", "阿yueyue", "李常超", "玄觞", "西瓜jun", "安九")):
        is_guofeng = True
    if is_guofeng and not has_hangul:
        styles.add("国风")

    # 6. 影视原声 (OST / Stage & Screen)
    is_ost = (
        ("stage & screen" in clean_genres)
        or _has_kw(artist_l, _OST_ARTISTS)
        or _has_kw(combined_l, _OST_KWS)
    )
    if is_ost:
        styles.add("影视原声")

    # 7. 华语 (Mandopop / Chinese) — strictly exclude Korean & translated foreign tracks
    is_chinese_artist = _has_kw(artist_l, _MANDOPOP_ARTISTS)
    is_translated_foreign = _has_kw(combined_l, (
        "just one last dance",
        "richard clayderman",
        "k.williams",
        "菊次郎的夏天",
        "水边的阿狄丽娜",
        "save the one, save the all",
        "westlife",
        "eagles",
        "carpenters",
        "asca",
        "雲雀",
        "westlife",
        "taylor swift",
        "justin bieber",
        "maroon 5",
        "alan walker",
        "coldplay",
        "imagine dragons",
        "linkin park",
        "blackpink",
        "twice",
        "aoa",
        "kara",
        "exid",
        "wonder girls",
        "girls’ generation",
        "girls' generation",
    ))
    is_chinese_track = (
        is_chinese_artist
        or is_guofeng
        or is_chinese_cover
        or (has_cjk_title_or_artist and not has_hangul and not effective_has_kana and not is_jpop_artist)
    )
    if has_hangul and not is_chinese_cover:
        is_chinese_track = False
    if is_kpop and not is_chinese_cover and not _has_kw(combined_l, _KPOP_EXCEPT_NON_KPOP):
        is_chinese_track = False
    if is_translated_foreign and not is_chinese_cover and not is_chinese_artist:
        is_chinese_track = False
    if is_jpop and not is_chinese_cover and not is_chinese_artist:
        is_chinese_track = False
    if eff_artist.lower() in ("hiroki", "hiroyuki sawano", "satoru kōsaki", "hiromi mizutani", "makoto miyazaki", "masahiro aoki", "mili", "rize", "sound horizon", "yuki kajiura", "佐藤康夫", "荒木毬菜", "瑞葵", "小林未郁", "西川貴教", "asca", "vivienne", "sennarin", "otokaze"):
        is_chinese_track = False
    if _has_kw(album_l, ("original soundtrack", "サウンドトラック", "bleach", "進撃の巨人", "七つの大罪", "空の境界", "a/z|aliez", "bootleg", "pale blue", "834.194", "covers the city", "泽日生作品选˙日语版", "罪恶王冠", "甲铁城", "o1")):
        if not is_chinese_cover and not is_chinese_artist:
            is_chinese_track = False
    if _has_kw(combined_l, ("小苹果",)) and "little apple" not in title_l:
        is_chinese_track = True
    if is_chinese_track:
        styles.add("华语")

    # 8. 轻音乐 (Instrumental / Classical / New Age / Easy Listening) with strict exclusions
    light_genre_hit = bool(clean_genres & {"classical", "new age", "easy listening"})
    light_artist_hit = _has_kw(artist_l, _LIGHT_ARTISTS)
    light_kw_hit = _has_kw(combined_l, _LIGHT_KWS)
    light_excluded = _has_kw(artist_l, _LIGHT_EXCLUDE_ARTISTS) or _has_kw(combined_l, _LIGHT_EXCLUDE_KWS)
    if _has_kw(title_l, ("piano version", "music box", "acoustic", "纯音乐", "钢琴版", "insturmental")):
        light_excluded = False
    if "rap" in clean_genres or _has_kw(combined_l, ("meets hiphop", "the next episode", "snoop dogg")):
        light_excluded = True
    if is_guofeng and not _has_kw(combined_l, ("纯音乐", "钢琴版", "instrumental", "music box", "武侠音乐")):
        # Avoid dragging vocal Guofeng songs like 浪人琵琶 into 轻音乐
        if not light_artist_hit and not light_genre_hit:
            light_kw_hit = False
    if not light_excluded and (light_genre_hit or light_artist_hit or light_kw_hit):
        styles.add("轻音乐")

    # 9. 电子 (Electronic / Dance / House / Phonk / Remix)
    is_edm = (
        bool(clean_genres & {"electronic", "dance", "house", "techno", "trance", "dubstep"})
        or _has_kw(artist_l, _EDM_ARTISTS)
        or _has_kw(combined_l, _EDM_KWS)
    )
    if is_epic and not _has_kw(title_l, ("dubstep", "remix", "edm")):
        is_edm = False
    if eff_artist.lower() in ("july", "dj okawari") and not _has_kw(title_l, ("remix", "dubstep")):
        is_edm = False
    if is_edm:
        styles.add("电子")

    # 10. Rap (Hip-Hop / Rap)
    is_rap = (
        ("rap" in clean_genres)
        or ("hip-hop" in clean_genres)
        or _has_kw(artist_l, _RAP_ARTISTS)
        or _has_kw(combined_l, _RAP_KWS)
    )
    if is_rap:
        styles.add("Rap")

    # 11. R&B (R&B / Soul)
    is_rnb = (
        bool(clean_genres & {"r&b", "soul", "funk"})
        or _has_kw(artist_l, _RNB_ARTISTS)
        or bool(artist_exact_tokens & _RNB_EXACT_ARTISTS)
    )
    if is_rnb:
        styles.add("R&B")

    # 12. 流行/摇滚 (Pop / Rock / Broad Popular)
    has_pop_rock_genre = bool(clean_genres & {"pop/rock", "pop", "rock", "alternative", "indie", "country", "folk", "jazz", "vocal", "latin", "reggae", "religious"})
    is_pure_instrumental = ("轻音乐" in styles or "史诗配乐" in styles) and not (is_edm or is_rap or is_rnb)
    if not is_pure_instrumental and (
        has_pop_rock_genre
        or _has_kw(artist_l, _WESTERN_POP_ARTISTS)
        or _has_kw(title_l, ("just one last dance", "answer the phone"))
        or is_rnb
        or is_kpop
        or is_jpop
        or (is_chinese_track and not is_guofeng and "轻音乐" not in styles)
    ):
        styles.add("流行/摇滚")

    # 13. 欧美流行 (Western Pop / Non-East-Asian Pop/Electronic/R&B/Rap)
    is_east_asian = is_chinese_track or is_jpop or is_kpop or is_guofeng or has_hangul or effective_has_kana or has_cjk_title_or_artist
    if _has_kw(combined_l, ("just one last dance", "richard clayderman", "k.williams", "carpenters")):
        is_east_asian = False
    is_western_pop = (
        not is_east_asian
        and not is_epic
        and not ("轻音乐" in styles and not (is_edm or is_rap or is_rnb or "流行/摇滚" in styles))
        and (
            _has_kw(artist_l, _WESTERN_POP_ARTISTS)
            or has_pop_rock_genre
            or is_edm
            or is_rap
            or is_rnb
            or has_cyrillic
            or has_viet
            or ("international" in clean_genres)
        )
    )
    if is_western_pop and not (is_edm or is_rap or is_rnb or _has_kw(artist_l, _WESTERN_POP_ARTISTS)):
        if clean_genres and not (clean_genres & {"pop/rock", "pop", "rock", "electronic", "r&b", "rap", "country", "latin", "reggae", "religious", "vocal", "jazz", "international"}):
            is_western_pop = False
    if is_western_pop:
        styles.add("欧美流行")

    if "史诗配乐" in styles and not _has_kw(title_l, ("dubstep", "remix")):
        styles.discard("流行/摇滚")
        styles.discard("欧美流行")

    if not styles:
        return [UNLABELED_PLAYLIST]

    return [name for name in STYLE_PLAYLIST_NAMES if name in styles]


@dataclass
class PlexStyleSyncState:
    running: bool = False
    stage: str = "idle"
    message: str = ""
    last_sync_at: str = ""
    last_result: dict[str, Any] = field(default_factory=dict)
    error: str = ""


_style_state = PlexStyleSyncState()
_style_lock = asyncio.Lock()


def get_style_sync_status() -> dict[str, Any]:
    return {
        "running": _style_state.running,
        "stage": _style_state.stage,
        "message": _style_state.message,
        "last_sync_at": _style_state.last_sync_at,
        "last_result": _style_state.last_result,
        "error": _style_state.error,
    }


async def load_style_config() -> dict[str, Any]:
    async with AsyncSessionLocal() as session:
        auto_raw = await get_setting_value(session, "plex.style_auto_sync", "false")
        sec_id = (await get_setting_value(session, "plex.style_section_id", "")).strip()
        last_json = await get_setting_value(session, "plex.style_last_sync_json", "")
    if last_json and not _style_state.last_sync_at:
        try:
            saved = json.loads(last_json)
            if isinstance(saved, dict):
                _style_state.last_sync_at = str(saved.get("last_sync_at") or "")
                _style_state.last_result = saved.get("last_result") if isinstance(saved.get("last_result"), dict) else {}
                _style_state.message = str(saved.get("message") or "")
                _style_state.error = str(saved.get("error") or "")
        except Exception:
            pass
    return {
        "auto_sync": auto_raw.lower() == "true",
        "section_id": sec_id,
    }


async def save_style_config(updates: dict[str, Any]) -> dict[str, Any]:
    async with AsyncSessionLocal() as session:
        if "auto_sync" in updates and updates["auto_sync"] is not None:
            await set_setting_value(session, "plex.style_auto_sync", "true" if bool(updates["auto_sync"]) else "false", commit=False)
        if "section_id" in updates and updates["section_id"] is not None:
            await set_setting_value(session, "plex.style_section_id", str(updates["section_id"]).strip(), commit=False)
        await session.commit()
    return await load_style_config()


async def _detect_main_music_section_id(client: httpx.AsyncClient, url: str, token: str, staging_subdir: str, configured_sec_id: str) -> str:
    """Resolve the main Plex music library section ID (avoiding the dedicated daily-recommend library or ASMR)."""
    if configured_sec_id:
        return configured_sec_id
    data = await _plex_get_json(client, f"{url}/library/sections", token)
    dirs = data.get("MediaContainer", {}).get("Directory", []) or []
    candidates: list[tuple[int, str]] = []
    for d in dirs:
        if d.get("type") != "artist":
            continue
        sid = str(d.get("key") or "").strip()
        title = str(d.get("title") or "").strip().lower()
        locs = [str(l.get("path") or "").replace("\\", "/").lower() for l in (d.get("Location") or [])]
        if any(staging_subdir.lower() in p.rstrip("/").split("/")[-1] for p in locs if p):
            continue
        if "asmr" in title:
            continue
        score = 10 if title in ("音乐", "music", "main music") else 1
        candidates.append((score, sid))
    if not candidates:
        raise RuntimeError("未找到可用的 Plex 主音乐库，请在设置中指定风格歌单扫描的音乐库 ID")
    candidates.sort(key=lambda x: -x[0])
    return candidates[0][1]


STYLE_MANAGED_RECORDS_KEY = "plex.style_managed_records_v1"


async def _load_style_managed_records() -> dict[str, dict[str, str]]:
    """
    Per-(machine_id, section_id, style_name) verified ownership records created by Easy Music (P0-01).
    Only playlist IDs recorded here may ever be replaced/deleted automatically; unmanaged private
    playlists with the same title are preserved untouched!
    """
    async with AsyncSessionLocal() as session:
        raw = await get_setting_value(session, STYLE_MANAGED_RECORDS_KEY, "{}")
    try:
        data = json.loads(raw or "{}")
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, dict[str, str]] = {}
    for k, v in data.items():
        if isinstance(v, dict) and str(v.get("playlist_id") or "").strip():
            out[str(k)] = {
                "playlist_id": str(v.get("playlist_id") or "").strip(),
                "title": str(v.get("title") or "").strip(),
                "section_id": str(v.get("section_id") or "").strip(),
                "machine_id": str(v.get("machine_id") or "").strip(),
                "style_name": str(v.get("style_name") or "").strip(),
                "verified_at": str(v.get("verified_at") or "").strip(),
                "last_count": str(v.get("last_count") or "0").strip(),
                "pending_delete_ids": [str(x) for x in (v.get("pending_delete_ids") or []) if x],
            }
    return out


async def _save_style_managed_records(records: dict[str, dict[str, Any]]) -> None:
    async with AsyncSessionLocal() as session:
        await set_setting_value(session, STYLE_MANAGED_RECORDS_KEY, json.dumps(records, ensure_ascii=False))


def _style_record_key(machine_id: str, section_id: str, style_name: str) -> str:
    return f"{machine_id}:{section_id}:{style_name}"


async def compute_style_playlist_plan(
    client: httpx.AsyncClient,
    cfg,
    section_id: str = "",
) -> dict[str, Any]:
    """Read-only scan of the main Plex music library and compute exact target playlists, ownership & diffs."""
    root = await _plex_get_json(client, f"{cfg.url}/", cfg.token)
    machine_id = str(root.get("MediaContainer", {}).get("machineIdentifier") or "").strip()
    if not machine_id:
        raise RuntimeError("无法获取 Plex machineIdentifier")

    style_cfg = await load_style_config()
    eff_sec_id = await _detect_main_music_section_id(
        client, cfg.url, cfg.token, cfg.staging_subdir, section_id or style_cfg["section_id"]
    )
    managed_records = await _load_style_managed_records()

    tracks_raw = (
        await _plex_get_json(client, f"{cfg.url}/library/sections/{eff_sec_id}/all", cfg.token, params={"type": 10})
    ).get("MediaContainer", {}).get("Metadata", []) or []
    albums_raw = (
        await _plex_get_json(client, f"{cfg.url}/library/sections/{eff_sec_id}/all", cfg.token, params={"type": 9})
    ).get("MediaContainer", {}).get("Metadata", []) or []
    artists_raw = (
        await _plex_get_json(client, f"{cfg.url}/library/sections/{eff_sec_id}/all", cfg.token, params={"type": 8})
    ).get("MediaContainer", {}).get("Metadata", []) or []

    album_genres = {str(a.get("ratingKey") or ""): [g.get("tag", "") for g in (a.get("Genre") or [])] for a in albums_raw}
    artist_genres = {str(a.get("ratingKey") or ""): [g.get("tag", "") for g in (a.get("Genre") or [])] for a in artists_raw}

    staging_marker = f"/{cfg.staging_subdir.lower()}/"
    alive_tracks: dict[str, dict[str, Any]] = {}
    skipped_daily = 0
    skipped_deleted = 0
    for t in tracks_raw:
        rk = str(t.get("ratingKey") or "").strip()
        if not rk:
            continue
        fp = ""
        try:
            fp = str(t["Media"][0]["Part"][0]["file"] or "")
        except Exception:
            pass
        if staging_marker in fp.replace("\\", "/").lower():
            skipped_daily += 1
            continue
        if t.get("deletedAt"):
            skipped_deleted += 1
            continue
        info = {
            "rk": rk,
            "title": str(t.get("title") or ""),
            "artist": str(t.get("grandparentTitle") or ""),
            "album": str(t.get("parentTitle") or ""),
            "pk": str(t.get("parentRatingKey") or ""),
            "gk": str(t.get("grandparentRatingKey") or ""),
            "genres": [g.get("tag", "") for g in (t.get("Genre") or [])],
            "file": fp,
            "addedAt": int(t.get("addedAt") or 0),
        }
        alive_tracks[rk] = info

    # Classify every alive main-library track deterministically (newest added first for nice playlist order)
    ordered_tracks = sorted(alive_tracks.values(), key=lambda x: (-x["addedAt"], x["artist"].lower(), x["title"].lower()))
    target_keys: dict[str, list[str]] = {name: [] for name in STYLE_PLAYLIST_NAMES}
    for tr in ordered_tracks:
        assigned = classify_track(tr, album_genres=album_genres, artist_genres=artist_genres)
        for style_name in assigned:
            target_keys[style_name].append(tr["rk"])

    # Fetch existing audio playlists
    pl_raw = (
        await _plex_get_json(client, f"{cfg.url}/playlists", cfg.token, params={"playlistType": "audio"})
    ).get("MediaContainer", {}).get("Metadata", []) or []

    existing_by_id: dict[str, dict[str, Any]] = {}
    existing_by_title: dict[str, list[dict[str, Any]]] = {}
    for pl in pl_raw:
        rk = str(pl.get("ratingKey") or "").strip()
        title = str(pl.get("title") or "").strip()
        if rk:
            existing_by_id[rk] = pl
        if not bool(pl.get("smart")) and title:
            existing_by_title.setdefault(title, []).append(pl)

    # Check if records exist for this same server under a different section ID
    other_section_records = sorted({
        rec.get("section_id", "")
        for rec in managed_records.values()
        if rec.get("machine_id") == machine_id and rec.get("section_id") and rec.get("section_id") != eff_sec_id
    })

    plan_items: list[dict[str, Any]] = []
    for name in STYLE_PLAYLIST_NAMES:
        rec_key = _style_record_key(machine_id, eff_sec_id, name)
        rec = managed_records.get(rec_key)
        managed_id = str(rec.get("playlist_id") or "").strip() if rec else ""
        pending_del_ids = [
            pid for pid in (rec.get("pending_delete_ids") or [])
            if pid and pid != managed_id and pid in existing_by_id
        ] if rec else []

        managed_pl = existing_by_id.get(managed_id) if (managed_id and managed_id in existing_by_id and not bool(existing_by_id[managed_id].get("smart"))) else None
        effective_old_id = managed_id if managed_pl is not None else ""
        old_summary = str(managed_pl.get("summary") or "") if managed_pl else ""

        # Identify unmanaged private playlists sharing our target title — NEVER touch or delete them! (P0-01)
        conflict_pls = [
            pl for pl in (existing_by_title.get(name) or [])
            if str(pl.get("ratingKey") or "").strip() not in ({effective_old_id} | set(pending_del_ids))
        ]
        conflict_ids = [str(p.get("ratingKey") or "").strip() for p in conflict_pls if p.get("ratingKey")]
        target_title = f"{name} (Easy Music)" if conflict_ids else name

        # Also check if our previously created target_title "(Easy Music)" has unmanaged conflicts
        if target_title != name:
            extra_conflicts = [
                pl for pl in (existing_by_title.get(target_title) or [])
                if str(pl.get("ratingKey") or "").strip() not in ({effective_old_id} | set(pending_del_ids))
            ]
            for p in extra_conflicts:
                cid = str(p.get("ratingKey") or "").strip()
                if cid and cid not in conflict_ids:
                    conflict_ids.append(cid)

        old_keys: list[str] = []
        if effective_old_id:
            items_meta = (
                await _plex_get_json(client, f"{cfg.url}/playlists/{effective_old_id}/items", cfg.token)
            ).get("MediaContainer", {}).get("Metadata", []) or []
            old_keys = [str(m.get("ratingKey") or "").strip() for m in items_meta if m.get("ratingKey")]

        new_keys = target_keys[name]
        old_set = set(old_keys)
        new_set = set(new_keys)
        added_ids = [rk for rk in new_keys if rk not in old_set]
        removed_ids = [rk for rk in old_keys if rk not in new_set]
        dead_removed = [rk for rk in removed_ids if rk not in alive_tracks]
        reclassified_removed = [rk for rk in removed_ids if rk in alive_tracks]

        # Strict ordered comparison so reordering-only updates are NEVER ignored! (P2-08)
        same_members = (old_set == new_set) and (len(old_keys) == len(new_keys))
        order_changed = same_members and (old_keys != new_keys)
        cur_title = str(managed_pl.get("title") or "").strip() if managed_pl else ""
        title_changed = bool(effective_old_id and new_keys and cur_title != target_title)
        unchanged = (old_keys == new_keys) and not pending_del_ids and not title_changed and (bool(effective_old_id) or not new_keys)

        def _fmt(rk: str) -> dict[str, str]:
            info = alive_tracks.get(rk)
            if not info:
                return {"ratingKey": rk, "label": f"[失效条目 #{rk}]"}
            return {"ratingKey": rk, "label": f"{info['artist']} - {info['title']}"}

        plan_items.append(
            {
                "name": name,
                "target_title": target_title,
                "record_key": rec_key,
                "existing_id": effective_old_id,
                "managed_id": effective_old_id,
                "pending_delete_ids": pending_del_ids,
                "unmanaged_conflict_ids": conflict_ids,
                "has_conflict": len(conflict_ids) > 0,
                "conflict_warning": (
                    f"检测到 {len(conflict_ids)} 张未确认归属的同名歌单（ID: {', '.join(conflict_ids)}），将保留不删除"
                    if conflict_ids
                    else ""
                ),
                "summary": old_summary,
                "old_count": len(old_keys),
                "new_count": len(new_keys),
                "added_count": len(added_ids),
                "removed_count": len(removed_ids),
                "dead_removed_count": len(dead_removed),
                "reclassified_removed_count": len(reclassified_removed),
                "order_changed": order_changed,
                "unchanged": unchanged,
                "new_keys": new_keys,
                "added_samples": [_fmt(rk) for rk in added_ids[:15]],
                "removed_samples": [_fmt(rk) for rk in reclassified_removed[:15]],
            }
        )

    return {
        "machine_id": machine_id,
        "section_id": eff_sec_id,
        "other_section_records": other_section_records,
        "alive_tracks": len(alive_tracks),
        "skipped_daily": skipped_daily,
        "skipped_deleted": skipped_deleted,
        "has_conflicts": any(p["has_conflict"] for p in plan_items),
        "playlists": plan_items,
    }


async def preview_style_playlists(section_id: str = "") -> dict[str, Any]:
    cfg = await load_plex_config()
    if not cfg.url or not cfg.token:
        raise RuntimeError("请先在设置中填写 Plex 地址和 Token")
    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0), verify=False) as client:
        plan = await compute_style_playlist_plan(client, cfg, section_id=section_id)
    return {
        **plan,
        "playlists": [{k: v for k, v in p.items() if k != "new_keys"} for p in plan["playlists"]],
    }


async def _rebuild_single_style_playlist(
    client: httpx.AsyncClient,
    cfg,
    machine_id: str,
    section_id: str,
    item: dict[str, Any],
    managed_records: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    name = item["name"]
    target_title = item.get("target_title") or name
    rec_key = item["record_key"]
    new_keys: list[str] = item["new_keys"]
    old_id = item["existing_id"]
    pending_del_ids: list[str] = list(item.get("pending_delete_ids") or [])
    summary = item["summary"]

    if item["unchanged"]:
        return {
            "name": name,
            "target_title": target_title,
            "action": "unchanged",
            "count": len(new_keys),
            "order_changed": False,
            "unmanaged_conflict_ids": item.get("unmanaged_conflict_ids") or [],
            "ok": True,
        }

    # Empty target branch: strictly check every DELETE result and preserve failed IDs for retry! (P1-05)
    if not new_keys:
        to_delete = ([old_id] if old_id else []) + [pid for pid in pending_del_ids if pid != old_id]
        failed_ids: list[str] = []
        del_errors: list[str] = []
        for pid in to_delete:
            if not pid:
                continue
            d_ok, d_err = await _delete_and_confirm_plex_playlist(client, cfg, pid)
            if not d_ok:
                failed_ids.append(pid)
                del_errors.append(f"#{pid}({d_err})")

        if failed_ids:
            managed_records[rec_key] = {
                "playlist_id": failed_ids[0],
                "title": target_title,
                "section_id": section_id,
                "machine_id": machine_id,
                "style_name": name,
                "verified_at": datetime.utcnow().isoformat(),
                "last_count": "0",
                "pending_delete_ids": failed_ids,
            }
            return {
                "name": name,
                "target_title": target_title,
                "action": "clear_failed",
                "count": 0,
                "ok": False,
                "failed_delete_ids": failed_ids,
                "delete_error": "；".join(del_errors),
                "unmanaged_conflict_ids": item.get("unmanaged_conflict_ids") or [],
            }

        managed_records.pop(rec_key, None)
        return {
            "name": name,
            "target_title": target_title,
            "action": "cleared",
            "count": 0,
            "ok": True,
            "unmanaged_conflict_ids": item.get("unmanaged_conflict_ids") or [],
        }

    pl_before = (
        await _plex_get_json(client, f"{cfg.url}/playlists", cfg.token, params={"playlistType": "audio"})
    ).get("MediaContainer", {}).get("Metadata", []) or []
    pre_ids = {str(p.get("ratingKey") or "").strip() for p in pl_before if p.get("ratingKey")}

    nonce = uuid.uuid4().hex[:8]
    temp_title = f"{target_title} [EM-S-{nonce}]"
    uri = f"server://{machine_id}/com.plexapp.plugins.library/library/metadata/{','.join(new_keys)}"
    resp = await client.post(
        f"{cfg.url}/playlists",
        headers=_plex_headers(cfg.token),
        params={
            "type": "audio",
            "title": temp_title,
            "smart": "0",
            "uri": uri,
        },
    )
    resp.raise_for_status()

    new_pl_id = ""
    try:
        meta = (resp.json() or {}).get("MediaContainer", {}).get("Metadata", []) or []
        if meta and isinstance(meta[0], dict):
            cand = str(meta[0].get("ratingKey") or "").strip()
            if cand and cand not in pre_ids:
                new_pl_id = cand
    except Exception:
        new_pl_id = ""

    if not new_pl_id:
        for delay in (0.0, 0.2, 0.4, 0.6):
            if delay > 0:
                await asyncio.sleep(delay)
            after_meta = (
                await _plex_get_json(client, f"{cfg.url}/playlists", cfg.token, params={"playlistType": "audio"})
            ).get("MediaContainer", {}).get("Metadata", []) or []
            matches = [
                str(p.get("ratingKey") or "").strip()
                for p in after_meta
                if str(p.get("ratingKey") or "").strip() not in pre_ids
                and str(p.get("title") or "").strip() == temp_title
            ]
            if len(matches) == 1:
                new_pl_id = matches[0]
                break

    if not new_pl_id:
        raise RuntimeError(f"风格歌单「{name}」创建后无法确认唯一临时 ID，已保留旧歌单")

    ok_items, verified_cnt, v_err = await _verify_plex_playlist_items(
        client, cfg, new_pl_id, new_keys, max_attempts=4
    )
    if not ok_items:
        await _try_cleanup_temp_playlist(client, cfg, new_pl_id)
        raise RuntimeError(f"风格歌单「{name}」回读校验失败（{v_err}，{verified_cnt}/{len(new_keys)}）")

    put_params: dict[str, str] = {"title": target_title}
    if summary:
        put_params["summary"] = summary
    put_resp = await client.put(
        f"{cfg.url}/playlists/{new_pl_id}",
        headers=_plex_headers(cfg.token),
        params=put_params,
    )
    put_resp.raise_for_status()

    # Delete ONLY previously verified managed IDs (never unmanaged private playlists!)
    to_delete = ([old_id] if (old_id and old_id != new_pl_id) else []) + [
        pid for pid in pending_del_ids if pid and pid != new_pl_id and pid != old_id
    ]
    failed_ids = []
    del_errors = []
    for pid in to_delete:
        d_ok, d_err = await _delete_and_confirm_plex_playlist(client, cfg, pid)
        if not d_ok:
            failed_ids.append(pid)
            del_errors.append(f"#{pid}({d_err})")

    # Persist verified ownership record for new_pl_id + any pending failed deletions
    managed_records[rec_key] = {
        "playlist_id": new_pl_id,
        "title": target_title,
        "section_id": section_id,
        "machine_id": machine_id,
        "style_name": name,
        "verified_at": datetime.utcnow().isoformat(),
        "last_count": str(verified_cnt),
        "pending_delete_ids": failed_ids,
    }

    return {
        "name": name,
        "target_title": target_title,
        "action": "rebuilt" if old_id else "created",
        "count": verified_cnt,
        "added": item["added_count"],
        "removed": item["removed_count"],
        "order_changed": bool(item.get("order_changed")),
        "old_id": old_id,
        "new_id": new_pl_id,
        "ok": len(del_errors) == 0,
        "failed_delete_ids": failed_ids,
        "delete_error": "；".join(del_errors),
        "unmanaged_conflict_ids": item.get("unmanaged_conflict_ids") or [],
    }


async def _persist_style_state() -> None:
    payload = {
        "last_sync_at": _style_state.last_sync_at,
        "last_result": _style_state.last_result,
        "message": _style_state.message,
        "error": _style_state.error,
    }
    try:
        async with AsyncSessionLocal() as session:
            await set_setting_value(session, "plex.style_last_sync_json", json.dumps(payload, ensure_ascii=False))
    except Exception:
        pass


async def sync_style_playlists(trigger: str = "manual", section_id: str = "") -> dict[str, Any]:
    if _style_lock.locked():
        raise RuntimeError("Plex 风格歌单正在重建中，请稍候")
    async with _style_lock:
        cfg = await load_plex_config()
        style_cfg = await load_style_config()
        if trigger == "scheduled" and not style_cfg["auto_sync"]:
            return {"ok": False, "skipped": True, "message": "风格歌单自动更新未启用"}
        if not cfg.url or not cfg.token:
            err = "请先在设置中填写 Plex 地址和 Token"
            _style_state.error = err
            _style_state.message = err
            return {"ok": False, "error": err}

        _style_state.running = True
        _style_state.stage = "analyzing"
        _style_state.error = ""
        _style_state.message = "正在扫描 Plex 主音乐库并计算风格分类..."
        _style_state.last_result = {}

        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(30.0), verify=False) as client:
                plan = await compute_style_playlist_plan(client, cfg, section_id=section_id)

                # Safety circuit-breaker: refuse empty library or mass wipe-out of managed playlists (P0-01)
                if plan["alive_tracks"] == 0:
                    raise RuntimeError("目标 Plex 音乐库当前无可用曲目，已中止风格歌单重建以防误清现有歌单")

                nonempty_managed = [p for p in plan["playlists"] if p["managed_id"] and p["old_count"] > 0]
                becoming_empty = [p for p in nonempty_managed if p["new_count"] == 0]
                if len(nonempty_managed) >= 3 and len(becoming_empty) * 2 >= len(nonempty_managed):
                    raise RuntimeError(
                        f"检测到 {len(becoming_empty)}/{len(nonempty_managed)} 个已托管风格歌单将归零，疑似扫描异常或库变更，已中止自动重建"
                    )

                managed_records = await _load_style_managed_records()
                results: list[dict[str, Any]] = []
                updated_cnt = 0
                failed_names: list[str] = []

                _style_state.stage = "rebuilding"
                for idx, item in enumerate(plan["playlists"], 1):
                    _style_state.message = f"正在按规则重建风格歌单 ({idx}/{len(plan['playlists'])})：{item['name']}"
                    res = await _rebuild_single_style_playlist(
                        client, cfg, plan["machine_id"], plan["section_id"], item, managed_records
                    )
                    await _save_style_managed_records(managed_records)
                    results.append(res)
                    if res["action"] in ("rebuilt", "created", "cleared"):
                        updated_cnt += 1
                    if not res.get("ok"):
                        failed_names.append(item["name"])

                all_ok = len(failed_names) == 0
                total_added = sum(p["added_count"] for p in plan["playlists"])
                total_removed = sum(p["removed_count"] for p in plan["playlists"])
                total_dead = sum(p["dead_removed_count"] for p in plan["playlists"])
                conflicts_cnt = sum(1 for p in plan["playlists"] if p["has_conflict"])
                summary = (
                    f"风格歌单重建完成：共 {plan['alive_tracks']} 首有效曲目，"
                    f"更新 {updated_cnt}/{len(plan['playlists'])} 个歌单"
                    f"（新增归类 +{total_added} · 移除 -{total_removed}，含失效清理 {total_dead}）"
                    + (f" · 保留 {conflicts_cnt} 处未确认归属同名歌单" if conflicts_cnt else "")
                    + (f" · 以下歌单删除旧版失败：{', '.join(failed_names)}" if failed_names else "")
                )

                _style_state.stage = "completed" if all_ok else "partial"
                _style_state.error = "" if all_ok else f"以下歌单删除旧版失败：{', '.join(failed_names)}"
                _style_state.message = summary
                _style_state.last_sync_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                _style_state.last_result = {
                    "ok": all_ok,
                    "section_id": plan["section_id"],
                    "alive_tracks": plan["alive_tracks"],
                    "skipped_daily": plan["skipped_daily"],
                    "skipped_deleted": plan["skipped_deleted"],
                    "updated_playlists": updated_cnt,
                    "total_added": total_added,
                    "total_removed": total_removed,
                    "total_dead_removed": total_dead,
                    "conflicts_count": conflicts_cnt,
                    "playlists": results,
                }
                await _persist_style_state()
                return _style_state.last_result
        except Exception as exc:
            _style_state.stage = "error"
            _style_state.error = str(exc)
            _style_state.message = f"风格歌单重建失败：{exc}"
            _style_state.last_sync_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            _style_state.last_result = {"ok": False, "error": str(exc)}
            await _persist_style_state()
            return {"ok": False, "error": str(exc)}
        finally:
            _style_state.running = False
