"""ネットネット指数ランキング生成スクリプト

換金性の高い流動資産 = 現金預金 + 受取手形・売掛金 + 有価証券 + 投資有価証券 - 貸倒引当金(流動)
正味流動資産       = 換金性の高い流動資産 - 負債合計 - 非支配株主持分
ネットネット指数   = 時価総額 / 正味流動資産

B/S は EDINET API v2 の XBRL→CSV (type=5) から、各社の最新の
有価証券報告書(120) / 半期報告書(160) / 四半期報告書(140) を使う。
株価は yfinance (東証 .T) の直近終値。株数は同じ書類の発行済株式数 - 自己株式数。

環境変数 EDINET_API_KEY が必要。
"""
from __future__ import annotations

import csv
import datetime as dt
import html
import io
import json
import os
import re
import sys
import time
import zipfile
from pathlib import Path

import requests

API = "https://api.edinet-fsa.go.jp/api/v2"
KEY = os.environ.get("EDINET_API_KEY", "")
ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DOCS = ROOT / "docs"
STATE_FILE = DATA / "doclist_state.json"
BS_CACHE_FILE = DATA / "bs_cache.json"

DOC_TYPES = {"120", "140", "160"}          # 有報 / 四半期 / 半期
LOOKBACK_DAYS = 400                         # 初回に遡る日数
TIME_BUDGET_SEC = int(os.environ.get("TIME_BUDGET_SEC", str(5 * 3600)))
SLEEP = float(os.environ.get("EDINET_SLEEP", "0.6"))
THRESHOLD = 1.3                             # この値未満を掲載

JST = dt.timezone(dt.timedelta(hours=9))
START = time.time()
session = requests.Session()


def log(*a):
    print(*a, flush=True)


def get(url, params=None, retries=4):
    params = dict(params or {})
    params["Subscription-Key"] = KEY
    for i in range(retries):
        try:
            r = session.get(url, params=params, timeout=90)
            if r.status_code == 200:
                return r
            log(f"  HTTP {r.status_code} {url} (try {i+1})")
        except requests.RequestException as e:
            log(f"  error {e} (try {i+1})")
        time.sleep(3 * (i + 1))
    return None


# ---------------------------------------------------------------- 書類一覧
def load_json(p: Path, default):
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return default


def update_doclist(state: dict) -> dict:
    today = dt.datetime.now(JST).date()
    last = state.get("last_date")
    start = (dt.date.fromisoformat(last) - dt.timedelta(days=3)) if last \
        else today - dt.timedelta(days=LOOKBACK_DAYS)
    latest = state.setdefault("latest", {})
    d = start
    n = 0
    while d <= today:
        r = get(f"{API}/documents.json", {"date": d.isoformat(), "type": 2})
        if r is None:
            log(f"書類一覧の取得に失敗: {d}")
            d += dt.timedelta(days=1)
            continue
        try:
            res = r.json().get("results") or []
        except ValueError:
            log(f"書類一覧のJSONが読めない: {d} {r.text[:200]}")
            res = []
        for x in res:
            if x.get("docTypeCode") not in DOC_TYPES or not x.get("secCode"):
                continue
            if x.get("csvFlag") != "1" or x.get("withdrawalStatus") != "0":
                continue
            e = x["edinetCode"]
            key = (x.get("periodEnd") or "", x.get("submitDateTime") or "")
            cur = latest.get(e)
            if cur and (cur.get("periodEnd") or "", cur.get("submitDateTime") or "") >= key:
                continue
            latest[e] = {k: x.get(k) for k in (
                "docID", "secCode", "filerName", "docTypeCode",
                "periodEnd", "submitDateTime", "docDescription")}
            n += 1
        d += dt.timedelta(days=1)
        if d.day == 1:
            log(f"  書類一覧 {d} まで / 対象会社 {len(latest)} 社")
        time.sleep(SLEEP)
    state["last_date"] = today.isoformat()
    log(f"書類一覧: 更新 {n} 件 / 対象会社 {len(latest)} 社")
    return state


