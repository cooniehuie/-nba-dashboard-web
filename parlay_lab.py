"""Exploratory, read-only parlay builder and independent baseline comparison."""
import itertools
import math
import re
import pandas as pd
import streamlit as st
from parlay_probability import joint_bounds, wilson_interval, yes_break_even, yes_expected_value
from parlay_context import game_day_context, injury_status, parse_game, name_key, team_key, starter_match, team_context, matchup_adjustment
from parlay_calibration import train as train_probabilities, predict as calibrated_predict
from parlay_joint import correlated_joint
from parlay_predictive import audit as predictive_audit
from parlay_huie_projections import (historical_projection_results, enrich_huie_projections,
                                      opponent_adjusted_projections, blowout_adjusted_projections)
from parlay_quotes import fetch_quote_feed, match_quote
from statistics import pstdev

def _col(df, *names):
    for name in names:
        for col in df.columns:
            if str(col).strip().lower() == name.lower():
                return col
    return None

def _num(value):
    try:
        if pd.isna(value): return None
        found = re.search(r"-?\d+(?:\.\d+)?", str(value))
        return float(found.group()) if found else None
    except (ValueError, TypeError):
        return None

def _market_label(value):
    """Recognize a single NBA stat market; reject combined or unclear props."""
    text=str(value or "").casefold().replace("_"," ")
    detected=set()
    if re.search(r"\b(assists?|ast)\b",text):detected.add("Assists")
    if re.search(r"\b(rebounds?|reb)\b",text):detected.add("Rebounds")
    if re.search(r"\b(3pm|3ptm?|fg3m|threes?|three[- ]?pointers?|three[- ]?points?|3[- ]?pointers?|3[- ]?points?|3s)\b",text):
        detected.add("Threes")
    if re.search(r"\b(points?|pts)\b",text):
        if "Threes" not in detected or re.search(r"\b(points?|pts)\s*(?:[+&/]|and)\s*",text):
            detected.add("Points")
    return next(iter(detected)) if len(detected)==1 else None

def _join_bankroll_safe_lines(bankroll, props, diagnostics=None):
    """Join verified safe lines to props; avoid guesses on duplicate players/markets."""
    info=diagnostics if diagnostics is not None else {}
    info.update({"bankroll_rows":len(bankroll) if bankroll is not None else 0,
                 "props_rows":len(props) if props is not None else 0,
                 "numeric_safe_lines":0,"player_matches":0,"market_matches":0,
                 "matched_rows":0,"game_label_fallbacks":0,
                 "ambiguous_rows":0,"unmatched_markets":0})
    if bankroll is None or props is None or bankroll.empty or props.empty:
        return pd.DataFrame()
    bp=_col(bankroll,"Player")
    bg=_col(bankroll,"Game")
    bl=_col(bankroll,"Safer line","Safe line")
    bm=_col(bankroll,"Our play","Market")
    pp=_col(props,"Player")
    pg=_col(props,"Game")
    pm=_col(props,"Market")
    if any(x is None for x in (bp,bl,pp,pm)):
        info["error"]="Missing player, safe-line or market columns"
        return pd.DataFrame()
    def game_key(value):
        pair=parse_game(str(value))
        if pair:return frozenset(pair)
        return re.sub(r"[^a-z0-9]","",str(value).casefold())
    def player_match(a,b):
        aa=name_key(a).split()
        bb=name_key(b).split()
        if len(aa)<2 or len(bb)<2:return False
        return aa==bb or (aa[0][0]==bb[0][0] and aa[1:]==bb[1:])
    ready=[]
    for i,row in props.iterrows():
        market=_market_label(row[pm])
        if market is None:continue
        ready.append({"index":i,"market":market,"player":row[pp],
                      "game":row[pg] if pg is not None else None,"row":row})
    chosen={}
    invalid=set()
    for _,row in bankroll.iterrows():
        safe=_num(row[bl])
        if safe is None:continue
        info["numeric_safe_lines"]+=1
        play=str(row[bm]) if bm is not None else ""
        if re.search(r"\b(under|unders)\b",play.casefold()):
            continue
        candidates=[p for p in ready if player_match(row[bp],p["player"])]
        if not candidates:continue
        info["player_matches"]+=1
        market=_market_label(play+" "+str(row[bl]))
        if market:
            candidates=[p for p in candidates if p["market"]==market]
        if not candidates:
            info["unmatched_markets"]+=1
            continue
        info["market_matches"]+=1
        # Games often use different labels (e.g. BKN @ DAL vs Brooklyn at Dallas).
        # Only relax a game mismatch if player + market is already unique.
        if bg is not None and pg is not None and pd.notna(row[bg]):
            same_game=[p for p in candidates if game_key(row[bg])==game_key(p["game"])]
            if same_game:
                candidates=same_game
            elif len(candidates)==1:
                info["game_label_fallbacks"]+=1
        if len(candidates)!=1:
            info["ambiguous_rows"]+=1
            continue
        match=candidates[0]
        idx=match["index"]
        if idx in chosen and chosen[idx]!=safe:
            invalid.add(idx)
            info["ambiguous_rows"]+=1
        else:
            chosen[idx]=safe
    matched=[]
    for item in ready:
        idx=item["index"]
        if idx not in chosen or idx in invalid:continue
        record=item["row"].to_dict()
        record["Safer line"]=chosen[idx]
        matched.append(record)
    info["matched_rows"]=len(matched)
    return pd.DataFrame(matched)

