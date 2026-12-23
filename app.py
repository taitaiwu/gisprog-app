"""
新北 YouBike 站點狀態：115-1 地理資訊系統運用程式的 App。

資料來源有兩個，使用者可以在畫面上選：
- TDX（交通部運輸資料流通服務平臺），透過 tdx.py 取得，會扣會員點數。
- 新北市政府資料開放平臺，透過 ntpc.py 取得，不用金鑰、不扣點。
選 TDX 但 TDX 失敗時，會自動改用新北市的資料；選新北市但新北失敗時，不會改抓 TDX（保護 TDX 額度）。

- 沒有設定環境變數 TDX_MODE（開發時）：兩個來源都讀 data/snapshot/ 的快照，不會呼叫 API。
- TDX_MODE=live（部署時）：呼叫 API，全站共用快取，3 分鐘內只呼叫一次。

執行方式：
1. Linux    ：在終端機輸入 solara run app.py --no-open
2. Windows  ：在終端機輸入 py -m solara run app.py --no-open
   （不要用 python：這台電腦的 python 會連到 Anaconda，套件版本不對，圖表會畫不出來）
"""

import html
from datetime import datetime
from pathlib import Path

import geopandas as gpd
import ipyleaflet
import ipywidgets
import ipyvue
import leafmap
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import solara
import solara.server.settings
import traitlets

import history
import ntpc
import tdx

# 關掉 Solara 預設固定在右下角的「This website runs on Solara」，改寫在頁尾。
solara.server.settings.theme.show_banner = False

縣市 = "NewTaipei"  # TDX 的縣市代碼
TDX來源 = "TDX（交通部）"
新北來源 = "新北市政府開放資料"
來源說明 = {
    TDX來源: "交通部運輸資料流通服務平臺（TDX）「公共自行車站點資料」與「公共自行車即時車位資料」",
    新北來源: "新北市政府資料開放平臺「YouBike 即時資料」，依政府資料開放授權條款－第 1 版使用",
}
自動檢查秒數 = 60  # 頁面開著時，每 60 秒重新讀一次伺服器上的快取（不一定會呼叫 TDX）
狀態們 = ["空車", "滿站", "正常", "暫停營運"]
未對到 = "未對到行政區"

BOUNDARY_PATH = (
    Path(__file__).parent / "data" / "鄉(鎮、市、區)界線1140318" / "TOWN_MOI_1140318.shp"
)

# 讀檔放在元件外面：App 啟動時只讀一次，切換選項時不會重新讀檔。
# 行政區界線（內政部國土測繪中心，TWD97 經緯度）。原檔是全臺灣，用 where 只讀新北市的 29 區。
行政區界 = gpd.read_file(BOUNDARY_PATH, where="COUNTYNAME = '新北市'")

# 歷史資料：history.py 在伺服器啟動時已經把 Parquet 快照讀進 DuckDB。
# 資料概況與鄉鎮清單不會隨使用者操作改變，啟動時查一次就好。
即時頁名稱 = "即時狀態"
歷史頁名稱 = "歷史資料"
頁面們 = [即時頁名稱, 歷史頁名稱]  # 「頁面」選單的選項
歷史概況 = history.資料概況()
歷史鄉鎮們 = history.鄉鎮清單()  # 站數多的排前面


# ---------- 資料處理 ----------
def 加上行政區(表):
    """TDX 的資料沒有行政區欄位：用經緯度做空間連結（點落在哪個行政區的面裡）。

    每次讀資料都重新連結，所以新設的站只要站點資料有座標，也對得到行政區。
    落在界線外（例如海邊、界線上）的站，行政區填「未對到行政區」。
    """
    點 = gpd.points_from_xy(表["經度"], 表["緯度"])
    站點 = gpd.GeoDataFrame(表[["StationUID"]], geometry=點, crs="EPSG:4326")  # TDX 座標是 WGS84
    站點 = 站點.to_crs(行政區界.crs)  # 轉成和界線相同的座標系統，兩邊才能比對
    結果 = gpd.sjoin(站點, 行政區界[["TOWNNAME", "geometry"]], predicate="within", how="left")
    結果 = 結果[~結果.index.duplicated()]  # 萬一一個點同時落在兩個面裡，只留第一個
    表 = 表.copy()
    表["行政區"] = 結果["TOWNNAME"].fillna(未對到)
    return 表


def 改用新北備援():
    """TDX 失敗時改抓新北市的資料。新北也失敗（或從來沒成功過）就回傳 None，維持 TDX 原本的處理。"""
    try:
        備援 = ntpc.取得即時資料()
    except Exception as e:  # 例如新北的快照檔不存在：不能讓備援把整個頁面弄壞
        print("新北備援失敗：", repr(e), flush=True)
        return None
    if 備援["錯誤"] or 備援["抓取時間"] is None:
        return None
    return 備援


def 讀取資料(來源):
    """依使用者選的來源讀一次資料（快取沒過期就不會呼叫 API），並加上行政區與這次檢查的時間。

    - 選新北市：只讀 ntpc.py，絕對不呼叫 TDX（不扣點）。
    - 選 TDX：讀 tdx.py；TDX 失敗時，改用新北市的資料（只在 live 模式，開發時不呼叫 API）。
    """
    if 來源 == 新北來源:
        結果 = ntpc.取得即時資料()
        結果["備援原因"] = None
    else:
        結果 = tdx.取得即時資料(縣市)
        結果["備援原因"] = None
        結果["來源名稱"] = TDX來源
        if 結果["錯誤"] and tdx.即時模式:
            備援 = 改用新北備援()
            if 備援 is None:
                結果["錯誤"] += "（新北市開放資料也讀不到）"
            else:
                備援["備援原因"] = 結果["錯誤"]
                備援["TDX下次重試"] = 結果["下次更新"]
                結果 = 備援
    if 結果["備援原因"] or 來源 == 新北來源:
        結果["來源名稱"] = 新北來源
    結果["表"] = 加上行政區(結果["表"])
    結果["檢查時間"] = datetime.now(tdx.TW)
    結果["TDX呼叫次數"] = len(tdx.呼叫紀錄)
    結果["新北呼叫次數"] = len(ntpc.呼叫紀錄)
    return 結果


