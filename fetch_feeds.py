#!/usr/bin/env python3
"""抓取誠品新書、arXiv CS 新論文、Jellycat 現貨，輸出 data.json 與 dashboard.html。

只用 Python 標準函式庫（3.9 以上）。用法：
    python3 fetch_feeds.py                     # 三個來源全抓
    python3 fetch_feeds.py --only arxiv        # 只抓一個來源（arxiv / eslite / jellycat）
    python3 fetch_feeds.py --dump-html debug/  # 另存原始網頁，解析失敗時方便除錯
    python3 fetch_feeds.py --serve             # 開本機網頁 http://127.0.0.1:8765
                                               # 每次開啟頁面就更新（10 分鐘內開過則略過），
                                               # 可按「立即更新」，每天台灣時間 00:00 自動更新

瀏覽器備援（選用）：一般請求拿到的網頁解析不到資料時，改用 Chromium 載入再解析。
    pip install playwright && playwright install chromium

輸出：
    data.json       可拖進 Claude 頁面的「載入資料」
    dashboard.html  直接用瀏覽器開啟（封面圖片會從原站載入）

禮貌原則：遵守各站 robots.txt（不碰誠品 /search、Jellycat 搜尋與篩選網址），
每次請求之間預設間隔 3 秒（arXiv API 規範）或 10 秒（Jellycat robots.txt 對爬蟲的要求）。
"""
import argparse, base64, datetime as dt, html, json, re, sys, time
import urllib.request, urllib.error, urllib.parse
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

FROZEN = getattr(sys, "frozen", False)  # 打包成 exe 時為 True
HERE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))  # index.html、img/ 所在
HOME = Path(sys.executable).resolve().parent if FROZEN else HERE        # output/ 放在 exe 旁邊
UA = "personal-reading-digest/1.0 (+personal use; python-urllib)"
TZ = dt.timezone(dt.timedelta(hours=8))
DUMP = None
BLOCKED = set()   # 這次執行中回應「拒絕存取／驗證是否為機器人」的網站
BLOCK_CODES = (403, 429, 503)
CHALLENGE = re.compile(r"<title>[^<]*(just a moment|access denied|attention required|security check|are you a robot|robot check)[^<]*</title>|cf-chl-", re.I)


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def get(url, delay=0.0, tries=3):
    for i in range(tries):
        if delay:
            time.sleep(delay)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8"})
            with urllib.request.urlopen(req, timeout=40) as r:
                body = r.read().decode(r.headers.get_content_charset() or "utf-8", "replace")
            if CHALLENGE.search(body[:20000]):
                log(f"  網站要求驗證，停止讀取這個網站 {url}")
                BLOCKED.add(host_of(url))
                return ""
            if DUMP:
                name = re.sub(r"[^A-Za-z0-9]+", "_", url)[-120:] + ".html"
                (DUMP / name).write_text(body, encoding="utf-8")
            return body
        except urllib.error.HTTPError as e:
            log(f"  HTTP {e.code} {url}")
            if e.code in BLOCK_CODES:
                log(f"  停止讀取這個網站 {host_of(url)}")
                BLOCKED.add(host_of(url))
                return ""
            if e.code in (404, 410):
                return ""
        except Exception as e:  # 網路暫時錯誤
            log(f"  錯誤 {e} {url}")
        time.sleep(5 * (i + 1))
    return ""


def host_of(url):
    return url.split("//", 1)[-1].split("/", 1)[0].lower()


class Renderer:
    """備援：一般請求拿到的網頁解析不到資料（多半是內容要靠 JavaScript 產生）時，
    改用 Chromium 載入後再解析。需要另外安裝：pip install playwright && playwright install chromium
    網站回應拒絕存取或要求驗證時不會改用瀏覽器，而是停止讀取該網站並保留上次資料。"""

    def __init__(self, mode="auto"):
        self.mode, self.pw, self.browser, self.off = mode, None, None, mode == "never"

    def ensure(self):
        if self.off:
            return False
        if self.browser is None:
            try:
                from playwright.sync_api import sync_playwright
                self.pw = sync_playwright().start()
                self.browser = self.pw.chromium.launch()
            except Exception as e:
                log(f"  無法啟動瀏覽器備援（{type(e).__name__}）；要用請先安裝 playwright")
                self.off = True
                return False
        return True

    def get(self, url, delay=0.0):
        if self.off or host_of(url) in BLOCKED or not self.ensure():
            return ""
        if delay:
            time.sleep(delay)
        page = self.browser.new_page(locale="zh-TW")
        try:
            r = page.goto(url, wait_until="networkidle", timeout=60000)
            if r is not None and r.status in BLOCK_CODES:
                log(f"  瀏覽器載入回應 HTTP {r.status}，停止讀取這個網站 {url}")
                BLOCKED.add(host_of(url))
                return ""
            body = page.content()
            if CHALLENGE.search(body[:20000]):
                log(f"  網站要求驗證，停止讀取這個網站 {url}")
                BLOCKED.add(host_of(url))
                return ""
            if DUMP:
                (DUMP / ("rendered_" + re.sub(r"[^A-Za-z0-9]+", "_", url)[-110:] + ".html")).write_text(body, encoding="utf-8")
            return body
        except Exception as e:
            log(f"  瀏覽器載入失敗 {url}: {e}")
            return ""
        finally:
            page.close()

    def close(self):
        try:
            if self.browser:
                self.browser.close()
            if self.pw:
                self.pw.stop()
        except Exception:
            pass
        self.browser = self.pw = None


RENDER = Renderer("never")


def fetch_page(url, delay, ok):
    """先用一般請求；解析不到資料時改用瀏覽器載入。ok(body) 判斷這份網頁是否有要的資料。"""
    body = "" if RENDER.mode == "always" else get(url, delay=delay)
    if ok(body) or host_of(url) in BLOCKED or RENDER.off:
        return body
    log(f"  改用瀏覽器載入 {url}")
    body2 = RENDER.get(url, delay=0 if body else delay)
    return body2 if ok(body2) else body