def _source_candidates(bankroll, all_props=None, diagnostics=None):
    """Always combine the two saved workbook sheets when both are available.

    Bankroll's descriptive 'Our play' field can be parsed as a market, so
    checking whether _candidates(bankroll) is empty is NOT a valid trigger
    for joining. Using it silently drops all Sam projections.
    """
    if all_props is not None and not all_props.empty:
        joined=_join_bankroll_safe_lines(bankroll, all_props, diagnostics)
        return _candidates(joined), joined
    return _candidates(bankroll), pd.DataFrame()

def _candidate_diagnostics(df):
    """Aggregate input coverage only; never expose private player data in logs."""
    if df is None or df.empty:
        return {"Matched input rows": 0}
    stats=("Last game","2 games ago","3 games ago")
    columns=[_col(df,name) for name in stats]
    report={"Matched input rows":len(df),
            "Recognized markets":sum(_market_label(v) is not None for v in df[_col(df,"Market")])
                                  if _col(df,"Market") is not None else 0}
    for label,col in zip(stats,columns):
        report["Numeric "+label]=sum(_num(v) is not None for v in df[col]) if col is not None else 0
    report["Three recorded games"]=sum(
        all(col is not None and _num(row[col]) is not None for col in columns)
        for _,row in df.iterrows())
    avgcol=_col(df,"Last 3 avg","Last 3 average")
    report["Numeric last-3 average"]=sum(_num(v) is not None for v in df[avgcol]) if avgcol is not None else 0
    projcol=_col(df,"Model projection")
    report["Numeric Sam projections"]=sum(_num(v) is not None for v in df[projcol]) if projcol is not None else 0
    return report

def _candidates(df, *, reference_only=False):
    """Parse independent projections from All Player Props only.\n\n    Accept both legacy ``Reference line`` and newer ``Line`` workbook headers.\n    A Bankroll Builder safe/alternate line is never a fallback here.\n    """
    if df is None or df.empty:return pd.DataFrame()
    p=_col(df,"Player","Player name")
    m=_col(df,"Market","Stat","Stat type","Prop type","Prop","Category")
    line=_col(df,"Reference line","Line") if reference_only else _col(df,"Safer line","Safe line","Safe alternate line")
    game=_col(df,"Game","Matchup")
    projection=_col(df,"Model projection","Sam projection","Projection")
    avg_col=_col(df,"Last 3 avg","Last 3 average")
    history=[
        _col(df,"Last game","1 game","1 game ago","Last","Game 1"),
        _col(df,"2 games ago","2 games","2 games back","Game 2"),
        _col(df,"3 games ago","3 games","3 games back","Game 3"),
    ]
    if p is None or line is None:return pd.DataFrame()
    rows=[]
    for _,r in df.iterrows():
        name=str(r[p]).strip()
        target=_num(r[line])
        if not name or name.lower()=="nan" or target is None:continue
        market=_market_label(r[m]) if m is not None and pd.notna(r[m]) else None
        if market is None:
            market=_market_label(r[line]) if pd.notna(r[line]) else None
        if market not in ("Points","Rebounds","Assists","Threes"):continue
        values=[_num(r[c]) if c is not None else None for c in history]
        valid=[v for v in values if v is not None]
        # An average is a projection baseline, not proof of three separate hits.
        recent_complete=len(valid)==3
        observed_avg=sum(valid)/3 if recent_complete else (_num(r[avg_col]) if avg_col is not None else None)
        baseline=round(observed_avg,2) if observed_avg is not None else None
        recent_hits=sum(v>=target for v in valid) if recent_complete else None
        sam=_num(r[projection]) if projection else None
        rows.append({"Player":name,"Market":market,"Safe line":target,
                     "Line source":("All Player Props · "+str(line)) if reference_only else "Safe line",
                     "Game":str(r[game]) if game else "Unknown",
                     "Sam projection":sam,"Huie baseline":baseline,
                     "Recent hits":recent_hits,"Games":len(valid),
                     "Recent hit rate":recent_hits/3 if recent_hits is not None else None,
                     "Baseline source":"3 separate games" if recent_complete else
                                       ("Workbook last-3 average" if baseline is not None else "Unavailable"),
                     "Baseline margin":round(baseline-target,2) if baseline is not None else None,
                     "Sam margin":round(sam-target,2) if sam is not None else None})
    result=pd.DataFrame(rows)
    if result.empty:return result
    return result.drop_duplicates(subset=["Player","Market","Safe line","Game"])

