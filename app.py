from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
import json
import os
import numpy as np
import pandas as pd
import requests
import streamlit as st


# =========================================================
# 基本設定
# =========================================================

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
# 側邊欄搜尋與控制
# =========================================================

search_query = st.sidebar.text_input(
    "🔍 側邊欄快速查找台股",
    placeholder="輸入代號或名稱 (例: 2330)",
)

history_days_limit = st.sidebar.slider(
    "📊 歷史交易日抓取上限",
    min_value=10,
    max_value=25,
    value=22,
    step=1,
    help="20日均價與模型至少需要 21 個交易日（含當日）；調低可加快初次載入速度。",
)


# =========================================================
# 數值解析與快速抓取 TWSE 資料
# =========================================================

def _parse_num(val):
    if val is None:
        return None
    s = str(val).replace(",", "").strip()
    if s in ["", "-", "--", "---", "X", "N/A", "nan", "None"]:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_mi_index_payload(data):
    m_dict = {}
    if not isinstance(data, dict) or data.get("stat") != "OK":
        return m_dict

    for table in data.get("tables", []):
        rows = table.get("data", [])
        if not rows or len(rows) < 50:
            continue

        fields = [str(col).strip() for col in table.get("fields", [])]
        idx_code = 0
        idx_name = 1
        idx_tv = None
        idx_high = 6
        idx_close = 8
        idx_dir = 9
        idx_chg = 10

        if fields:
            for i, col_name in enumerate(fields):
                if "證券代號" in col_name:
                    idx_code = i
                elif "證券名稱" in col_name:
                    idx_name = i
                elif "成交金額" in col_name:
                    idx_tv = i
                elif "最高價" in col_name:
                    idx_high = i
                elif "收盤價" in col_name:
                    idx_close = i
                elif "漲跌(+/-)" in col_name or col_name == "漲跌":
                    idx_dir = i
                elif "漲跌價差" in col_name:
                    idx_chg = i

        table_stocks = {}
        for row in rows:
            max_needed = max(idx_code, idx_name, idx_close)
            if len(row) <= max_needed:
                continue

            code = str(row[idx_code]).strip()
            if not (len(code) == 4 and code.isdigit()):
                continue

            close_p = _parse_num(row[idx_close])
            if close_p is None or close_p <= 0:
                continue

            name = str(row[idx_name]).strip()

            tv = 0.0
            if idx_tv is not None and idx_tv < len(row):
                parsed_tv = _parse_num(row[idx_tv])
                if parsed_tv is not None:
                    tv = parsed_tv
            else:
                for fallback_idx in (4, 5):
                    if fallback_idx < len(row):
                        parsed_tv = _parse_num(row[fallback_idx])
                        if parsed_tv is not None:
                            tv = parsed_tv
                            break

            high_p = close_p
            if idx_high < len(row):
                parsed_high = _parse_num(row[idx_high])
                if parsed_high is not None and parsed_high > 0:
                    high_p = parsed_high

            dir_str = str(row[idx_dir]) if idx_dir < len(row) else ""
            sign = -1.0 if ("-" in dir_str or "跌" in dir_str) else 1.0
            chg_num = _parse_num(row[idx_chg]) if idx_chg < len(row) else 0.0
            chg_val = (chg_num if chg_num is not None else 0.0) * sign

            prev_p = close_p - chg_val
            pct_val = (chg_val / prev_p) * 100.0 if prev_p > 0 else 0.0

            table_stocks[code] = {
                "官方名稱": name,
                "收盤價": close_p,
                "最高價": high_p,
                "漲跌幅(%)": round(pct_val, 2),
                "成交金額": tv,
            }

        if len(table_stocks) > len(m_dict):
            m_dict = table_stocks

    return m_dict


