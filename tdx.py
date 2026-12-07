"""
TDX 資料層：token 快取、全站共用的 TTL 快取、開發模式讀快照、API 失敗時保留上一次成功的資料。

這個模組在伺服器上只載入一次，所有使用者共用同一份快取：
不管有幾個人同時開著 App，同一個縣市的即時資料 3 分鐘內只會呼叫 TDX 一次。

環境變數：
- TDX_MODE：設為 live 才會呼叫 TDX；沒設（或設成其他值）就是開發模式，讀 data/snapshot/ 的快照。
- TDX_CLIENT_ID、TDX_CLIENT_SECRET：TDX 會員中心的金鑰。只放在 Codespaces secrets 或 Render 的 Environment Variables。
"""

import gzip
import json
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests

TW = ZoneInfo("Asia/Taipei")
AUTH_URL = "https://tdx.transportdata.tw/auth/realms/TDXConnect/protocol/openid-connect/token"
API_BASE = "https://tdx.transportdata.tw/api/basic/v2/Bike"
快照資料夾 = Path(__file__).parent / "data" / "snapshot"

即時模式 = os.environ.get("TDX_MODE", "").strip().lower() == "live"
快取分鐘 = 3  # 即時資料 3 分鐘內抓過就不再呼叫（TDX 每 1 分鐘更新一次；估算每月約 2.2 點，見 README 改版筆記）
站點快取小時 = 24  # 站點位置很少變動，一天抓一次就好
失敗後等幾分鐘 = 2  # 呼叫失敗後先等 2 分鐘再試，避免每個使用者都去重試、碰到每分鐘 5 次的上限

# $select：只拿 App 用得到的欄位，傳輸量比較小（臺中市即時資料 gzip 後 29.8 KB → 19.1 KB，2026-11-19 實測）
即時欄位 = "StationUID,ServiceStatus,AvailableRentBikes,AvailableReturnBikes,SrcUpdateTime,UpdateTime"
站點欄位 = "StationUID,StationID,StationName,StationPosition,BikesCapacity"

_token = {"value": None, "expires": 0.0}
_快取 = {}  # 縣市代碼 → 這個縣市的站點、即時資料、抓取時間、錯誤訊息
_鎖 = threading.Lock()  # 同一時間只讓一個使用者去更新快取，其他人等它更新完直接用
呼叫紀錄 = []  # 這次啟動後的每一次 API 呼叫（時間、種類、狀態碼、gzip KB），用來核對會員中心的使用統計


def _取得token(重新取得=False):
    """回傳 access token；還沒過期就沿用（token 效期 24 小時，TDX 要求實作 token 快取）。"""
    if not 重新取得 and _token["value"] and time.time() < _token["expires"] - 60:
        return _token["value"]
    r = requests.post(
        AUTH_URL,
        data={
            "grant_type": "client_credentials",
            "client_id": os.environ["TDX_CLIENT_ID"],
            "client_secret": os.environ["TDX_CLIENT_SECRET"],
        },
        timeout=30,
    )
    r.raise_for_status()
    資料 = r.json()
    _token["value"] = 資料["access_token"]
    _token["expires"] = time.time() + 資料["expires_in"]
    return _token["value"]


def _呼叫(種類, 縣市, 欄位):
    """呼叫一次 TDX（種類是 Station 或 Availability），回傳 list。401 時換新 token 再試一次，其他錯誤直接丟出。"""
    for 第幾次 in range(2):
        r = requests.get(
            f"{API_BASE}/{種類}/City/{縣市}",
            headers={"authorization": f"Bearer {_取得token(重新取得=第幾次 > 0)}", "Accept-Encoding": "gzip"},
            params={"$format": "JSON", "$select": 欄位},
            timeout=30,
        )
        紀錄 = {
            "時間": datetime.now(TW).strftime("%m-%d %H:%M:%S"),
            "種類": 種類,
            "縣市": 縣市,
            "狀態碼": r.status_code,
            "gzip_KB": round(int(r.headers.get("Content-Length", 0)) / 1024, 1),  # 扣點以 gzip 後的量計算
        }
        呼叫紀錄.append(紀錄)
        print("TDX 呼叫", 紀錄, flush=True)  # 印在終端機與 Render 的 Logs，方便核對次數
        if r.status_code == 401 and 第幾次 == 0:
            continue  # token 失效：換新的再試一次
        r.raise_for_status()
        return r.json()


def _讀快照(種類, 縣市):
    """開發模式：讀 data/snapshot/ 裡的原始回應（和 API 回傳的格式一樣）。"""
    檔案 = 快照資料夾 / f"{種類.lower()}_{縣市}.json.gz"
    with gzip.open(檔案, "rt", encoding="utf-8") as f:
        return json.load(f)


def _整理站點(資料):
    """站點 API 的 list → 每站一列：StationUID、站名、經度、緯度、車柱數。"""
    表 = pd.DataFrame(
        {
            "StationUID": [d["StationUID"] for d in 資料],
            "站名": [d["StationName"]["Zh_tw"].replace("YouBike2.0_", "") for d in 資料],
            "經度": [d["StationPosition"]["PositionLon"] for d in 資料],
            "緯度": [d["StationPosition"]["PositionLat"] for d in 資料],
            "車柱數": [d.get("BikesCapacity") for d in 資料],
        }
    )
    表["車柱數"] = 表["車柱數"].astype("Int64")  # 有些站沒有車柱數，用可空整數，不會變成小數
    return 表