# ---------------------------------------------------------------- XBRL CSV 解析
CTX_BS = re.compile(r"^(?!Prior)(?!FilingDate)[A-Za-z]*Instant(_NonConsolidatedMember)?$")
RECV_RE = re.compile(r"^(Notes|Accounts|ElectronicallyRecorded).*(Receivable|MonetaryClaimsOperating)")
RECV_EXCLUDE = re.compile(r"Allowance|NCA|Noncurrent|Long|Affiliat|Subsidiar|Lease|Installment|Due|Investment"
                          r"|ReceivableOther|^Other")


def parse_csv_zip(blob: bytes) -> dict:
    """{(element_local, context_id): value} を返す（数値のみ）。"""
    facts = {}
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        for name in z.namelist():
            base = name.rsplit("/", 1)[-1]
            if not base.endswith(".csv") or base.startswith("jpaud"):
                continue
            text = z.read(name).decode("utf-16", errors="replace")
            rd = csv.reader(io.StringIO(text), delimiter="\t")
            header = next(rd, None)
            if not header:
                continue
            for row in rd:
                if len(row) < 9:
                    continue
                elem, ctx, val = row[0], row[2], row[8]
                v = val.replace(",", "").strip()
                if not re.fullmatch(r"-?\d+(\.\d+)?", v):
                    continue
                local = elem.split(":", 1)[-1]
                prefix = elem.split(":", 1)[0]
                facts.setdefault((local, ctx), (prefix, float(v)))
    return facts


def recv_total(items: dict) -> float:
    """売上債権の合計。合算科目（受取手形及び売掛金、…及び契約資産）があれば
    内訳科目とは足さない（二重計上を防ぐ）。電子記録債権は別建てなので常に足す。"""
    erec = {l: v for l, v in items.items() if l.startswith("ElectronicallyRecorded")}
    rest = {l: v for l, v in items.items() if l not in erec}
    combined = {l: v for l, v in rest.items()
                if l.startswith("NotesAnd") or "AndContractAssets" in l
                or "NotesReceivableAccountsReceivable" in l or l.endswith("Net")}
    if combined:
        base = max(combined.values())
        # 合算科目に含まれない別建ての科目（完成工事未収入金など）は足す
        extra = sum(v for l, v in rest.items() if l not in combined and "CompletedConstruction" in l)
        return base + extra + sum(erec.values())
    return sum(rest.values()) + sum(erec.values())