def _parse_t86_payload(data):
    t_map = {}
    if not isinstance(data, dict) or data.get("stat") != "OK":
        return t_map

    rows = data.get("data", [])
    if not rows:
        return t_map

    fields = [str(col).strip() for col in data.get("fields", [])]
    idx_code = 0
    idx_name = 1
    idx_fii = 4
    idx_sitc = 10

    if fields:
        for i, col_name in enumerate(fields):
            if "證券代號" in col_name:
                idx_code = i
            elif "證券名稱" in col_name:
                idx_name = i
            elif "外陸資買賣超股數" in col_name or ("外資" in col_name and "買賣超" in col_name):
                idx_fii = i
            elif "投信買賣超股數" in col_name or ("投信" in col_name and "買賣超" in col_name):
                idx_sitc = i

    for row in rows:
        if len(row) <= max(idx_code, idx_name, idx_fii, idx_sitc):
            continue
        code = str(row[idx_code]).strip()
        if not (len(code) == 4 and code.isdigit()):
            continue

        f_val = _parse_num(row[idx_fii])
        t_val = _parse_num(row[idx_sitc])
        if f_val is None and t_val is None:
            continue

        t_map[code] = {
            "官方名稱": str(row[idx_name]).strip(),
            "外資淨買超股數": float(f_val if f_val is not None else 0.0),
            "投信淨買超股數": float(t_val if t_val is not None else 0.0),
        }

    return t_map


@st.cache_data(ttl=600, show_spinner=False)
def fetch_market_data(max_days: int = 22):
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

    # 產生近 55 天內「非週末（週一至週五）」候選日期
    now = datetime.now()
    weekday_candidates = []
    for offset in range(55):
        dt = now - timedelta(days=offset)
        if dt.weekday() < 5:
            weekday_candidates.append(dt.strftime("%Y%m%d"))

    def fetch_mi_single(d_str):
        url = (
            "https://www.twse.com.tw/rwd/zh/afterTrading/"
            f"MI_INDEX?response=json&type=ALLBUT0999&date={d_str}"
        )
        try:
            res = requests.get(url, headers=headers, timeout=3.5)
            if res.status_code == 200:
                parsed = _parse_mi_index_payload(res.json())
                if parsed and len(parsed) >= 100:
                    return d_str, parsed
        except Exception:
            pass
        return d_str, None

    market_by_date = {}
    # 分批平行抓取，避免一次送出太多請求造成卡死或限流
    batch_size = 8
    for i in range(0, len(weekday_candidates), batch_size):
        batch = weekday_candidates[i:i + batch_size]
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = {executor.submit(fetch_mi_single, d): d for d in batch}
            for future in as_completed(futures):
                d_str, parsed = future.result()
                if parsed:
                    market_by_date[d_str] = parsed
        if len(market_by_date) >= max_days:
            break

    valid_dates = sorted(market_by_date.keys(), reverse=True)[:max_days]
    if not valid_dates:
        return {}, {}, {}, [], {}, {}, {}

    historical_market = {d: market_by_date[d] for d in valid_dates}
    latest_date = valid_dates[0]
    prev_date = valid_dates[1] if len(valid_dates) > 1 else latest_date

    today_dict = historical_market[latest_date]
    prev_dict = historical_market[prev_date]

    inst_target_dates = valid_dates[:10]

    def fetch_t86_single(d_str):
        url = (
            "https://www.twse.com.tw/rwd/zh/fund/"
            f"T86?response=json&date={d_str}&selectType=ALLBUT0999"
        )
        try:
            res = requests.get(url, headers=headers, timeout=4.0)
            if res.status_code == 200:
                return d_str, _parse_t86_payload(res.json())
        except Exception:
            pass
        return d_str, {}

    historical_inst = {d: {} for d in inst_target_dates}
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = {executor.submit(fetch_t86_single, d): d for d in inst_target_dates}
        for future in as_completed(futures):
            d_str, t_map = future.result()
            historical_inst[d_str] = t_map

    latest_inst = historical_inst.get(latest_date, {})

    fii_consec_days = {}
    sitc_consec_days = {}

    all_codes = set()
    for d_str in inst_target_dates:
        all_codes.update(historical_inst.get(d_str, {}).keys())

    for code in all_codes:
        f_days = 0
        for d_str in inst_target_dates:
            day_data = historical_inst.get(d_str, {}).get(code)
            if day_data is not None and day_data.get("外資淨買超股數", 0) > 0:
                f_days += 1
            else:
                break
        fii_consec_days[code] = f_days

        s_days = 0
        for d_str in inst_target_dates:
            day_data = historical_inst.get(d_str, {}).get(code)
            if day_data is not None and day_data.get("投信淨買超股數", 0) > 0:
                s_days += 1
            else:
                break
        sitc_consec_days[code] = s_days

    return (
        today_dict,
        prev_dict,
        latest_inst,
        valid_dates,
        fii_consec_days,
        sitc_consec_days,
        historical_market,
    )