@st.cache_data(ttl=21600, show_spinner=False)
def _nba_history_bundle(days_back=30, as_of=None):
    """Reuse completed ESPN summaries for projections and blowout validation."""
    from concurrent.futures import ThreadPoolExecutor
    from datetime import date, datetime, timedelta
    from zoneinfo import ZoneInfo
    from collections import defaultdict
    from parlay_blowout import espn_rotation_game
    from parlay_context import fetch_json
    from parlay_predictive import _number

    tz=ZoneInfo("America/Los_Angeles")
    end=date.fromisoformat(as_of) if as_of else datetime.now(tz).date()

    def fetch_day(day):
        try:
            return day, fetch_json("https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates="+day.strftime("%Y%m%d"))
        except Exception:
            return day, None

    def fetch_event(event):
        try:
            summary=fetch_json("https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event="+str(event["id"]))
            return event, summary
        except Exception:
            return event, None

    result=defaultdict(list)
    games=[]
    incomplete=set()
    days=[end-timedelta(days=offset) for offset in range(1,days_back+1)]
    events={}
    with ThreadPoolExecutor(max_workers=12) as pool:
        for day, board in pool.map(fetch_day,days):
            if board is None:
                incomplete.add(day)
                continue
            for event in board.get("events",[]):
                if (event.get("status") or {}).get("type",{}).get("state")!="post":
                    continue
                game_id=str(event.get("id") or "")
                if not game_id.isdigit():
                    continue
                try:
                    kickoff=datetime.fromisoformat(event["date"].replace("Z","+00:00")).astimezone(tz).date()
                except (KeyError, ValueError, TypeError, AttributeError):
                    continue
                if end-timedelta(days=days_back)<=kickoff<end:
                    events[game_id]=(kickoff,event)
        for event, summary in pool.map(fetch_event,(event for _,event in events.values())):
            day=events[str(event["id"])][0]
            if summary is None:
                incomplete.add(day)
                continue
            day_key=day.isoformat()
            try:
                rotation=espn_rotation_game(event,summary,day_key)
            except (KeyError,TypeError,ValueError):
                rotation=None
            if rotation:
                games.append(rotation)
            for team in summary.get("boxscore",{}).get("players",[]):
                code=str(team.get("team",{}).get("abbreviation","")).upper()
                for group in team.get("statistics",[]):
                    keys=[str(k).lower() for k in group.get("keys",[])]
                    labels=[str(k).lower() for k in group.get("labels",[])]
                    for athlete in group.get("athletes",[]):
                        if athlete.get("didNotPlay") or athlete.get("inactive"):
                            continue
                        stats=athlete.get("stats",[])
                        def stat(*options):
                            for k in options:
                                idx=keys.index(k) if k in keys else (labels.index(k) if k in labels else -1)
                                if 0<=idx<len(stats):
                                    value=stats[idx]
                                    return _number(value.split("-")[0] if isinstance(value,str) else value)
                            return None
                        info=athlete.get("athlete",{})
                        name=str(info.get("displayName") or info.get("fullName") or "").casefold()
                        if not name or not code:
                            continue
                        result[name,code].append({"date":day_key,"event_id":str(event["id"]),
                            "starter":athlete.get("starter"),"exit_flag":athlete.get("ejected") is True,
                            "stats":{"Points":stat("pts","points"),"Rebounds":stat("reb","rebs","rebounds"),
                                     "Assists":stat("ast","assists"),
                                     "Threes":stat("3pt","3pm","3-pt","threepointfieldgoalsmade-threepointfieldgoalsattempted"),
                                     "Minutes":stat("min","minutes")}})
    return dict(result),len(incomplete),games


def _historical_boxscores(days_back=30):
    history,failures,_=_nba_history_bundle(days_back)
    return history,failures


_historical_boxscores.clear = _nba_history_bundle.clear


@st.cache_data(ttl=21600, show_spinner=False)
def _blowout_model(history, games, date_key):
    from parlay_blowout import fit
    return fit(history,games,date_key)


def _render_blowout_audit(model, data):
    from parlay_blowout import audit_rows
    with st.expander("Blowout risk · historical validation"):
        st.caption("Risk uses Huie’s own team ratings and verified fourth-quarter score and substitution history. "
                   "The minutes adjustment compares this matchup’s risk with recent games already in the baseline. "
                   "No Sam forecasts or betting spreads are inputs.")
        if model is None:
            st.info("Blowout history unavailable. The original projections are unchanged.")
            return
        rows=audit_rows(model)
        risk_count=int(data["Blowout risk"].notna().sum()) if "Blowout risk" in data else 0
        applied=int(data["Minutes adjustment"].fillna(0).ne(0).sum()) if "Minutes adjustment" in data else 0
        st.caption(f'{model["labeled"][0]} labeled games · {risk_count} props with a risk estimate · {applied} props with a minutes adjustment')
        if rows:
            st.dataframe(pd.DataFrame(rows),hide_index=True,use_container_width=True)
        else:
            st.info("Not enough pregame history for a held-out comparison. The original projections are unchanged.")
        st.caption("At least 45 held-out forecasts across four or more dates, lower minutes error, "
                   "and at least 1% lower stat error are required to activate an adjustment.")