def extract(facts: dict) -> dict:
    # 連結があれば連結、なければ個別
    consolidated = any(l == "Liabilities" and c.endswith("Instant") and "_" not in c
                       for (l, c) in facts) or \
        any(l == "LiabilitiesIFRS" and "_" not in c for (l, c) in facts)

    def ok_ctx(c):
        if not CTX_BS.match(c):
            return False
        return ("_NonConsolidatedMember" not in c) if consolidated else ("_NonConsolidatedMember" in c)

    bs = {}
    for (l, c), (p, v) in facts.items():
        if ok_ctx(c):
            bs.setdefault(l, v)

    def g(*names):
        for n in names:
            if n in bs:
                return bs[n]
        return None

    ifrs = "LiabilitiesIFRS" in bs and "Liabilities" not in bs
    out = {"consolidated": consolidated, "ifrs": ifrs, "v2": True}
    if ifrs:
        out["cash"] = g("CashAndCashEquivalentsIFRS")
        out["recv"] = g("TradeAndOtherReceivablesCAIFRS") or 0.0
        out["sec"] = g("OtherFinancialAssetsCAIFRS") or 0.0
        out["invsec"] = 0.0   # IFRSは投資有価証券に相当する科目が会社ごとにばらつくため含めない
        out["allow"] = 0.0
        out["liab"] = g("LiabilitiesIFRS")
        out["nci"] = g("NonControllingInterestsIFRS") or 0.0
    else:
        out["cash"] = g("CashAndDeposits", "CashAndCashEquivalents")
        recv_items = {l: v for l, v in bs.items()
                      if RECV_RE.match(l) and not RECV_EXCLUDE.search(l)
                      and "FromContractsWithCustomers" not in l}
        out["recv_parts"] = recv_items
        out["recv"] = recv_total(recv_items)
        out["sec"] = g("ShortTermInvestmentSecurities", "SecuritiesCA") or 0.0
        out["invsec"] = g("InvestmentSecurities") or 0.0
        out["allow"] = abs(g("AllowanceForDoubtfulAccountsCA") or 0.0)
        out["liab"] = g("Liabilities")
        out["nci"] = g("NonControllingInterests") or 0.0
    out["current_assets"] = g("CurrentAssets", "CurrentAssetsIFRS")

    # 株数（発行済 - 自己株式）
    issued = None
    treasury = 0.0
    for (l, c), (p, v) in facts.items():
        if "_" in c and not c.endswith("_OrdinaryShareMember"):
            continue
        if l in ("TotalNumberOfIssuedSharesSummaryOfBusinessResults",
                 "NumberOfIssuedSharesAsOfFilingDateIssuedSharesTotalNumberOfSharesEtc",
                 "NumberOfIssuedSharesAsOfFiscalYearEndIssuedSharesTotalNumberOfSharesEtc",
                 "TotalNumberOfIssuedSharesIssuedSharesTotalNumberOfSharesEtc"):
            if c.startswith(("FilingDate", "Current", "Interim")):
                issued = max(issued or 0, v)
        if l == "TotalNumberOfSharesHeldTreasurySharesEtc" and c.startswith(("FilingDate", "Current", "Interim")):
            treasury = max(treasury, v)
    out["issued"] = issued
    out["treasury"] = treasury
    return out


def fetch_bs(doc_id: str) -> dict | None:
    r = get(f"{API}/documents/{doc_id}", {"type": 5})
    if r is None:
        return None
    if not r.content.startswith(b"PK"):
        log(f"  {doc_id}: ZIPでない応答 {r.text[:150]}")
        return None
    try:
        return extract(parse_csv_zip(r.content))
    except Exception as e:  # noqa: BLE001
        log(f"  {doc_id}: 解析エラー {e}")
        return None


# ---------------------------------------------------------------- 株価
def fetch_prices(codes: list[str]) -> dict:
    import yfinance as yf
    prices = {}
    todo = [f"{c}.T" for c in codes]
    for rnd in range(6):
        missing = []
        for i in range(0, len(todo), 60):
            chunk = todo[i:i + 60]
            try:
                df = yf.download(chunk, period="10d", interval="1d", auto_adjust=False,
                                 progress=False, group_by="ticker", threads=False)
            except Exception as e:  # noqa: BLE001
                log(f"株価取得エラー: {str(e)[:120]}")
                missing += chunk
                time.sleep(30)
                continue
            for t in chunk:
                try:
                    s = df[t]["Close"].dropna() if len(chunk) > 1 else df["Close"].dropna()
                except Exception:  # noqa: BLE001
                    s = []
                if len(s):
                    prices[t[:-2]] = (float(s.iloc[-1]), s.index[-1].date().isoformat())
                else:
                    missing.append(t)
            time.sleep(4)
        log(f"株価 {rnd+1}回目: 取得 {len(prices)} / 残り {len(missing)}")
        if not missing or len(missing) == len(todo) and rnd > 1:
            break
        todo = missing
        time.sleep(90)
    log(f"株価: {len(prices)} / {len(codes)} 銘柄")
    return prices


# ---------------------------------------------------------------- 出力
BADGES = [(0.50, "激安", "red"), (0.66, "超割安", "orange"),
          (1.00, "ネット", "green"), (THRESHOLD, "準ネット", "blue")]