# =========================================================
# 讀取資料
# =========================================================

with st.spinner("⏳ 正在快速取得 TWSE 交易日與法人資料..."):
    (
        today_dict,
        prev_dict,
        latest_inst,
        target_dates,
        fii_consec_days,
        sitc_consec_days,
        historical_market,
    ) = fetch_market_data(history_days_limit)

    latest_date = target_dates[0] if target_dates else datetime.now().strftime("%Y%m%d")
    prev_date = target_dates[1] if len(target_dates) > 1 else latest_date


if target_dates:
    preview_days = "、".join(target_dates[:5])
    st.sidebar.markdown("---")
    st.sidebar.success(
        f"📅 有效對應交易日：{latest_date}\n"
        f"(對比前一日 {prev_date}，共 {len(target_dates)} 日)\n"
        f"近期交易日：{preview_days}"
    )
    if st.sidebar.button("🔄 重新抓取 TWSE 資料"):
        fetch_market_data.clear()
        st.rerun()
else:
    st.sidebar.markdown("---")
    st.sidebar.warning("⚠️ 暫無可用 TWSE 交易日資料，請稍後再試或檢查網路連線。")
    if st.sidebar.button("🔄 重試抓取"):
        fetch_market_data.clear()
        st.rerun()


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
# 計算 20 日平均成交值與 20日價格模型指標（嚴格依 target_dates 排序）
# =========================================================

def _ordered_history_dates():
    if target_dates:
        return [d for d in target_dates if d in historical_market]
    return sorted(historical_market.keys(), reverse=True)


def calculate_amt_20d_metrics(code, today_amt):
    if today_amt <= 0 or not historical_market:
        return 0.0, 0.0

    ordered_dates = _ordered_history_dates()
    latest_d = ordered_dates[0] if ordered_dates else None

    historical_values = []
    for d_str in ordered_dates:
        if latest_d and d_str == latest_d:
            continue
        day_data = historical_market.get(d_str, {})
        if code in day_data:
            amt = day_data[code].get("成交金額", 0)
            if amt > 0:
                historical_values.append(amt)
        if len(historical_values) >= 20:
            break

    if not historical_values:
        return 0.0, 0.0

    avg_20d = float(np.mean(historical_values))
    ratio = (today_amt / avg_20d) if avg_20d > 0 else 0.0
    return round(avg_20d / 100000000, 2), round(ratio, 2)


def calculate_ai_20_model(code, current_close):
    if not historical_market or current_close <= 0:
        return 0.0, "🟡 【盤整震盪 - 資料不足】"

    ordered_dates = _ordered_history_dates()
    latest_d = ordered_dates[0] if ordered_dates else None

    historical_prices = []
    for d_str in ordered_dates:
        if latest_d and d_str == latest_d:
            continue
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
            sqrt_strength_sum = float(sqrt_values.sum())
            ratio_median = float(positive[ratio_col].median())
        else:
            sqrt_strength_mean = 0.0
            sqrt_strength_sum = 0.0
            ratio_median = 0.0

        total_amt = float(sub["成交值(億)"].sum())
        avg_amt = total_amt / total_stocks if total_stocks else 0.0
        market_attention = float(np.log1p(max(total_amt, 0.0)))
        temperature = diffusion * sqrt_strength_mean * market_attention * 10.0

        group_rows.append({
            "族群": g_name,
            "追蹤個股數": total_stocks,
            f"{investor}正向數": positive_count,
            f"{investor}擴散度(%)": round(diffusion * 100, 1),
            f"{investor}√強度": round(sqrt_strength_mean, 3),
            f"{investor}√強度總和": round(sqrt_strength_sum, 3),
            f"{investor}本比中位數(%)": round(ratio_median, 3),
            "總成交值億": round(total_amt, 2),
            "平均成交值億": round(avg_amt, 2),
            "市場注意力": round(market_attention, 3),
            f"{investor}族群溫度": round(temperature, 2),
            "平均漲跌幅(%)": round(sub["漲跌幅(%)"].mean(), 2),
            f"{investor}平均連買日": round(
                sub[f"{investor}連買日"].mean(), 1
            ),
        })

    result = pd.DataFrame(group_rows)
    if not result.empty:
        result = result.sort_values(
            by=[f"{investor}族群溫度", f"{investor}擴散度(%)", "總成交值億"],
            ascending=False
        ).reset_index(drop=True)

    return result