def text_of(fragment):
    t = re.sub(r"<(script|style)[\s\S]*?</\1>", " ", fragment, flags=re.I)
    t = re.sub(r"<br\s*/?>|</(p|div|li|h\d|tr)>", "\n", t, flags=re.I)
    t = re.sub(r"<[^>]+>", " ", t)
    return re.sub(r"[ \t ]+", " ", html.unescape(t))


# ---------------- arXiv ----------------
ATOM = {"a": "http://www.w3.org/2005/Atom", "x": "http://arxiv.org/schemas/atom"}
CS_NAMES = {
    "cs.AI": "人工智慧", "cs.AR": "硬體架構", "cs.CC": "計算複雜度", "cs.CE": "計算工程與金融", "cs.CG": "計算幾何",
    "cs.CL": "計算語言學", "cs.CR": "密碼與資安", "cs.CV": "電腦視覺", "cs.CY": "電腦與社會", "cs.DB": "資料庫",
    "cs.DC": "分散與平行計算", "cs.DL": "數位圖書館", "cs.DM": "離散數學", "cs.DS": "資料結構與演算法",
    "cs.ET": "新興技術", "cs.FL": "形式語言", "cs.GL": "一般文獻", "cs.GR": "電腦圖學", "cs.GT": "賽局理論",
    "cs.HC": "人機互動", "cs.IR": "資訊檢索", "cs.IT": "資訊理論", "cs.LG": "機器學習", "cs.LO": "邏輯",
    "cs.MA": "多代理人系統", "cs.MM": "多媒體", "cs.MS": "數學軟體", "cs.NA": "數值分析", "cs.NE": "神經與演化計算",
    "cs.NI": "網路架構", "cs.OH": "其他", "cs.OS": "作業系統", "cs.PF": "效能", "cs.PL": "程式語言",
    "cs.RO": "機器人", "cs.SC": "符號計算", "cs.SD": "聲音", "cs.SE": "軟體工程", "cs.SI": "社會與資訊網路", "cs.SY": "系統與控制",
}
STOP = set("""a an the of for and or in on to with by from via as at is are be we our this that these those it its using use
based towards toward into over under than more most new novel approach approaches method methods model models paper study
results show propose proposed framework can which while when where how what not no also both between across their they
such each one two three via without within through large language learning data task tasks performance existing
may every still whether per here there them then than been being has have had were was do does did yet only even""".split())


def keywords_from(title, abstract, k=5):
    words = re.findall(r"[A-Za-z][A-Za-z\-]{2,}", f"{title} {title} {abstract}")
    c = Counter(w.lower() for w in words if w.lower() not in STOP)
    return [w for w, _ in c.most_common(k)]


def parse_arxiv(xml_text):
    root = ET.fromstring(xml_text)
    out = []
    for e in root.findall("a:entry", ATOM):
        g = lambda p: (e.findtext(p, "", ATOM) or "").strip()
        aid = g("a:id").rsplit("/abs/", 1)[-1]
        title = re.sub(r"\s+", " ", g("a:title"))
        abstract = re.sub(r"\s+", " ", g("a:summary"))
        comment = g("x:comment")
        cats = [c.get("term") for c in e.findall("a:category", ATOM)]
        prim = e.find("x:primary_category", ATOM)
        kw = []
        m = re.search(r"keywords?\s*[:：]\s*(.+)", comment, re.I)
        if m:
            kw = [s.strip() for s in re.split(r"[;,]", m.group(1)) if s.strip()][:8]
        clean = re.sub(r"v\d+$", "", aid)
        out.append({
            "id": clean,
            "title": title,
            "authors": [a.findtext("a:name", "", ATOM).strip() for a in e.findall("a:author", ATOM)],
            "published": g("a:published")[:10],
            "updated": g("a:updated")[:10],
            "primary": prim.get("term") if prim is not None else (cats[0] if cats else ""),
            "categories": cats,
            "keywords": kw,
            "keywords_auto": keywords_from(title, abstract),
            "comment": comment,
            "abstract": abstract,
            "url": "https://arxiv.org/abs/" + clean,
        })
    return out


def fetch_arxiv(n, start=0):
    log(f"arXiv：取第 {start + 1} 篇起共 {n} 篇 cs.* 投稿")
    url = ("https://export.arxiv.org/api/query?search_query=cat:cs.*"
           f"&sortBy=submittedDate&sortOrder=descending&start={start}&max_results={n}")
    body = get(url, delay=3)
    return parse_arxiv(body) if body else []


ARXIV_HTML_DELAY = 15  # arxiv.org/robots.txt 對一般爬蟲要求的 Crawl-delay


def arxiv_figure(aid):
    """讀 arXiv 的 HTML 版論文（/html 在 robots.txt 允許之列），回傳第一張 figure 圖片的網址。
    有 HTML 版但沒有圖時回傳空字串；還沒有 HTML 版（剛投稿的論文常見）或讀取失敗時回傳 None，下次再試。"""
    url = f"https://arxiv.org/html/{aid}"
    body = get(url, delay=ARXIV_HTML_DELAY, tries=2)
    if not body:
        return None
    m = re.search(r'<base\s+href="([^"]+)"', body)
    base = urllib.parse.urljoin(url + "/", html.unescape(m.group(1))) if m else url.rstrip("/") + "/"
    for fm in re.finditer(r'<figure\b[^>]*class="[^"]*\bltx_figure\b[^"]*"[^>]*>(.*?)</figure>', body, re.S):
        for im in re.finditer(r"<img\b[^>]*>", fm.group(1)):
            tag = im.group(0)
            src = re.search(r'\bsrc="([^"]+)"', tag)
            if not src or src.group(1).startswith("data:"):
                continue
            w = re.search(r'\bwidth="(\d+)', tag)
            if w and int(w.group(1)) < 80:  # 跳過小圖示
                continue
            u = urllib.parse.urljoin(base, html.unescape(src.group(1)))
            return u if u.startswith("https://") else ""
    return ""


