from fastapi import Request
from html.parser import HTMLParser
from datetime import datetime, timezone
import asyncio
import html as html_lib
import re
import json
import os
import time
from urllib.parse import quote
from typing import Dict, List, Any, Optional

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

load_dotenv()

API_TOKEN = os.getenv("PROJECT_API_TOKEN", "").strip()
API_BASE = os.getenv("PROJECT_API_BASE", "").strip().rstrip("/")
DEFAULT_TAG = os.getenv("DEFAULT_PLAYER_TAG", "#QJVLULC29").strip()

app = FastAPI(title="Project Ranked Roster Tracker v3")
app.mount("/static", StaticFiles(directory="static"), name="static")

SNAPSHOTS: Dict[str, Dict[str, Any]] = {}
CUR_LOGS_CACHE: Dict[str, Dict[str, Any]] = {}
PREV_SEASON_CACHE: Dict[str, Dict[str, Any]] = {}

# Tier rules: (weekly_attack_cap, promo_cutoff_rank, demo_start_rank)
TIER_RULES = [
    ("legend league iii", (24, 5, 86)),
    ("legend league ii", (30, 3, 86)),
    ("electro 33", (18, 15, 86)),
    ("electro 32", (18, 20, 81)),
    ("electro 31", (18, 20, 81)),
    ("dragon 30", (14, 20, 81)),
    ("dragon 29", (14, 20, 81)),
    ("dragon 28", (14, 25, 81)),
    ("titan 27", (12, 30, 81)),
    ("titan 26", (12, 35, 81)),
    ("titan 25", (12, 25, 81)),
    ("p.e.k.k.a 24", (12, 30, 81)),
    ("p.e.k.k.a 23", (12, 35, 81)),
    ("p.e.k.k.a 22", (12, 30, 81)),
]


def normalize_tag(tag: str) -> str:
    clean = tag.strip().upper()
    return clean if clean.startswith("#") else f"#{clean}"


def encode_tag(tag: str) -> str:
    return quote(normalize_tag(tag), safe="")


def api_headers() -> Dict[str, str]:
    return {"Authorization": f"Bearer {API_TOKEN}", "Accept": "application/json"}


def get_tier_rule(tier_name: str):
    lower = tier_name.lower()
    for key, rule in sorted(TIER_RULES, key=lambda x: len(x[0]), reverse=True):
        if key in lower:
            return rule
    return (18, 20, 81)


def is_legend_one(tier_name: str) -> bool:
    lower = tier_name.lower().strip()
    return ("legend" in lower) and ("ii" not in lower) and ("iii" not in lower) and ("1" in lower or lower.endswith(" i"))


def compute_log_stats(logs: List[Dict[str, Any]]) -> Dict[str, Any]:
    count = len(logs)
    if count == 0:
        return {"count": 0, "avgStars": 0.0, "avgDestruction": 0.0, "avgTrophies": 0.0}
    total_stars = sum(b.get("stars", 0) for b in logs)
    total_dest = sum(b.get("destructionPercentage", 0) for b in logs)
    total_trophies = sum(b.get("trophies", 0) for b in logs)
    return {
        "count": count,
        "avgStars": round(total_stars / count, 2),
        "avgDestruction": round(total_dest / count, 1),
        "avgTrophies": round(total_trophies / count, 1),
    }