def build_common_group_summary(d_fii, d_sitc):
    if d_fii.empty or d_sitc.empty:
        return pd.DataFrame()

    fii = d_fii[["代號", "族群", "外本比(%)", "成交值(億)"]].copy()
    sitc = d_sitc[["代號", "投本比(%)"]].copy()

    merged = fii.merge(sitc, on="代號", how="inner")
    if merged.empty:
        return pd.DataFrame()

    rows = []
    for g_name, sub in merged.groupby("族群", dropna=False):
        fii_positive = sub[sub["外本比(%)"] > 0]
        sitc_positive = sub[sub["投本比(%)"] > 0]
        common = sub[(sub["外本比(%)"] > 0) & (sub["投本比(%)"] > 0)]

        total = len(sub)
        common_count = len(common)
        common_diffusion = common_count / total if total else 0.0

        if common_count:
            fii_sqrt = np.sqrt(common["外本比(%)"].clip(lower=0))
            sitc_sqrt = np.sqrt(common["投本比(%)"].clip(lower=0))
            common_strength = float(((fii_sqrt + sitc_sqrt) / 2).mean())
        else:
            common_strength = 0.0

        total_amt = float(sub["成交值(億)"].sum())
        attention = float(np.log1p(max(total_amt, 0.0)))
        temperature = common_diffusion * common_strength * attention * 10.0

        rows.append({
            "族群": g_name,
            "共同追蹤個股數": total,
            "外資正向數": len(fii_positive),
            "投信正向數": len(sitc_positive),
            "雙法人共同數": common_count,
            "共同擴散度(%)": round(common_diffusion * 100, 1),
            "共同√強度": round(common_strength, 3),
            "總成交值億": round(total_amt, 2),
            "市場注意力": round(attention, 3),
            "雙法人共同溫度": round(temperature, 2),
        })

    result = pd.DataFrame(rows)
    if not result.empty:
        result = result.sort_values(
            by=["雙法人共同溫度", "共同擴散度(%)", "總成交值億"],
            ascending=False
        ).reset_index(drop=True)

    return result


# =========================================================
# 產生各法人個股資料
# =========================================================

df_amt = build_dataframe_for_codes(amt_top100_codes)
df_fii = build_dataframe_for_codes(fii_top100_codes)
df_sitc = build_dataframe_for_codes(sitc_top100_codes)

grp_fii = build_group_summary(df_fii, "外資")
grp_sitc = build_group_summary(df_sitc, "投信")
grp_common = build_common_group_summary(df_fii, df_sitc)


# =========================================================
# 持續追蹤買進清單邏輯 (條件：模型為建議買進 且 雙法人皆買超)
# =========================================================

def update_buy_tracking_list():
    sitc_map = {}
    if not df_sitc.empty:
        sitc_map = df_sitc.set_index("代號")["投本比(%)"].to_dict()

    fii_map = {}
    if not df_fii.empty:
        fii_map = df_fii.set_index("代號")["外本比(%)"].to_dict()

    candidate_rows = {}
    for df_source in [df_fii, df_sitc]:
        if not df_source.empty:
            for _, r in df_source.iterrows():
                code = str(r["代號"])
                if code not in candidate_rows:
                    candidate_rows[code] = r

    updated_track = {}
    for code, info_row in candidate_rows.items():
        model_status = str(info_row["AI-20日模型狀態"])
        fii_ratio = float(fii_map.get(code, info_row.get("外本比(%)", 0.0)))
        sitc_ratio = float(sitc_map.get(code, info_row.get("投本比(%)", 0.0)))

        if "建議買進" in model_status and fii_ratio > 0 and sitc_ratio > 0:
            updated_track[code] = {
                "官方名稱": info_row["官方名稱"],
                "族群": info_row["族群"],
                "突破燈號": info_row["突破燈號"],
                "AI-20日模型狀態": model_status,
                "外本比(%)": round(fii_ratio, 3),
                "投本比(%)": round(sitc_ratio, 3),
                "雙法人合佔比(%)": round(fii_ratio + sitc_ratio, 3),
                "收盤價": info_row["收盤價"],
                "漲跌幅(%)": info_row["漲跌幅(%)"],
                "最後更新日": latest_date,
            }

    st.session_state.buy_track_list = updated_track
    save_buy_track_db(updated_track)