def fill_figures(out, ids, lock=None, on_write=None, batch=5):
    """逐篇找縮圖並寫回 data.json。找圖不占用 lock，只有寫檔時才取得，
    所以本機網頁在找圖期間仍可「載入更多」。"""
    found = {}

    def flush():
        if not found:
            return
        if lock:
            lock.acquire()
        try:
            data = json.loads((out / "data.json").read_text(encoding="utf-8"))
            for x in data.get("arxiv", {}).get("items", []):
                if x["id"] not in found:
                    continue
                if found[x["id"]] is None:  # 還沒有 HTML 版：記次數，試滿 FIG_TRIES 次就不再找
                    x["figure_tries"] = x.get("figure_tries", 0) + 1
                    if x["figure_tries"] >= FIG_TRIES:
                        x["figure"] = ""
                else:
                    x["figure"] = found[x["id"]]
            write_outputs(data, out, quiet=True)
        finally:
            if lock:
                lock.release()
        found.clear()
        if on_write:
            on_write()

    if ids:
        log(f"arXiv 縮圖：逐篇讀 HTML 版，共 {len(ids)} 篇，每篇間隔 {ARXIV_HTML_DELAY} 秒")
    for i, aid in enumerate(ids, 1):
        if "arxiv.org" in BLOCKED:
            log("  arxiv.org 拒絕存取，停止找縮圖")
            break
        found[aid] = r = arxiv_figure(aid)
        log(f"  {i}/{len(ids)} {aid}：" + ("找到縮圖" if r else "沒有圖" if r == "" else "還沒有 HTML 版，下次再試"))
        if i % batch == 0:
            flush()
    flush()


FIG_TRIES = 4  # 每天一次，約試四天


def figure_todo(items, limit):
    """還沒找過縮圖的論文（新到舊），最多 limit 篇。figure 為空字串代表找過但沒有。"""
    return [x["id"] for x in items if "figure" not in x][:max(limit, 0)]


# ---------------- 誠品 ----------------
ESLITE = "https://www.eslite.com"
ESLITE_CATS = {"3": "中文書", "42401": "外文書", "42507": "日文書", "42187": "電子書", "42637": "童書"}
# 中文書第二層分類（誠品線上中文書頁左側選單，2026-12-20）；頁面類別選單用同一份清單
BOOK_CATS = [("28", "文學"), ("63", "心理勵志"), ("80", "商業財經"), ("61", "人文史哲"), ("76", "社會科學"),
             ("4", "藝術設計"), ("97", "語言學習"), ("23110", "考試用書"), ("48867", "國高中技職考用"),
             ("9", "生活風格"), ("141", "飲食"), ("125", "旅遊"), ("153", "醫學保健"), ("119", "自然科普"),
             ("110", "電腦"), ("137", "動漫畫／圖文"), ("45", "輕小說"), ("83", "親子教養"), ("334", "青少年"),
             ("162", "簡體書")]


def _b64list(v):
    v = html.unescape(v)
    try:
        raw = base64.urlsafe_b64decode(v + "=" * (-len(v) % 4)).decode("utf-8")
        val = json.loads(raw)
        return val if isinstance(val, list) else [str(val)]
    except Exception:
        return []


def img_url(u):
    """整理圖片網址：補上 https、去掉尺寸樣板，只接受 http(s)。"""
    u = html.unescape((u or "").strip().split(",")[0].split(" ")[0])
    if u.startswith("//"):
        u = "https:" + u
    u = u.replace("{:size}", "500x659")
    return u if u.startswith("http") else ""


def meta(page, prop):
    m = re.search(r'<meta[^>]+(?:property|name)="%s"[^>]+content="([^"]*)"' % re.escape(prop), page) or \
        re.search(r'<meta[^>]+content="([^"]*)"[^>]+(?:property|name)="%s"' % re.escape(prop), page)
    return html.unescape(m.group(1)).strip() if m else ""


def parse_eslite_product(page, url):
    people = {"author": [], "translator": [], "painter": [], "manufacturer": []}
    for key, val in re.findall(r'/search\?(author|translator|painter|manufacturer)=([A-Za-z0-9_\-=%]+)', page):
        for name in _b64list(val.replace("%3D", "=")):
            if name not in people[key]:
                people[key].append(name)
    txt = text_of(page)
    def spec(label):
        m = re.search(label + r"\s*/\s*([^\n]+?)\s*(?:\n|$)", txt)
        return m.group(1).strip() if m else ""
    title = meta(page, "og:title").split("│")[0].split("|")[0].strip()
    if not title:
        m = re.search(r"<h1[^>]*>([\s\S]*?)</h1>", page)
        title = text_of(m.group(1)).strip() if m else ""
    pub = re.search(r"出\s*版\s*日\s*期\s*[：:]\s*(\d{4}/\d{1,2}/\d{1,2})", txt)
    crumb = []
    b = re.search(r'breadcrumb[\s\S]{0,4000}?</(?:nav|ol|ul)>', page)
    if b:
        crumb = [text_of(t).strip() for t in re.findall(r'<a[^>]+href="[^"]*/category/\d+/\d+"[^>]*>([\s\S]*?)</a>', b.group(0))]
        crumb = [c for c in crumb if c]
    cover = meta(page, "og:image")
    lang = re.sub(r"^\w+:", "", spec("語言"))
    binding = re.sub(r"^\w+:", "", spec("裝訂"))
    is_ebook = any("電子書" in c for c in crumb) or "電子書" in binding or "/ebook" in url
    nums = [int(x.replace(",", "")) for x in re.findall(r"\$\s*([\d,]{2,7})", txt[:6000])]
    price = meta(page, "product:price:amount") or meta(page, "product:price")
    return {
        "id": url.rstrip("/").rsplit("/", 1)[-1],
        "title": title,
        "authors": people["author"], "translators": people["translator"], "illustrators": people["painter"],
        "publisher": (people["manufacturer"] or [""])[0],
        "published": pub.group(1).replace("/", "-") if pub else "",
        "language": lang,
        "subject": " > ".join(crumb[1:] if len(crumb) > 1 else crumb),
        "format": "電子書" if is_ebook else "紙本",
        "binding": binding,
        "price": int(float(price)) if price else (min(nums) if nums else None),
        "list_price": max(nums) if nums else None,
        "isbn": spec("ISBN13"),
        "cover": img_url(cover),
        "url": url,
    }