def 狀態統計(表):
    """計算一群站的各狀態站數。比例的分母是營運中的站（不含暫停營運）。"""
    次數 = 表["狀態"].value_counts()
    統計 = {狀態: int(次數.get(狀態, 0)) for 狀態 in 狀態們}
    統計["站數"] = len(表)
    統計["營運中"] = 統計["站數"] - 統計["暫停營運"]
    return 統計


def 各區狀態統計(表):
    """每個行政區一列：站數、營運中、空車、滿站、暫停營運、空車比例，依空車比例由高到低排。

    對不到行政區的站不列入（只有一兩站，放進來會變成比例 0% 或 100% 的怪長條）。
    """
    有行政區 = 表[表["行政區"] != 未對到]
    統計 = pd.crosstab(有行政區["行政區"], 有行政區["狀態"])
    for 狀態 in 狀態們:
        if 狀態 not in 統計.columns:
            統計[狀態] = 0  # 某個狀態全市都沒有時，crosstab 不會有這一欄
    統計["站數"] = 統計[狀態們].sum(axis=1)
    統計["營運中"] = 統計["站數"] - 統計["暫停營運"]
    統計["空車比例"] = (統計["空車"] / 統計["營運中"]).round(3)  # 營運中為 0 時是空值
    統計 = 統計[["站數", "營運中", "空車", "滿站", "暫停營運", "空車比例"]]
    統計.columns.name = None  # 拿掉 crosstab 留下的欄名標題「狀態」
    return 統計.sort_values("空車比例", ascending=False).reset_index()


def 各區表格(表):
    """把各區統計表整理成給人看的樣子：比例改成百分比文字、編號從 1 開始。"""
    表 = 表.copy()
    表["空車比例"] = 表["空車比例"].map(lambda 值: "—" if pd.isna(值) else f"{值:.1%}")
    表.index = range(1, len(表) + 1)  # 編號從 1 開始，剛好是排名
    return 表


def 某區各站(表, 區名):
    """取出某個行政區每個站的車輛數，依可借車由少到多排。"""
    站表 = 表[表["行政區"] == 區名]
    站表 = 站表[["StationUID", "站名", "狀態", "可借車", "可還空位", "車柱數"]]
    站表 = 站表.sort_values(["可借車", "可還空位"], ascending=[True, False])
    站表 = 站表.reset_index(drop=True)
    站表.index = 站表.index + 1  # 編號從 1 開始
    return 站表


def 資料狀態(結果):
    """畫面上這份資料是「即時」、「快照」、「更新失敗，顯示舊資料」，還是 TDX 失敗後的新北備援。"""
    if 結果["備援原因"]:
        return "TDX 失敗，改用新北市開放資料"
    if 結果["抓取時間"] is None:
        return "快照"
    if 結果["錯誤"]:
        return "更新失敗，顯示舊資料"
    return "即時"


def 加上狀態標示(標題, 結果):
    """不是即時資料時，在標題後面標出資料狀態；往下捲看不到提醒框時，也不會誤認。"""
    狀態 = 資料狀態(結果)
    if 狀態 == "即時":
        return 標題
    return f"{標題}（{狀態}）"


def 時間文字(時間):
    """把時間轉成「2026-11-10 07:59:56」；沒有時間時回傳「—」。"""
    if 時間 is None or pd.isna(時間):
        return "—"
    return 時間.strftime("%Y-%m-%d %H:%M:%S")


# ---------- 自動更新：跟著使用者的頁面走 ----------
def use_定時檢查(秒數):
    """頁面開著時，每隔「秒數」回傳一個新的數字，讓元件重新讀一次資料。

    這不是背景輪詢：
    - 只有這個頁面顯示在畫面上時才會計時；頁面關掉（元件卸載）時，solara 會通知執行緒停止。
    - 每次到時間，只是重新讀 tdx.py 裡全站共用的快取；快取還沒過期就不會呼叫 TDX。
    """
    次數, 設定次數 = solara.use_state(0)

    def 等一下(停止事件):
        # 等待期間頁面關掉，wait 會立刻回傳 True，就不再更新
        if not 停止事件.wait(秒數):
            設定次數(次數 + 1)

    # 次數一變，就重新開始等下一輪（一次只等一輪，不是無限迴圈）
    solara.use_thread(等一下, dependencies=[次數])
    return 次數


# reactive：值改變時，用到它的元件會自動重新執行。
行政區 = solara.reactive("全部")
資料來源 = solara.reactive(TDX來源)  # 每位使用者各自選；快取還是全站共用
選取站點 = solara.reactive(None)
目前頁面 = solara.reactive(即時頁名稱)
歷史鄉鎮 = solara.reactive(歷史鄉鎮們[0] if 歷史鄉鎮們 else None)


# ---------- 畫面樣式 ----------
# 配色集中放在這裡，要換顏色只改這幾行。
# 站點狀態用 Okabe-Ito 色盲友善色盤，並搭配不同形狀、大小與文字，不靠顏色也分得出來。
狀態樣式 = {
    "空車": {"顏色": "#D55E00", "形狀": "方形", "大小": 18, "文字": "空", "字色": "#ffffff"},
    "滿站": {"顏色": "#CC79A7", "形狀": "菱形", "大小": 18, "文字": "滿", "字色": "#111827"},
    "暫停營運": {"顏色": "#E5E7EB", "形狀": "虛線圓", "大小": 16, "文字": "停", "字色": "#374151"},
    "正常": {"顏色": "#0072B2", "形狀": "圓形", "大小": 12, "文字": "", "字色": "#ffffff"},
}
主色 = "#0072B2"  # 藍：一般長條（和「正常」同色）
強調色 = "#E69F00"  # 橘：選取的行政區
灰色 = "#d1d5db"  # 灰：沒選取的行政區
空位色 = "#e5e7eb"  # 淺灰：可還空位
選取框色 = "#FACC15"  # 黃：表格中選取的站