update_buy_tracking_list()


# =========================================================
# 市場共識邏輯與個股綜合觀察
# =========================================================

def build_market_consensus(d_fii, d_sitc, common_groups):
    if d_fii.empty or d_sitc.empty:
        return pd.DataFrame()

    fii_codes = set(d_fii["代號"].astype(str))
    sitc_codes = set(d_sitc["代號"].astype(str))
    common_codes = fii_codes.intersection(sitc_codes)

    if not common_codes:
        return pd.DataFrame()

    consensus_df = d_fii[
        d_fii["代號"].astype(str).isin(common_codes)
    ].copy()

    if consensus_df.empty:
        return pd.DataFrame()

    sitc_ratio_map = d_sitc.set_index("代號")["投本比(%)"].to_dict()
    consensus_df["投本比(%)"] = consensus_df["代號"].map(sitc_ratio_map).fillna(0.0)

    consensus_df["雙法人合佔比(%)"] = (
        consensus_df["外本比(%)"] + consensus_df["投本比(%)"]
    ).round(3)

    consensus_df = consensus_df[
        consensus_df["雙法人合佔比(%)"] > 0
    ].copy()

    if consensus_df.empty:
        return pd.DataFrame()

    common_temp_map = (
        common_groups.set_index("族群")["雙法人共同溫度"].to_dict()
        if not common_groups.empty else {}
    )

    consensus_df["雙法人共同溫度"] = (
        consensus_df["族群"].map(common_temp_map).fillna(0.0)
    )

    consensus_df["綜合得分"] = round(
        np.sqrt(consensus_df["雙法人合佔比(%)"].clip(lower=0)) * 0.6
        + np.sqrt(consensus_df["雙法人共同溫度"].clip(lower=0)) * 0.4,
        2
    )

    return consensus_df.sort_values(
        by=["綜合得分", "雙法人合佔比(%)"],
        ascending=False
    ).reset_index(drop=True)


df_consensus = build_market_consensus(df_fii, df_sitc, grp_common)


if search_query:
    q = search_query.strip()
    for d in [df_consensus, df_amt, df_fii, df_sitc]:
        if not d.empty:
            match = (
                d["代號"].astype(str).str.contains(q, case=False, na=False, regex=False)
                | d["官方名稱"].astype(str).str.contains(q, case=False, na=False, regex=False)
            )
            d.drop(d.index[~match], inplace=True)


def update_map_from_editor(edited_df):
    if not edited_df.empty and "代號" in edited_df.columns and "族群" in edited_df.columns:
        updated_map = st.session_state.user_industry_map.copy()
        for _, row in edited_df.iterrows():
            c_code = str(row["代號"]).strip()
            c_ind = str(row["族群"]).strip() if pd.notna(row["族群"]) else ""
            if c_ind != "":
                updated_map[c_code] = c_ind
            elif c_code in updated_map:
                del updated_map[c_code]
        st.session_state.user_industry_map = updated_map
        save_db(updated_map)
        st.success("✅ 族群設定已成功更新！")


# =========================================================
# 分頁介面
# =========================================================

tab_buy_suggest, tab1, tab2, tab3, tab4, tab5, tab6 = st.tabs([
    "🎯 建議買進名單",
    "🤝 雙法人共同擴散",
    "🔥 雙法人共識",
    "🌍 外資族群雷達",
    "🏛️ 投信族群雷達",
    "💰 成交值 TOP 100",
    "📋 法人個股 TOP 100",
])

