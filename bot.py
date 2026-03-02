import os
import math
import re
import time
import unicodedata
from datetime import datetime

import pandas as pd
from understatapi import UnderstatClient
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters

# =========================
# TOKEN (Render / serveur)
# =========================
# Sur Render: mets une variable d'environnement BOT_TOKEN
TOKEN = os.getenv("BOT_TOKEN")

# Si tu veux tourner juste sur ton PC, tu peux mettre à la place:
# TOKEN = "COLLE_ICI_TON_TOKEN_TELEGRAM"

# =========================
# LIGUES / ALIAS
# =========================
LEAGUE_ALIASES = {
    "epl": "EPL",
    "premier league": "EPL",
    "pl": "EPL",
    "la liga": "La liga",
    "laliga": "La liga",
    "bundesliga": "Bundesliga",
    "serie a": "Serie A",
    "ligue 1": "Ligue 1",
    "l1": "Ligue 1",
    "rfpl": "RFPL",
}

TEAM_ALIASES = {
    "Paris Saint Germain": ["psg", "paris sg", "paris saint-germain", "paris"],
    "Marseille": ["om", "olympique de marseille", "o.m", "marseille"],
    "Lyon": ["ol", "olympique lyonnais", "lyon"],
    "Lille": ["losc", "lille osc", "lille"],
    "Monaco": ["as monaco", "monaco"],
}

# =========================
# REGLAGES "PRO"
# =========================
W_5 = 0.65
W_15 = 0.35

W_PTS = 0.45
W_SOT = 0.30
W_XGDIFF = 0.25

# Over/Under lignes (tu peux ajouter 6.5, 7.5 si tu veux)
OU_LINES = [0.5, 1.5, 2.5, 3.5, 4.5, 5.5]

# Ajustements pro
HOME_ADV = 1.06
AWAY_ADV = 0.94
LEAGUE_BLEND = 0.25
RESCALE_TO_LEAGUE_TOTAL = True
DIXON_COLES_RHO = -0.10
MAX_GOALS = 10

# =========================
# CACHE (30 min)
# =========================
CACHE_TTL_SECONDS = 30 * 60
_CACHE = {}  # key -> (timestamp, value)


def cache_get(key):
    item = _CACHE.get(key)
    if not item:
        return None
    ts, value = item
    if time.time() - ts > CACHE_TTL_SECONDS:
        _CACHE.pop(key, None)
        return None
    return value


def cache_set(key, value):
    _CACHE[key] = (time.time(), value)


# =========================
# UTILS
# =========================
def norm(s: str) -> str:
    s = s.strip().lower()
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"\s+", " ", s)
    return s


def season_for_europe(today: datetime) -> int:
    return today.year if today.month >= 7 else today.year - 1


def to_float(x):
    try:
        return float(x)
    except Exception:
        return 0.0


def to_int(x):
    try:
        return int(float(x))
    except Exception:
        return 0


def mix(v5: float, v15: float) -> float:
    return W_5 * v5 + W_15 * v15


def resolve_league(league_raw: str) -> str:
    n = norm(league_raw)
    if n in LEAGUE_ALIASES:
        return LEAGUE_ALIASES[n]
    raise ValueError(
        f"Ligue non supportée par Understat: '{league_raw}'. "
        f"Dispo: Ligue 1 / EPL / La Liga / Serie A / Bundesliga / RFPL"
    )


def parse_input(text: str):
    """
    Format unique :
      Ligue | EquipeA vs EquipeB | cotes...

    Cotes acceptées:
      1X2 : D= / N= / E=  (ou 1= / X= / 2=)
      BTTS : BTTS_OUI= / BTTS_NON= (ou BTTSY= / BTTSN=)
      Over/Under : O0.5= / U0.5= ... O5.5= / U5.5=
    """
    parts = [p.strip() for p in text.split("|")]
    if len(parts) < 2:
        return None

    league_raw = parts[0]
    match_raw = parts[1]
    odds_blob = " ".join(parts[2:]) if len(parts) >= 3 else ""

    m = re.split(r"\s*(?:vs|v|-|/)\s*", match_raw, flags=re.IGNORECASE)
    if len(m) != 2:
        return None

    team_a = m[0].strip()
    team_b = m[1].strip()

    odds = {}
    if odds_blob:
        cleaned = odds_blob.replace(",", " ").replace(":", "=")
        pairs = re.findall(r"(?i)\b([a-z0-9_.]+)\s*=\s*([0-9]+(?:\.[0-9]+)?)\b", cleaned)

        for k, v in pairs:
            kk = norm(k).replace(" ", "")
            vv = float(v)

            # 1X2
            if kk in ["d", "1"]:
                odds["1"] = vv
            elif kk in ["n", "x"]:
                odds["x"] = vv
            elif kk in ["e", "2"]:
                odds["2"] = vv

            # BTTS
            elif kk in ["btts_oui", "bttsoui", "bttsy", "btts_yes", "bttsyes"]:
                odds["btts_y"] = vv
            elif kk in ["btts_non", "bttsnon", "bttsn", "btts_no", "bttsno"]:
                odds["btts_n"] = vv

            # O/U générique
            else:
                mo = re.fullmatch(r"o(\d+(?:\.\d+)?)", kk)
                mu = re.fullmatch(r"u(\d+(?:\.\d+)?)", kk)
                if mo:
                    odds[f"o{mo.group(1)}"] = vv
                elif mu:
                    odds[f"u{mu.group(1)}"] = vv

    return league_raw, team_a, team_b, odds


