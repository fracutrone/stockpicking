"""Revisione del modello (pesi e soglie). Scrive i risultati in data/review/.

1. Punteggio vs rendimenti: per ogni fotografia mensile, correlazione di rango (Spearman) tra punteggio
   e rendimento successivo e rendimento medio per quintile di punteggio.
2. Aree vs rendimenti: correlazione tra il punteggio di ciascuna area e il rendimento dalla prima
   fotografia. Valutazione e Tecnica dipendono dal prezzo di oggi (look-ahead) e sono solo indicative.
3. Red flag: quanti titoli esclude ciascuna, quanti sono esclusi SOLO da quella, e quali aziende
   solide (grandi, con punteggio da prime 100) vengono escluse.
4. Varianti: ROIC senza avviamento e intangibili; Beneish senza la componente di crescita dei ricavi
   (SGI neutralizzato) e Beneish con accruals positivi obbligatori.
"""
from __future__ import annotations

import json
import math

import numpy as np
import pandas as pd

from .common import DATA, load_config, log
from .metrics import FX, _num, beneish
from .scoring import score_all
from .tracking import SNAP, _price_at, _series_adj

OUT = DATA / "review"

FLAG_KEYS = [
    ("Liquidità", "liquidita"), ("Beneish", "beneish"), ("Debt/Equity", "debt_equity"),
    ("PFN/EBITDA", "pfn_ebitda"), ("Copertura interessi", "copertura"), ("Margine lordo", "margine_lordo"),
    ("ROIC medio", "roic"), ("Altman", "altman"), ("Patrimonio/attivo", "patrimonio_attivo"),
    ("Perdita", "perdita"),
]


def _flag_key(text: str) -> str:
    for prefix, key in FLAG_KEYS:
        if text.startswith(prefix):
            return key
    return "altro"


def _roic_ex_goodwill(y: dict):
    oi = _num(y.get("operating_income"))
    if oi is None:
        return None
    tax, pre = _num(y.get("tax")), _num(y.get("pretax_income"))
    rate = tax / pre if tax is not None and pre else None
    rate = 0.25 if rate is None else min(max(rate, 0.0), 0.35)
    gi = _num(y.get("goodwill_and_intangibles"))
    if gi is None:
        gi = (_num(y.get("goodwill")) or 0) + (_num(y.get("intangibles")) or 0)
    ic = (_num(y.get("equity")) or 0) + (_num(y.get("total_debt")) or 0) - (_num(y.get("cash")) or 0) - gi
    if ic <= 0:
        return None   # capitale tangibile nullo o negativo: rendimento non misurabile (tipico dei business asset-light)
    return oi * (1 - rate) / ic


def _variants(rec: dict, n_years: int) -> dict:
    years = (rec.get("years") or [])[-n_years:]
    out = {"roic_ex_gw_avg": None, "roic_ex_gw_n": 0, "beneish_no_growth": None, "tata": None, "sgi": None}
    vals = [v for v in (_roic_ex_goodwill(y) for y in years) if v is not None]
    if vals:
        out["roic_ex_gw_avg"] = float(np.mean(vals))
        out["roic_ex_gw_n"] = len(vals)
    if len(years) >= 2:
        t, p = years[-1], years[-2]
        m = beneish(t, p)
        st, sp = _num(t.get("revenue")), _num(p.get("revenue"))
        if m is not None and st and sp and sp > 0:
            sgi = st / sp
            out["sgi"] = sgi
            out["beneish_no_growth"] = m - 0.892 * (sgi - 1)   # componente crescita ricavi neutralizzata
        ni, cfo, ta = _num(t.get("net_income")), _num(t.get("cfo")), _num(t.get("total_assets"))
        if ni is not None and cfo is not None and ta:
            out["tata"] = (ni - cfo) / ta
    return out


def _returns(snap: pd.DataFrame, adj: dict, fx: FX, start, end) -> pd.Series:
    def one(t, ccy):
        s = adj.get(t)
        p0, p1 = _price_at(s, start), _price_at(s, end)
        r0, r1 = fx.usd_rate(ccy, start), fx.usd_rate(ccy, end)
        if not p0 or not p1 or r0 is None or r1 is None:
            return np.nan
        return (p1 * r1) / (p0 * r0) - 1
    return pd.Series([one(t, c) for t, c in zip(snap["ticker"], snap["trading_currency"])], index=snap.index)


def _spearman(a: pd.Series, b: pd.Series):
    d = pd.DataFrame({"a": a, "b": b}).dropna()
    if len(d) < 20:
        return None, len(d)
    return float(d["a"].rank().corr(d["b"].rank())), len(d)