ATHENA_API = "https://athena.eslite.com/api"   # 誠品線上網頁自己用的資料服務（robots.txt：Allow: /api/）
ATHENA_DELAY = 1.0   # 資料服務每次請求間隔秒數
_TREE = {}


def eslite_leaves(cid, delay):
    """分類代號底下的第 3 層分類。誠品書單只掛在第 3 層，第 1、2 層直接查會是 0 本。"""
    if not _TREE:
        tree = get_json(f"{ATHENA_API}/v1/categories", delay)
        nodes = tree if isinstance(tree, list) else (tree.get("data") or tree.get("categories") or [])
        def walk(ns):
            for n in ns or []:
                if isinstance(n, dict) and "id" in n:
                    _TREE[str(n["id"])] = n
                    walk(n.get("children"))
        walk(nodes)
        log(f"誠品：分類樹 {len(_TREE)} 個節點")
    node = _TREE.get(str(cid))
    if not node:
        return [str(cid)]
    out = []
    def walk3(n):
        kids = [k for k in n.get("children") or [] if isinstance(k, dict)]
        if int(n.get("depth") or 0) >= 3 or not kids:
            out.append(str(n["id"]))
        else:
            for k in kids:
                walk3(k)
    walk3(node)
    return out


def eslite_list(cid, n, delay):
    """第 3 層分類最新上架的 n 本（依出版日期新到舊）。"""
    q = urllib.parse.urlencode({"page_no": 1, "sort_type": "date", "sort_order": "desc",
                                "page_size": n, "is_available": "true"})
    return (get_json(f"{ATHENA_API}/v1/categories/{cid}/products?{q}", delay) or {}).get("products") or []


def fetch_eslite(cats, limit, delay, per_cat=0):
    """per_cat > 0：中文書各主類別（BOOK_CATS）各取最新 per_cat 本；否則從 cats 各分類合計取最新 limit 本。
    其餘留在 pending（[商品代號, 類別]），往下捲時再補。出版日期晚於今天的預購書不列。"""
    delay = max(ATHENA_DELAY, 0) if delay else 0
    today = dt.datetime.now(TZ).strftime("%Y-%m-%d")
    groups = [(cid, name) for cid, name in BOOK_CATS] if per_cat else [(c.split("/")[-1], "") for c in cats]
    n = per_cat or limit
    ids, pending, seen = [], [], set()
    pool_all = []
    for cid, name in groups:
        if host_of(ATHENA_API) in BLOCKED:
            break
        leaves = eslite_leaves(cid, delay)
        log(f"誠品：{name or cid}，{len(leaves)} 個子分類")
        pool = []
        for leaf in leaves:
            if host_of(ATHENA_API) in BLOCKED:
                break
            for c in eslite_list(leaf, n, delay):
                g, d = str(c.get("guid") or ""), str(c.get("manufacturer_date") or "")[:10]
                if g and g not in seen and (not d or d <= today):
                    seen.add(g)
                    pool.append((d, g))
        pool.sort(reverse=True)
        if per_cat:
            ids += [(g, name) for _, g in pool[:per_cat]]
            pending += [[g, name] for _, g in pool[per_cat:]]
        else:
            pool_all += pool
    if not per_cat:
        pool_all.sort(reverse=True)
        ids = [(g, "") for _, g in pool_all[:limit]]
        pending = [[g, ""] for _, g in pool_all[limit:]]
    return fetch_eslite_products(ids, delay), pending


def tag_subject(book, cat):
    if cat and book["subject"].split(" > ")[0] != cat:
        book["subject"] = cat + (" > " + book["subject"] if book["subject"] else "")
    return book


def _names(v):
    return [x.strip() for x in re.split(r"[、,，;；/]", v or "") if x.strip()]


def eslite_book(info, guid):
    spec = {s.get("tag"): re.sub(r"^\w+:", "", str(s.get("name") or "")).strip()
            for s in info.get("product_specifications") or [] if isinstance(s, dict)}
    prices = [int(float(info[k])) for k in ("final_price", "retail_price") if info.get(k)]
    photos = sorted([p for p in info.get("photos") or [] if isinstance(p, dict)], key=lambda p: p.get("position") or 0)
    cover = (photos[0].get("large_path") or photos[0].get("original_path")) if photos else ""
    return {
        "id": guid,
        "title": (info.get("name") or "").strip(),
        "authors": _names(info.get("author")), "translators": _names(info.get("translator")),
        "illustrators": _names(info.get("painter")),
        "publisher": (info.get("supplier") or "").strip(),
        "published": str(info.get("manufacturer_date") or "")[:10],
        "language": spec.get("language", ""),
        "subject": (info.get("level3_name") or "").strip(),
        "format": "電子書" if info.get("is_ebook") else "紙本",
        "binding": spec.get("coverType", ""),
        "price": min(prices) if prices else None,
        "list_price": max(prices) if prices else None,
        "isbn": info.get("isbn13") or "",
        "cover": img_url(cover),
        "url": f"{ESLITE}/product/{guid}",
    }


