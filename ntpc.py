"""
新北市政府資料開放平臺 YouBike 即時資料層：寫法仿照 tdx.py，兩個檔案可以對照著看。

- 公開 API，不用金鑰，不扣 TDX 點數。
- 和 tdx.py 一樣：TDX_MODE 不是 live 時只讀 data/snapshot/ntpc_NewTaipei.csv，不呼叫 API。
- 快取是全站共用的（模組層級），3 分鐘內只呼叫一次；失敗時保留最後一次成功的資料。
- 整理後的欄位和 tdx.取得即時資料() 的表一樣，所以 app.py 的地圖、圖表都不用改。

資料授權：政府資料開放授權條款－第 1 版。
"""

import io
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import requests

import tdx  # 重用 tdx.py 的時區、即時模式設定、狀態判斷與錯誤說明

API_URL = "https://data.ntpc.gov.tw/api/datasets/010e5b15-3823-4b20-b401-b1cf000550c5/csv"
每次筆數 = 3000  # 新北市約 1,600 站，一次抓 3,000 筆就能全部拿到，不用分頁
快照檔案 = Path(__file__).parent / "data" / "snapshot" / "ntpc_NewTaipei.csv"
來源網頁 = "https://data.ntpc.gov.tw/datasets/010e5b15-3823-4b20-b401-b1cf000550c5"

快取分鐘 = 3  # 和 TDX 一樣 3 分鐘；新北的 API 不扣點，但也不要呼叫得太頻繁
必要欄位 = ["sno", "sna", "tot_quantity", "sbi_quantity", "bemp", "act", "mday", "lat", "lng"]

_快取 = {}  # 站點表、抓取時間、錯誤訊息……全站共用一份
_鎖 = threading.Lock()  # 同一時間只讓一個使用者去更新快取
呼叫紀錄 = []  # 這次啟動後的每一次 API 呼叫（時間、狀態碼、KB），印在 Logs 方便核對


def _讀CSV(來源):
    """讀 CSV：sno、act 這類代碼欄位指定為字串，避免被轉成數字。"""
    表 = pd.read_csv(來源, dtype={"sno": str, "act": str})
    缺少 = [欄位 for 欄位 in 必要欄位 if 欄位 not in 表.columns]
    if 缺少:
        raise ValueError(f"新北資料缺少欄位：{'、'.join(缺少)}")
    return 表


def _呼叫():
    """呼叫一次新北市的 API，回傳原始的 DataFrame。失敗時丟出例外。"""
    r = requests.get(
        API_URL,
        params={"page": 0, "size": 每次筆數},
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=30,
    )
    紀錄 = {
        "時間": datetime.now(tdx.TW).strftime("%m-%d %H:%M:%S"),
        "狀態碼": r.status_code,
        "KB": round(len(r.content) / 1024, 1),
    }
    呼叫紀錄.append(紀錄)
    print("新北 API 呼叫", 紀錄, flush=True)
    r.raise_for_status()
    表 = _讀CSV(io.StringIO(r.text))
    if len(表) >= 每次筆數:
        print(f"注意：新北資料剛好 {len(表)} 筆，可能還有下一頁沒抓到", flush=True)
    return 表


def _讀快照():
    """開發模式：讀 data/snapshot/ntpc_NewTaipei.csv（和 API 回傳的 CSV 格式一樣）。"""
    if not 快照檔案.exists():
        raise FileNotFoundError(f"找不到新北市快照：{快照檔案}，請把新北 API 下載的 CSV 放到這裡")
    return _讀CSV(快照檔案)