def _history_view(data):
    st.subheader("External results · ESPN completed NBA games")
    st.caption("Huie's independent projections automatically use verified completed ESPN games when the workbook lacks recent stats. ESPN history is cached for six hours; no results are fabricated.")
    auto=st.checkbox("Automatically load verified ESPN history for Huie's model",
                     value=True,key="lab_auto_history")
    if st.button("Refresh verified ESPN history",key="lab_fetch_history"):
        _nba_history_bundle.clear()
        _blowout_model.clear()
    st.session_state["lab_history_enabled"]=auto
    if not auto:
        for key in ("lab_history_results","lab_history_raw","lab_calibration","lab_rotation_games"):
            st.session_state.pop(key,None)
        st.info("ESPN history loading is off. Huie projections require three actual games or a recorded workbook average.")
        return
    with st.spinner("Checking recent completed NBA box scores..."):
        try:
            from datetime import datetime
            from zoneinfo import ZoneInfo
            today=datetime.now(ZoneInfo("America/Los_Angeles")).date().isoformat()
            history,failures,rotation_games=_nba_history_bundle(as_of=today)
        except Exception as exc:
            st.warning("Historical results could not be retrieved: "+str(exc))
            return
    st.session_state["lab_history_raw"]=history
    st.session_state["lab_rotation_games"]=rotation_games
    model_audit=predictive_audit(history)
    st.session_state["lab_predictive_audit"]=model_audit
    with st.expander("Predictive model evaluation · actual ESPN outcomes"):
        st.caption("The proposed recency-shrunk rate × minutes forecast is checked against the preceding five-game average using only earlier games to predict later ones. A market switches to the enhanced model only if the recent chronological evaluation includes at least 45 observations on at least four dates AND improves MAE by 1.5% or more.")
        if model_audit:
            st.dataframe(pd.DataFrame([{"Market":m,**v} for m,v in model_audit.items()]),
                         use_container_width=True,hide_index=True)
        else:
            st.info("Insufficient completed ESPN history for a reliable predictive comparison. Existing historical baseline remains in use.")
    st.session_state["lab_calibration"]=train_probabilities(history)
    calibration=st.session_state["lab_calibration"]
    if calibration:
        with st.expander("Walk-forward probability calibration · held-out results"):
            calibration_rows=[{"Market":market,"Training examples":row["train_n"],
                               "Holdout examples":row["holdout_n"],
                               "Brier score":row["brier"],"Naive baseline Brier":row["naive_brier"],
                               "Passed held-out check":row["calibrated"]}
                              for market,row in calibration.items()]
            st.dataframe(pd.DataFrame(calibration_rows),hide_index=True,use_container_width=True)
            st.caption("Calibration uses synthetic historical alternate lines (not archived Robinhood prices). Markets that fail the holdout check produce no forecast probability.")
    else:
        st.caption("Not enough ESPN completed games to validate hit-probability calibration.")
    results=historical_projection_results(data,history,model_audit)
    output=results.to_dict("records") if not results.empty else []
    if output:
        st.session_state["lab_history_results"]=pd.DataFrame(output)
        st.dataframe(pd.DataFrame(output),use_container_width=True,hide_index=True)
    else:
        st.session_state.pop("lab_history_results",None)
        st.info("No unambiguous completed-game records were found for the current candidates.")
    # Walk-forward evaluation: predict each game only from the five games
    # before it. This avoids training on the result being predicted.
    backtest=[]
    for (name,team),games in history.items():
        chronological=sorted(games,key=lambda x:x["date"])
        for market in ("Points","Rebounds","Assists","Threes"):
            valid=[(g["date"],g["stats"].get(market)) for g in chronological
                   if g["stats"].get(market) is not None]
            for i in range(5,len(valid)):
                prior=[float(x[1]) for x in valid[i-5:i]]
                predicted=sum(prior)/5
                actual=float(valid[i][1])
                backtest.append({"Player":name,"Market":market,
                                 "Date":valid[i][0],"Predicted":predicted,
                                 "Actual":actual,"Absolute error":abs(predicted-actual)})
    with st.expander("Historical backtest · 5-game rolling baseline"):
        st.caption("Walk-forward mean absolute error from previous-five-game forecasts. This measures Huie's simple baseline only, not Sam's historical performance or betting returns.")
        if backtest:
            back=pd.DataFrame(backtest)
            summary=back.groupby("Market",as_index=False).agg(
                Predictions=("Actual","size"),MAE=("Absolute error","mean"))
            summary["MAE"]=summary["MAE"].round(2)
            st.dataframe(summary,use_container_width=True,hide_index=True)
            st.caption("A lower MAE means a more accurate stat projection. Do not compare MAE across different stat types as though they share the same scale.")
        else:st.info("Not enough verified games for a walk-forward backtest.")
    if failures:st.warning(str(failures)+" dates could not be fetched; historical samples are incomplete.")

def dual_model_eligible(data, minimum_recent_hits=2):
    """Strict dual-projection OVER agreement; optional descriptive form filter.

    The calling site supplies Reference line as the internal Safe line field.
    Missing estimates NEVER qualify; equality does not qualify.
    """
    if data is None or data.empty:return data
    required=["Huie baseline","Safe line","Sam projection"]
    if minimum_recent_hits is not None:required.append("Recent hits")
    if any(col not in data.columns for col in required):
        return data.iloc[0:0].copy()
    recent_ok=(pd.Series(True,index=data.index) if minimum_recent_hits is None
               else pd.to_numeric(data["Recent hits"],errors="coerce").ge(minimum_recent_hits))
    line=pd.to_numeric(data["Safe line"],errors="coerce")
    huie=pd.to_numeric(data["Huie baseline"],errors="coerce")
    sam=pd.to_numeric(data["Sam projection"],errors="coerce")
    return data[recent_ok & line.notna() & huie.gt(line) & sam.gt(line)].copy()