def fetch_eslite_products(pids, delay):
    """pids：商品代號，或 (代號, 類別)。明細來自誠品線上的商品資料服務。"""
    delay = max(ATHENA_DELAY, 0) if delay else 0
    books = []
    for pid in pids:
        pid, cat = (pid if isinstance(pid, (list, tuple)) else (pid, ""))
        if host_of(ATHENA_API) in BLOCKED:
            break
        log(f"  商品 {pid}")
        info = get_json(f"{ATHENA_API}/v1/products/{pid}?datetime={dt.datetime.now(TZ).strftime('%Y%m%d%H%M%S')}", delay)
        if info and info.get("name"):
            try:
                books.append(tag_subject(eslite_book(info, str(pid)), cat))
            except Exception as e:
                log(f"  解析失敗 {pid}: {e!r}")
    books.sort(key=lambda b: b["published"] or "", reverse=True)
    return books


HOLMES = "https://holmes.eslite.com/v1/search"          # 誠品線上自己的搜尋服務（robots.txt 只擋 googlebot）
ATHENA = "https://athena.eslite.com/api/v1/products/{}"   # 誠品線上商品資料
NOT_PLUSH_ZH = re.compile(r"斜背包|背包|提袋|吊飾|掛飾|鑰匙圈|書|毯|安撫巾|搖鈴|卡片")
STORE_NONE = re.compile(r"無庫存|缺貨|暫無")


def get_json(url, delay=0.0):
    body = get(url, delay=delay)
    try:
        return json.loads(body) if body else {}
    except ValueError:
        return {}


def store_stock(pid, delay):
    """開商品頁、按「查詢門市庫存」，回傳有庫存的門市名稱。需要瀏覽器（playwright）；
    品牌旗艦館商品沒有門市庫存，不用查。查不到時回傳 None（不是 0 家）。"""
    if host_of(ESLITE) in BLOCKED or not RENDER.ensure():
        return None
    if delay:
        time.sleep(delay)
    page = RENDER.browser.new_page(locale="zh-TW")
    try:
        r = page.goto(f"{ESLITE}/product/{pid}", wait_until="networkidle", timeout=60000)
        if r is not None and r.status in BLOCK_CODES:
            log(f"  門市庫存：商品頁回應 HTTP {r.status}，停止讀取 {host_of(ESLITE)}")
            BLOCKED.add(host_of(ESLITE))
            return None
        btn = page.get_by_text("查詢門市庫存", exact=True)
        if not btn.count():
            log(f"  門市庫存：頁面沒有查詢按鈕（HTTP {r.status if r else '?'}，標題「{page.title()[:40]}」）")
            return None
        btn.first.click()
        page.get_by_text("庫存狀態").first.wait_for(timeout=15000)
        rows = page.evaluate("""() => {
          const out = [];
          for (const el of document.querySelectorAll('*')) {
            if (el.children.length < 3 || el.children.length > 6) continue;
            const t = [...el.children].map(c => c.innerText.trim());
            if (/^誠品/.test(t[0]) && /庫存|電洽|有貨|現貨/.test(t[t.length - 1])) out.push([t[0], t[t.length - 1]]);
          }
          return out;
        }""")
        names = []
        for name, status in rows:
            if not STORE_NONE.search(status) and name not in names:
                names.append(name)
        return names
    except Exception as e:
        log(f"  門市庫存查詢失敗 {pid}: {type(e).__name__}")
        return None
    finally:
        page.close()


def fetch_eslite_jc(max_pages, delay):
    """誠品線上的 Jellycat 玩偶，兩種貨源：
    可訂購：線上按鈕是「加入購物車」（搜尋服務的 button_status = add_to_shopping_cart）；
    門市有現貨：商品頁「查詢門市庫存」列出的門市（品牌旗艦館商品沒有門市庫存）。
    兩者都沒有的商品不列入。"""
    items, seen = [], set()
    for page_no in range(1, max_pages + 1):
        log(f"誠品 Jellycat：讀搜尋結果第 {page_no} 頁")
        d = get_json(f"{HOLMES}?{urllib.parse.urlencode({'q': 'jellycat', 'page_size': 100, 'page_no': page_no})}", delay)
        res = d.get("results") or []
        for r in res:
            pid, name = str(r.get("id", "")), r.get("name", "")
            if pid in seen or "jellycat" not in name.lower():
                continue
            seen.add(pid)
            cats = " ".join(r.get("categories") or [])
            if "絨毛玩偶" not in cats or NOT_PLUSH.search(name) or NOT_PLUSH_ZH.search(name):
                continue
            photo = r.get("product_photo_url", "")
            m = re.search(r"/(?:newItem/)?(\d{4})/(\d{2})/(\d{2})/", photo) or re.search(r"/(\d{4})(\d{2})(\d{2})\d{6,}\.\w+$", photo)
            items.append({"id": pid, "name": re.sub(r"\s+", " ", name),
                          "price": int(float(r["final_price"])) if r.get("final_price") else None,
                          "url": f"{ESLITE}/product/{pid}", "image": img_url(photo),
                          "listed": "-".join(m.groups()) if m else "",
                          "online": r.get("button_status") == "add_to_shopping_cart",
                          "stores": None, "flagship": None})
        if len(res) < 100 or page_no * 100 >= int(d.get("total_size") or 0):
            break
    for it in items:
        info = get_json(ATHENA.format(it["id"]) + "?datetime=" + dt.datetime.now(TZ).strftime("%Y%m%d%H%M%S"), delay)
        if info:
            it["flagship"] = bool(info.get("mall_products"))
        if it["flagship"]:
            it["stores"] = []
        else:
            log(f"  門市庫存 {it['name']}")
            it["stores"] = store_stock(it["id"], delay)
    items = [it for it in items if it["online"] or it["stores"]]
    items.sort(key=lambda x: x["listed"], reverse=True)
    return items


# ---------------- Jellycat ----------------
NOT_PLUSH = re.compile(r"bag charm|\bbag\b|decoration|\bbook\b|personalised|gift card|blanket|comforter|rattle|tote|wreath", re.I)
SOLD_OUT = re.compile(r"out of stock|sold out|retired|coming soon|notify me|unavailable", re.I)
IN_STOCK = re.compile(r"add to (bag|cart|basket)|choose options|buy now", re.I)


