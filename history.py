"""歷史資料層：用 DuckDB 查 data/history/ 裡的 Parquet 快照（W10 收集的 14 次快照）。

- 不呼叫 TDX，不扣點。資料放在 repo 裡，跟著 Docker 映像一起部署：
  Render 重啟、休眠後，執行時寫入的檔案會消失，但映像裡的檔案還在。
- 不載入 spatial 擴充功能：「每個站在哪一區」已經在 W13 notebook 用 ST_Within 算好，
  存成 站點鄉鎮_縣市.parquet。App 只做查詢，空間運算留在 notebook。
- 使用者選的值一律用 ? 傳進 SQL（參數化查詢），不接進 SQL 字串。
- 建完表就關掉讀檔與連網：之後的查詢就算被 SQL 注入，也讀不到伺服器上的檔案。

換縣市時，改下面的「縣市」，並把 data/history/ 換成自己縣市的檔案。
"""

from pathlib import Path

import duckdb

縣市 = "NewTaipei"
歷史資料夾 = Path(__file__).parent / "data" / "history"
快照檔 = (歷史資料夾 / "availability" / f"{縣市}_*.parquet").as_posix()  # * 萬用字元：14 個檔一次讀
站點鄉鎮檔 = (歷史資料夾 / f"站點鄉鎮_{縣市}.parquet").as_posix()

# 伺服器啟動時建一次，所有使用者共用（和 tdx.py 的快取一樣放在模組層級）
_con = duckdb.connect()  # 記憶體中的資料庫
_con.sql(f"""
CREATE TABLE 歷史 AS
SELECT timezone('Asia/Taipei', k.抓取時間)            AS 抓取時間,  -- 轉成臺灣時間：Render 的時鐘是 UTC
       k.StationUID,
       replace(n.站點名稱, 'YouBike2.0_', '')          AS 站名,
       n.鄉鎮市區,
       coalesce(k.AvailableRentBikes, 0) = 0          AS 空車       -- 和 W12 一樣：Moovo 可借車為 0 時沒有這個欄位
FROM read_parquet('{快照檔}') k
JOIN read_parquet('{站點鄉鎮檔}') n ON k.StationUID = n.StationUID
WHERE k.ServiceStatus = 1                                        -- 只看正常營運的站
""")
# 表建好了，關掉讀檔與連網。之後的查詢就算被 SQL 注入，也讀不到伺服器上的檔案
# （例如環境變數裡的 TDX 金鑰）。要讀新的檔案，寫在這一行之前。
_con.execute("SET enable_external_access = false")


def _查詢(sql, 參數=None):
    """執行一段 SQL，回傳 pandas DataFrame。

    同一個連線不能同時給好幾個使用者用，所以每次查詢開一個自己的 cursor，查完就關。
    """
    with _con.cursor() as cur:
        return cur.execute(sql, 參數 or []).df()


def 資料概況():
    """快照數、第一次與最後一次的時間、列數：畫面上要告訴使用者這是哪一段時間的資料。"""
    表 = _查詢("""
        SELECT count(DISTINCT 抓取時間) AS 快照數, min(抓取時間) AS 開始, max(抓取時間) AS 結束, count(*) AS 列數
        FROM 歷史
    """)
    return 表.iloc[0].to_dict()


def 鄉鎮清單():
    """有資料的鄉鎮市區，站數多的排前面。沒有使用者輸入，不需要參數。"""
    表 = _查詢("SELECT 鄉鎮市區 FROM 歷史 GROUP BY 鄉鎮市區 ORDER BY count(DISTINCT StationUID) DESC, 鄉鎮市區")
    return 表["鄉鎮市區"].tolist()


def 各區排行(最少站數):
    """各鄉鎮市區不分小時的空車比例，由高到低。最少站數由使用者選，用 ? 傳。"""
    return _查詢(
        """
        SELECT 鄉鎮市區,
               count(DISTINCT StationUID)              AS 站數,
               count(*)                                AS 站次,
               count(*) FILTER (WHERE 空車)            AS 空車站次,
               round(空車站次 / 站次, 3)                AS 空車比例
        FROM 歷史
        GROUP BY 鄉鎮市區
        HAVING count(DISTINCT StationUID) >= ?
        ORDER BY 空車比例 DESC
        """,
        [最少站數],
    )


def 鄉鎮小時(鄉鎮):
    """一個鄉鎮市區各小時的空車比例，並列出全縣市的比例對照。鄉鎮由使用者選，用 ? 傳。"""
    return _查詢(
        """
        WITH 全縣市 AS (
            SELECT hour(抓取時間) AS 小時, round(count(*) FILTER (WHERE 空車) / count(*), 3) AS 全縣市比例
            FROM 歷史
            GROUP BY ALL
        )
        SELECT hour(h.抓取時間)                         AS 小時,
               count(DISTINCT h.抓取時間)               AS 快照數,
               count(*)                                AS 站次,
               count(*) FILTER (WHERE h.空車)          AS 空車站次,
               round(空車站次 / 站次, 3)                AS 空車比例,
               any_value(a.全縣市比例)                  AS 全縣市比例
        FROM 歷史 h
        JOIN 全縣市 a ON hour(h.抓取時間) = a.小時
        WHERE h.鄉鎮市區 = ?
        GROUP BY ALL
        ORDER BY 小時
        """,
        [鄉鎮],
    )


def 鄉鎮站點(鄉鎮, 幾站=10):
    """一個鄉鎮市區裡，最常空車的站。鄉鎮與站數都用 ? 傳。"""
    return _查詢(
        """
        SELECT 站名,
               count(*)                        AS 營運次數,
               count(*) FILTER (WHERE 空車)    AS 空車次數
        FROM 歷史
        WHERE 鄉鎮市區 = ?
        GROUP BY ALL
        HAVING 空車次數 > 0
        ORDER BY 空車次數 DESC, 站名
        LIMIT ?
        """,
        [鄉鎮, 幾站],
    )