def parse_log_timestamp(raw: Any) -> int:
    if isinstance(raw, (int, float)):
        v = int(raw)
        return v // 1000 if v > 10_000_000_000 else v
    s = str(raw or "").strip()
    if not s:
        return 0
    if s.isdigit():
        v = int(s)
        return v // 1000 if v > 10_000_000_000 else v
    if len(s) >= 15 and s[8] == "T" and s[:8].isdigit() and s[9:15].isdigit():
        try:
            dt = datetime.strptime(s[:15], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except Exception:
            pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return 0


def extract_latest_log_activity(
    attack_logs: List[Dict[str, Any]],
    defense_logs: List[Dict[str, Any]],
) -> Dict[str, Any]:
    def_ts, def_trophies = 0, None
    for b in (defense_logs or []):
        raw_t = b.get("creationTime") or b.get("battleTimestamp") or b.get("timestamp")
        ts = parse_log_timestamp(raw_t)
        if ts > def_ts:
            def_ts = ts
            def_trophies = b.get("trophies")

    atk_ts, atk_trophies = 0, None
    for b in (attack_logs or []):
        raw_t = b.get("creationTime") or b.get("battleTimestamp") or b.get("timestamp")
        ts = parse_log_timestamp(raw_t)
        if ts > atk_ts:
            atk_ts = ts
            atk_trophies = b.get("trophies")

    if def_ts >= atk_ts and def_ts > 0:
        best_ts, best_type, best_trophies = def_ts, "defense", def_trophies
    elif atk_ts > 0:
        best_ts, best_type, best_trophies = atk_ts, "attack", atk_trophies
    else:
        best_ts, best_type, best_trophies = 0, None, None

    return {
        "lastActivityAt": best_ts,
        "lastActivityType": best_type,
        "lastActivityTrophies": best_trophies,
        "lastDefenseAt": def_ts,
        "lastDefenseTrophies": def_trophies,
    }


def diff_and_update_snapshot(group_key: str, members: List[Dict[str, Any]]) -> Dict[str, Any]:
    now = time.time()
    prev_state = SNAPSHOTS.get(group_key)

    if not prev_state:
        SNAPSHOTS[group_key] = {
            "members": {
                m["tag"]: {
                    "trophies": m["trophies"],
                    "attacks": m["attacks"],
                    "defenses": m["defenses"],
                    "last_active": 0,
                    "last_delta": 0,
                    "last_type": None,
                }
                for m in members
            },
            "events": [],
        }
        return SNAPSHOTS[group_key]

    prev_members = prev_state["members"]
    events = prev_state["events"]

    for idx, m in enumerate(members, start=1):
        tag = m["tag"]
        old = prev_members.get(tag)
        if not old:
            prev_members[tag] = {
                "trophies": m["trophies"],
                "attacks": m["attacks"],
                "defenses": m["defenses"],
                "last_active": 0,
                "last_delta": 0,
                "last_type": None,
            }
            continue

        atk_diff = m["attacks"] - old["attacks"]
        def_diff = m["defenses"] - old["defenses"]
        trophy_diff = m["trophies"] - old["trophies"]

        if atk_diff > 0:
            old["last_active"] = now
            old["last_delta"] = trophy_diff
            old["last_type"] = "attack"
            ev = {
                "type": "attack",
                "tag": tag,
                "name": m["name"],
                "rank": idx,
                "delta": trophy_diff,
                "trophies": m["trophies"],
                "timestamp": int(now),
                "opponentName": "",
                "opponentTag": "",
                "stars": None,
                "destruction": None,
                "_needsLookup": True,
            }
            events.insert(0, ev)
        elif def_diff > 0:
            old["last_active"] = now
            old["last_delta"] = trophy_diff
            old["last_type"] = "defense"
            ev = {
                "type": "defense",
                "tag": tag,
                "name": m["name"],
                "rank": idx,
                "delta": trophy_diff,
                "trophies": m["trophies"],
                "timestamp": int(now),
                "opponentName": "",
                "opponentTag": "",
                "stars": None,
                "destruction": None,
                "_needsLookup": True,
            }
            events.insert(0, ev)

        old["trophies"] = m["trophies"]
        old["attacks"] = m["attacks"]
        old["defenses"] = m["defenses"]

    prev_state["events"] = events[:50]
    return prev_state


def blend_rate(
    cur_count: int,
    cur_avg: Optional[float],
    prev_avg: Optional[float],
    group_avg: float,
    pure_threshold: int = 12,
):
    if cur_count >= pure_threshold and cur_avg is not None:
        return cur_avg, "Cur Only"
    if cur_count > 0 and cur_avg is not None and prev_avg is not None:
        w = min(0.85, cur_count / (cur_count + 6.0))
        return (w * cur_avg) + ((1.0 - w) * prev_avg), "Blended"
    if cur_count > 0 and cur_avg is not None:
        w = cur_count / (cur_count + 3.0)
        return (w * cur_avg) + ((1.0 - w) * group_avg), "Current"
    if prev_avg is not None:
        return prev_avg, "Last Szn"
    return group_avg, "Group Avg"


@app.get("/")
def serve_home():
    return FileResponse("static/index.html")


@app.get("/api/config")
def get_config():
    return {"defaultTag": DEFAULT_TAG}


@app.get("/api/search/players")
async def search_players_by_name(q: str = Query(..., min_length=2)):
    query = q.strip()
    if query.startswith("#"):
        clean = normalize_tag(query)
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(f"{API_BASE}/players/{encode_tag(clean)}", headers=api_headers())
            if r.status_code != 200:
                return {"items": []}
            p = r.json()
            return {
                "items": [{
                    "tag": p.get("tag", clean),
                    "name": p.get("name", "Unknown"),
                    "townHallLevel": p.get("townHallLevel", 0),
                    "clanName": (p.get("clan") or {}).get("name", "No Clan"),
                    "trophies": p.get("trophies", 0),
                }]
            }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(
                "https://api.clashk.ing/v2/player/search",
                params={"query": query},
                headers={"Accept": "application/json"},
            )
            if r.status_code != 200:
                return {"items": []}
            raw = r.json()
    except Exception:
        return {"items": []}

    rows = raw if isinstance(raw, list) else (raw.get("items") or raw.get("players") or raw.get("results") or [])
    items = []
    for p in rows[:12]:
        clan_obj = p.get("clan") if isinstance(p.get("clan"), dict) else {}
        tag = p.get("tag") or p.get("playerTag") or ""
        if not tag:
            continue
        items.append({
            "tag": normalize_tag(tag),
            "name": p.get("name") or p.get("playerName") or "Unknown",
            "townHallLevel": p.get("townHallLevel") or p.get("th") or 0,
            "clanName": clan_obj.get("name") or p.get("clanName") or p.get("clan_name") or "No Clan",
            "trophies": p.get("trophies") or 0,
        })
    return {"items": items}


@app.get("/api/search/clans")
async def search_clans(q: str = Query(..., min_length=2)):
    query = q.strip()
    async with httpx.AsyncClient(timeout=12.0) as client:
        if query.startswith("#"):
            r = await client.get(f"{API_BASE}/clans/{encode_tag(query)}", headers=api_headers())
            if r.status_code != 200:
                return {"items": []}
            clans = [r.json()]
        else:
            clans_by_tag = {}
            r_active = await client.get(
                f"{API_BASE}/clans",
                params={"name": query, "minMembers": 5, "limit": 50},
                headers=api_headers(),
            )
            if r_active.status_code == 200:
                for c in r_active.json().get("items") or []:
                    if c.get("tag"):
                        clans_by_tag[c["tag"]] = c

            if len(clans_by_tag) < 15:
                r_all = await client.get(
                    f"{API_BASE}/clans",
                    params={"name": query, "limit": 30},
                    headers=api_headers(),
                )
                if r_all.status_code == 200:
                    for c in r_all.json().get("items") or []:
                        if c.get("tag") and c["tag"] not in clans_by_tag:
                            clans_by_tag[c["tag"]] = c

            q_lower = query.lower()
            clans = sorted(
                clans_by_tag.values(),
                key=lambda c: (
                    (c.get("name") or "").strip().lower() == q_lower,
                    c.get("clanLevel", 0),
                    c.get("members", 0),
                ),
                reverse=True,
            )[:25]

    return {
        "items": [
            {
                "tag": c.get("tag", ""),
                "name": c.get("name", "Unknown"),
                "members": c.get("members", 0),
                "clanLevel": c.get("clanLevel", 0),
                "badgeUrl": (c.get("badgeUrls") or {}).get("small", ""),
            }
            for c in clans
        ]
    }


@app.get("/api/clans/{clan_tag}/members")
async def get_clan_members(clan_tag: str):
    async with httpx.AsyncClient(timeout=12.0) as client:
        r = await client.get(f"{API_BASE}/clans/{encode_tag(clan_tag)}/members", headers=api_headers())
        if r.status_code != 200:
            raise HTTPException(status_code=r.status_code, detail="Could not load clan members.")
        members = r.json().get("items") or []

    return {
        "items": [
            {
                "tag": m.get("tag", ""),
                "name": m.get("name", "Unknown"),
                "role": m.get("role", "member"),
                "townHallLevel": m.get("townHallLevel", 0),
                "trophies": m.get("trophies", 0),
                "leagueName": (m.get("leagueTier") or m.get("league") or {}).get("name", ""),
            }
            for m in members
        ]
    }


@app.get("/api/player/{player_tag}")
async def inspect_player(player_tag: str):
    clean_tag = normalize_tag(player_tag)
    encoded_tag = encode_tag(clean_tag)
    async with httpx.AsyncClient(timeout=12.0) as client:
        p_resp = await client.get(f"{API_BASE}/players/{encoded_tag}", headers=api_headers())
        if p_resp.status_code != 200:
            raise HTTPException(status_code=p_resp.status_code, detail="Could not load player profile.")
        p = p_resp.json()

        b_resp = await client.get(f"{API_BASE}/players/{encoded_tag}/battlelog", headers=api_headers())
        recent = []
        if b_resp.status_code == 200:
            for b in (b_resp.json().get("items") or [])[:8]:
                recent.append({
                    "attack": bool(b.get("attack", True)),
                    "battleType": b.get("battleType", "ranked"),
                    "opponentName": b.get("opponentName", "Opponent"),
                    "opponentTH": b.get("opponentTownHallLevel", 0),
                    "stars": b.get("stars", 0),
                    "destruction": b.get("destructionPercentage", 0),
                    "timestamp": b.get("battleTimestamp", ""),
                })

    tier = p.get("leagueTier") or {}
    return {
        "tag": p.get("tag", clean_tag),
        "name": p.get("name", "Unknown"),
        "townHallLevel": p.get("townHallLevel", 0),
        "expLevel": p.get("expLevel", 0),
        "trophies": p.get("trophies", 0),
        "bestTrophies": p.get("bestTrophies", 0),
        "warStars": p.get("warStars", 0),
        "clanName": (p.get("clan") or {}).get("name", "No Clan"),
        "clanTag": (p.get("clan") or {}).get("tag", ""),
        "leagueName": tier.get("name", "Unranked"),
        "leagueIcon": (tier.get("iconUrls") or {}).get("small", ""),
        "recentBattles": recent,
    }


@app.get("/api/roster/{player_tag}")
async def get_ranked_roster(player_tag: str):
    if not API_TOKEN or not API_BASE:
        raise HTTPException(status_code=500, detail="Missing API configuration in .env")

    clean_tag = normalize_tag(player_tag)
    encoded_tag = encode_tag(clean_tag)

    async with httpx.AsyncClient(timeout=15.0) as client:
        p_resp = await client.get(f"{API_BASE}/players/{encoded_tag}", headers=api_headers())
        if p_resp.status_code != 200:
            raise HTTPException(status_code=p_resp.status_code, detail="Player not found or API access denied.")
        player_data = p_resp.json()

        tier_obj = player_data.get("leagueTier") or {}
        tier_name = tier_obj.get("name", "Unranked")
        tier_icon = (tier_obj.get("iconUrls") or {}).get("small", "")
        group_tag = player_data.get("currentLeagueGroupTag")
        season_id = player_data.get("currentLeagueSeasonId")

        if is_legend_one(tier_name):
            return {
                "isLegendOne": True,
                "leagueInfo": {"tierName": tier_name, "tierIcon": tier_icon},
                "targetPlayer": {
                    "tag": player_data.get("tag"),
                    "name": player_data.get("name"),
                    "townHallLevel": player_data.get("townHallLevel", 0),
                    "clanName": (player_data.get("clan") or {}).get("name", "No Clan"),
                    "clanTag": (player_data.get("clan") or {}).get("tag", ""),
                    "trophies": player_data.get("trophies", 0),
                },
                "roster": [],
                "liveEvents": [],
                "attackLogs": [],
                "defenseLogs": [],
                "performance": {},
                "threatCount": 0,
            }

        if not group_tag or not season_id:
            raise HTTPException(status_code=404, detail="This player is not currently placed in a 100-player ranked group.")

        encoded_group = encode_tag(group_tag)
        g_resp = await client.get(
            f"{API_BASE}/leaguegroup/{encoded_group}/{season_id}",
            params={"playerTag": clean_tag},
            headers=api_headers(),
        )
        if g_resp.status_code != 200:
            raise HTTPException(status_code=g_resp.status_code, detail="Could not load the 100-player ranked group.")

        group_data = g_resp.json()
        raw_members = group_data.get("members") or []
        attack_logs = group_data.get("attackLogs") or []
        defense_logs = group_data.get("defenseLogs") or []

        cap, promo_rank, demo_rank = get_tier_rule(tier_name)

        normalized_members = []
        for m in raw_members:
            atk_w = m.get("attackWinCount", 0)
            atk_l = m.get("attackLoseCount", 0)
            def_w = m.get("defenseWinCount", 0)
            def_l = m.get("defenseLoseCount", 0)
            normalized_members.append({
                "tag": normalize_tag(m.get("playerTag", "")),
                "name": m.get("playerName", "Unknown"),
                "clanName": m.get("clanName") or "No Clan",
                "clanTag": m.get("clanTag") or "",
                "trophies": m.get("leagueTrophies", 0),
                "attacks": atk_w + atk_l,
                "attackWins": atk_w,
                "attackLosses": atk_l,
                "defenses": def_w + def_l,
                "defenseWins": def_w,
                "defenseLosses": def_l,
            })

        normalized_members.sort(key=lambda x: (x["trophies"], x["attackWins"]), reverse=True)

        group_key = f"{group_tag}_{season_id}"
        snap = diff_and_update_snapshot(group_key, normalized_members)
        now = time.time()

        # Enrich newly detected live events with exact opponent matchup details
        pending = [ev for ev in snap["events"][:8] if ev.get("_needsLookup")]
        if pending:
            async def lookup_matchup(ev):
                ev.pop("_needsLookup", None)
                try:
                    r = await client.get(
                        f"{API_BASE}/leaguegroup/{encoded_group}/{season_id}",
                        params={"playerTag": ev["tag"]},
                        headers=api_headers(),
                    )
                    if r.status_code == 200:
                        gd = r.json()
                        log_key = "attackLogs" if ev["type"] == "attack" else "defenseLogs"
                        logs = gd.get(log_key) or []
                        if logs:
                            logs.sort(key=lambda x: x.get("creationTime", ""), reverse=True)
                            latest = logs[0]
                            battle_trophies = latest.get("trophies")
                            ev["opponentName"] = latest.get("opponentName") or "Opponent"
                            ev["opponentTag"] = latest.get("opponentPlayerTag") or ""
                            ev["stars"] = latest.get("stars")
                            ev["destruction"] = latest.get("destructionPercentage")
                            ev["battleTrophies"] = battle_trophies
                            st_m = snap["members"].get(ev["tag"])
                            if st_m is not None:
                                st_m["last_battle"] = {
                                    "type": ev["type"],
                                    "opponentName": ev["opponentName"],
                                    "opponentTag": ev["opponentTag"],
                                    "stars": ev["stars"],
                                    "destruction": ev["destruction"],
                                    "battleTrophies": battle_trophies,
                                    "netDelta": ev["delta"],
                                }
                except Exception:
                    pass

            await asyncio.gather(*(lookup_matchup(ev) for ev in pending))

        # Cache target player's own exact off/def right away
        CUR_LOGS_CACHE[f"{group_key}_{clean_tag}"] = {
            "attacks": len(attack_logs),
            "defenses": len(defense_logs),
            "offense": sum(b.get("trophies", 0) for b in attack_logs),
            "defense": sum(b.get("trophies", 0) for b in defense_logs),
            **extract_latest_log_activity(attack_logs, defense_logs),
        }

        enriched = []
        target_obj = None
        for idx, m in enumerate(normalized_members, start=1):
            st = snap["members"][m["tag"]]
            cur_c = CUR_LOGS_CACHE.get(f"{group_key}_{m['tag']}") or {}
            snap_ts = int(st["last_active"]) if st["last_active"] else 0
            log_ts = int(cur_c.get("lastActivityAt") or 0)
            lb = st.get("last_battle") or {}

            if snap_ts >= log_ts and snap_ts > 0:
                act_ts = snap_ts
                act_type = st.get("last_type") or lb.get("type")
                act_trophies = lb.get("battleTrophies") if lb.get("battleTrophies") is not None else st["last_delta"]
            elif log_ts > 0:
                act_ts = log_ts
                act_type = cur_c.get("lastActivityType")
                act_trophies = cur_c.get("lastActivityTrophies")
            else:
                act_ts = 0
                act_type = None
                act_trophies = None

            def_ts = int(cur_c.get("lastDefenseAt") or 0)
            def_trophies = cur_c.get("lastDefenseTrophies")
            if act_type == "defense" and act_ts > def_ts:
                def_ts = act_ts
                def_trophies = act_trophies

            is_live = (now - act_ts) < 600 if act_ts else False
            remaining_atk = max(0, cap - m["attacks"])
            row = {
                **m,
                "rank": idx,
                "isLive": is_live,
                "lastActive": act_ts,
                "lastActivityAt": act_ts,
                "lastActivityType": act_type,
                "lastActivityTrophies": act_trophies,
                "lastDefenseAt": def_ts,
                "lastDefenseTrophies": def_trophies,
                "lastDelta": st["last_delta"],
                "lastBattle": st.get("last_battle"),
                "remainingAttacks": remaining_atk,
                "maxPotential": m["trophies"] + (remaining_atk * 40),
                "isThreat": False,
            }
            if m["tag"] == clean_tag:
                row["townHallLevel"] = player_data.get("townHallLevel", 0)
                target_obj = row
            enriched.append(row)

        threat_count = 0
        if target_obj:
            for row in enriched:
                if (
                    row["rank"] > target_obj["rank"]
                    and row["remainingAttacks"] > 0
                    and row["maxPotential"] >= target_obj["trophies"]
                ):
                    row["isThreat"] = True
                    threat_count += 1

        attack_logs.sort(key=lambda x: x.get("creationTime", ""), reverse=True)
        defense_logs.sort(key=lambda x: x.get("creationTime", ""), reverse=True)

        return {
            "isLegendOne": False,
            "leagueInfo": {
                "tierName": tier_name,
                "tierIcon": tier_icon,
                "seasonId": str(season_id),
                "groupTag": group_tag,
                "weeklyCap": cap,
                "promoCutoff": promo_rank,
                "demoStart": demo_rank,
            },
            "targetPlayer": target_obj,
            "roster": enriched,
            "liveEvents": snap["events"],
            "attackLogs": attack_logs,
            "defenseLogs": defense_logs,
            "performance": {
                "attack": compute_log_stats(attack_logs),
                "defense": compute_log_stats(defense_logs),
            },
            "threatCount": threat_count,
        }


@app.get("/api/roster/{player_tag}/analytics")
async def get_roster_analytics(player_tag: str):
    """Fetch exact Offense/Defense trophies + Last Season stats for all 100 players and compute EOS predictions."""
    clean_tag = normalize_tag(player_tag)
    headers = api_headers()

    async with httpx.AsyncClient(timeout=15.0) as client:
        p_resp = await client.get(f"{API_BASE}/players/{encode_tag(clean_tag)}", headers=headers)
        if p_resp.status_code != 200:
            raise HTTPException(status_code=p_resp.status_code, detail="Player not found.")
        player_data = p_resp.json()

        tier_name = (player_data.get("leagueTier") or {}).get("name", "Unranked")
        group_tag = player_data.get("currentLeagueGroupTag")
        season_id = player_data.get("currentLeagueSeasonId")
        if is_legend_one(tier_name) or not group_tag or not season_id:
            return {"groupKey": "", "players": {}}

        cap, _, _ = get_tier_rule(tier_name)
        encoded_group = encode_tag(group_tag)
        g_resp = await client.get(
            f"{API_BASE}/leaguegroup/{encoded_group}/{season_id}",
            params={"playerTag": clean_tag},
            headers=headers,
        )
        if g_resp.status_code != 200:
            raise HTTPException(status_code=g_resp.status_code, detail="Could not load group.")
        raw_members = g_resp.json().get("members") or []

        group_key = f"{group_tag}_{season_id}"
        sem = asyncio.Semaphore(14)

        async def fetch_member_stats(m: Dict[str, Any]):
            tag = normalize_tag(m.get("playerTag", ""))
            atk_cnt = m.get("attackWinCount", 0) + m.get("attackLoseCount", 0)
            def_cnt = m.get("defenseWinCount", 0) + m.get("defenseLoseCount", 0)
            trophies = m.get("leagueTrophies", 0)

            # 1. Current season exact offense & defense trophies (cached by attack/defense counts)
            cur_key = f"{group_key}_{tag}"
            cur_cached = CUR_LOGS_CACHE.get(cur_key)
            latest_act = {
                "lastActivityAt": 0,
                "lastActivityType": None,
                "lastActivityTrophies": None,
                "lastDefenseAt": 0,
                "lastDefenseTrophies": None,
            }
            if cur_cached and cur_cached["attacks"] == atk_cnt and cur_cached["defenses"] == def_cnt and "lastDefenseAt" in cur_cached:
                offense = cur_cached["offense"]
                defense = cur_cached["defense"]
                latest_act = {k: cur_cached.get(k) for k in latest_act}
            elif atk_cnt == 0 and def_cnt == 0:
                offense = 0
                defense = 0
                CUR_LOGS_CACHE[cur_key] = {"attacks": 0, "defenses": 0, "offense": 0, "defense": 0, **latest_act}
            else:
                offense, defense = 0, 0
                async with sem:
                    try:
                        r = await client.get(
                            f"{API_BASE}/leaguegroup/{encoded_group}/{season_id}",
                            params={"playerTag": tag},
                            headers=headers,
                        )
                        if r.status_code == 200:
                            gd = r.json()
                            a_logs = gd.get("attackLogs") or []
                            d_logs = gd.get("defenseLogs") or []
                            offense = sum(b.get("trophies", 0) for b in a_logs)
                            defense = sum(b.get("trophies", 0) for b in d_logs)
                            latest_act = extract_latest_log_activity(a_logs, d_logs)
                            CUR_LOGS_CACHE[cur_key] = {
                                "attacks": atk_cnt,
                                "defenses": def_cnt,
                                "offense": offense,
                                "defense": defense,
                                **latest_act,
                            }
                    except Exception:
                        pass

            # 2. Previous season stats (cached once per player for the session)
            prev_info = PREV_SEASON_CACHE.get(tag)
            if prev_info is None:
                prev_info = {"prevAtkAvg": None, "prevDefAvg": None, "prevTotal": None}
                async with sem:
                    try:
                        pr = await client.get(f"{API_BASE}/players/{encode_tag(tag)}", headers=headers)
                        if pr.status_code == 200:
                            pd = pr.json()
                            pg = pd.get("previousLeagueGroupTag")
                            ps = pd.get("previousLeagueSeasonId")
                            if pg and ps:
                                pgr = await client.get(
                                    f"{API_BASE}/leaguegroup/{encode_tag(pg)}/{ps}",
                                    params={"playerTag": tag},
                                    headers=headers,
                                )
                                if pgr.status_code == 200:
                                    pgd = pgr.json()
                                    p_alogs = pgd.get("attackLogs") or []
                                    p_dlogs = pgd.get("defenseLogs") or []
                                    p_off = sum(b.get("trophies", 0) for b in p_alogs)
                                    p_def = sum(b.get("trophies", 0) for b in p_dlogs)
                                    prev_info = {
                                        "prevAtkAvg": round(p_off / len(p_alogs), 2) if p_alogs else None,
                                        "prevDefAvg": round(p_def / len(p_dlogs), 2) if p_dlogs else None,
                                        "prevTotal": p_off + p_def if (p_alogs or p_dlogs) else None,
                                    }
                    except Exception:
                        pass
                PREV_SEASON_CACHE[tag] = prev_info

            return {
                "tag": tag,
                "trophies": trophies,
                "attacks": atk_cnt,
                "defenses": def_cnt,
                "offense": offense,
                "defense": defense,
                "prevAtkAvg": prev_info["prevAtkAvg"],
                "prevDefAvg": prev_info["prevDefAvg"],
                "prevTotal": prev_info["prevTotal"],
                **latest_act,
            }

        results = await asyncio.gather(*(fetch_member_stats(m) for m in raw_members))

    # Group-wide fallback averages for players with 0 data
    atk_rates = [r["offense"] / r["attacks"] for r in results if r["attacks"] > 0]
    def_rates = [r["defense"] / r["defenses"] for r in results if r["defenses"] > 0]
    group_atk_avg = (sum(atk_rates) / len(atk_rates)) if atk_rates else 28.0
    group_def_avg = (sum(def_rates) / len(def_rates)) if def_rates else 12.0

    for r in results:
        cur_atk_avg = (r["offense"] / r["attacks"]) if r["attacks"] > 0 else None
        cur_def_avg = (r["defense"] / r["defenses"]) if r["defenses"] > 0 else None

        est_atk, atk_src = blend_rate(r["attacks"], cur_atk_avg, r["prevAtkAvg"], group_atk_avg, pure_threshold=12)
        est_def, def_src = blend_rate(r["defenses"], cur_def_avg, r["prevDefAvg"], group_def_avg, pure_threshold=10)

        rem_atk = max(0, cap - r["attacks"])
        rem_def = max(0, cap - r["defenses"])

        r["eosTotal"] = round(r["trophies"] + (rem_atk * est_atk) + (rem_def * est_def))
        r["eosSource"] = "Final" if (rem_atk == 0 and rem_def == 0) else atk_src
        r["estAtkAvg"] = round(est_atk, 1)
        r["estDefAvg"] = round(est_def, 1)

    # Compute Offense Rank, Defense Rank, and EOS Projected Rank
    for idx, r in enumerate(sorted(results, key=lambda x: (x["offense"], x["trophies"]), reverse=True), start=1):
        r["offenseRank"] = idx
    for idx, r in enumerate(sorted(results, key=lambda x: (x["defense"], x["trophies"]), reverse=True), start=1):
        r["defenseRank"] = idx
    for idx, r in enumerate(sorted(results, key=lambda x: (x["eosTotal"], x["trophies"]), reverse=True), start=1):
        r["eosRank"] = idx

    return {
        "groupKey": group_key,
        "players": {r["tag"]: r for r in results},
    }

HISTORY_FILE = "history_db.json"


def load_history_db() -> Dict[str, Any]:
    if not os.path.exists(HISTORY_FILE):
        return {}
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_history_db(db: Dict[str, Any]) -> None:
    try:
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(db, f, indent=2)
    except Exception:
        pass


def date_to_season_id(val: Any) -> str:
    s = str(val or "").strip()
    if s.isdigit() and int(s) >= 1_700_000_000:
        return s
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", s)
    if m:
        dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), 5, 0, tzinfo=timezone.utc)
        return str(int(dt.timestamp()))
    return str(int(time.time()))


