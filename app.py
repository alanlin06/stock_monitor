from datetime import datetime, timedelta
import json
import os
import time
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import streamlit as st


# =========================================================
# 基本設定
# =========================================================

TAIPEI_TZ = ZoneInfo("Asia/Taipei")

st.set_page_config(
    page_title="台股市場共識策略",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.title("台股強勢策略")

DB_FILE = "industry_db.json"
BUY_TRACK_FILE = "buy_track_db.json"  # 用於持久化收集建議買進的股票清單


# =========================================================
# 族群資料庫與買進追蹤清單管理
# =========================================================

def load_db():
    if os.path.exists(DB_FILE):
        try:
            with open(DB_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass

    return {
        "2330": "半導體(晶圓代工)",
        "3711": "半導體(封測)",
        "2449": "半導體(封測)",
        "2382": "AI伺服器",
        "3231": "AI伺服器",
        "2356": "AI伺服器",
        "6669": "AI伺服器/矽智財",
        "8105": "硬板",
    }


def save_db(db_data):
    try:
        with open(DB_FILE, "w", encoding="utf-8") as f:
            json.dump(
                db_data,
                f,
                ensure_ascii=False,
                indent=4,
            )
    except Exception as e:
        st.error(f"儲存檔案失敗: {e}")


def load_buy_track_db():
    if os.path.exists(BUY_TRACK_FILE):
        try:
            with open(BUY_TRACK_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_buy_track_db(track_data):
    try:
        with open(BUY_TRACK_FILE, "w", encoding="utf-8") as f:
            json.dump(
                track_data,
                f,
                ensure_ascii=False,
                indent=4,
            )
    except Exception as e:
        st.error(f"儲存追蹤檔案失敗: {e}")


if "user_industry_map" not in st.session_state:
    st.session_state.user_industry_map = load_db()

if "buy_track_list" not in st.session_state:
    st.session_state.buy_track_list = load_buy_track_db()


# =========================================================
# 側邊欄搜尋與快取控制
# =========================================================

search_query = st.sidebar.text_input(
    "🔍 側邊欄快速查找台股",
    placeholder="輸入代號或名稱 (例: 2330)",
)

if st.sidebar.button("🔄 強制重新抓取最新資料", use_container_width=True):
    st.cache_data.clear()
    st.rerun()


# =========================================================
# 輔助解析函式：動態對應 TWSE MI_INDEX 欄位
# =========================================================

def _find_col_index(fields, candidates, fallback=None):
    cleaned = [str(col).replace(" ", "").strip() for col in fields]
    for cand in candidates:
        cand_clean = cand.replace(" ", "").strip()
        for idx, col in enumerate(cleaned):
            if cand_clean == col or cand_clean in col:
                return idx
    return fallback


def _parse_mi_index_payload(payload):
    m_dict = {}
    if not isinstance(payload, dict) or payload.get("stat") != "OK":
        return m_dict

    for table in payload.get("tables", []):
        rows = table.get("data", [])
        if not rows:
            continue

        fields = table.get("fields", [])
        idx_code = _find_col_index(fields, ["證券代號", "股票代號"], fallback=0)
        idx_name = _find_col_index(fields, ["證券名稱", "股票名稱"], fallback=1)
        idx_tv = _find_col_index(fields, ["成交金額"], fallback=4)
        idx_high = _find_col_index(fields, ["最高價"], fallback=6)
        idx_close = _find_col_index(fields, ["收盤價"], fallback=8)
        idx_dir = _find_col_index(fields, ["漲跌(+/-)", "漲跌"], fallback=9)
        idx_chg = _find_col_index(fields, ["漲跌價差"], fallback=10)

        matched_stock_rows = 0

        for row in rows:
            max_needed = max(idx_code, idx_name, idx_close)
            if len(row) <= max_needed:
                continue

            code = str(row[idx_code]).strip()
            if not (len(code) == 4 and code.isdigit()):
                continue

            try:
                name = str(row[idx_name]).strip()

                close_raw = str(row[idx_close]).replace(",", "").strip()
                if close_raw in ["--", "-", "", "None"]:
                    continue
                close_p = float(close_raw)
                if close_p <= 0:
                    continue

                tv = 0.0
                if idx_tv is not None and len(row) > idx_tv:
                    tv_raw = str(row[idx_tv]).replace(",", "").strip()
                    if tv_raw not in ["--", "-", "", "None"]:
                        tv = float(tv_raw)

                high_p = close_p
                if idx_high is not None and len(row) > idx_high:
                    high_raw = str(row[idx_high]).replace(",", "").strip()
                    if high_raw not in ["--", "-", "", "None"]:
                        high_p = float(high_raw)

                chg_val = 0.0
                if idx_chg is not None and len(row) > idx_chg:
                    chg_raw = str(row[idx_chg]).replace(",", "").strip()
                    if chg_raw not in ["--", "-", "", "None"]:
                        raw_num = float(chg_raw)
                        dir_str = str(row[idx_dir]) if (idx_dir is not None and len(row) > idx_dir) else ""
                        sign = -1.0 if ("-" in dir_str or "跌" in dir_str or raw_num < 0) else 1.0
                        chg_val = abs(raw_num) * sign

                prev_p = close_p - chg_val
                pct_val = (chg_val / prev_p) * 100 if prev_p > 0 else 0.0

                m_dict[code] = {
                    "官方名稱": name,
                    "收盤價": close_p,
                    "最高價": high_p,
                    "漲跌幅(%)": round(pct_val, 2),
                    "成交金額": tv,
                }
                matched_stock_rows += 1
            except Exception:
                continue

        if matched_stock_rows >= 50:
            break

    return m_dict


# =========================================================
# 取得 TWSE 資料、歷史成交值與計算連續買超天數
# =========================================================

@st.cache_data(ttl=600)
def fetch_market_data():
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": "https://www.twse.com.tw/zh/trading/fund/T86.html",
        "X-Requested-With": "XMLHttpRequest",
    }

    session = requests.Session()
    session.headers.update(headers)

    def fetch_mi_index_dict(d_str):
        url = (
            "https://www.twse.com.tw/rwd/zh/afterTrading/"
            f"MI_INDEX?response=json&type=ALLBUT0999&date={d_str}"
        )
        for attempt in range(2):
            try:
                res = session.get(url, timeout=6)
                if res.status_code == 200:
                    parsed = _parse_mi_index_payload(res.json())
                    if len(parsed) >= 50:
                        return parsed
            except Exception:
                pass
            time.sleep(0.05 * (attempt + 1))
        return {}

    curr_dt = datetime.now(TAIPEI_TZ)
    dates = []
    historical_market = {}

    for _ in range(55):
        d_str = curr_dt.strftime("%Y%m%d")
        day_map = fetch_mi_index_dict(d_str)
        if len(day_map) >= 50:
            dates.append(d_str)
            historical_market[d_str] = day_map
            if len(dates) >= 30:
                break
        curr_dt -= timedelta(days=1)
        time.sleep(0.03)

    if len(dates) == 0:
        return {}, {}, {}, [], {}, {}, {}

    latest_date = dates[0]
    prev_date = dates[1] if len(dates) > 1 else latest_date

    today_dict = historical_market.get(latest_date, {})
    prev_dict = historical_market.get(prev_date, {})

    historical_inst = {}
    for d_str in dates[:10]:
        target_dt = datetime.strptime(d_str, "%Y%m%d")
        t_map = {}
        for _ in range(4):
            target_d = target_dt.strftime("%Y%m%d")
            url = (
                "https://www.twse.com.tw/rwd/zh/fund/"
                f"T86?response=json&date={target_d}&selectType=ALLBUT0999"
            )
            try:
                r = session.get(url, timeout=6)
                if r.status_code == 200:
                    d = r.json()
                    if d.get("stat") == "OK" and "data" in d and len(d["data"]) > 0:
                        for row in d["data"]:
                            if len(row) > 10:
                                code = str(row[0]).strip()
                                name = str(row[1]).strip()
                                if len(code) == 4 and code.isdigit():
                                    try:
                                        f_val = float(str(row[4]).replace(",", ""))
                                        t_val = float(str(row[10]).replace(",", ""))
                                        t_map[code] = {
                                            "官方名稱": name,
                                            "外資淨買超股數": f_val,
                                            "投信淨買超股數": t_val,
                                        }
                                    except Exception:
                                        pass
                        if t_map:
                            break
            except Exception:
                pass
            target_dt -= timedelta(days=1)
            time.sleep(0.03)
        historical_inst[d_str] = t_map

    latest_inst = historical_inst.get(latest_date, {})

    fii_consec_days = {}
    sitc_consec_days = {}

    all_codes = set()
    for d_str in dates[:10]:
        all_codes.update(historical_inst.get(d_str, {}).keys())

    for code in all_codes:
        f_days = 0
        for d_str in dates[:10]:
            day_data = historical_inst.get(d_str, {}).get(code, {})
            if day_data.get("外資淨買超股數", 0) > 0:
                f_days += 1
            else:
                break
        fii_consec_days[code] = f_days

        s_days = 0
        for d_str in dates[:10]:
            day_data = historical_inst.get(d_str, {}).get(code, {})
            if day_data.get("投信淨買超股數", 0) > 0:
                s_days += 1
            else:
                break
        sitc_consec_days[code] = s_days

    return (
        today_dict,
        prev_dict,
        latest_inst,
        dates,
        fii_consec_days,
        sitc_consec_days,
        historical_market,
    )


# =========================================================
# 讀取資料
# =========================================================

with st.spinner("⏳ 正在取得市場資料並計算籌碼擴散、蓄勢指標與 20日價格模型..."):
    (
        today_dict,
        prev_dict,
        latest_inst,
        target_dates,
        fii_consec_days,
        sitc_consec_days,
        historical_market,
    ) = fetch_market_data()

    has_valid_market = len(target_dates) > 0 and len(today_dict) > 0
    latest_date = target_dates[0] if has_valid_market else None
    prev_date = target_dates[1] if len(target_dates) > 1 else latest_date


if latest_date:
    st.sidebar.markdown("---")
    st.sidebar.success(f"📅 有效對應交易日：{latest_date}\n(對比 {prev_date})")
else:
    st.sidebar.markdown("---")
    st.sidebar.warning("⚠️ 目前尚未取得有效交易日資料，請稍後再試或點擊重新抓取。")


# =========================================================
# 取得 TOP 100 清單
# =========================================================

def get_top_n_amt_codes(m_dict, n=100):
    s = sorted(
        [(k, v["成交金額"]) for k, v in m_dict.items() if v["成交金額"] > 0],
        key=lambda x: x[1],
        reverse=True,
    )
    return [item[0] for item in s[:n]]


def get_top_n_fii_codes(inst_map, n=100):
    s = sorted(
        [(code, data["外資淨買超股數"]) for code, data in inst_map.items()],
        key=lambda x: x[1],
        reverse=True,
    )
    return [item[0] for item in s[:n]]


def get_top_n_sitc_codes(inst_map, n=100):
    s = sorted(
        [(code, data["投信淨買超股數"]) for code, data in inst_map.items()],
        key=lambda x: x[1],
        reverse=True,
    )
    return [item[0] for item in s[:n]]


amt_top100_codes = get_top_n_amt_codes(today_dict, 100)
fii_top100_codes = get_top_n_fii_codes(latest_inst, 100)
sitc_top100_codes = get_top_n_sitc_codes(latest_inst, 100)


def get_inst_info(code):
    return latest_inst.get(code, {"外資淨買超股數": 0.0, "投信淨買超股數": 0.0})


# =========================================================
# 計算 20 日平均成交值與 20日價格模型指標
# =========================================================

def calculate_amt_20d_metrics(code, today_amt):
    if today_amt <= 0 or not historical_market or not target_dates:
        return 0.0, 0.0

    historical_values = []
    ordered_past_dates = target_dates[1:]

    for d_str in ordered_past_dates:
        day_data = historical_market.get(d_str, {})
        if code in day_data:
            amt = day_data[code].get("成交金額", 0)
            if amt > 0:
                historical_values.append(amt)
        if len(historical_values) >= 20:
            break

    if len(historical_values) == 0:
        return 0.0, 0.0

    avg_20d = float(np.mean(historical_values))
    ratio = (today_amt / avg_20d) if avg_20d > 0 else 0.0
    return round(avg_20d / 100000000, 2), round(ratio, 2)


def calculate_ai_20_model(code, current_close):
    if not historical_market or not target_dates or current_close <= 0:
        return 0.0, "🟡 【盤整震盪 - 資料不足】"

    historical_prices = []
    ordered_past_dates = target_dates[1:]

    for d_str in ordered_past_dates:
        day_data = historical_market.get(d_str, {})
        if code not in day_data:
            continue

        p = day_data[code].get("收盤價", 0)
        if p > 0:
            historical_prices.append(float(p))

        if len(historical_prices) >= 20:
            break

    if len(historical_prices) < 20:
        return 0.0, "🟡 【盤整震盪 - 資料不足】"

    previous_20 = list(reversed(historical_prices[:20]))

    ma20_prices = previous_20[-19:] + [float(current_close)]
    ma20 = float(np.mean(ma20_prices))

    bias20 = (
        ((float(current_close) - ma20) / ma20) * 100
        if ma20 > 0 else 0.0
    )

    price_20d_ago = previous_20[0]

    momentum20 = (
        ((float(current_close) - price_20d_ago) / price_20d_ago) * 100
        if price_20d_ago > 0 else 0.0
    )

    model_score = round(
        bias20 * 0.5 + momentum20 * 0.5,
        2
    )

    if model_score <= -2.5:
        status = "🟢 【建議買進 - 價格修正/低接】"
    elif model_score >= 4.0:
        status = "🔴 【建議賣出 - 價格過熱/高檔】"
    else:
        status = "🟡 【盤整震盪 - 區間整理】"

    return model_score, status


def build_dataframe_for_codes(codes_list):
    rows = []

    for c in codes_list:
        if c not in today_dict:
            continue
        info = today_dict[c]

        amt_today = info["成交金額"]
        pct_chg = info["漲跌幅(%)"]
        ind = st.session_state.user_industry_map.get(c, "未分類")
        close_p = info["收盤價"]
        inst_info = get_inst_info(c)

        fii_shares = inst_info["外資淨買超股數"]
        sitc_shares = inst_info["投信淨買超股數"]
        est_total_shares = (amt_today / close_p) * 15 if close_p > 0 else 1e7

        fii_ratio = max(0.0, (fii_shares / est_total_shares) * 100)
        sitc_ratio = max(0.0, (sitc_shares / est_total_shares) * 100)
        combined_ratio = fii_ratio + sitc_ratio

        f_days = fii_consec_days.get(c, 0)
        s_days = sitc_consec_days.get(c, 0)

        avg_20d_yi, amt_ratio = calculate_amt_20d_metrics(c, amt_today)
        ai20_score, ai20_status = calculate_ai_20_model(c, close_p)

        signal_light = "⚪ 正常"
        if c in prev_dict:
            prev_high = prev_dict[c].get("最高價", prev_dict[c].get("收盤價", 0))
            if prev_high > 0 and close_p > prev_high:
                signal_light = "🔴 【突破前高/過熱紅燈】"

        rows.append({
            "代號": c,
            "官方名稱": info["官方名稱"],
            "族群": ind,
            "突破燈號": signal_light,
            "AI-20日模型狀態": ai20_status,
            "模型分數": ai20_score,
            "外資連買日": f_days,
            "投信連買日": s_days,
            "外本比(%)": round(fii_ratio, 3),
            "投本比(%)": round(sitc_ratio, 3),
            "雙法人合佔比(%)": round(combined_ratio, 3),
            "漲跌幅(%)": pct_chg,
            "收盤價": close_p,
            "成交值(億)": round(amt_today / 100000000, 2),
            "20日平均成交值(億)": avg_20d_yi,
            "成交值20日比": amt_ratio,
        })

    return pd.DataFrame(rows)


# =========================================================
# 族群籌碼擴散、法人強度與市場注意力模型
# =========================================================

def build_group_summary(df, investor="外資"):
    if df.empty:
        return pd.DataFrame()

    ratio_col = "外本比(%)" if investor == "外資" else "投本比(%)"
    group_rows = []

    for g_name, sub in df.groupby("族群", dropna=False):
        total_stocks = len(sub)
        positive = sub[sub[ratio_col] > 0].copy()

        positive_count = len(positive)
        diffusion = positive_count / total_stocks if total_stocks > 0 else 0.0

        if positive_count > 0:
            sqrt_values = np.sqrt(positive[ratio_col].clip(lower=0))
            sqrt_strength_mean = float(sqrt_values.mean())
            sqrt_strength_sum = float(sqrt_values