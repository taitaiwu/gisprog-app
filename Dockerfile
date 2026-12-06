# 部署到 Render 時使用（沿用 HW5）
FROM python:3.12-slim

# 以非 root 使用者執行（uid 1000，沿用 HuggingFace 官方範例）
RUN useradd -m -u 1000 user
USER user
ENV HOME=/home/user \
    PATH=/home/user/.local/bin:$PATH
WORKDIR $HOME/app

# 使用者斷線（手機切到背景、網路中斷）時，Solara 預設會保留他的工作階段 24 小時，
# 頁面裡的自動更新計時器也會跟著跑 24 小時，等於沒人看也在呼叫 TDX。
# 這裡改成斷線 2 分鐘就結束。
ENV SOLARA_KERNEL_CULL_TIMEOUT=2m

# 先裝套件、再複製程式：只改程式時，不用重裝套件
COPY --chown=user requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=user . .

# 使用 7860 埠：Render 的環境變數 PORT 要設成 7860
EXPOSE 7860
CMD ["solara", "run", "app.py", "--host=0.0.0.0", "--port=7860", "--production"]