def bs_point(v):
    """B/Sの時点。半期報告書の periodEnd は事業年度末なので、6か月前の月末に直す。"""
    pe = v.get("periodEnd")
    if not pe or v.get("docTypeCode") != "160":
        return pe
    d = dt.date.fromisoformat(pe)
    y, m = d.year, d.month - 6
    if m <= 0:
        y, m = y - 1, m + 12
    first_next = dt.date(y + (m == 12), m % 12 + 1, 1)
    return (first_next - dt.timedelta(days=1)).isoformat()


def badge(x):
    for lim, label, cls in BADGES:
        if x < lim:
            return label, cls
    return None


def oku(v):
    return f"{v/1e8:,.1f}"


def render(rows, base_date, stats):
    def tr(r):
        label, cls = badge(r["index"])
        return (f'<tr><td class="rk">{r["rank"]}</td><td class="cd">{r["code"]}</td>'
                f'<td class="nm">{html.escape(r["name"])}<span class="sub">B/S {r["bs_date"]}'
                f'{" ・IFRS" if r["ifrs"] else ""}{"" if r["consolidated"] else " ・単体"}</span></td>'
                f'<td class="num">{r["index"]:.3f}</td>'
                f'<td class="num s">{oku(r["mcap"])}</td><td class="num s">{oku(r["nn"])}</td>'
                f'<td><span class="b {cls}">{label}</span></td></tr>')
    body = "\n".join(tr(r) for r in rows)
    counts = {lab: sum(1 for r in rows if badge(r["index"])[0] == lab) for _, lab, _ in BADGES}
    return f"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ネットネット指数ランキング</title>