# 頁面的 CSS：像 Bootstrap 的 card 一樣，每一塊內容放在一個白色「容器」裡。
頁面樣式 = """
.v-application { background: #f3f4f6 !important; }
/* 欄位裡的內容（表格、圖）不能把欄位撐寬，否則手機上整頁會超出螢幕 */
.v-application, .v-application__wrap, .整頁, .整頁 .v-sheet, .整頁 [class*="v-col"] {
    min-width: 0 !important; }
.容器 .js-plotly-plot, .容器 .plot-container { max-width: 100%; }
.地圖容器 .jupyter-widgets, .地圖容器 .leaflet-container { max-width: 100%; min-width: 0; }
/* 地圖外層的輸出區會比容器寬幾 px，出現多餘的水平捲軸；地圖本身不會超出，所以直接藏起來 */
.地圖容器 .jp-OutputArea-output { overflow-x: hidden !important; }
.整頁 { max-width: 1280px; width: 100%; align-self: center; margin: 0 auto; padding: 24px 16px; }
.容器 { background: white; border: 1px solid #e5e7eb; border-radius: 10px;
        padding: 20px 24px; }
.標題容器 { background: #1e3a8a; border: none; color: white; }
.大標題 { font-size: 28px; font-weight: 700; }
.副標題 { font-size: 15px; opacity: .85; }
.容器標題 { font-size: 18px; font-weight: 700; color: #111827; }
.說明文字 { color: #6b7280; font-size: 13px; }
.solara-data-table table { width: 100% !important; }  /* 表格和容器同寬（要蓋過 Solara 預設樣式） */
.圖說明 { min-height: 40px; }  /* 並排的兩張圖，說明文字一行或兩行都佔一樣的高度，圖才會對齊 */
.頁尾 { color: #6b7280; font-size: 12px; line-height: 1.8; text-align: center; }
/* 資料時間：每一項一行，手機上也不會擠在一起 */
.時間列 { font-size: 14px; color: #111827; line-height: 1.8; }
/* 提醒框：快照資料或更新失敗時顯示，避免把舊資料當成即時資料 */
.提醒框 { background: #fef3c7; border: 1px solid #f59e0b; border-radius: 8px;
          padding: 10px 14px; color: #78350f; font-size: 14px; line-height: 1.7; }
/* 摘要指標卡片 */
.指標卡 { border: 1px solid #e5e7eb; border-radius: 8px; padding: 12px 16px; height: 100%; }
.指標名稱 { font-size: 14px; color: #374151; font-weight: 600; }
.指標數字 { font-size: 28px; font-weight: 700; color: #111827; line-height: 1.3; }
.指標比例 { font-size: 14px; color: #374151; }
/* 手機（約 390 px）：標題與內距縮小，避免擠出螢幕 */
@media (max-width: 600px) {
    .整頁 { padding: 12px 8px; }
    .容器 { padding: 14px 14px; }
    .大標題 { font-size: 22px; }
}
"""


def 站點符號(狀態, 選取=False):
    """回傳某個狀態的地圖符號（HTML）與它的大小。地圖標記和圖例共用這個函式，兩邊才會一致。"""
    樣式 = 狀態樣式[狀態]
    大小 = 樣式["大小"]
    共同 = (
        f"width:{大小}px;height:{大小}px;box-sizing:border-box;display:flex;"
        "align-items:center;justify-content:center;"
        f"font:700 11px/1 sans-serif;color:{樣式['字色']};background:{樣式['顏色']};"
    )
    if 選取:
        共同 += f"box-shadow:0 0 0 3px {選取框色},0 0 0 4px #111827;"

    if 樣式["形狀"] == "方形":
        return f'<div style="{共同}border:2px solid #fff;border-radius:2px">{樣式["文字"]}</div>', 大小
    if 樣式["形狀"] == "菱形":
        # 方塊轉 45 度變菱形，裡面的字再轉回來才會是正的
        文字 = f'<span style="transform:rotate(-45deg)">{樣式["文字"]}</span>'
        return f'<div style="{共同}border:2px solid #fff;transform:rotate(45deg)">{文字}</div>', 大小
    if 樣式["形狀"] == "虛線圓":
        return f'<div style="{共同}border:2px dashed #374151;border-radius:50%">{樣式["文字"]}</div>', 大小
    return f'<div style="{共同}border:2px solid #fff;border-radius:50%"></div>', 大小


class 圖表重新量寬度(ipyvue.VueTemplate):
    """看不見的小元件：顯示到畫面上 0.5 秒後，通知瀏覽器「視窗大小變了」。

    Plotly 圖在第一次畫的時候就決定寬度，如果那時版面還沒排好（常發生在手機上），
    圖會用預設的 700 px，超出螢幕。收到通知後，圖會依照所在的容器重新量寬度。
    """

    template = traitlets.Unicode(
        """
        <template><span></span></template>
        <script>
        module.exports = {
            mounted() {
                setTimeout(() => window.dispatchEvent(new Event("resize")), 500);
            },
        };
        </script>
        """
    ).tag(sync=True)


def 統一圖表樣式(圖, 高度):
    """所有圖表共用的外觀：白底、緊湊的邊界、隱藏圖例標題。"""
    圖.update_layout(
        template="plotly_white",
        height=高度,
        margin={"l": 10, "r": 40, "t": 10, "b": 10},
        font={"size": 13},
        legend_title_text="",
    )
    return 圖


