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
        "