@st.cache_data(ttl=900,show_spinner=False)
def _live_nba_context():
    return game_day_context()

@st.cache_data(ttl=21600,show_spinner=False)
def _recent_opponent_context(opponents):
    return team_context(opponents,days=21,max_per_team=6)

@st.cache_data(ttl=180,show_spinner=False)
def _configured_contract_quotes(url,token):
    return fetch_quote_feed(url,token)

def render(all_props):
    st.title("🧪 Smart Parlay Builder & Huie's Model Lab")
    st.caption("All Player Props only · Sam's model versus Huie's independent model · both must exceed the same Reference line. No bets are placed.")
    if all_props is None or all_props.empty:
        st.info("Today's All Player Props sheet is missing. Upload a workbook containing Player, Market, Line (or Reference line) and Model projection.")
        return
    data=_candidates(all_props,reference_only=True)
    if data.empty:
        st.warning("No usable All Player Props rows contain a player, recognized stat market and numeric Line / Reference line. Bankroll Builder safe lines are not used.")
        st.caption("Available All Player Props columns: "+", ".join(map(str,all_props.columns)))
        st.dataframe(pd.DataFrame([{"Check":k,"Rows":v} for k,v in _candidate_diagnostics(all_props).items()]),use_container_width=True,hide_index=True)
        return
    st.subheader("Huie's Model Lab · independent recent-games baseline")
    st.write("Huie's projection uses independently verified NBA box scores: recent per-minute production, changing playing time, and matchup context where reliable. The enhanced minutes-and-rate formula activates only when a chronological historical evaluation supports it; otherwise the historical fallback remains.")
    st.caption("Recent 3-game hit rates are descriptive. External injury, lineup and matchup data are shown only when verified. Calibrated probabilities require a held-out historical check.")
    missing_sam=data["Sam projection"].notna().sum()==0
    missing_history=data["Games"].lt(3).any()
    with st.expander("All Player Props · data coverage",expanded=bool(missing_sam)):
        st.dataframe(pd.DataFrame([{"Check":k,"Rows":v} for k,v in _candidate_diagnostics(all_props).items()]),use_container_width=True,hide_index=True)
        st.caption("Line / Reference line comes exclusively from All Player Props; Bankroll Builder safe lines are never substituted. Historical n/a entries are not game results, and lines are not Sam projections.")
    if missing_sam:
        st.warning("All Player Props has no numeric Sam model projections for these rows. No player can qualify until the Model projection column contains real numbers.")
    if missing_history:
        st.info("The saved workbook has missing recent-game statistics. Huie's model will automatically check verified ESPN completed games below; players with insufficient data remain unverified.")
    _history_view(data)
    historical=st.session_state.get("lab_history_results")
    if st.session_state.get("lab_history_enabled"):
        data=enrich_huie_projections(data,historical)
    st.subheader("Game-day availability and risk checks")
    st.caption("Manual injury/role review is required: this is not a live injury feed. Excluded players are never used in generated parlays.")
    excluded_text=st.text_area("Exclude players (one per line; injury, minutes limit, or uncertain role)",
                               value="",key="lab_excluded_players",height=80)
    exclusions={x.strip().casefold() for x in excluded_text.splitlines() if x.strip()}
    st.subheader("ESPN injury reports and verified starters")
    st.caption("ESPN injury listings are not a medical clearance. Starter confirmations use complete NBA official starting fives when published, or ESPN in-progress/final boxscores. Pregame listings are otherwise unknown.")
    use_live=st.checkbox("Load ESPN game-day injury and confirmed-starter checks",value=True,key="lab_live_context")
    live=None
    if use_live:
        with st.spinner("Checking injury report and game-day information..."):
            live=_live_nba_context()
        if live["injury_error"]:
            st.warning("ESPN injury report unavailable ("+live["injury_error"]+"). Player availability remains unverified.")
        else:
            st.caption("ESPN injury list retrieved at "+live["checked_at"]+" · Players not listed are not automatically cleared.")
        if live["schedule_error"]:
            st.caption("ESPN game schedule unavailable; starters cannot be verified.")
    for idx,pick in data.iterrows():
        status="Feed not checked";flag="unknown";starting="Unconfirmed"
        side=parse_game(pick.get("Game",""))
        team=str(pick.get("ESPN team","")) if pd.notna(pick.get("ESPN team")) else ""
        if live is not None:
            if live["injuries"] is not None:
                flag,status=injury_status(pick["Player"],team,live["injuries"])
            if side:
                game=next((g for g in live["games"] if {g["away"],g["home"]}==set(side)),None)
                if game:
                    if game["state"]=="pre":
                        starting="Unconfirmed (pregame)"
                    elif game["state"] in ("in","post"):
                        known=live["starters"].get(game["id"],set())
                        matched=starter_match(pick["Player"],team,known)
                        if matched is True:
                            starting="Confirmed ESPN starter"
                        elif matched is False:
                            starting="Not an ESPN-confirmed starter"
                        else:
                            starting="Unverified (boxscore or player match incomplete)"
                official=live.get("official_starters",{}).get(frozenset(side))
                if official:
                    verified=starter_match(pick["Player"],team,official["players"])
                    if verified is True:
                        starting="Confirmed NBA official starter"
                    elif verified is False:
                        starting="Not listed in confirmed NBA starting five"
        data.at[idx,"ESPN injury flag"]=flag
        data.at[idx,"ESPN injury status"]=status
        data.at[idx,"Starter verification"]=starting
    st.dataframe(data[["Player","Market","ESPN injury status","Starter verification"]],
                 hide_index=True,use_container_width=True)
    exclude_uncertain=st.checkbox("Exclude ESPN-listed questionable/probable/uncertain players",value=True)
    st.subheader("Opponent defense and pace")
    st.caption("Optional exploratory adjustments from completed ESPN team boxscores. Uses at least five verified opponent games and compares with the observed game subset, not a full-league average.")
    use_matchup=st.checkbox("Apply verified recent pace/defense adjustments where available",value=True,key="lab_matchup_context")
    opponent_for={}
    for idx,pick in data.iterrows():
        teams=parse_game(pick.get("Game",""))
        team=team_key(pick.get("ESPN team","")) if pd.notna(pick.get("ESPN team")) else ""
        if teams and team in teams:
            opponent_for[idx]=teams[0] if teams[1]==team else teams[1]
    if use_matchup and opponent_for:
        with st.spinner("Checking recent completed opponent boxscores..."):
            context=_recent_opponent_context(tuple(sorted(set(opponent_for.values()))))
        data=opponent_adjusted_projections(data,context["rows"])
        if "Matchup context" in data:
            st.dataframe(data[["Player","Market","Matchup context"]].dropna(subset=["Matchup context"]),
                         hide_index=True,use_container_width=True)
        if context["failures"]:
            st.caption(f'{context["failures"]} ESPN game requests were unavailable; incomplete samples were not imputed.')
    elif use_matchup:
        st.caption("Opponent matchup adjustments require unambiguous ESPN player-team matches from External Historical Results; no unidentified team is guessed.")
    apply_blowout=st.checkbox("Apply validated blowout minutes adjustments",value=True,key="lab_nba_blowout")
    blowout_model=None
    history=st.session_state.get("lab_history_raw",{})
    rotation_games=st.session_state.get("lab_rotation_games",[])
    if history and rotation_games:
        try:
            from datetime import datetime
            from zoneinfo import ZoneInfo
            as_of=datetime.now(ZoneInfo("America/Los_Angeles")).date().isoformat()
            blowout_model=_blowout_model(history,rotation_games,as_of)
            data=blowout_adjusted_projections(data,blowout_model,apply_blowout)
        except Exception:
            st.warning("Blowout assessment unavailable. Original minutes forecasts are used.")
    _render_blowout_audit(blowout_model,data)
    st.subheader("Model comparison · final projections")
    st.caption("The displayed Huie projection is the value actually used for parlay qualification, including any selected matchup adjustment. Sam's model projection is never used to calculate Huie's.")
    show=data.sort_values(["Baseline margin","Sam margin"],ascending=False,na_position="last").copy()
    show["Recent hit rate"]=show["Recent hit rate"].map(
        lambda x:f"{x:.0%}" if pd.notna(x) else "Unverified")
    display=show.rename(columns={"Safe line":"Reference line","Huie baseline":"Huie projection",
                                 "Baseline source":"Huie method",
                                 "Baseline margin":"Huie margin",
                                 "Adaptive candidate":"Experimental forecast"})
    preferred=["Player","Market","Reference line","Sam projection","Huie projection","Experimental forecast",
               "Huie method","Expected minutes","Blowout risk","Minutes adjustment","Blowout role",
               "Blowout validation","Minutes trend","Recent rate change",
               "Predictive validation","Matchup context","Sam margin","Huie margin",
               "Recent hits","Recent hit rate","Game"]
    cols=[col for col in preferred if col in display.columns]
    st.dataframe(display[cols],use_container_width=True,hide_index=True,
                 column_config={"Blowout risk":st.column_config.NumberColumn("Blowout risk",format="percent"),
                                "Minutes adjustment":st.column_config.NumberColumn("Minutes adjustment",format="%+.2f")})
    st.caption(f'{int(data["Huie baseline"].notna().sum())} Huie projections available from verified player data; '+
               f'{int(data["Sam projection"].notna().sum())} Sam projections available. '+
               "Missing history, unverified opponent adjustments, or absent player estimates are never invented.")

    st.subheader("Smart Parlay Builder")
    st.info("OVER agreement only: Sam projection > Reference line AND Huie projection > Reference line. Equal-to-line, under-line and missing projections are excluded.")
    leg_count=st.select_slider("Number of legs",options=[2,3,4],value=2)
    recent_filter=st.selectbox("Optional recent-game filter",["Model agreement only (no recent-hit minimum)","At least 2 of 3 recent hits","All 3 recent hits"],index=0)
    require_history=st.checkbox("Require at least 5 verified external games",value=False)
    different_games=st.checkbox("Prefer different matchups",value=True)
    max_parlays=st.slider("Combinations to show",1,15,5)
    st.caption("These filters avoid repeating the same player within one parlay; they do not estimate correlation or odds.")
    overlap_limit=st.slider("Maximum appearances of a player across displayed parlays",1,5,2)
    # The All Player Props Reference line is the ONLY qualifying threshold.
    # Recent form is optional; never override the strict two-model agreement.
    recent_min=[None,2,3][["Model agreement only (no recent-hit minimum)","At least 2 of 3 recent hits","All 3 recent hits"].index(recent_filter)]
    eligible=dual_model_eligible(data,recent_min)
    if exclusions:
        eligible=eligible[~eligible["Player"].astype(str).str.casefold().isin(exclusions)]
    if require_history:
        eligible=eligible[eligible.get("External games",pd.Series(0,index=eligible.index)).fillna(0)>=5]
    if "ESPN injury flag" in eligible:
        eligible=eligible[eligible["ESPN injury flag"]!="block"]
        if exclude_uncertain:
            eligible=eligible[eligible["ESPN injury flag"]!="review"]
    calibration=st.session_state.get("lab_calibration",{})
    eligible["Calibrated probability"]=eligible.apply(
        lambda r:calibrated_predict(r["Huie baseline"],r["Safe line"],
                                    r.get("Historical SD"),calibration.get(r["Market"])),axis=1)
    eligible["Consensus margin"] = eligible[["Baseline margin","Sam margin"]].min(axis=1)
    if eligible["Calibrated probability"].notna().any():
        st.subheader("Validated single-leg probability forecasts")
        probability_view=eligible[["Player","Market","Safe line","Calibrated probability"]].copy()
        probability_view["Calibrated probability"]=probability_view["Calibrated probability"].map(
            lambda p:f"{p:.1%}" if pd.notna(p) else "Not validated")
        st.dataframe(probability_view.rename(columns={"Safe line":"Reference line"}),hide_index=True,use_container_width=True)
    else:
        st.caption("No eligible market has passed the held-out calibration check. Numerical win probabilities and EV are withheld.")
    st.caption(f"{len(eligible)} All Player Props candidates pass both-model-above-Reference-line agreement and the optional filters.")
    # Laplace-smoothed historical hit frequency is descriptive, not a
    # calibrated future probability; use only as a ranking tie-breaker.
    eligible["Observed hit rate"] = eligible.apply(
        lambda x:(x["External hits"]+1)/(x["External games"]+2)
        if pd.notna(x.get("External games")) and x.get("External games",0)>=5
        else ((x["Recent hits"]+1)/(x["Games"]+2)
              if pd.notna(x.get("Recent hits")) and x.get("Games",0)>=3 else float("nan")),axis=1)
    # Consensus edge is normalized so threes and points can be compared.
    eligible["Relative consensus edge"]=(eligible["Consensus margin"]/
                                        eligible["Safe line"].clip(lower=1))
    eligible=eligible.sort_values(["Relative consensus edge","Observed hit rate"],ascending=False,na_position="last").head(24)
    # Cap candidate pool for predictable compute, avoid duplicate players in one parlay.
    combos=[]
    for group in itertools.combinations(eligible.to_dict("records"),leg_count):
        if len({x["Player"] for x in group})!=leg_count:continue
        if different_games and len({x["Game"] for x in group})!=leg_count:continue
        score=sum(float(x["Relative consensus edge"]) for x in group)+sum(float(x["Observed hit rate"]) if pd.notna(x["Observed hit rate"]) else 0.0 for x in group)*0.1
        combos.append((score,group))
    combos.sort(key=lambda item:item[0],reverse=True)
    if not combos:
        st.info("No parlay combinations satisfy the current filters. Try a smaller leg count, turn off the optional recent-hit requirement, or allow shared matchups. Both model projections must still exceed the Reference line.")
        return
    selected=[]
    player_exposure={}
    for _,group in combos:
        if any(player_exposure.get(x["Player"],0)>=overlap_limit for x in group):continue
        selected.append(group)
        for x in group:player_exposure[x["Player"]]=player_exposure.get(x["Player"],0)+1
        if len(selected)>=max_parlays:break
    if not selected:
        st.warning("No combinations meet the cross-parlay player exposure limit.")
        return
    st.subheader("Contract-price comparison")
    st.caption("Automatic quotes can come from an administrator-configured HTTPS source; Robinhood prediction-market quotes are not available through the connected Robinhood integration. A manual YES price and fee may also be entered.")
    quote_url=st.secrets.get("PREDICTION_QUOTES_URL","")
    quote_token=st.secrets.get("PREDICTION_QUOTES_BEARER","")
    external_quotes=[]
    if quote_url:
        try:
            external_quotes=_configured_contract_quotes(str(quote_url),str(quote_token))
            st.caption(f"{len(external_quotes)} fresh, structurally validated YES quotes from configured feed (20-minute maximum age). This does not independently verify the feed provider.")
        except Exception as exc:
            st.warning("Configured quote source unavailable: "+type(exc).__name__+". No quote is assumed.")
    else:
        st.caption("No trusted quotes feed configured in Streamlit Secrets. Prices and actual fees must be entered manually.")
    unique_legs={}
    for group in selected:
        for leg in group:
            key=(leg["Player"],leg["Market"],leg["Safe line"])
            unique_legs[key]=leg
    price_rows=[]
    feed_matches={}
    for key,v in unique_legs.items():
        quote=match_quote(v["Player"],v["Market"],v["Safe line"],external_quotes)
        if quote:feed_matches[key]=quote
        price_rows.append({"Player":v["Player"],"Market":v["Market"],"Reference line":v["Safe line"],
                           "YES price ($)":quote["price"] if quote else None,
                           "Fee / contract ($)":quote["fee"] if quote else None,
                           "Observed hit frequency":round(v["Observed hit rate"],3)})
    price_input=st.data_editor(pd.DataFrame(price_rows),hide_index=True,
                               disabled=["Player","Market","Reference line","Observed hit frequency"],
                               column_config={"YES price ($)":st.column_config.NumberColumn(
                                   "YES price ($)",min_value=0.01,max_value=0.99,step=0.01),
                                   "Fee / contract ($)":st.column_config.NumberColumn(
                                   "Fee / contract ($)",min_value=0.0,max_value=0.99,step=0.01)},
                               use_container_width=True,key="lab_contract_prices")
    entered={}
    for _,row in price_input.iterrows():
        value=row["YES price ($)"]
        if pd.notna(value) and 0<float(value)<1:
            raw_fee=row["Fee / contract ($)"]
            fee=float(raw_fee) if pd.notna(raw_fee) and 0<=float(raw_fee)<1 else None
            entered[(row["Player"],row["Market"],row["Reference line"])]=(float(value),fee)
    if entered:
        comparison=[]
        for key,leg in unique_legs.items():
            if key not in entered:continue
            observed=float(leg["Observed hit rate"])
            price,fee=entered[key]
            p=leg.get("Calibrated probability")
            p=float(p) if pd.notna(p) else None
            threshold=yes_break_even(price,fee) if fee is not None else None
            ev=yes_expected_value(p,price,fee) if p is not None and fee is not None else None
            quote=feed_matches.get(key)
            from_feed=bool(quote and abs(price-quote["price"])<1e-8 and fee is not None
                           and abs(fee-quote["fee"])<1e-8)
            comparison.append({"Player":leg["Player"],"Market":leg["Market"],
                               "Price source":"Configured fresh feed" if from_feed else "Manual entry",
                               "Reference line":leg["Safe line"],"Manual YES price":round(price,3),
                               "Manual fee":round(fee,3) if fee is not None else None,
                               "Price-only break-even":round(price,3),
                               "Break-even incl fee":round(threshold,3) if threshold is not None else None,
                               "Observed frequency":round(observed,3),
                               "Validated single-leg probability":round(p,3) if p is not None else None,
                               "Illustrative EV / $1 contract":round(ev,3) if ev is not None else None})
        st.dataframe(pd.DataFrame(comparison),use_container_width=True,hide_index=True)
        st.warning("Feed quotes are NOT verified live Robinhood prices. Manual overrides are marked. EV is withheld unless BOTH the actual fee and a held-out-validated single-leg probability are available. This is per-contract math, NOT a combo-parlay profit forecast.")
    for idx,group in enumerate(selected,1):
        with st.expander(f"Candidate parlay {idx} · {leg_count} legs",expanded=idx==1):
            for leg in group:
                prob=leg.get("Calibrated probability")
                prob_text=f"{prob:.1%} held-out-calibrated scenario" if pd.notna(prob) else "probability not validated"
                form=f"{int(leg['Recent hits'])}/3" if pd.notna(leg.get("Recent hits")) else "unverified"
                st.write(f"**{leg['Player']} — {leg['Market']} OVER {leg['Safe line']:g}** · Sam {leg['Sam projection']:g} · Huie {leg['Huie baseline']:g} · recent form {form} · {prob_text} · {leg['Game']}")
    st.subheader("Joint parlay probability and uncertainty")
    st.caption("Dependence-aware Fréchet bounds require validated marginal probabilities. Where sufficient overlapping historical game dates exist, an additional shrinkage-correlation simulation is shown as a SCENARIO, not a verified chance to win.")
    historical_raw=st.session_state.get("lab_history_raw",{})
    joint_rows=[]
    for idx,group in enumerate(selected,1):
        probabilities=[x.get("Calibrated probability") for x in group]
        valid=all(pd.notna(p) and 0<float(p)<1 for p in probabilities)
        if valid:
            low,high=joint_bounds([float(p) for p in probabilities])
            scenario=correlated_joint(group,historical_raw) if historical_raw else None
            joint_rows.append({"Parlay":idx,"Legs":len(group),
                               "Joint lower bound":round(low,3),"Joint upper bound":round(high,3),
                               "Correlation scenario":scenario.get("scenario_probability") if scenario else None,
                               "Common historical dates":scenario.get("minimum_common_game_dates") if scenario else None,
                               "Source":"Held-out marginal calibration; paired ESPN history" if scenario else "Held-out marginal calibration; dependence unavailable"})
        else:
            joint_rows.append({"Parlay":idx,"Legs":len(group),
                               "Joint lower bound":None,"Joint upper bound":None,
                               "Correlation scenario":None,"Common historical dates":None,
                               "Source":"Not enough validated historical data"})
    st.dataframe(pd.DataFrame(joint_rows),hide_index=True,use_container_width=True)
    st.warning("A correlation scenario is not a calibrated joint win probability. Where paired history is insufficient, the app does NOT assume independence. Do not interpret these as confirmed positive-EV parlays.")
    st.caption("All Player Props Reference lines only, not Bankroll Builder safe lines. Ranked by normalized two-model consensus and verified form where available, NOT expected value. Injury reports do not guarantee participation and no parlay is labeled profitable.")