def 各區比較圖(表, 選取區, 高度=None):
    """畫各區空車比例的橫條圖；選了某一區時，那一區用橘色標示，其他區變灰色。

    高度沒指定時，每區給 32 px；和其他圖並排時，可以指定成一樣的高度。
    """
    圖 = px.bar(
        表,
        x="空車比例",
        y="行政區",
        orientation="h",
        text="空車比例",
        labels={"行政區": "", "空車比例": "空車比例（空車站數 ÷ 營運中站數）"},
    )
    if 選取區 == "全部":
        圖.update_traces(marker_color=主色)
    else:
        # 顏色清單的順序要和「表」的列順序一致，每一列對應一根長條。
        顏色們 = [強調色 if 區 == 選取區 else 灰色 for 區 in 表["行政區"]]
        圖.update_traces(marker_color=顏色們)
    圖.update_traces(texttemplate="%{x:.1%}", textposition="outside", cliponaxis=False)
    # x 軸右邊多留 20% 空間，長條外面的百分比數字才不會被截掉。
    最大比例 = 表["空車比例"].max()
    if pd.isna(最大比例) or 最大比例 == 0:
        最大比例 = 0.1
    圖.update_layout(
        yaxis={"categoryorder": "total ascending"},
        xaxis={"tickformat": ".0%", "range": [0, 最大比例 * 1.2]},
    )
    # 每區至少給 32 px 高度，行政區名稱才不會被 Plotly 自動隔行省略。
    if 高度 is None:
        高度 = 60 + 32 * len(表)
    return 統一圖表樣式(圖, 高度)


def 單區各站圖(表, 高度):
    """畫某區可借車最少的幾個站：有顏色的是可借車（空車朱紅色），淺灰色是可還空位。

    只畫可借車的話，0 台的長條長度是 0 會看不到；疊上空位後，空車站會是一整條灰色，一眼就看得出來。
    （表要先依可借車由少到多排好）
    """
    表 = 表[::-1]  # Plotly 橫條圖由下往上畫，反過來才會讓最缺車的站在最上面
    可借車 = 表["可借車"].astype("float")  # Int64 的空值轉成 NaN，Plotly 才看得懂
    可還空位 = 表["可還空位"].astype("float")
    可借車顏色 = [狀態樣式["空車"]["顏色"] if 狀態 == "空車" else 主色 for 狀態 in 表["狀態"]]
    圖 = go.Figure()
    圖.add_bar(
        name="可借車",
        x=可借車,
        y=表["站名"],
        orientation="h",
        marker_color=可借車顏色,
        customdata=表["狀態"],
        hovertemplate="%{y}（%{customdata}）<br>可借車：%{x} 台<extra></extra>",
    )
    圖.add_bar(
        name="可還空位",
        x=可還空位,
        y=表["站名"],
        orientation="h",
        marker_color=空位色,
        hovertemplate="%{y}<br>可還空位：%{x} 個<extra></extra>",
    )
    圖.update_layout(
        barmode="stack",
        xaxis_title="車位數",
        legend={"orientation": "h", "y": 1.0, "yanchor": "bottom", "x": 0, "traceorder": "normal"},
    )
    return 統一圖表樣式(圖, 高度)


def 顯示值(值):
    """popup 裡的值：空值顯示「—」，其他轉成安全的 HTML 文字。"""
    if 值 is None or pd.isna(值) or str(值).strip() == "":
        return "—"
    return html.escape(str(值))