with tab_buy_suggest:
    st.markdown("### 🎯 建議買進名單（雙法人皆買超 ＆ 法人佔比與燈號追蹤）")
    st.caption(
        "篩選邏輯：僅納入模型狀態為「建議買進」且「外資與投信皆有買超（外本比 > 0 且 投本比 > 0）」的股票；"
        "若當日收盤價格大於前一日交易日之高點，將自動標示🔴【突破前高/過熱紅燈】。"
    )

    track_data = st.session_state.get("buy_track_list", {})
    if track_data:
        track_rows = []
        for code, info in track_data.items():
            track_rows.append({
                "代號": code,
                "官方名稱": info.get("官方名稱", ""),
                "族群": info.get("族群", ""),
                "突破燈號": info.get("突破燈號", "⚪ 正常"),
                "AI-20日模型狀態": info.get("AI-20日模型狀態", ""),
                "外本比(%)": info.get("外本比(%)", 0.0),
                "投本比(%)": info.get("投本比(%)", 0.0),
                "雙法人合佔比(%)": info.get("雙法人合佔比(%)", 0.0),
                "收盤價": info.get("收盤價", 0.0),
                "漲跌幅(%)": info.get("漲跌幅(%)", 0.0),
                "最後更新日": info.get("最後更新日", ""),
            })
        df_track = pd.DataFrame(track_rows)

        ed_track = st.data_editor(
            df_track,
            use_container_width=True,
            hide_index=True,
            disabled=[c for c in df_track.columns if c not in ["族群"]],
            key="ed_buy_track_list",
        )
        if st.button("💾 儲存建議買進名單族群修改", key="btn_save_buy_track"):
            update_map_from_editor(ed_track)
    else:
        st.info("目前沒有同時符合「建議買進」且「雙法人皆買超」條件的股票。")


with tab1:
    st.markdown("### 🤝 雙法人共同擴散（依建議買進清單篩選）")
    st.info(
        "此分頁的個股明細已直接連動並過濾『建議買進名單』中的股票；"
        "請在下方勾選您想檢視的族群，即可快速過濾對應的建議買進個股！"
    )

    track_data = st.session_state.get("buy_track_list", {})
    if track_data:
        track_codes = list(track_data.keys())

        buy_df_list = []
        for c in track_codes:
            matched_row = None
            for df_source in [df_fii, df_sitc]:
                if not df_source.empty:
                    sub = df_source[df_source["代號"].astype(str) == str(c)]
                    if not sub.empty:
                        matched_row = sub.iloc[0].copy()
                        break
            if matched_row is not None:
                buy_df_list.append(matched_row)

        if buy_df_list:
            buy_df = pd.DataFrame(buy_df_list).drop_duplicates(subset=["代號"])

            group_counts = buy_df["族群"].value_counts().reset_index()
            group_counts.columns = ["族群", "建議買進個股數"]
            group_counts.insert(0, "選取", False)

            edited_group_counts = st.data_editor(
                group_counts,
                use_container_width=True,
                hide_index=True,
                disabled=[c for c in group_counts.columns if c != "選取"],
                key="ed_buy_group_selection",
            )

            selected_groups = edited_group_counts[edited_group_counts["選取"].astype(bool)]["族群"].tolist()

            st.markdown("---")
            st.markdown("#### 🎯 建議買進清單中的族群個股明細")

            if selected_groups:
                filtered_buy_stocks = buy_df[buy_df["族群"].isin(selected_groups)].sort_values(by="雙法人合佔比(%)", ascending=False)
                if not filtered_buy_stocks.empty:
                    st.success(f"目前顯示已勾選族群：`{', '.join(selected_groups)}` 的建議買進個股")
                    st.dataframe(filtered_buy_stocks, use_container_width=True, hide_index=True)
                else:
                    st.info("所選族群中目前沒有符合條件的建議買進個股。")
            else:
                st.caption("👆 請在上方勾選您想檢視的族群，即可在此處展開對應的建議買進個股清單。")
        else:
            st.info("目前『建議買進名單』中沒有可用的詳細市場數據。")
    else:
        st.info("目前『建議買進名單』中沒有任何股票。")