def jellycat_cards(page, base):
    blocks = re.findall(r"<article[^>]*class=\"[^\"]*card[\s\S]*?</article>", page, re.I)
    if not blocks:  # 備援：以 data-product-id / data-entity-id 切段
        idx = [m.start() for m in re.finditer(r'data-(?:product|entity)-id="\d+"', page)]
        blocks = [page[a:b] for a, b in zip(idx, idx[1:] + [len(page)])]
    items = []
    for blk in blocks:
        hrefs = [h for h in re.findall(r'href="([^"#?]+/)"', blk) if base.split("//")[1] in h or h.startswith("/")]
        if not hrefs:
            continue
        url = hrefs[0] if hrefs[0].startswith("http") else base + hrefs[0]
        t = re.search(r'class="[^"]*card-title[^"]*"[^>]*>([\s\S]*?)</', blk)
        name = text_of(t.group(1)).strip() if t else ""
        if not name:
            a = re.search(r'alt="([^"]+)"', blk)
            name = html.unescape(a.group(1)).strip() if a else url.rstrip("/").rsplit("/", 1)[-1].replace("-", " ").title()
        body = text_of(blk)
        price = re.search(r"(From\s*)?([€£$]\s?[\d.,]+)", body)
        img = re.search(r'(?:data-src|data-srcset|srcset|src)="([^" ]+\.(?:jpe?g|png|webp)[^" ]*)', blk, re.I)
        status = "out" if SOLD_OUT.search(body) else ("in" if IN_STOCK.search(body) else "unknown")
        items.append({"name": re.sub(r"\s+", " ", name), "url": url,
                      "price": (price.group(1) or "") + price.group(2) if price else "",
                      "image": img_url(img.group(1)) if img else "", "status": status})
    return items


def fetch_jellycat(store, max_pages, delay):
    base = {"eu": "https://eu.jellycat.com", "uk": "https://jellycat.com", "us": "https://us.jellycat.com"}[store]
    seen, items = set(), []
    for p in range(1, max_pages + 1):
        url = f"{base}/shop-all" + (f"?page={p}" if p > 1 else "")
        log(f"Jellycat：第 {p} 頁")
        page = fetch_page(url, delay, lambda b: bool(jellycat_cards(b, base)))
        cards = jellycat_cards(page, base) if page else []
        new = [c for c in cards if c["url"] not in seen]
        if not new:
            break
        for c in new:
            seen.add(c["url"])
            items.append(c)
    plush = [c for c in items if c["status"] == "in" and not NOT_PLUSH.search(c["name"])]
    log(f"  共 {len(items)} 件，現貨玩偶 {len(plush)} 件")
    return plush, base


# ---------------- 輸出 ----------------
def write_outputs(data, outdir, quiet=False):
    outdir.mkdir(parents=True, exist_ok=True)
    js = json.dumps(data, ensure_ascii=False, indent=1)
    (outdir / "data.json").write_text(js, encoding="utf-8")
    tpl = (HERE / "index.html").read_text(encoding="utf-8")
    safe = js.replace("</", "<\\/")
    page = re.sub(r'(<script id="data" type="application/json">)[\s\S]*?(</script>)',
                  lambda m: m.group(1) + safe + m.group(2), tpl, count=1)
    (outdir / "dashboard.html").write_text(page, encoding="utf-8")
    if not quiet:
        log(f"完成：{outdir/'data.json'}、{outdir/'dashboard.html'}")


def run_fetch(a, progress=None):
    """抓一次並寫出 data.json 與 dashboard.html。某來源抓到 0 筆時保留上一次的資料。
    每抓完一個來源就寫檔一次，progress(來源) 會在寫檔後被呼叫。"""
    global RENDER
    BLOCKED.clear()
    RENDER = Renderer(a.browser)
    try:
        return _run_fetch(a, progress)
    finally:
        RENDER.close()


def _run_fetch(a, progress):
    want = set(a.only or ["arxiv", "eslite", "jellycat", "eslite_jc"])
    out = Path(a.out)
    old = {}
    if (out / "data.json").exists():
        try:
            old = json.loads((out / "data.json").read_text(encoding="utf-8"))
        except ValueError:
            old = {}
    data = dict(old) if a.merge else {}
    data.pop("snapshot", None)
    now = dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
    failed = []

    hosts = {"arxiv": "export.arxiv.org", "eslite": "www.eslite.com", "jellycat": "", "eslite_jc": "www.eslite.com"}

    def safe(key, fn):
        """單一來源出錯時記錄原因、保留上次資料，不讓整次更新中斷。"""
        try:
            return fn()
        except Exception as e:
            import traceback
            log(f"  {key} 出錯：{e!r}")
            traceback.print_exc()
            return None

    def put(key, block):
        if block is None:
            block = {"fetched": now, "source": "", "items": []}
        blocked = (hosts[key] in BLOCKED) if hosts[key] else any("jellycat" in h for h in BLOCKED)
        if block["items"] or not old.get(key, {}).get("items"):
            data[key] = block
        else:
            why = "網站拒絕存取或要求驗證" if blocked else "抓取失敗"
            failed.append(f"{ {'arxiv': 'arXiv', 'eslite': '誠品', 'jellycat': 'Jellycat', 'eslite_jc': '誠品 Jellycat'}[key]}（{why}）")
            data[key] = dict(old[key], stale=f"{now} {why}，顯示上次資料")
            log(f"  {key} 這次抓到 0 筆，保留上次資料")
        write_outputs(data, out)
        if progress:
            progress(key)

    def do_arxiv():
        papers = fetch_arxiv(a.arxiv_max)
        prev = {x["id"]: x for x in old.get("arxiv", {}).get("items", [])}
        for x in papers:
            for k in ("figure", "figure_tries"):
                if k in prev.get(x["id"], {}):
                    x[k] = prev[x["id"]][k]
        return {"fetched": now, "source": "arXiv API（export.arxiv.org）", "items": papers, "cat_names": CS_NAMES}

    def do_eslite():
        cats = [c.strip() for c in a.eslite_cats.split(",") if c.strip()]
        books, pending = fetch_eslite(cats, a.eslite_limit, a.delay, a.eslite_per_cat)
        return {"fetched": now, "source": "誠品線上資料服務（athena.eslite.com）", "items": books, "pending": pending,
                "categories": [n for _, n in BOOK_CATS]}

    def do_jellycat():
        items, base = fetch_jellycat(a.jellycat_store, a.jellycat_pages, max(a.delay, 10))
        return {"fetched": now, "source": base, "items": items}

    def do_eslite_jc():
        return {"fetched": now, "source": "誠品線上搜尋服務與商品頁門市庫存", "items": fetch_eslite_jc(a.eslite_jc_pages, a.delay)}

    for key, fn in (("arxiv", do_arxiv), ("eslite", do_eslite), ("jellycat", do_jellycat), ("eslite_jc", do_eslite_jc)):
        if key in want:
            put(key, safe(key, fn))
    write_outputs(data, out)
    return failed