def _整理(原始):
    """新北的欄位 → 和 TDX 相同的欄位。回傳（整理好的表, 沒有座標的站數）。

    - StationUID：TDX 的代碼是 "NWT" + 新北的 sno（已用快照核對過，1,622 站全部對得到）。
    - 可借車 sbi_quantity、可還空位 bemp、營運狀態 act（1 營運中、0 停止）、車柱數 tot_quantity。
    - 資料時間 mday：格式是 20261207T100404，臺灣時間。
    """
    表 = pd.DataFrame(
        {
            "StationUID": "NWT" + 原始["sno"],
            "站名": 原始["sna"].str.removeprefix("YouBike2.0_"),
            "經度": pd.to_numeric(原始["lng"], errors="coerce"),
            "緯度": pd.to_numeric(原始["lat"], errors="coerce"),
            "車柱數": pd.to_numeric(原始["tot_quantity"], errors="coerce").astype("Int64"),
            "ServiceStatus": pd.to_numeric(原始["act"], errors="coerce").astype("Int64"),
            "可借車": pd.to_numeric(原始["sbi_quantity"], errors="coerce").astype("Int64"),
            "可還空位": pd.to_numeric(原始["bemp"], errors="coerce").astype("Int64"),
            "UpdateTime": pd.to_datetime(原始["mday"], format="%Y%m%dT%H%M%S", errors="coerce"),
        }
    )
    表["UpdateTime"] = 表["UpdateTime"].dt.tz_localize(tdx.TW)  # mday 沒有時區，標成臺灣時間
    沒有座標 = 表["經度"].isna() | 表["緯度"].isna()
    表 = 表[~沒有座標].reset_index(drop=True)
    表["狀態"] = tdx.判斷狀態(表)
    return 表, int(沒有座標.sum())


def _錯誤說明(e):
    """把例外轉成使用者看得懂的原因（新北的 API 不用金鑰，所以不會有金鑰錯誤）。"""
    if isinstance(e, (ValueError, FileNotFoundError)):
        return str(e)
    if isinstance(e, requests.HTTPError):
        return f"HTTP {e.response.status_code}"
    if isinstance(e, requests.Timeout):
        return "連線逾時"
    if isinstance(e, requests.ConnectionError):
        return "連不上新北市資料開放平臺"
    return type(e).__name__


def _更新(現在):
    """到了下次更新時間才呼叫 API。成功就換掉舊資料；失敗就保留上一次成功的資料，並記下錯誤。"""
    if 現在 < _快取.get("下次更新", 現在):
        return
    try:
        _快取["表"], _快取["沒有座標"] = _整理(_呼叫())
        _快取["抓取時間"] = 現在
        _快取["錯誤"] = None
        _快取["下次更新"] = 現在 + timedelta(minutes=快取分鐘)
    except Exception as e:
        _快取["錯誤"] = f"{現在:%H:%M} 新北資料更新失敗：{_錯誤說明(e)}"
        _快取["下次更新"] = 現在 + timedelta(minutes=tdx.失敗後等幾分鐘)
        print(_快取["錯誤"], repr(e), flush=True)
        if "表" not in _快取:  # 剛啟動就失敗，手上沒有任何資料：先顯示快照
            _快取["表"], _快取["沒有座標"] = _整理(_讀快照())
            _快取["抓取時間"] = None


def 取得即時資料():
    """回傳一個 dict，鍵值和 tdx.取得即時資料() 一樣。快取還沒過期就直接回傳，不會呼叫 API。"""
    with _鎖:
        現在 = datetime.now(tdx.TW)
        if tdx.即時模式:
            _更新(現在)
        elif "表" not in _快取:  # 開發模式：只讀一次快照，之後都用記憶體裡的
            _快取["表"], _快取["沒有座標"] = _整理(_讀快照())
            _快取["抓取時間"] = None
            _快取["錯誤"] = None
        表 = _快取["表"]
        錯誤 = _快取.get("錯誤")
        抓取時間 = _快取.get("抓取時間")
        下次更新 = _快取.get("下次更新") if tdx.即時模式 else None
        沒有座標 = _快取["沒有座標"]

    return {
        "表": 表,
        "資料時間": 表["UpdateTime"].max(),  # 新北平臺的更新時間（不是我們抓取的時間）
        "抓取時間": 抓取時間,  # None 表示目前顯示的是快照
        "下次更新": 下次更新,
        "錯誤": 錯誤,
        "沒有座標": 沒有座標,
        "呼叫次數": len(呼叫紀錄),
    }
