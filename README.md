# netnet-ranking

ネットネット指数ランキング（全上場銘柄）を EDINET API から自動で作る。

- 計算: `netnet.py`
- 自動実行: `.github/workflows/update.yml`（平日 18:17 JST、手動実行も可）
- 出力: GitHub Pages（`docs/index.html`）、全件CSV `docs/netnet_all.csv`
- 必要な Secret: `EDINET_API_KEY`