def 建立圖示(狀態, 選取):
    """某個狀態的地圖符號（DivIcon）。同一張地圖裡，同狀態的站共用同一個圖示，不用每站做一個。"""
    符號, 大小 = 站點符號(狀態, 選取)
    return ipyleaflet.DivIcon(
        html=符號,
        icon_size=(大小, 大小),
        icon_anchor=(大小 // 2, 大小 // 2),
        class_name="",
    )


def 站點資訊HTML(站):
    """點擊站點時，popup 裡要顯示的內容。"""
    資訊列 = [
        ("站名", 站["站名"]),
        ("行政區", 站["行政區"]),
        ("狀態", 站["狀態"]),
        ("可借車", f'{顯示值(站["可借車"])} 台'),
        ("可還空位", f'{顯示值(站["可還空位"])} 個'),
        ("車柱數", f'{顯示值(站["車柱數"])} 個'),
        ("站點代碼", 站["StationUID"]),
        ("資料時間", 時間文字(站["UpdateTime"])),
    ]
    資訊內容 = "".join(
        f"<div><strong>{html.escape(欄名)}：</strong>{顯示值(值)}</div>" for 欄名, 值 in 資訊列
    )
    return f'<div style="min-width:170px;line-height:1.7">{資訊內容}</div>'


def 建立標記(站, 圖示):
    """把一個站做成地圖標記。圖示由外面傳進來（共用），popup 也由整張地圖共用，見 建立地圖()。"""
    return ipyleaflet.Marker(
        location=(float(站["緯度"]), float(站["經度"])),
        title=f'{站["站名"]}（{站["狀態"]}）',  # 滑鼠移上去會顯示，不需要另外的 widget
        icon=圖示,
        draggable=False,
        # 不是「正常」的站往上疊，才不會被旁邊的正常站蓋住
        z_index_offset=0 if 站["狀態"] == "正常" else 1000,
    )


def 建立地圖(資料, 站點代碼, 看全部):
    """建立整張地圖，回傳（地圖, 這張地圖建立的所有 widget）。

    為什麼要這樣寫（效能）：
    - 以前每站有自己的圖示和 popup，1,622 站會產生約 8,100 個 widget，全部要傳到瀏覽器。
    - 現在同狀態的站共用圖示（最多 8 個），popup 整張地圖只有一個：點了哪個站，才把那站的資訊填進去。
      widget 數量降到約 1,650 個。
    - 回傳的 widget 清單，是給 關閉地圖() 用的：地圖換掉時要關掉，記憶體才不會一直增加。
    """
    定位站 = 資料[資料["StationUID"] == 站點代碼]
    if not 定位站.empty:
        地圖中心 = [float(定位站.iloc[0]["緯度"]), float(定位站.iloc[0]["經度"])]
        縮放層級 = 17
    else:
        地圖中心 = [float(資料["緯度"].mean()), float(資料["經度"].mean())]
        縮放層級 = 10 if 看全部 else 13

    地圖 = leafmap.Map(
        center=地圖中心,
        zoom=縮放層級,
        height="480px",
        width="100%",
        basemap="OpenStreetMap",
        prefer_canvas=True,
    )

    # 共用的 popup：點標記時才填內容、移到那個站
    資訊框 = ipywidgets.HTML()
    彈出框 = ipyleaflet.Popup(child=資訊框, close_button=True, auto_close=False, max_width=260)

    def 顯示站點資訊(內容, 位置):
        資訊框.value = 內容
        彈出框.location = 位置
        if 彈出框 in 地圖.layers:  # 先拿掉再加回去，使用者關掉 popup 後才能再打開
            地圖.remove_layer(彈出框)
        地圖.add_layer(彈出框)

    def 綁定點擊(標記, 站):
        內容 = 站點資訊HTML(站)
        位置 = (float(站["緯度"]), float(站["經度"]))
        標記.on_click(lambda **_事件: 顯示站點資訊(內容, 位置))  # _事件：點擊事件的細節，這裡用不到

    圖示們 = {}  # (狀態, 是否選取) → DivIcon，同一張地圖裡共用
    正常標記 = []
    其他標記 = []
    for _, 站 in 資料.iterrows():
        選取 = 站["StationUID"] == 站點代碼
        鍵 = (站["狀態"], 選取)
        if 鍵 not in 圖示們:
            圖示們[鍵] = 建立圖示(站["狀態"], 選取)
        標記 = 建立標記(站, 圖示們[鍵])
        綁定點擊(標記, 站)
        if 站["狀態"] == "正常":
            正常標記.append(標記)
        else:
            其他標記.append(標記)

    群集 = ipyleaflet.MarkerCluster(
        markers=正常標記,
        name="正常的站",
        show_coverage_on_hover=False,
        spiderfy_on_max_zoom=True,
        disable_clustering_at_zoom=16,
    )
    其他圖層 = ipyleaflet.LayerGroup(layers=其他標記, name="空車、滿站、暫停營運")
    圖例 = 地圖圖例()
    圖例控制項 = ipyleaflet.WidgetControl(widget=圖例, position="bottomright")
    地圖.add_layer(群集)
    地圖.add_layer(其他圖層)
    地圖.add_control(圖例控制項)

    元件們 = [*正常標記, *其他標記, *圖示們.values(), 資訊框, 彈出框, 群集, 其他圖層, 圖例, 圖例控制項]
    return 地圖, 元件們


def 關閉地圖(地圖, 元件們):
    """把地圖和它建立的 widget 都關掉，釋放伺服器的記憶體。"""
    for 元件 in [*元件們, *地圖.layers, *地圖.controls, 地圖]:
        try:
            元件.close()
        except Exception:  # 已經關掉的就跳過
            pass


def 地圖圖例():
    """右下角的圖例：用和地圖一樣的符號。"""
    列們 = []
    for 狀態 in 狀態們:
        符號, _ = 站點符號(狀態)
        列們.append(
            '<div style="display:flex;align-items:center;gap:8px;margin-top:6px">'
            f'<span style="width:20px;display:flex;justify-content:center;flex:none">{符號}</span>'
            f"<span>{html.escape(狀態)}</span></div>"
        )
    圖例 = ipywidgets.HTML(
        value=(
            '<div style="background:white;padding:8px 12px;border-radius:6px;'
            'box-shadow:0 1px 5px #0005;color:#111827;font:12px/1.4 sans-serif">'
            "<strong>站點狀態</strong>" + "".join(列們) + "</div>"
        )
    )
    圖例.layout.max_width = "130px"
    return 圖例


# ---------- 元件 ----------
@solara.component
def 站點地圖(資料, 站點代碼, 結果):
    """依站點狀態繪製可點擊的 Leafmap 站點圖。"""
    with solara.Column(classes=["容器", "地圖容器"]):
        solara.Text(加上狀態標示("YouBike 站點地圖", 結果), classes=["容器標題"])
        solara.Text(
            "空車、滿站、暫停營運的站都會單獨顯示；正常的站在縮小時會合併成數字群集，放大後才分開。"
            "點擊站點可查看詳細資訊；黃框是表格中選取的站點。",
            classes=["說明文字"],
        )

        # 地圖版本：只有資料真的換了（來源、抓取時間、資料時間），或使用者換了行政區、選了別的站，
        # 才重建地圖。頁面每 60 秒的自動檢查如果資料沒變，就沿用原本的地圖，不會把 1,600 多站重做一次。
        地圖版本 = [
            結果["來源名稱"],
            str(結果["抓取時間"]),
            str(結果["資料時間"]),
            行政區.value,
            站點代碼,
        ]
        地圖與元件 = solara.use_memo(
            lambda: None if 資料.empty else 建立地圖(資料, 站點代碼, 行政區.value == "全部"),
            dependencies=地圖版本,
        )

        def 換地圖時關掉舊的():
            if 地圖與元件 is None:
                return None
            return lambda: 關閉地圖(*地圖與元件)  # 地圖換掉或頁面關閉時執行

        solara.use_effect(換地圖時關掉舊的, [地圖與元件])

        if 地圖與元件 is None:
            solara.Text("目前選取的行政區沒有站點資料。", classes=["說明文字"])
            return

        圖表重新量寬度.element()
        solara.display(地圖與元件[0])


@solara.component
def 資料時間區(結果):
    """資料時間、下次更新時間；快照或更新失敗時顯示提醒框。"""
    表 = 結果["表"]
    with solara.Column(classes=["容器"], gap="8px"):
        solara.Text("資料時間", classes=["容器標題"])
        if 結果["備援原因"]:
            solara.Text(
                f"⚠ TDX {結果['備援原因']}。已自動改用新北市政府開放資料"
                f"（資料時間 {時間文字(結果['資料時間'])}）；"
                f"TDX 會在 {時間文字(結果['TDX下次重試'])} 之後重試。",
                classes=["提醒框"],
            )
        if 結果["抓取時間"] is None:
            solara.Text(
                "⚠ 目前顯示的是快照資料，不是即時資料。"
                f"這份資料是{結果['來源名稱']}在 {時間文字(結果['資料時間'])} 的狀態。",
                classes=["提醒框"],
            )
        if 結果["錯誤"] and 結果["抓取時間"] is None:
            solara.Text(
                f"⚠ {結果['錯誤']}。啟動後還沒有成功取得即時資料，所以顯示上面的快照。",
                classes=["提醒框"],
            )
        elif 結果["錯誤"]:
            solara.Text(
                f"⚠ {結果['錯誤']}。畫面保留最後一次成功取得的資料"
                f"（本站抓取時間 {時間文字(結果['抓取時間'])}），不是最新狀態。",
                classes=["提醒框"],
            )

        if 結果["下次更新"] is None:
            下次更新 = "快照模式，不會更新（沒有設定 TDX_MODE=live）"
        elif 結果["錯誤"]:
            下次更新 = f"{時間文字(結果['下次更新'])} 之後重試（更新失敗後每 {tdx.失敗後等幾分鐘} 分鐘重試一次）"
        else:
            下次更新 = f"{時間文字(結果['下次更新'])} 之後（全站共用快取，至少 {tdx.快取分鐘} 分鐘更新一次）"

        with solara.Column(gap="0px", classes=["時間列"]):
            solara.Text(f"資料時間：{時間文字(結果['資料時間'])}（資料來源提供的更新時間，不是本站抓取的時間）")
            solara.Text(f"下次更新：{下次更新}")
            solara.Text(f"頁面上次檢查：{時間文字(結果['檢查時間'])}（頁面開著時每 {自動檢查秒數} 秒檢查一次）")
            solara.Text(f"資料來源：{來源說明[結果['來源名稱']]}，新北市共 {len(表)} 站")


@solara.component
def 摘要指標(表, 範圍, 結果):
    """空車、滿站、暫停營運三個指標，下面寫明比例的分母。"""
    統計 = 狀態統計(表)
    營運中 = 統計["營運中"]

    def 比例文字(數量):
        if 營運中 == 0:
            return "沒有營運中的站"
        return f"占營運中 {數量 / 營運中:.1%}"

    卡片們 = [
        ("空車", 統計["空車"], 比例文字(統計["空車"])),
        ("滿站", 統計["滿站"], 比例文字(統計["滿站"])),
        ("暫停營運", 統計["暫停營運"], f"占全部 {統計['站數']} 站"),
    ]
    with solara.Column(classes=["容器"], gap="8px"):
        solara.Text(加上狀態標示(f"摘要指標：{範圍}", 結果), classes=["容器標題"])
        with solara.ColumnsResponsive(12, small=4):
            for 名稱, 數量, 說明 in 卡片們:
                符號, _ = 站點符號(名稱)
                with solara.Column(classes=["指標卡"], gap="2px"):
                    with solara.Row(gap="8px", style={"align-items": "center"}):
                        solara.HTML(unsafe_innerHTML=符號)
                        solara.Text(f"{名稱}站數", classes=["指標名稱"])
                    solara.Text(f"{數量} 站", classes=["指標數字"])
                    solara.Text(說明, classes=["指標比例"])
        solara.Text(
            f"比例的分母是「營運中的站」（ServiceStatus = 1），{範圍}共 {營運中} 站，"
            f"不含暫停營運的 {統計['暫停營運']} 站。"
            "空車：可借車 0 台；滿站：可還空位 0 個；暫停營運：資料來源標示停止或暫停營運。",
            classes=["說明文字"],
        )


@solara.component
def Page():
    solara.Title("新北 YouBike 站點狀態")
    solara.Style(頁面樣式)

    with solara.Column(classes=["整頁"], gap="16px"):
        # ---------- 容器 1：標題 ----------
        with solara.Column(classes=["容器", "標題容器"], gap="4px"):
            solara.Text("新北 YouBike 站點狀態", classes=["大標題"])
            solara.Text("哪些行政區、哪些站借不到車或還不了車？", classes=["副標題"])

        # 只顯示選到的那一頁（切換用的「頁面」選單在各頁的選項容器裡）。
        # 切到歷史頁時，即時頁會卸載，它的定時檢查也會跟著停止。
        if 目前頁面.value == 歷史頁名稱:
            歷史頁()
        else:
            即時頁()


@solara.component
def 即時頁():
    """原本的即時狀態頁：讀 TDX 或新北市的資料（快取全站共用）。"""
    檢查次數 = use_定時檢查(自動檢查秒數)
    結果 = solara.use_memo(lambda: 讀取資料(資料來源.value), dependencies=[檢查次數, 資料來源.value])
    表 = 結果["表"]
    各區表 = 各區狀態統計(表)
    行政區們 = ["全部"] + sorted(各區表["行政區"])
    沒對到站 = 表[表["行政區"] == 未對到]

    with solara.Column(gap="16px"):
        # ---------- 容器 2：選項 ----------
        with solara.Column(classes=["容器"], gap="8px"):
            # 寬螢幕三個選單並排（各佔 4/12），手機上下排（各佔 12/12）。
            with solara.ColumnsResponsive(12, small=[4, 4, 4]):
                solara.Select(label="頁面", value=目前頁面, values=頁面們)
                solara.Select(label="資料來源", value=資料來源, values=[TDX來源, 新北來源])
                solara.Select(label="行政區", value=行政區, values=行政區們)
            solara.Text(
                "選 TDX 時，如果 TDX 讀不到，會自動改用新北市政府開放資料；"
                "選新北市時，只會讀新北市的資料。",
                classes=["說明文字"],
            )

        # ---------- 容器 3：資料時間 ----------
        資料時間區(結果)

        # ---------- 容器 4：摘要指標；容器 5：地圖 ----------
        if 行政區.value == "全部":
            範圍表 = 表
            範圍 = "新北市"
        else:
            範圍表 = 表[表["行政區"] == 行政區.value]
            範圍 = 行政區.value
        摘要指標(範圍表, 範圍, 結果)
        站點地圖(範圍表, 選取站點.value, 結果)

        # ---------- 容器 6：表格；容器 7：長條圖 ----------
        if 行政區.value == "全部":
            內容_全部(各區表)
        elif 行政區.value in 各區表["行政區"].values:
            內容_單區(表, 各區表)
        else:
            with solara.Column(classes=["容器"]):
                solara.Text("目前資料中沒有這個行政區的站點。", classes=["說明文字"])

        # ---------- 容器 8：頁尾（資料來源） ----------
        with solara.Column(classes=["容器", "頁尾"], gap="0px"):
            solara.Text(
                f"資料來源：{來源說明[結果['來源名稱']]}（新北市）。"
                f"資料時間：{時間文字(結果['資料時間'])}。"
            )
            solara.Text(
                "行政區界線：內政部國土測繪中心「鄉鎮市區界線（TWD97 經緯度）」，"
                "依政府資料開放授權條款第 1 版使用。本站用站點經緯度判斷所在行政區。"
            )
            if len(沒對到站) > 0:
                站名們 = "、".join(沒對到站["站名"].head(5))
                solara.Text(
                    f"有 {len(沒對到站)} 站的座標不在任何行政區界線內（{站名們}），"
                    "這些站有算進「新北市」的摘要與地圖，但不列入各區統計。"
                )
            if 結果["沒有座標"] > 0:
                solara.Text(
                    f"即時資料中有 {結果['沒有座標']} 站在站點資料裡找不到座標（可能是新設的站），"
                    "所以沒有顯示在地圖與統計中。"
                )
            solara.Text(
                f"這次伺服器啟動後，呼叫 TDX 資料 API {結果['TDX呼叫次數']} 次（扣點，不含取得 token）、"
                f"新北市開放資料 API {結果['新北呼叫次數']} 次（不扣點）；快照模式都是 0。"
            )
            solara.Text("本網頁使用 Solara 製作")


@solara.component
def 內容_全部(各區表):
    """選「全部」時：一個容器放各區統計表，下一個容器放和容器同寬的各區比較圖。"""
    with solara.Column(classes=["容器"]):
        solara.Text("各區站點狀態", classes=["容器標題"])
        solara.Text(
            "空車比例 = 空車站數 ÷ 營運中站數（不含暫停營運）。依空車比例由高到低排序。",
            classes=["說明文字"],
        )
        solara.DataFrame(各區表格(各區表), items_per_page=10)

    with solara.Column(classes=["容器"]):
        圖表重新量寬度.element()
        solara.Text("各區空車比例長條圖", classes=["容器標題"])
        solara.FigurePlotly(各區比較圖(各區表, "全部"))


@solara.component
def 內容_單區(表, 各區表):
    """選了某一區時：一個容器放該區各站明細，下一個容器並排兩張圖。"""
    站表 = 某區各站(表, 行政區.value)
    這區 = 各區表[各區表["行政區"] == 行政區.value].iloc[0]
    排名 = 各區表.index[各區表["行政區"] == 行政區.value][0] + 1  # 各區表已依空車比例由高到低排好
    顯示站數 = min(30, len(站表))  # 一區最多兩百多站，圖只畫最缺車的 30 站，完整清單看表格
    # 兩張圖並排，用同一個高度才整齊：站的圖每站 24 px，各區圖每區至少 20 px
    圖高度 = max(90 + 24 * 顯示站數, 60 + 20 * len(各區表))

    with solara.Column(classes=["容器"]):
        solara.Text(f"{行政區.value}各站明細", classes=["容器標題"])
        solara.Text(
            "在站點資料列的任一欄位按 ⋮，選「地圖定位」即可跳到該站。",
            classes=["說明文字"],
        )
        if pd.isna(這區["空車比例"]):
            比例說明 = "沒有營運中的站，無法計算空車比例。"
        else:
            比例說明 = f"空車比例 {這區['空車比例']:.1%}，在全市 {len(各區表)} 區中排第 {排名}。"
        solara.Text(
            f"共 {這區['站數']} 站，營運中 {這區['營運中']} 站，空車 {這區['空車']} 站。{比例說明}",
            classes=["說明文字"],
        )
        表格欄位 = [欄位 for 欄位 in 站表.columns if 欄位 != "StationUID"]

        def 地圖定位(欄位, 列號):
            if 欄位 not in 表格欄位:
                raise ValueError(f"無法定位表格欄位：{欄位}")
            選取站點.value = str(站表.loc[int(列號), "StationUID"])

        solara.DataFrame(
            站表[表格欄位],
            items_per_page=10,
            cell_actions=[
                solara.CellAction(
                    name="地圖定位",
                    icon="mdi-map-marker",
                    on_click=地圖定位,
                )
            ],
        )

    with solara.Column(classes=["容器"]):
        圖表重新量寬度.element()
        with solara.ColumnsResponsive(12, medium=[6, 6]):  # 寬螢幕兩張圖並排，手機上下排
            with solara.Column():
                solara.Text("各區空車比例", classes=["容器標題"])
                solara.Text(f"橘色是{行政區.value}", classes=["說明文字", "圖說明"])
                solara.FigurePlotly(各區比較圖(各區表, 行政區.value, 圖高度))
            with solara.Column():
                solara.Text(f"{行政區.value}最缺車的 {顯示站數} 站", classes=["容器標題"])
                solara.Text(
                    "有顏色的是可借車（朱紅色是空車），灰色是可還空位；滑鼠移到長條上可看數字。",
                    classes=["說明文字", "圖說明"],
                )
                solara.FigurePlotly(單區各站圖(站表.head(顯示站數), 圖高度))


# ---------- 歷史頁 ----------
def 歷史小時圖(表, 鄉鎮):
    """畫某個鄉鎮市區各小時的空車比例（長條），並用折線疊上全新北的比例當對照。"""
    圖 = go.Figure()
    圖.add_bar(
        name=鄉鎮,
        x=表["小時"],
        y=表["空車比例"],
        marker_color=主色,
        customdata=表[["快照數", "站次", "空車站次"]],
        hovertemplate=(
            "%{x} 點：%{y:.1%}<br>"
            "空車站次 %{customdata[2]} ÷ 營運站次 %{customdata[1]}<br>"
            "這個小時有 %{customdata[0]} 次快照<extra></extra>"
        ),
    )
    圖.add_scatter(
        name="全新北",
        x=表["小時"],
        y=表["全縣市比例"],
        mode="lines+markers",
        line={"color": 強調色, "width": 2},
        hovertemplate="%{x} 點 全新北：%{y:.1%}<extra></extra>",
    )
    圖.update_layout(
        xaxis={"title": "小時（臺灣時間）", "tickmode": "linear", "dtick": 1, "range": [-0.5, 23.5]},
        yaxis={"title": "空車比例", "tickformat": ".0%", "rangemode": "tozero"},
        legend={"orientation": "h", "y": 1.0, "yanchor": "bottom", "x": 0},
    )
    return 統一圖表樣式(圖, 380)


def 歷史小時表格(表):
    """把各小時統計整理成給人看的表格：小時寫成「07 點」，比例改成百分比文字。"""
    表 = 表.copy()
    表["小時"] = 表["小時"].map(lambda 時: f"{int(時):02d} 點")
    表["空車比例"] = 表["空車比例"].map(lambda 值: f"{值:.1%}")
    表["全縣市比例"] = 表["全縣市比例"].map(lambda 值: f"{值:.1%}")
    表 = 表.rename(columns={"站次": "營運站次", "全縣市比例": "全新北空車比例"})
    表.index = range(1, len(表) + 1)
    return 表


@solara.component
def 歷史頁():
    """歷史資料頁：查 history.py 的 DuckDB 表，不呼叫任何 API、不會自動更新。"""
    鄉鎮 = 歷史鄉鎮.value
    # 只有使用者換了鄉鎮市區才重新查詢
    小時表 = solara.use_memo(lambda: history.鄉鎮小時(鄉鎮), dependencies=[鄉鎮])
    站點表 = solara.use_memo(lambda: history.鄉鎮站點(鄉鎮, 10), dependencies=[鄉鎮])

    with solara.Column(gap="16px"):
        # ---------- 容器 2：選項（和即時頁同一個位置） ----------
        with solara.Column(classes=["容器"], gap="8px"):
            # 「頁面」選單放在和即時頁相同的位置（最左邊），寬螢幕並排、手機上下排
            with solara.ColumnsResponsive(12, small=[4, 8]):
                solara.Select(label="頁面", value=目前頁面, values=頁面們)
                solara.Select(label="鄉鎮市區", value=歷史鄉鎮, values=歷史鄉鎮們)
            solara.Text("鄉鎮市區依站數由多到少排列。", classes=["說明文字"])

        # ---------- 容器 3：資料時間 ----------
        with solara.Column(classes=["容器"], gap="8px"):
            solara.Text("資料時間", classes=["容器標題"])
            solara.Text(
                "⚠ 這一頁是過去抓取的快照，不是即時資料、不會自動更新。"
                "要看現在的狀態，請切回「即時狀態」。",
                classes=["提醒框"],
            )
            with solara.Column(gap="0px", classes=["時間列"]):
                solara.Text(
                    f"時間範圍：{時間文字(歷史概況['開始'])} ～ {時間文字(歷史概況['結束'])}（臺灣時間）"
                )
                solara.Text(f"快照數：{歷史概況['快照數']} 次（共 {歷史概況['列數']:,} 筆站點紀錄）")
                solara.Text("資料來源：TDX 公共自行車即時車位資料的定時快照，只算營運中（ServiceStatus = 1）的站")
            solara.Text(
                "快照不是每小時都有，次數也不平均：有些小時只有 1 次快照，比例容易受當下狀況影響，"
                "請搭配表格的「快照數」一起看。",
                classes=["說明文字"],
            )

        # ---------- 容器 4：各小時空車比例圖 ----------
        with solara.Column(classes=["容器"], gap="8px"):
            圖表重新量寬度.element()
            solara.Text(f"{鄉鎮}各小時的空車比例（歷史快照）", classes=["容器標題"])
            solara.Text(
                "空車比例 = 空車站次 ÷ 營運站次（同一小時內所有快照合計）。"
                "藍色長條是這一區，橘色折線是全新北。沒有長條的小時代表那個小時沒有快照。",
                classes=["說明文字"],
            )
            if 小時表.empty:
                solara.Text("這個鄉鎮市區沒有歷史資料。", classes=["說明文字"])
            else:
                solara.FigurePlotly(歷史小時圖(小時表, 鄉鎮))

        # ---------- 容器 5：各小時明細表 ----------
        with solara.Column(classes=["容器"], gap="8px"):
            solara.Text(f"{鄉鎮}各小時明細", classes=["容器標題"])
            if not 小時表.empty:
                solara.DataFrame(歷史小時表格(小時表), items_per_page=24)

        # ---------- 容器 6：最常空車的站 ----------
        with solara.Column(classes=["容器"], gap="8px"):
            solara.Text(f"{鄉鎮}最常空車的站（最多 10 站）", classes=["容器標題"])
            solara.Text("營運次數：這個站在快照中正常營運的次數；空車次數：其中可借車為 0 的次數。", classes=["說明文字"])
            if 站點表.empty:
                solara.Text("這段期間沒有站出現空車。", classes=["說明文字"])
            else:
                站點表 = 站點表.copy()
                站點表.index = range(1, len(站點表) + 1)
                solara.DataFrame(站點表, items_per_page=10)

        # ---------- 容器 7：頁尾 ----------
        with solara.Column(classes=["容器", "頁尾"], gap="0px"):
            solara.Text(
                f"歷史資料：{時間文字(歷史概況['開始'])} ～ {時間文字(歷史概況['結束'])}，"
                f"共 {歷史概況['快照數']} 次快照。不是即時資料、不會自動更新。"
            )
            solara.Text("站點所在的鄉鎮市區，是事先用站點座標與內政部國土測繪中心的鄉鎮市區界線算好的。")
            solara.Text("本網頁使用 Solara 製作")