def build_week_summary(
    season_id: str,
    tier_name: str,
    rank: Optional[int],
    attack_logs: List[Dict[str, Any]],
    defense_logs: List[Dict[str, Any]],
    source: str = "Supercell",
) -> Dict[str, Any]:
    atk_cnt = len(attack_logs)
    def_cnt = len(defense_logs)
    off_trophies = sum(int(b.get("trophies") or 0) for b in attack_logs)
    def_trophies = sum(int(b.get("trophies") or 0) for b in defense_logs)

    atk_stars = sum(int(b.get("stars") or 0) for b in attack_logs)
    atk_dest = sum(float(b.get("destructionPercentage") or 0) for b in attack_logs)
    atk_triples = sum(1 for b in attack_logs if int(b.get("stars") or 0) == 3)

    def_stars = sum(int(b.get("stars") or 0) for b in defense_logs)
    def_dest = sum(float(b.get("destructionPercentage") or 0) for b in defense_logs)

    return {
        "seasonId": str(season_id),
        "tierName": tier_name or "Ranked",
        "rank": rank,
        "totalTrophies": off_trophies + def_trophies,
        "offenseTrophies": off_trophies,
        "defenseTrophies": def_trophies,
        "attacks": atk_cnt,
        "defenses": def_cnt,
        "avgAtkStars": round(atk_stars / atk_cnt, 2) if atk_cnt else 0.0,
        "avgAtkDest": round(atk_dest / atk_cnt, 1) if atk_cnt else 0.0,
        "tripleRate": round((atk_triples / atk_cnt) * 100, 1) if atk_cnt else 0.0,
        "avgDefStars": round(def_stars / def_cnt, 2) if def_cnt else 0.0,
        "avgDefDest": round(def_dest / def_cnt, 1) if def_cnt else 0.0,
        "source": source,
        "updatedAt": int(time.time()),
    }