<style>
body{{margin:0;background:#f5f5f2;color:#1f2d3d;font-family:"Hiragino Sans","Noto Sans JP","Yu Gothic",sans-serif}}
.wrap{{max-width:1100px;margin:0 auto;padding:20px 16px 60px}}
h1{{font-size:28px;margin:8px 0 10px;padding-bottom:12px;border-bottom:3px solid #1f2d3d;letter-spacing:.05em}}
.meta{{color:#666;font-size:14px;margin:12px 0 20px}}
.box{{background:#fff;border-left:5px solid #3d6fb4;border-radius:8px;padding:18px 22px;margin-bottom:24px;box-shadow:0 1px 3px rgba(0,0,0,.05)}}
.box h2{{font-size:19px;margin:0 0 10px}}
.f{{background:#eef2f6;border-radius:4px;padding:9px 14px;margin:8px 0;font-size:14px}}
.b{{display:inline-block;min-width:64px;text-align:center;border-radius:999px;padding:4px 12px;color:#fff;font-size:12px;font-weight:700}}
.red{{background:#b03a2e}}.orange{{background:#d9822b}}.green{{background:#5aa864}}.blue{{background:#3d7cc9}}
.legend .b{{font-size:15px;padding:7px 16px;margin:6px 8px 0 0}}
table{{width:100%;border-collapse:collapse;background:#fff;font-size:15px}}
th{{background:#22344f;color:#fff;padding:11px 8px;text-align:left;font-size:14px;position:sticky;top:0}}
td{{padding:10px 8px;border-bottom:1px solid #e6e6e6}}
tr:nth-child(even) td{{background:#f8f9fb}}
.rk{{font-weight:700;text-align:center;width:44px}}.cd{{font-family:monospace;color:#444;width:56px}}
.num{{text-align:right;font-variant-numeric:tabular-nums}}.s{{color:#555;font-size:13px}}
.sub{{display:block;color:#999;font-size:11px;margin-top:2px}}
.note{{color:#777;font-size:12px;line-height:1.7;margin-top:18px}}
@media(max-width:640px){{.hide-sm{{display:none}} td.s,th.s{{display:none}} h1{{font-size:22px}}}}
</style></head><body><div class="wrap">
<h1>ネットネット指数ランキング</h1>
<div class="meta">基準日: {base_date} / 該当銘柄: {len(rows)}社（指数{THRESHOLD}未満） / データソース: EDINET API、Yahoo!ファイナンス（株価）</div>
<div class="box">
<h2>ネットネット指数とは</h2>
<p style="font-size:14px">企業の解散価値に対する時価総額の割安度を示す指標。<b>1未満の銘柄は理論上、保有資産だけで時価総額以上の価値があり「解散価値割れ」</b>と判断される。</p>
<div class="f">換金性の高い流動資産 ＝ 現金預金 ＋ 受取手形・売掛金 ＋ 有価証券 ＋ 投資有価証券 − 貸倒引当金</div>
<div class="f">正味流動資産 ＝ 換金性の高い流動資産 − 負債合計 − 非支配株主持分</div>
<div class="f">ネットネット指数 ＝ 時価総額 ÷ 正味流動資産</div>
<div class="legend"><span class="b red">激安: &lt; 0.50（{counts['激安']}）</span><span class="b orange">超割安: &lt; 0.66（{counts['超割安']}）</span><span class="b green">ネットネット株: &lt; 1.00（{counts['ネット']}）</span><span class="b blue">準ネットネット: &lt; {THRESHOLD}（{counts['準ネット']}）</span></div>
</div>
<table><thead><tr><th>順位</th><th>コード</th><th>銘柄名</th><th style="text-align:right">指数</th><th class="s" style="text-align:right">時価総額(億)</th><th class="s" style="text-align:right">正味流動資産(億)</th><th>判定</th></tr></thead>
<tbody>
{body}
</tbody></table>
<div class="note">
・B/Sは各社がEDINETに提出した最新の有価証券報告書／半期報告書／四半期報告書（連結優先、なければ単体）。「B/S」は貸借対照表の時点（半期報告書は中間期末）。<br>
・時価総額＝直近終値 ×（発行済株式数 − 自己株式数）。株数は同じ書類の値のため、提出後の株式分割・自社株買いは反映されない。<br>
・IFRS採用会社は「その他の金融資産（流動）」を有価証券として扱い、投資有価証券は含めない。<br>
・対象書類 {stats['docs']}社 / B/S取得 {stats['bs']}社 / 株価取得 {stats['price']}社 / 計算対象 {stats['calc']}社。<br>
・<a href="netnet_all.csv">全銘柄の計算結果CSV（内訳つき）</a><br>
・投資判断は自己責任で。数値は自動抽出のため、必ず原本で確認すること。
</div></div></body></html>"""


# ---------------------------------------------------------------- main
def main():
    if not KEY:
        sys.exit("EDINET_API_KEY が設定されていません")
    DATA.mkdir(exist_ok=True)
    DOCS.mkdir(exist_ok=True)

    # キーの確認（失敗したら即終了）
    chk = session.get(f"{API}/documents.json",
                      params={"date": dt.date.today().isoformat(), "type": 2, "Subscription-Key": KEY},
                      timeout=60)
    body = chk.text[:300]
    log(f"キー確認: HTTP {chk.status_code} {body[:200]}")
    try:
        st = chk.json().get("metadata", {}).get("status") or chk.json().get("StatusCode")
    except ValueError:
        st = None
    if chk.status_code != 200 or str(st) not in ("200", "None"):
        sys.exit("EDINET APIキーが使えません（上の応答を確認）")

    state = update_doclist(load_json(STATE_FILE, {}))
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

    cache = load_json(BS_CACHE_FILE, {})
    # 旧形式（recv_parts なし）で内訳が複数あるものは取り直す
    for k in [k for k, b in cache.items() if "recv_parts" not in b and len(b.get("recv_items") or []) > 1
              and any(x in i for i in b["recv_items"] for x in ("AndContractAssets", "FromContracts", "Net"))]:
        del cache[k]
    # 売上債権ゼロ（日本基準）は科目の取りこぼしの可能性があるので v2 の抽出で一度だけ取り直す
    for k in [k for k, b in cache.items() if not b.get("ifrs") and not b.get("recv") and not b.get("v2")]:
        del cache[k]
    latest = state["latest"]
    todo = [v["docID"] for v in latest.values() if v["docID"] not in cache]
    log(f"B/S 未取得: {len(todo)} 件")
    for i, doc_id in enumerate(todo, 1):
        if time.time() - START > TIME_BUDGET_SEC:
            log("時間切れのため残りは次回に回す")
            break
        res = fetch_bs(doc_id)
        if res is not None:
            cache[doc_id] = res
        if i % 100 == 0:
            log(f"  {i}/{len(todo)}")
            BS_CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        time.sleep(SLEEP)
    # 使われなくなった docID を掃除
    live = {v["docID"] for v in latest.values()}
    cache = {k: v for k, v in cache.items() if k in live}
    BS_CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")

    # 同じ証券コードで複数の EDINET コードがある場合は新しい方
    by_code = {}
    for e, v in latest.items():
        code = v["secCode"][:4]
        if code not in by_code or (v.get("periodEnd") or "") > (by_code[code].get("periodEnd") or ""):
            by_code[code] = v

    prices = fetch_prices(sorted(by_code))
    stats = {"docs": len(by_code), "bs": 0, "price": len(prices), "calc": 0}
    rows, skipped = [], {"bs": 0, "fields": 0, "price": 0, "shares": 0, "neg": 0}
    for code, v in by_code.items():
        b = cache.get(v["docID"])
        if not b:
            skipped["bs"] += 1
            continue
        stats["bs"] += 1
        if b.get("cash") is None or b.get("liab") is None:
            skipped["fields"] += 1
            continue
        if code not in prices:
            skipped["price"] += 1
            continue
        if not b.get("issued"):
            skipped["shares"] += 1
            continue
        recv = recv_total(b["recv_parts"]) if "recv_parts" in b else b["recv"]
        b = {**b, "recv": recv}
        liquid = b["cash"] + b["recv"] + b["sec"] + b["invsec"] - b["allow"]
        nn = liquid - b["liab"] - b["nci"]
        shares = b["issued"] - (b.get("treasury") or 0)
        price, pdate = prices[code]
        mcap = price * shares
        stats["calc"] += 1
        if nn <= 0 or mcap <= 0:
            skipped["neg"] += 1
            continue
        rows.append({"code": code, "name": v["filerName"], "index": mcap / nn,
                     "mcap": mcap, "nn": nn, "price": price, "price_date": pdate,
                     "bs_date": bs_point(v), "doc": v["docTypeCode"],
                     "docID": v["docID"], "ifrs": b.get("ifrs"),
                     "consolidated": b.get("consolidated"), **{k: b.get(k) for k in (
                         "cash", "recv", "sec", "invsec", "allow", "liab", "nci",
                         "issued", "treasury")}})
    log(f"除外内訳: {skipped}")

    rows.sort(key=lambda r: r["index"])
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    # 全件CSV（検算用）
    with open(DOCS / "netnet_all.csv", "w", encoding="utf-8-sig", newline="") as f:
        cols = ["rank", "code", "name", "index", "mcap", "nn", "price", "price_date", "bs_date",
                "doc", "docID", "ifrs", "consolidated", "cash", "recv", "sec", "invsec",
                "allow", "liab", "nci", "issued", "treasury"]
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)

    hits = [r for r in rows if r["index"] < THRESHOLD]
    base = max((r["price_date"] for r in rows), default=dt.date.today().isoformat())
    (DOCS / "index.html").write_text(render(hits, base, stats), encoding="utf-8")
    log(f"完了: 指数{THRESHOLD}未満 {len(hits)} 社 / 計算 {len(rows)} 社")
    for r in hits[:15]:
        log(f"  {r['rank']:>3} {r['code']} {r['name']} {r['index']:.3f}")


if __name__ == "__main__":
    main()