# ---------------- 本機網頁（--serve） ----------------
def next_run_at(hhmm, now=None):
    h, m = (int(x) for x in hhmm.split(":"))
    now = now or dt.datetime.now(TZ)
    t = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return t if t > now else t + dt.timedelta(days=1)


def serve(a):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    global RENDER
    a.merge = True  # 逐一更新來源時，其他來源先保留上次資料
    out = Path(a.out)
    lock = threading.Lock()
    st = {"running": False, "last_ok": "", "last_error": "", "next_run": "", "rev": 0, "done": []}
    last_ts = [0.0]
    if (out / "data.json").exists():
        last_ts[0] = (out / "data.json").stat().st_mtime
        st["last_ok"] = dt.datetime.fromtimestamp(last_ts[0], TZ).strftime("%Y-%m-%d %H:%M")

    def progress(key):
        st["done"].append(key)
        st["rev"] += 1

    figq = {"busy": False}

    def figs_later():
        """背景替還沒有縮圖的 arXiv 論文找圖；找到一批就更新 data.json，頁面會自動換上。"""
        if figq["busy"] or a.arxiv_figs <= 0:
            return
        figq["busy"] = True

        def run():
            tried = set()  # 這一輪找過的論文不再重找，還沒有 HTML 版的留到下次更新
            try:
                while True:
                    data = json.loads((out / "data.json").read_text(encoding="utf-8"))
                    todo = [i for i in figure_todo(data.get("arxiv", {}).get("items", []), 10 ** 6) if i not in tried]
                    if not todo or "arxiv.org" in BLOCKED:
                        break
                    tried.update(todo[:5])
                    fill_figures(out, todo[:5], lock=lock, on_write=lambda: st.__setitem__("rev", st["rev"] + 1))
            except Exception as e:
                log(f"找縮圖失敗：{e}")
            finally:
                figq["busy"] = False
        threading.Thread(target=run, daemon=True).start()

    def job(min_age=0):
        """開始一次完整更新。min_age 秒內剛更新過就不再更新（避免重複開頁時一直重抓）。"""
        if min_age and time.time() - last_ts[0] < min_age:
            return "fresh"
        if st["running"]:
            return "running"
        st["running"], st["done"] = True, []
        def work():
            lock.acquire()  # 若正在「載入更多」，等它結束再開始
            try:
                failed = run_fetch(a, progress)
                last_ts[0] = time.time()
                st["last_ok"] = dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
                st["last_error"] = "、".join(failed) if failed else ""
            except Exception as e:
                st["last_error"] = str(e)[:200]
                log(f"更新失敗：{e}")
            finally:
                st["running"] = False
                lock.release()
            figs_later()
        threading.Thread(target=work, daemon=True).start()
        return "started"

    def scheduler():
        while True:
            nxt = next_run_at(a.daily_at)
            st["next_run"] = nxt.strftime("%Y-%m-%d %H:%M")
            while dt.datetime.now(TZ) < nxt:
                time.sleep(min(60, max(1, (nxt - dt.datetime.now(TZ)).total_seconds())))
            log(f"排程更新 {st['next_run']}")
            job()
            time.sleep(61)

    class H(BaseHTTPRequestHandler):
        def send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path in ("/", "/index.html", "/dashboard.html"):
                f = out / "dashboard.html"
                if f.exists():
                    return self.send(200, f.read_bytes(), "text/html; charset=utf-8")
                tpl = (HERE / "index.html").read_text(encoding="utf-8")
                return self.send(200, tpl.encode(), "text/html; charset=utf-8")
            if path == "/data.json" and (out / "data.json").exists():
                return self.send(200, (out / "data.json").read_bytes(), "application/json; charset=utf-8")
            if path == "/api/status":
                return self.send(200, json.dumps(st, ensure_ascii=False).encode(), "application/json; charset=utf-8")
            m = re.fullmatch(r"/img/([\w.-]+\.(png|jpg))", path)
            if m and (HERE / "img" / m.group(1)).is_file():
                kind = "image/png" if m.group(2) == "png" else "image/jpeg"
                return self.send(200, (HERE / "img" / m.group(1)).read_bytes(), kind)
            self.send(404, b"not found", "text/plain")

        def do_POST(self):
            origin = self.headers.get("Origin", "")
            if origin and origin not in (f"http://127.0.0.1:{a.port}", f"http://localhost:{a.port}"):
                return self.send(403, b"forbidden", "text/plain")
            if self.path.startswith("/api/more?"):
                qs = urllib.parse.parse_qs(self.path.split("?", 1)[1])
                res = load_more((qs.get("src") or [""])[0], (qs.get("cat") or [""])[0])
                return self.send(200, json.dumps(res, ensure_ascii=False).encode(), "application/json; charset=utf-8")
            if self.path.split("?")[0] == "/api/refresh":
                # 開頁自動觸發（auto=1）時，10 分鐘內剛更新過就略過；按「立即更新」一律重抓
                r = job(600 if "auto=1" in self.path else 0)
                return self.send(202, json.dumps({"result": r}).encode(), "application/json")
            self.send(404, b"not found", "text/plain")

        def log_message(self, *args):
            pass

    def load_more(src, cat=""):
        """往下捲到底時，再抓一批較早的資料並併入 data.json。"""
        global RENDER
        if not lock.acquire(blocking=False):
            return {"busy": True}
        BLOCKED.clear()
        RENDER = Renderer(a.browser)
        try:
            data = json.loads((out / "data.json").read_text(encoding="utf-8"))
            blk = data.get(src) or {"items": []}
            items = blk.setdefault("items", [])
            if src == "arxiv":
                seen = {x["id"] for x in items}
                new = [x for x in fetch_arxiv(50, start=len(items)) if x["id"] not in seen]
                blk["more"] = bool(new)
            elif src == "eslite":
                pend = [p if isinstance(p, list) else [p, ""] for p in blk.get("pending", [])]
                seen = {x["id"] for x in items}
                pick = [p for p in pend if not cat or p[1] == cat][:12]
                blk["pending"] = [p for p in pend if p not in pick]
                new = fetch_eslite_products([p for p in pick if p[0] not in seen], a.delay)
                blk["more"] = bool(blk["pending"])
            else:
                return {"items": [], "more": False}
            if not new and BLOCKED:
                return {"error": "網站拒絕存取或要求驗證"}
            items.extend(new)
            data[src] = blk
            write_outputs(data, out)
            if src == "arxiv":
                threading.Timer(1, figs_later).start()
            return {"items": new, "more": blk["more"], "pending": blk.get("pending")}
        except Exception as e:
            log(f"載入更多失敗：{e}")
            return {"error": str(e)[:200]}
        finally:
            RENDER.close()
            lock.release()

    threading.Thread(target=scheduler, daemon=True).start()
    if not (out / "data.json").exists():
        job()
    else:
        figs_later()
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), H)
    log(f"本機網頁：http://127.0.0.1:{a.port}　每天台灣時間 {a.daily_at} 自動更新（Ctrl+C 結束）")
    if getattr(a, "open", False):
        import webbrowser
        threading.Timer(1.0, webbrowser.open, (f"http://127.0.0.1:{a.port}",)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


def main():
    global DUMP
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", choices=["arxiv", "eslite", "jellycat", "eslite_jc"], action="append")
    ap.add_argument("--eslite-jc-pages", type=int, default=3, help="誠品 Jellycat 搜尋結果最多讀幾頁（每頁 100 筆）")
    ap.add_argument("--eslite-per-cat", type=int, default=6,
                    help="中文書每個主類別取最新幾本（0 = 改用 --eslite-cats 的舊做法）")
    ap.add_argument("--arxiv-max", type=int, default=100)
    ap.add_argument("--figs-only", action="store_true", help="只替 output/data.json 裡還沒有縮圖的論文找圖")
    ap.add_argument("--arxiv-figs", type=int, default=100,
                    help="每次最多替幾篇還沒有縮圖的論文找圖（每篇間隔 15 秒；0 = 不找）")
    ap.add_argument("--eslite-cats", default="3,42401,42187,42637",
                    help="誠品分類代號，逗號分隔；1 層分類填代號（3=中文書），其他層填 2/137 這種形式")
    ap.add_argument("--eslite-limit", type=int, default=40, help="最多抓幾本書的明細")
    ap.add_argument("--jellycat-store", choices=["eu", "uk", "us"], default="eu",
                    help="eu = Europe & Rest of World（歐元），台灣讀者看這個；uk 英鎊；us 美元")
    ap.add_argument("--jellycat-pages", type=int, default=40)
    ap.add_argument("--delay", type=float, default=3.0, help="誠品每次請求間隔秒數")
    ap.add_argument("--out", default=str(HOME / "output"))
    ap.add_argument("--merge", action="store_true", help="保留舊 data.json 中這次沒抓的來源")
    ap.add_argument("--dump-html", metavar="DIR")
    ap.add_argument("--serve", action="store_true", help="開本機網頁，可手動更新並每天定時更新")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--daily-at", default="00:00", help="每天自動更新的台灣時間（HH:MM）")
    ap.add_argument("--browser", choices=["auto", "always", "never"], default="auto",
                    help="auto：一般請求解析不到資料時改用 Chromium 載入（需安裝 playwright）；always：一律用瀏覽器；never：不用")
    argv = sys.argv[1:]
    if FROZEN and not argv:  # 直接雙擊 exe：開本機網頁並打開瀏覽器
        argv = ["--serve", "--open"]
    ap.add_argument("--open", action="store_true", help="啟動本機網頁後自動用預設瀏覽器打開")
    a = ap.parse_args(argv)
    if a.dump_html:
        DUMP = Path(a.dump_html); DUMP.mkdir(parents=True, exist_ok=True)
    if a.serve:
        serve(a)
    elif a.figs_only:
        out = Path(a.out)
        data = json.loads((out / "data.json").read_text(encoding="utf-8"))
        fill_figures(out, figure_todo(data.get("arxiv", {}).get("items", []), a.arxiv_figs))
    else:
        run_fetch(a)
        if not a.only or "arxiv" in a.only:
            out = Path(a.out)
            data = json.loads((out / "data.json").read_text(encoding="utf-8"))
            try:
                fill_figures(out, figure_todo(data.get("arxiv", {}).get("items", []), a.arxiv_figs))
            except Exception as e:
                log(f"找縮圖出錯：{e!r}")


if __name__ == "__main__":
    main()