# =========================
# UNDERSTAT (avec cache)
# =========================
async def get_league_teams_cached(understat, league: str, season: int):
    key = ("teams", league, season)
    cached = cache_get(key)
    if cached is not None:
        return cached
    teams = await understat.league(league=league).get_teams(season=season)
    cache_set(key, teams)
    return teams


async def resolve_team_name(understat, league: str, season: int, team_input: str) -> str:
    teams = await get_league_teams_cached(understat, league, season)
    official = [t["title"] for t in teams]
    ni = norm(team_input)

    # match exact
    for t in official:
        if norm(t) == ni:
            return t

    # alias
    for off, aliases in TEAM_ALIASES.items():
        if ni == norm(off) or ni in [norm(a) for a in aliases]:
            for t in official:
                if norm(t) == norm(off):
                    return t

    # contains
    for t in official:
        if ni in norm(t) or norm(t) in ni:
            return t

    raise ValueError(f"Équipe introuvable dans {league} saison {season}: '{team_input}'")


async def get_team_id_cached(understat, league: str, season: int, team_title: str) -> str:
    key = ("team_id", league, season, team_title)
    cached = cache_get(key)
    if cached is not None:
        return cached

    teams = await get_league_teams_cached(understat, league, season)
    for t in teams:
        if t["title"] == team_title:
            cache_set(key, t["id"])
            return t["id"]
    raise ValueError(f"ID introuvable pour: {team_title}")


async def get_team_matches_cached(understat, team_id: str, season: int):
    key = ("matches", team_id, season)
    cached = cache_get(key)
    if cached is not None:
        return cached
    matches = await understat.team(team=team_id).get_matches(season=season)
    cache_set(key, matches)
    return matches


async def get_league_results_cached(understat, league: str, season: int):
    key = ("league_results", league, season)
    cached = cache_get(key)
    if cached is not None:
        return cached
    results = await understat.league(league=league).get_results(season=season)
    cache_set(key, results)
    return results


async def get_league_xg_averages_cached(understat, league: str, season: int):
    key = ("league_xg_avgs", league, season)
    cached = cache_get(key)
    if cached is not None:
        return cached

    results = await get_league_results_cached(understat, league, season)

    home_xgs = []
    away_xgs = []
    for m in results:
        xg = m.get("xG") or {}
        h = xg.get("h", None)
        a = xg.get("a", None)
        if h is None or a is None:
            continue
        home_xgs.append(float(h))
        away_xgs.append(float(a))

    if not home_xgs or not away_xgs:
        avgs = {"home": 1.35, "away": 1.15, "total": 2.50}
    else:
        home_avg = sum(home_xgs) / len(home_xgs)
        away_avg = sum(away_xgs) / len(away_xgs)
        avgs = {"home": home_avg, "away": away_avg, "total": home_avg + away_avg}

    cache_set(key, avgs)
    return avgs


# =========================
# STATS + SANTE + n/5
# =========================
def split_home_away(team_matches: list[dict]):
    played = [m for m in team_matches if m.get("isResult") is True or m.get("result") is not None]

    def keydate(m):
        return m.get("datetime") or m.get("date") or m.get("time") or ""

    played.sort(key=keydate, reverse=True)
    home = [m for m in played if m.get("h_a") == "h"]
    away = [m for m in played if m.get("h_a") == "a"]
    return home, away