@app.get("/api/player/{player_tag}/history")
async def get_player_history(player_tag: str, force: bool = False):
    clean_tag = normalize_tag(player_tag)
    enc_tag = encode_tag(clean_tag)
    headers = api_headers()
    db = load_history_db()

    # Always preserve archived/imported weeks (never wipe on force sync)
    raw_saved = db.get(clean_tag, {})
    player_weeks: Dict[str, Any] = {
        k: v for k, v in raw_saved.items() if str(k).isdigit() and int(k) >= 1_700_000_000
    }

    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            p_resp = await client.get(f"{API_BASE}/players/{enc_tag}", headers=headers)
            if p_resp.status_code == 200:
                pd = p_resp.json()
                tier_name = (pd.get("leagueTier") or {}).get("name", "Ranked")
                slots = [
                    (pd.get("currentLeagueGroupTag"), pd.get("currentLeagueSeasonId"), tier_name),
                    (pd.get("previousLeagueGroupTag"), pd.get("previousLeagueSeasonId"), "Previous Week"),
                ]
                for g_tag, s_id, t_label in slots:
                    if not g_tag or not s_id:
                        continue
                    try:
                        gr = await client.get(
                            f"{API_BASE}/leaguegroup/{encode_tag(g_tag)}/{s_id}",
                            params={"playerTag": clean_tag},
                            headers=headers,
                        )
                        if gr.status_code == 200:
                            gd = gr.json()
                            members = gd.get("members") or []
                            members.sort(key=lambda x: (x.get("leagueTrophies", 0), x.get("attackWinCount", 0)), reverse=True)
                            rank = next((i for i, m in enumerate(members, start=1) if normalize_tag(m.get("playerTag", "")) == clean_tag), None)
                            a_logs = gd.get("attackLogs") or []
                            d_logs = gd.get("defenseLogs") or []

                            sc_ts = int(s_id) if str(s_id).isdigit() else 0
                            matched_tier = None
                            if sc_ts:
                                for existing_id in list(player_weeks.keys()):
                                    if existing_id != str(s_id) and abs(int(existing_id) - sc_ts) <= 259200:
                                        matched_tier = player_weeks[existing_id].get("tierName")
                                        del player_weeks[existing_id]

                            existing = player_weeks.get(str(s_id)) or {}
                            final_tier = (
                                t_label
                                if t_label != "Previous Week"
                                else (matched_tier or existing.get("tierName") or "Ranked")
                            )
                            player_weeks[str(s_id)] = build_week_summary(str(s_id), final_tier, rank, a_logs, d_logs, source="Supercell")
                    except Exception:
                        pass
        except Exception:
            pass

    sorted_keys = sorted(player_weeks.keys(), key=lambda x: int(x) if str(x).isdigit() else 0, reverse=True)[:10]
    trimmed = {k: player_weeks[k] for k in sorted_keys}
    db[clean_tag] = trimmed
    save_history_db(db)
    return {"tag": clean_tag, "weeks": [trimmed[k] for k in sorted_keys]}