def _整理即時(資料):
    """即時 API 的 list → 每站一列。

    彰化縣、雲林縣（Moovo）沒有 AvailableReturnBikes，可借車數為 0 的站也沒有 AvailableRentBikes，
    所以用 d.get()：缺的欄位是空值，不是 0。
    """
    表 = pd.DataFrame(
        {
            "StationUID": [d["StationUID"] for d in 資料],
            "ServiceStatus": [d.get("ServiceStatus") for d in 資料],
            "可借車": [d.get("AvailableRentBikes") for d in 資料],
            "可還空位": [d.get("AvailableReturnBikes") for d in 資料],
            "UpdateTime": [d.get("UpdateTime") for d in 資料],
        }
    )
    表[["ServiceStatus", "可借車", "可還空位"]] = 表[["ServiceStatus", "可借車", "可還空位"]].astype("Int64")
    表["UpdateTime"] = pd.to_datetime(表["UpdateTime"]).dt.tz_convert(TW)
    return 表


def 判斷狀態(表):
    """依 ServiceStatus 與車數分成四類。順序很重要：先看是否營運，再看空車，最後看滿站。"""
    狀態 = pd.Series("正常", index=表.index)
    狀態[表["可還空位"].fillna(1) == 0] = "滿站"  # 沒有可還空位資料的縣市，不會被判成滿站
    狀態[表["可借車"].fillna(0) == 0] = "空車"  # Moovo 可借車為 0 時欄位不存在，所以空值當 0
    狀態[表["ServiceStatus"].fillna(-1) != 1] = "暫停營運"  # 0 停止營運、2 暫停營運
    return 狀態


def _錯誤說明(e):
    """把例外轉成使用者看得懂的原因。"""
    if isinstance(e, requests.HTTPError):
        狀態碼 = e.response.status_code
        # 取 token 就失敗（金鑰錯誤時 TDX 回 400，不是 401），要講清楚是金鑰的問題
        if str(e.response.url).startswith(AUTH_URL):
            return f"取得 token 失敗：HTTP {狀態碼}（金鑰錯誤，請檢查 TDX_CLIENT_ID、TDX_CLIENT_SECRET）"
        return {401: "HTTP 401（金鑰錯誤或 token 失效）", 429: "HTTP 429（呼叫太頻繁）"}.get(狀態碼, f"HTTP {狀態碼}")
    if isinstance(e, requests.Timeout):
        return "連線逾時"
    if isinstance(e, requests.ConnectionError):
        return "連不上 TDX"
    if isinstance(e, KeyError):
        return f"沒有設定環境變數 {e.args[0]}"
    return type(e).__name__


def _更新站點(快取, 縣市, 現在):
    """站點資料超過 24 小時才重抓；抓不到就沿用舊的，連舊的都沒有就讀快照。"""
    if "站點" in 快取 and 現在 - 快取["站點時間"] < timedelta(hours=站點快取小時):
        return
    try:
        快取["站點"] = _整理站點(_呼叫("Station", 縣市, 站點欄位))
    except Exception as e:
        print("站點資料取得失敗：", repr(e), flush=True)
        if "站點" in 快取:
            return
        快取["站點"] = _整理站點(_讀快照("Station", 縣市))
    快取["站點時間"] = 現在


def _更新即時(快取, 縣市, 現在):
    """到了下次更新時間才呼叫 API。成功就換掉舊資料；失敗就保留上一次成功的資料，並記下錯誤。"""
    if 現在 < 快取.get("下次更新", 現在):
        return
    try:
        快取["即時"] = _整理即時(_呼叫("Availability", 縣市, 即時欄位))
        快取["抓取時間"] = 現在
        快取["錯誤"] = None
        快取["下次更新"] = 現在 + timedelta(minutes=快取分鐘)
    except Exception as e:
        快取["錯誤"] = f"{現在:%H:%M} 更新失敗：{_錯誤說明(e)}"
        快取["下次更新"] = 現在 + timedelta(minutes=失敗後等幾分鐘)
        print(快取["錯誤"], repr(e), flush=True)  # 完整的錯誤只印在 Logs，畫面上顯示看得懂的原因
        if "即時" not in 快取:  # 剛啟動就失敗，手上沒有任何資料：先顯示快照，並清楚標示
            快取["即時"] = _整理即時(_讀快照("Availability", 縣市))
            快取["抓取時間"] = None


def 取得即時資料(縣市):
    """回傳一個 dict：合併好的站點表與資料時間等資訊。快取還沒過期就直接回傳，不會呼叫 API。"""
    with _鎖:
        快取 = _快取.setdefault(縣市, {})
        現在 = datetime.now(TW)
        if 即時模式:
            _更新站點(快取, 縣市, 現在)
            _更新即時(快取, 縣市, 現在)
        elif "即時" not in 快取:  # 開發模式：只讀一次快照，之後都用記憶體裡的
            快取["站點"] = _整理站點(_讀快照("Station", 縣市))
            快取["即時"] = _整理即時(_讀快照("Availability", 縣市))
            快取["抓取時間"] = None
            快取["錯誤"] = None
        即時, 站點 = 快取["即時"], 快取["站點"]
        錯誤 = 快取.get("錯誤")
        抓取時間 = 快取.get("抓取時間")
        下次更新 = 快取.get("下次更新") if 即時模式 else None

    表 = 即時.merge(站點, on="StationUID", how="left", indicator=True)
    沒有座標 = int((表["_merge"] == "left_only").sum())  # 即時資料有、站點資料沒有：新設站或代碼不一致
    表 = 表[表["_merge"] == "both"].drop(columns="_merge").reset_index(drop=True)
    表["狀態"] = 判斷狀態(表)
    return {
        "表": 表,
        "資料時間": 即時["UpdateTime"].max(),  # TDX 平臺的更新時間（不是我們抓取的時間）
        "抓取時間": 抓取時間,  # None 表示目前顯示的是快照
        "下次更新": 下次更新,
        "錯誤": 錯誤,
        "沒有座標": 沒有座標,
        "呼叫次數": len(呼叫紀錄),
    }