def summarize_last(matches: list[dict], n: int):
    last = matches[:n]
    if not last:
        return None
    rows = []
    for m in last:
        rows.append({
            "xG": to_float(m.get("xG", None)),
            "xGA": to_float(m.get("xGA", None)),
            "SoT": to_int(m.get("shots_on_target", None)),
            "Pts": to_int(m.get("pts", None)),
        })
    df = pd.DataFrame(rows)
    return {
        "n": len(df),
        "xG_avg": float(df["xG"].mean()),
        "xGA_avg": float(df["xGA"].mean()),
        "sot_avg": float(df["SoT"].mean()),
        "pts_avg": float(df["Pts"].mean()),
        "xGdiff_avg": float((df["xG"] - df["xGA"]).mean()),
    }


def health_score(s: dict) -> float:
    if not s or s["n"] == 0:
        return 0.0
    pts = float(s.get("pts_avg", 0.0))
    sot = float(s.get("sot_avg", 0.0))
    xgd = float(s.get("xGdiff_avg", 0.0))

    pts_norm = max(0.0, min(1.0, pts / 3.0))
    sot_norm = max(0.0, min(1.0, sot / 6.0))
    xgd_norm = max(0.0, min(1.0, (xgd + 1.2) / 2.4))

    score = 100.0 * (W_PTS * pts_norm + W_SOT * sot_norm + W_XGDIFF * xgd_norm)
    return round(score, 1)


def fmt_block(title: str, s5: dict, s15: dict, want5: int = 5, want15: int = 15) -> str:
    def one(label: str, s: dict, want: int):
        if not s:
            return f"{label} (0/{want}): n/a"
        hs = health_score(s)
        return (
            f"{label} ({s['n']}/{want}): "
            f"xG {s['xG_avg']:.2f} | xGA {s['xGA_avg']:.2f} | "
            f"SoT {s['sot_avg']:.2f} | Santé {hs}/100"
        )
    return f"**{title}**\n{one('5 derniers', s5, want5)}\n{one('15 derniers', s15, want15)}\n"


def has_xg_xga(s5: dict, s15: dict) -> bool:
    if not s5 or not s15:
        return False
    return all(k in s5 and k in s15 for k in ["xG_avg", "xGA_avg"])


# =========================
# MODELE PRO (Dixon–Coles)
# =========================
def poisson_pmf(k: int, lam: float) -> float:
    lam = max(0.0, float(lam))
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def dixon_coles_tau(i: int, j: int, lam_home: float, lam_away: float, rho: float) -> float:
    if i == 0 and j == 0:
        return 1 - (lam_home * lam_away * rho)
    if i == 0 and j == 1:
        return 1 + (lam_home * rho)
    if i == 1 and j == 0:
        return 1 + (lam_away * rho)
    if i == 1 and j == 1:
        return 1 - rho
    return 1.0


def score_matrix_dc(lam_home: float, lam_away: float, max_goals: int, rho: float):
    mat = [[0.0] * (max_goals + 1) for _ in range(max_goals + 1)]
    for i in range(max_goals + 1):
        pi = poisson_pmf(i, lam_home)
        for j in range(max_goals + 1):
            pj = poisson_pmf(j, lam_away)
            base = pi * pj
            mat[i][j] = base * dixon_coles_tau(i, j, lam_home, lam_away, rho)

    s = sum(sum(row) for row in mat)
    if s > 0:
        for i in range(max_goals + 1):
            for j in range(max_goals + 1):
                mat[i][j] /= s
    return mat


def probs_from_matrix(mat, ou_lines):
    max_goals = len(mat) - 1
    p1 = px = p2 = 0.0
    p_btts_yes = 0.0

    totals = {t: 0.0 for t in range(0, 2 * max_goals + 1)}

    for i in range(max_goals + 1):
        for j in range(max_goals + 1):
            p = mat[i][j]
            if i > j:
                p1 += p
            elif i == j:
                px += p
            else:
                p2 += p

            if i >= 1 and j >= 1:
                p_btts_yes += p

            totals[i + j] += p

    ou = {}
    for line in ou_lines:
        n = int(math.floor(line - 0.5))  # Under 2.5 => total <= 2
        p_under = sum(totals[t] for t in range(0, n + 1))
        p_over = 1.0 - p_under
        ou[line] = {"over": p_over, "under": p_under}

    return {
        "p1": p1, "px": px, "p2": p2,
        "p_btts_y": p_btts_yes, "p_btts_n": 1.0 - p_btts_yes,
        "ou": ou
    }


def fair_odds(p: float) -> float:
    return (1.0 / p) if p > 0 else float("inf")


def expected_value(p: float, odd: float) -> float:
    return p * odd - 1.0


def margin_pct(*odds: float) -> float:
    return (sum(1.0 / o for o in odds) - 1.0) * 100.0


