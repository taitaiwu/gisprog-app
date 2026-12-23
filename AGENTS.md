# 課程 App 專案規範（給 AI Coding Agent）

## 專案背景

- 這是彰師大地理系「地理資訊系統運用程式」學生的個人 App repo，使用者是正在學習 Python 與 GIS 程式設計的大學部學生。
- 用 [Solara](https://solara.dev/) 開發網頁 App，在 **GitHub Codespaces** 開發，之後部署到 Render（Docker，免費方案）。
- 執行方式：`solara run app.py --no-open`，預設在 8765 埠。

## 檔案結構

- `app.py`：App 主程式。
- `data/`：App 使用的資料。**唯讀：禁止修改、覆寫、刪除、移動或重新命名。** 要換資料時，由我自己放檔案進來。
- `requirements.txt`：套件清單，**每個套件都要固定版本**（`套件==版本`）。
- `Dockerfile`：部署到 Render 用。Render 的環境變數 `PORT` 設為 `7860`，與 Dockerfile 的 `--port=7860` 一致。
- `.devcontainer/`：Codespaces 的環境設定。

## DuckDB 規則

1. **DuckDB 固定 1.5.6**（`requirements.txt` 的 `duckdb==1.5.6`）。不要升級到 2.x：Python API 與空間函式的寫法不同。
2. **使用者輸入的任何值（下拉選單、滑桿、文字框、網址參數）都用參數化查詢傳進 SQL**：`cur.execute("… WHERE 欄 = ?", [值])`。禁止用 f-string、`+`、`format()` 把使用者的值接進 SQL 字串。
3. 連線放在 `history.py` 的模組層級，伺服器啟動時建一次；每次查詢用 `_con.cursor()` 開自己的 cursor。
4. App 裡不要 `INSTALL`／`LOAD` spatial 或其他擴充功能。需要空間運算時，在 notebook 算好、存成 Parquet 再放進 `data/history/`；真的需要時，先說明理由（擴充功能有數十 MB，Render 每次重啟都要重新下載）並取得我的同意。
5. 切小時、切日之前先轉臺灣時間：`timezone('Asia/Taipei', 抓取時間)`。Render 的時鐘是 UTC。
6. 歷史頁要標示資料的時間範圍、快照數，並寫明「不是即時資料、不會自動更新」。
7. `history.py` 建完表就執行 `SET enable_external_access = false`（關掉讀檔與連網），**不要移除**。要讀的 Parquet 都寫在建表那一段；之後的查詢讀不到檔案。

## TDX 額度規則（基礎會員每月 3 點，每把金鑰每分鐘 5 次）

1. **金鑰只從環境變數讀取**（`TDX_CLIENT_ID`、`TDX_CLIENT_SECRET`），不得寫進程式碼、README、測試檔或 commit。
2. **開發時不要呼叫 API。** 環境變數 `TDX_MODE` 不是 `live` 時讀 `data/snapshot/`。Solara 每次熱重載都會清掉記憶體裡的快取，開發時直接呼叫 API 會大量扣點。
3. **快取是全站共用的**（寫在 `tdx.py` 的模組層級），即時資料至少 3 分鐘才呼叫一次。不要改成每位使用者各一份，也不要把 `快取分鐘` 改小；需要改時，先說明理由與額度估算並取得我的同意。
4. **不要寫背景輪詢**（伺服器啟動就開始、沒人看也在跑的 `while True`、`threading.Timer`、排程）。頁面的自動更新只能跟著使用者的頁面走（`use_定時檢查`），而且只是重新讀快取。
5. 呼叫 TDX 一律加 `Accept-Encoding: gzip` 與 `$select`。
6. API 失敗時，畫面要顯示最後一次成功的資料，並清楚標示資料時間與失敗原因，不能讓使用者把舊資料當成即時資料。

## 新北市開放資料規則（`ntpc.py`，不用金鑰、不扣點）

1. **開發時不要呼叫 API。** `TDX_MODE` 不是 `live` 時讀 `data/snapshot/ntpc_NewTaipei.csv`。
2. **快取是全站共用的**（寫在 `ntpc.py` 的模組層級），至少 3 分鐘才呼叫一次；同樣不要寫背景輪詢。
3. 使用者選 TDX、TDX 失敗時，才自動改用新北的資料；**使用者選新北、新北失敗時，不可以自動改抓 TDX**（保護 TDX 額度）。
4. 畫面上的資料來源、資料時間要依實際使用的來源顯示；改用備援時要清楚標示原因。

## 程式撰寫規則

1. 註解與介面文字一律使用繁體中文（台灣用語）。
2. 以初學者看得懂為原則：一個函式只做一件事，避免過長的鏈式呼叫。
3. 圖表用 Plotly（`solara.FigurePlotly`），不要用 matplotlib。部署環境沒有中文字型，matplotlib 的中文會變成方框。
4. 讀檔放在元件外面，不要每次操作都重新讀檔。
5. 讀 CSV 時，`sno`、`act` 這類代碼欄位要指定為字串（`dtype={"sno": str, "act": str}`）。
6. 需要新增套件時，先說明理由並取得我的同意，再寫進 `requirements.txt` 並固定版本。
7. **API 金鑰、token、密碼不得寫進程式碼或 commit。** 需要時從環境變數讀取（Codespaces secrets、Render 的 Environment Variables）。

## 資料判讀原則

- 不要只憑欄位名稱猜測欄位的意義、單位或統計範圍。請先實際檢查資料內容，必要時查資料來源的官方說明，再列出你的判斷與依據；不確定時直接說不確定。
- 頁面上要標示資料來源與資料時間。

## 協作方式

- 新增或修改檔案前，先簡述計畫，並列出會動到哪些檔案。**只改我要求的檔案**，想順便修改其他檔案時，先問我。
- 執行安裝套件、刪除檔案或其他 shell 指令前，先說明這個指令做什麼。
- **不要自己執行 `git commit`、`git push`、`git reset`。** 改完後告訴我改了哪些檔案，由我看過 `git diff` 再自己 commit。
- 提出建議時附上理由，讓我能判斷要採納、拒絕或修改。