@app.post("/api/player/{player_tag}/history/import")
async def import_player_history(player_tag: str, request: Request):
    clean_tag = normalize_tag(player_tag)
    body = await request.json()
    incoming = body.get("weeks") or []
    db = load_history_db()
    player_weeks: Dict[str, Any] = {
        k: v for k, v in db.get(clean_tag, {}).items() if str(k).isdigit()
    }

    def to_int(v, default=0):
        try:
            if v is None or str(v).strip() == "":
                return default
            return int(float(str(v).replace(",", "").strip()))
        except Exception:
            return default

    def to_float(v, default=0.0):
        try:
            if v is None or str(v).strip() == "":
                return default
            return float(str(v).replace("%", "").replace(",", "").strip())
        except Exception:
            return default

    saved_count = 0
    for row in incoming:
        if not isinstance(row, dict):
            continue
        sid = date_to_season_id(row.get("date") or row.get("seasonId"))
        off_t = to_int(row.get("offenseTrophies"), 0)
        def_t = to_int(row.get("defenseTrophies"), 0)
        tot_t = to_int(row.get("totalTrophies"), 0)
        if tot_t == 0 and (off_t != 0 or def_t != 0):
            tot_t = off_t + def_t

        rk_raw = str(row.get("rank") or "").replace("#", "").strip()
        rk = int(rk_raw) if rk_raw.isdigit() else None

        # Merge if an entry exists within ±2 days
        ts_val = int(sid)
        for existing_id in list(player_weeks.keys()):
            if existing_id != sid and abs(int(existing_id) - ts_val) <= 172800:
                if player_weeks[existing_id].get("source") == "Supercell":
                    sid = existing_id
                else:
                    del player_weeks[existing_id]
                break

        player_weeks[sid] = {
            "seasonId": sid,
            "tierName": str(row.get("tierName") or "Ranked").strip() or "Ranked",
            "rank": rk,
            "totalTrophies": tot_t,
            "offenseTrophies": off_t,
            "defenseTrophies": def_t,
            "attacks": to_int(row.get("attacks"), 0),
            "defenses": to_int(row.get("defenses"), 0),
            "avgAtkStars": round(to_float(row.get("avgAtkStars"), 0.0), 2),
            "avgAtkDest": round(to_float(row.get("avgAtkDest"), 0.0), 1),
            "tripleRate": round(to_float(row.get("tripleRate"), 0.0), 1),
            "avgDefStars": round(to_float(row.get("avgDefStars"), 0.0), 2),
            "avgDefDest": round(to_float(row.get("avgDefDest"), 0.0), 1),
            "source": "Imported",
            "updatedAt": int(time.time()),
        }
        saved_count += 1

    sorted_keys = sorted(player_weeks.keys(), key=lambda x: int(x) if str(x).isdigit() else 0, reverse=True)[:10]
    trimmed = {k: player_weeks[k] for k in sorted_keys}
    db[clean_tag] = trimmed
    save_history_db(db)
    return {"tag": clean_tag, "saved": saved_count, "weeks": [trimmed[k] for k in sorted_keys]}


@app.delete("/api/player/{player_tag}/history/{season_id}")
async def delete_player_history_week(player_tag: str, season_id: str):
    clean_tag = normalize_tag(player_tag)
    db = load_history_db()
    player_weeks = db.get(clean_tag, {})
    if season_id in player_weeks:
        del player_weeks[season_id]
        db[clean_tag] = player_weeks
        save_history_db(db)
    return {"ok": True}