def run() -> None:
    cfg = load_config()
    rf = cfg["red_flags"]["usuale"]
    df, results, details = score_all()
    df = df.copy()
    df["score_all"] = [r.get("score") for r in results]
    for area in cfg["area_weights"]:
        df[f"area_{area}"] = [r.get("areas", {}).get(area) for r in results]
    df["flags_list"] = [r.get("flags") or [] for r in results]
    OUT.mkdir(parents=True, exist_ok=True)
    summary: dict = {"date": pd.Timestamp.now().date().isoformat()}

    # ---------------------------------------------------------- 1-2. punteggio e aree vs rendimenti
    weekly = pd.read_parquet(DATA / "prices_weekly.parquet")
    fxw = pd.read_parquet(DATA / "fx_weekly.parquet")
    fx, adj = FX(fxw), _series_adj(weekly)
    end = weekly["date"].max()
    snaps = []
    for f in sorted(SNAP.glob("*.csv")):
        snap = pd.read_csv(f)
        start = snap["date"].iloc[0]
        snap["ret"] = _returns(snap, adj, fx, start, end)
        rho, n = _spearman(snap["score"], snap["ret"])
        snap["q"] = pd.qcut(snap["score"].rank(method="first"), 5, labels=["Q5 (peggiori)", "Q4", "Q3", "Q2", "Q1 (migliori)"])
        quint = snap.groupby("q", observed=True)["ret"].mean().to_dict()
        snaps.append({"fotografia": f.stem, "dal": start, "al": end.date().isoformat(),
                      "giorni": int((end - pd.Timestamp(start)).days), "spearman_score_rendimento": rho, "n": n,
                      **{f"rend_{k}": v for k, v in quint.items()}})
    pd.DataFrame(snaps).to_csv(OUT / "score_vs_rendimenti.csv", index=False)
    summary["score_vs_rendimenti"] = snaps

    first = sorted(SNAP.glob("*.csv"))[0]
    s0 = pd.read_csv(first)
    s0["ret"] = _returns(s0, adj, fx, s0["date"].iloc[0], end)
    m = s0[["ticker", "ret"]].merge(df, on="ticker", how="inner")
    areas = []
    for area in cfg["area_weights"]:
        rho, n = _spearman(m[f"area_{area}"], m["ret"])
        areas.append({"area": area, "peso": cfg["area_weights"][area], "spearman": rho, "n": n,
                      "nota": "dipende dal prezzo di oggi: indicativo (look-ahead)" if area in ("valutazione", "tecnica") else ""})
    pd.DataFrame(areas).to_csv(OUT / "aree_vs_rendimenti.csv", index=False)
    summary["aree_vs_rendimenti"] = {"dal": s0["date"].iloc[0], "righe": areas}

    # ---------------------------------------------------------- 3. red flag
    us = df[(df["track"] == "usuale") & (df["status"].isin(["classificato", "escluso"]))].copy()
    us["flag_keys"] = us["flags_list"].apply(lambda fl: sorted({_flag_key(x) for x in fl}) if fl else [])
    esclusi = us[us["status"] == "escluso"]
    counts = {}
    for key in sorted({k for ks in esclusi["flag_keys"] for k in ks}):
        tot = int(esclusi["flag_keys"].apply(lambda ks: key in ks).sum())
        only = int(esclusi["flag_keys"].apply(lambda ks: ks == [key]).sum())
        counts[key] = {"titoli_con_flag": tot, "esclusi_solo_da_questa": only}
    summary["red_flag"] = {"usuale_totale": int(len(us)), "usuale_esclusi": int(len(esclusi)), "per_flag": counts}

    # aziende solide escluse: punteggio da prime 100 e capitalizzazione > 10 mld $
    classif_scores = df.loc[df["status"] == "classificato", "score_all"].sort_values(ascending=False).reset_index(drop=True)
    cut100 = float(classif_scores.iloc[99]) if len(classif_scores) >= 100 else float(classif_scores.min())
    solide = esclusi[(esclusi["score_all"] >= cut100) & (esclusi["market_cap_usd"].fillna(0) >= 10e9)].copy()
    solide["posizione_ombra"] = solide["score_all"].apply(lambda s: int((classif_scores > s).sum()) + 1)
    solide["motivi"] = solide["flags_list"].apply(lambda fl: " | ".join(fl))
    solide = solide.sort_values("score_all", ascending=False)
    solide[["ticker", "name", "region", "sector", "industry", "score_all", "posizione_ombra", "market_cap_usd", "motivi"]] \
        .to_csv(OUT / "solide_escluse.csv", index=False)
    summary["solide_escluse"] = {"soglia_punteggio_top100": cut100, "n": int(len(solide))}

    # ---------------------------------------------------------- 4. varianti ROIC e Beneish
    n_years = cfg["general"]["history_years"]
    var = []
    for _, r in us.iterrows():
        v = _variants(details[r.ticker]["rec"], n_years)
        var.append({"ticker": r.ticker, "name": r["name"], "sector": r.sector, "industry": r.industry,
                    "status": r.status, "flag_keys": ",".join(r.flag_keys), "score": r.score_all,
                    "roic_avg": r.get("roic_avg"), "beneish_m": r.get("beneish_m"),
                    "revenue_cagr": r.get("revenue_cagr"), **v})
    var = pd.DataFrame(var)
    var.to_csv(OUT / "varianti_usuale.csv", index=False)

    rmin, bmax = rf["roic_min"], rf["beneish_m_max"]
    roic_fail_now = var["roic_avg"].notna() & (var["roic_avg"] < rmin)
    roic_fail_alt = var["roic_ex_gw_avg"].notna() & (var["roic_ex_gw_avg"] < rmin)
    ben_fail_now = var["beneish_m"].notna() & (var["beneish_m"] > bmax)
    ben_fail_ng = var["beneish_no_growth"].notna() & (var["beneish_no_growth"] > bmax)
    ben_fail_acc = ben_fail_now & var["tata"].notna() & (var["tata"] > 0)
    only = lambda key: var["flag_keys"] == key
    summary["varianti"] = {
        "roic": {"falliscono_oggi": int(roic_fail_now.sum()),
                 "falliscono_senza_avviamento": int((roic_fail_now & roic_fail_alt).sum()),
                 "recuperati": int((roic_fail_now & ~roic_fail_alt).sum()),
                 "recuperati_e_rientrano_in_classifica": int((roic_fail_now & ~roic_fail_alt & only("roic")).sum()),
                 "nuovi_esclusi_con_variante": int((~roic_fail_now & roic_fail_alt & var["roic_avg"].notna()).sum()),
                 "nota": "ROIC senza avviamento non calcolabile (capitale tangibile <= 0) per "
                         f"{int(var['roic_ex_gw_avg'].isna().sum())} titoli: in quel caso la variante non li esclude"},
        "beneish": {"falliscono_oggi": int(ben_fail_now.sum()),
                    "falliscono_senza_crescita": int(ben_fail_ng.sum()),
                    "falliscono_solo_con_accruals_positivi": int(ben_fail_acc.sum()),
                    "recuperati_senza_crescita_e_rientrano": int((ben_fail_now & ~ben_fail_ng & only("beneish")).sum()),
                    "recuperati_accruals_e_rientrano": int((ben_fail_now & ~ben_fail_acc & only("beneish")).sum())},
    }
    rec_roic = var[roic_fail_now & ~roic_fail_alt & only("roic")].sort_values("score", ascending=False)
    rec_ben = var[ben_fail_now & ~ben_fail_ng & only("beneish")].sort_values("score", ascending=False)
    rec_roic.to_csv(OUT / "recuperati_roic_senza_avviamento.csv", index=False)
    rec_ben.to_csv(OUT / "recuperati_beneish_senza_crescita.csv", index=False)
    summary["esempi_recuperati_roic"] = rec_roic.head(15)[["ticker", "name", "industry", "roic_avg", "roic_ex_gw_avg", "score"]].to_dict("records")
    summary["esempi_recuperati_beneish"] = rec_ben.head(15)[["ticker", "name", "industry", "beneish_m", "beneish_no_growth", "revenue_cagr", "score"]].to_dict("records")
    summary["esempi_solide_escluse"] = solide.head(25)[["ticker", "name", "industry", "score_all", "posizione_ombra", "motivi"]].to_dict("records")

    def clean(o):
        if isinstance(o, dict):
            return {k: clean(v) for k, v in o.items()}
        if isinstance(o, list):
            return [clean(v) for v in o]
        if isinstance(o, float) and (math.isnan(o) or math.isinf(o)):
            return None
        if hasattr(o, "item"):
            return clean(o.item())
        return o
    with open(OUT / "summary.json", "w", encoding="utf-8") as fh:
        json.dump(clean(summary), fh, ensure_ascii=False, indent=1, default=str)
    log.info("Revisione completata: risultati in data/review/")