with tab2:
    st.markdown("### 🔥 雙法人共識")
    st.info(
        "外資與投信各自獨立計算族群擴散；本頁只在最後觀察兩法人共同正向的個股，"
        "避免單一法人剛開始擴散時被另一法人尚未進場而過早排除。"
    )

    if not df_consensus.empty:
        ed_consensus = st.data_editor(
            df_consensus,
            use_container_width=True,
            hide_index=True,
            disabled=[c for c in df_consensus.columns if c not in ["族群"]],
            key="ed_consensus_top100",
        )

        if st.button("💾 儲存雙法人共識族群修改", key="btn_save_consensus"):
            update_map_from_editor(ed_consensus)
    else:
        st.info("目前無符合條件的雙法人共識個股。")


with tab3:
    st.markdown("### 🌍 外資族群雷達")
    st.caption("資料來源：外資買超 TOP 100；只把外本比 > 0 的股票視為正向籌碼。")

    if not grp_fii.empty:
        st.dataframe(grp_fii, use_container_width=True, hide_index=True)

        st.markdown("#### 外資族群正向個股")
        positive_fii = df_fii[df_fii["外本比(%)"] > 0].copy()

        if not positive_fii.empty:
            ed_fii_positive = st.data_editor(
                positive_fii,
                use_container_width=True,
                hide_index=True,
                disabled=[c for c in positive_fii.columns if c not in ["族群"]],
                key="ed_fii_positive",
            )

            if st.button("💾 儲存外資族群修改", key="btn_save_fii"):
                update_map_from_editor(ed_fii_positive)
        else:
            st.info("目前外資 TOP 100 中沒有外本比 > 0 的資料。")
    else:
        st.info("目前無外資族群資料。")


with tab4:
    st.markdown("### 🏛️ 投信族群雷達")
    st.caption("資料來源：投信買超 TOP 100；只把投本比 > 0 的股票視為正向籌碼。")

    if not grp_sitc.empty:
        st.dataframe(grp_sitc, use_container_width=True, hide_index=True)

        st.markdown("#### 投信族群正向個股")
        positive_sitc = df_sitc[df_sitc["投本比(%)"] > 0].copy()

        if not positive_sitc.empty:
            ed_sitc_positive = st.data_editor(
                positive_sitc,
                use_container_width=True,
                hide_index=True,
                disabled=[c for c in positive_sitc.columns if c not in ["族群"]],
                key="ed_sitc_positive",
            )

            if st.button("💾 儲存投信族群修改", key="btn_save_sitc"):
                update_map_from_editor(ed_sitc_positive)
        else:
            st.info("目前投信 TOP 100 中沒有投本比 > 0 的資料。")
    else:
        st.info("目前無投信族群資料。")


with tab5:
    st.markdown("### 💰 成交值 TOP 100")
    st.caption("成交值不直接決定法人籌碼強度；在族群雷達中作為『市場注意力』的獨立確認因子。")

    if not df_amt.empty:
        ed_amt = st.data_editor(
            df_amt,
            use_container_width=True,
            hide_index=True,
            disabled=[c for c in df_amt.columns if c not in ["族群"]],
            key="ed_amt_top100",
        )

        if st.button("💾 儲存成交值族群修改", key="btn_save_amt"):
            update_map_from_editor(ed_amt)
    else:
        st.info("目前無符合條件的成交值資料。")


with tab6:
    st.markdown("### 📋 法人個股 TOP 100")

    st.markdown("#### 🌍 外資買超 TOP 100")
    if not df_fii.empty:
        ed_fii = st.data_editor(
            df_fii,
            use_container_width=True,
            hide_index=True,
            disabled=[c for c in df_fii.columns if c not in ["族群"]],
            key="ed_fii_top100",
        )
        if st.button("💾 儲存外資個股族群修改", key="btn_save_fii_top100"):
            update_map_from_editor(ed_fii)
    else:
        st.info("目前無符合條件的外資買超資料。")

    st.markdown("#### 🏛️ 投信買超 TOP 100")
    if not df_sitc.empty:
        ed_sitc = st.data_editor(
            df_sitc,
            use_container_width=True,
            hide_index=True,
            disabled=[c for c in df_sitc.columns if c not in ["族群"]],
            key="ed_sitc_top100",
        )
        if st.button("💾 儲存投信個股族群修改", key="btn_save_sitc_top100"):
            update_map_from_editor(ed_sitc)
    else:
        st.info("目前無符合條件的投信買超資料。")