# =========================
# TELEGRAM HANDLERS
# =========================
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "✅ Bot xG/xGA + SoT + Santé + Value (1X2 / BTTS / Over-Under)\n\n"
        "FORMAT UNIQUE :\n"
        "Ligue | EquipeA vs EquipeB | cotes\n\n"
        "Ex:\n"
        "Ligue 1 | Paris Saint-Germain vs Marseille | D=1.80 N=3.60 E=4.80 "
        "BTTS_OUI=1.90 BTTS_NON=1.90 O2.5=1.95 U2.5=1.85"
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    parsed = parse_input(update.message.text or "")
    if not parsed:
        await update.message.reply_text("❌ Format incorrect. Tape /start pour voir l’exemple.")
        return

    league_raw, team_a_in, team_b_in, odds = parsed

    try:
        league = resolve_league(league_raw)
    except Exception as e:
        await update.message.reply_text(f"⚠️ {e}")
        return

    season = season_for_europe(datetime.now())

    try:
        async with UnderstatClient() as client:
            understat = client.understat()

            team_a = await resolve_team_name(understat, league, season, team_a_in)
            team_b = await resolve_team_name(understat, league, season, team_b_in)

            a_id = await get_team_id_cached(understat, league, season, team_a)
            b_id = await get_team_id_cached(understat, league, season, team_b)

            a_matches = await get_team_matches_cached(understat, a_id, season)
            b_matches = await get_team_matches_cached(understat, b_id, season)

            a_home, a_away = split_home_away(a_matches)
            b_home, b_away = split_home_away(b_matches)

            a_home5, a_home15 = summarize_last(a_home, 5), summarize_last(a_home, 15)
            a_away5, a_away15 = summarize_last(a_away, 5), summarize_last(a_away, 15)
            b_home5, b_home15 = summarize_last(b_home, 5), summarize_last(b_home, 15)
            b_away5, b_away15 = summarize_last(b_away, 5), summarize_last(b_away, 15)

            msg = []
            msg.append(f"Match: **{team_a} vs {team_b}**")
            msg.append(f"Ligue: **{league_raw}** (Understat: {league}, saison: {season})")
            msg.append(f"⚡ Cache: {CACHE_TTL_SECONDS//60} min\n")

            msg.append(f"🟦 **{team_a}**")
            msg.append(fmt_block("DOMICILE", a_home5, a_home15))
            msg.append(fmt_block("EXTÉRIEUR", a_away5, a_away15))

            msg.append(f"🟥 **{team_b}**")
            msg.append(fmt_block("DOMICILE", b_home5, b_home15))
            msg.append(fmt_block("EXTÉRIEUR", b_away5, b_away15))

            # markets only if xG/xGA ok
            xg_ok = (
                has_xg_xga(a_home5, a_home15) and has_xg_xga(a_away5, a_away15) and
                has_xg_xga(b_home5, b_home15) and has_xg_xga(b_away5, b_away15)
            )
            if not xg_ok:
                msg.append("💰 **Markets**")
                msg.append("❌ xG/xGA insuffisant → pas de 1X2 / Over / BTTS calculables (donc pas de value).")
                await update.message.reply_text("\n".join(msg), parse_mode="Markdown")
                return

            # lambdas RAW
            a_home_xg = mix(a_home5["xG_avg"], a_home15["xG_avg"])
            a_home_xga = mix(a_home5["xGA_avg"], a_home15["xGA_avg"])
            b_away_xg = mix(b_away5["xG_avg"], b_away15["xG_avg"])
            b_away_xga = mix(b_away5["xGA_avg"], b_away15["xGA_avg"])

            lam_home_raw = (a_home_xg + b_away_xga) / 2.0
            lam_away_raw = (b_away_xg + a_home_xga) / 2.0

            # pro adjustments
            lam_home = lam_home_raw * HOME_ADV
            lam_away = lam_away_raw * AWAY_ADV

            league_avgs = await get_league_xg_averages_cached(understat, league, season)
            league_home = league_avgs["home"]
            league_away = league_avgs["away"]
            league_total = league_avgs["total"]

            lam_home = (1 - LEAGUE_BLEND) * lam_home + LEAGUE_BLEND * league_home
            lam_away = (1 - LEAGUE_BLEND) * lam_away + LEAGUE_BLEND * league_away

            if RESCALE_TO_LEAGUE_TOTAL:
                total = lam_home + lam_away
                if total > 1e-9:
                    scale = league_total / total
                    lam_home *= scale
                    lam_away *= scale

            mat = score_matrix_dc(lam_home, lam_away, max_goals=MAX_GOALS, rho=DIXON_COLES_RHO)
            probs = probs_from_matrix(mat, OU_LINES)

            msg.append("📊 **Modèle match (PRO)**")
            msg.append(f"λ_home={lam_home:.2f} | λ_away={lam_away:.2f}")
            msg.append(f"⚙️ home_adv={HOME_ADV} away_adv={AWAY_ADV} | blend={LEAGUE_BLEND} | rho={DIXON_COLES_RHO}")
            msg.append(f"📈 Moyenne ligue xG: home={league_home:.2f} away={league_away:.2f} total={league_total:.2f}\n")

            # -------- 1X2 --------
            if all(k in odds for k in ["1", "x", "2"]):
                o1, ox, o2 = odds["1"], odds["x"], odds["2"]
                msg.append(f"🏦 **Marge 1X2**: {margin_pct(o1, ox, o2):.2f}%")
                rows = [
                    ("D (Domicile)", probs["p1"], o1, expected_value(probs["p1"], o1)),
                    ("N (Nul)", probs["px"], ox, expected_value(probs["px"], ox)),
                    ("E (Extérieur)", probs["p2"], o2, expected_value(probs["p2"], o2)),
                ]
                best = max(rows, key=lambda r: r[3])
                msg.append("💰 **VALUE 1X2 (tout affiché)**")
                for label, p, o, e in rows:
                    crown = "🏆 " if label == best[0] else ""
                    tag = "✅ VALUE" if e > 0 else "❌"
                    msg.append(f"{crown}{label} | cote={o:.2f} | p={p:.3f} | fair={fair_odds(p):.2f} | EV={e:+.3f} {tag}")
                msg.append("")
            else:
                msg.append("ℹ️ Cotes 1X2 manquantes (D/N/E) → pas de value 1X2.\n")

            # -------- BTTS --------
            if all(k in odds for k in ["btts_y", "btts_n"]):
                oy, on = odds["btts_y"], odds["btts_n"]
                msg.append(f"🏦 **Marge BTTS**: {margin_pct(oy, on):.2f}%")
                rows = [
                    ("BTTS OUI", probs["p_btts_y"], oy, expected_value(probs["p_btts_y"], oy)),
                    ("BTTS NON", probs["p_btts_n"], on, expected_value(probs["p_btts_n"], on)),
                ]
                best = max(rows, key=lambda r: r[3])
                msg.append("💰 **VALUE BTTS (tout affiché)**")
                for label, p, o, e in rows:
                    crown = "🏆 " if label == best[0] else ""
                    tag = "✅ VALUE" if e > 0 else "❌"
                    msg.append(f"{crown}{label} | cote={o:.2f} | p={p:.3f} | fair={fair_odds(p):.2f} | EV={e:+.3f} {tag}")
                msg.append("")
            else:
                msg.append("ℹ️ Cotes BTTS manquantes → pas de value BTTS.\n")

            # -------- Over/Under --------
            msg.append("💰 **OVER/UNDER** (probas + value si cotes données)")
            for line in OU_LINES:
                p_over = probs["ou"][line]["over"]
                p_under = probs["ou"][line]["under"]

                msg.append(f"**O/U {line:.1f}** — Over={p_over:.3f} Under={p_under:.3f}")

                key_o = f"o{line}"
                key_u = f"u{line}"

                if key_o in odds and key_u in odds:
                    oo, ou = odds[key_o], odds[key_u]
                    msg.append(f"Marge O/U {line:.1f}: {margin_pct(oo, ou):.2f}%")

                    ev_over = expected_value(p_over, oo)
                    ev_under = expected_value(p_under, ou)

                    rows = [
                        (f"Over {line:.1f}", p_over, oo, ev_over),
                        (f"Under {line:.1f}", p_under, ou, ev_under),
                    ]
                    best = max(rows, key=lambda r: r[3])
                    for label, p, o, e in rows:
                        crown = "🏆 " if label == best[0] else ""
                        tag = "✅ VALUE" if e > 0 else "❌"
                        msg.append(f"{crown}{label} | cote={o:.2f} | fair={fair_odds(p):.2f} | EV={e:+.3f} {tag}")
                else:
                    msg.append(f"Cotes manquantes (ex: O{line}=... U{line}=...)")

                msg.append("")

            await update.message.reply_text("\n".join(msg), parse_mode="Markdown")

    except Exception as e:
        await update.message.reply_text(f"❌ Erreur: {e}")


def main():
    if not TOKEN:
        raise RuntimeError("BOT_TOKEN manquant. Mets ton token dans la variable d'environnement BOT_TOKEN (Render) ou dans le code.")
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.run_polling()


if __name__ == "__main__":
    main()
