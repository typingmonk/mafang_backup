#!/usr/bin/env python3
"""下載 Matters 文章備份中的所有圖片（內文圖＋封面），並產生離線版 HTML。

用法（在 repo 根目錄執行）：
    python3 -I scripts/backup_images.py

步驟：
  1. 透過 server.matters.town GraphQL 取得每篇文章封面網址（快取於 covers.json）
  2. 從 JSON 的 contentHTML 取出所有 <img src>，以圖片 UUID 去重
  3. 下載盡可能接近原圖的版本：
       - imagedelivery.net（Cloudflare Images）：把 /public 換成 /w=12000，取得原始像素尺寸
       - assets.matters.news：直接下載（即為原檔）
     已存在的檔案會跳過，可中斷後續跑
  4. 寫出 images_manifest.csv（每張圖出現在哪些文章、尺寸、sha256）
  5. 由 index.html 產生 index_offline.html（圖片改指向本地，並在每篇開頭加上封面）
"""
import csv
import hashlib
import json
import re
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_JSON = ROOT / "mafang_matters_全文備份.json"
SRC_HTML = ROOT / "index.html"
OUT_HTML = ROOT / "index_offline.html"
IMG_DIR = ROOT / "images"
COVERS_JSON = ROOT / "covers.json"
MANIFEST = ROOT / "images_manifest.csv"
FAILED = ROOT / "images_failed.csv"

UA = "Mozilla/5.0 (archive script)"
GRAPHQL = "https://server.matters.town/graphql"
UUID_RE = re.compile(r"/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})[./]", re.I)
IMG_RE = re.compile(r'<img[^>]+src="([^"]+)"')
CTYPE_EXT = {"image/jpeg": "jpeg", "image/png": "png", "image/gif": "gif",
             "image/webp": "webp", "image/svg+xml": "svg", "image/avif": "avif"}
MAGIC = [(b"\xff\xd8\xff", "image/jpeg"), (b"\x89PNG", "image/png"), (b"GIF8", "image/gif"),
         (b"RIFF", "image/webp")]


def http(url, data=None, headers=None, timeout=60):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.headers.get("Content-Type", "").split(";")[0].strip(), r.read()


def uuid_of(url):
    m = UUID_RE.search(url)
    return m.group(1).lower() if m else None


def best_url(url):
    if "imagedelivery.net" in url:
        return re.sub(r"/[^/]+$", "/w=12000", url)
    return url


# ---------- 1. 封面 ----------
def fetch_covers(articles):
    covers = json.loads(COVERS_JSON.read_text()) if COVERS_JSON.exists() else {}
    todo = [a["shortHash"] for a in articles if a["shortHash"] not in covers]
    for i in range(0, len(todo), 20):
        chunk = todo[i:i + 20]
        q = "{" + " ".join(f'a{j}: article(input:{{shortHash:"{h}"}}){{ shortHash cover }}'
                           for j, h in enumerate(chunk)) + "}"
        _, body = http(GRAPHQL, json.dumps({"query": q}).encode(), {"Content-Type": "application/json"})
        data = json.loads(body).get("data") or {}
        for j, h in enumerate(chunk):
            node = data.get(f"a{j}")
            if node is not None:
                covers[h] = node.get("cover")
        time.sleep(0.5)
    COVERS_JSON.write_text(json.dumps(covers, ensure_ascii=False, indent=1, sort_keys=True))
    print(f"[covers] {sum(1 for v in covers.values() if v)} 篇有封面 / {len(covers)} 篇已查詢")
    return covers


# ---------- 2. 清單 ----------
def build_index(articles, covers):
    imgs = {}  # uuid -> dict
    for a in articles:
        h, date = a["shortHash"], a["createdAt"][:10]
        refs = [(u, "content", n) for n, u in enumerate(IMG_RE.findall(a["contentHTML"]), 1)]
        if covers.get(h):
            refs.append((covers[h], "cover", 0))
        for u, role, n in refs:
            uid = uuid_of(u)
            if not uid:
                print(f"[warn] 無法辨識 UUID：{u}")
                continue
            e = imgs.setdefault(uid, {"uuid": uid, "urls": set(), "uses": []})
            e["urls"].add(u)
            e["uses"].append(f"{date}:{h}:{role}{'#' + str(n) if n else ''}")
    for e in imgs.values():
        cf = sorted(u for u in e["urls"] if "imagedelivery.net" in u)
        e["source"] = best_url(cf[0] if cf else sorted(e["urls"])[0])
    return imgs


# ---------- 3. 下載 ----------
def existing_file(uid):
    hits = [p for p in IMG_DIR.glob(uid + ".*") if not p.name.endswith(".part")]
    return hits[0] if hits else None


def download(e):
    uid = e["uuid"]
    p = existing_file(uid)
    if p is None:
        err = None
        for attempt in range(3):
            try:
                ctype, body = http(e["source"])
                sniff = next((t for m, t in MAGIC if body.startswith(m)), None)
                if not ctype.startswith("image/") or len(body) == 0:
                    raise ValueError(f"非圖片回應 {ctype} {len(body)}B")
                ext = CTYPE_EXT.get(sniff or ctype, ctype.split("/")[-1])
                p = IMG_DIR / f"{uid}.{ext}"
                tmp = p.with_name(p.name + ".part")
                tmp.write_bytes(body)
                tmp.rename(p)
                err = None
                break
            except Exception as ex:  # noqa: BLE001
                err = ex
                time.sleep(2 * (attempt + 1))
        if err:
            e["error"] = str(err)
            return e
        time.sleep(0.2)
    e["file"] = p.relative_to(ROOT).as_posix()
    data = p.read_bytes()
    e["bytes"] = len(data)
    e["sha256"] = hashlib.sha256(data).hexdigest()
    return e


# ---------- 5. 離線 HTML ----------
def make_offline(imgs, covers):
    html = SRC_HTML.read_text()
    local = {uid: e["file"] for uid, e in imgs.items() if e.get("file")}

    def repl(m):
        uid = uuid_of(m.group(2))
        return f'{m.group(1)}{local[uid]}"' if uid in local else m.group(0)

    html = re.sub(r'(<img[^>]+src=")([^"]+)"', repl, html)

    def add_cover(m):
        h, block = m.group(1), m.group(0)
        uid = uuid_of(covers.get(h) or "")
        if not uid or uid not in local:
            return block
        article_body = html_by_article.get(h, "")
        if uid in article_body:  # 封面已出現在內文中
            return block
        return block + f'<figure class="cover"><img src="{local[uid]}" alt="封面"></figure>'

    html_by_article = dict(re.findall(r'<article id="a([0-9a-z]+)">(.*?)</article>', html, re.S))
    html = re.sub(r'<article id="a([0-9a-z]+)">.*?<p class="meta">.*?</p>', add_cover, html, flags=re.S)
    html = html.replace("圖片仍連結到原圖床。", "圖片（含封面）已下載至 images/，本頁可完全離線瀏覽。")
    OUT_HTML.write_text(html)
    remote = re.findall(r'<img[^>]+src="(https?://[^"]+)"', html)
    print(f"[html] 已寫出 {OUT_HTML.name}，剩餘遠端圖片 {len(remote)} 張")


def main():
    articles = json.loads(SRC_JSON.read_text())
    IMG_DIR.mkdir(exist_ok=True)
    covers = fetch_covers(articles)
    imgs = build_index(articles, covers)
    print(f"[index] 不重複圖片 {len(imgs)} 張")

    done = 0
    with ThreadPoolExecutor(max_workers=4) as ex:
        for e in ex.map(download, imgs.values()):
            done += 1
            if done % 25 == 0 or done == len(imgs):
                print(f"[download] {done}/{len(imgs)}", flush=True)

    ok = sorted((e for e in imgs.values() if e.get("file")), key=lambda e: min(e["uses"]))
    bad = [e for e in imgs.values() if e.get("error")]
    with MANIFEST.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["uuid", "file", "bytes", "sha256", "source_url", "original_urls", "used_in"])
        for e in ok:
            w.writerow([e["uuid"], e["file"], e["bytes"], e["sha256"], e["source"],
                        " ".join(sorted(e["urls"])), " ".join(sorted(e["uses"]))])
    if bad:
        with FAILED.open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["uuid", "source_url", "error", "used_in"])
            for e in bad:
                w.writerow([e["uuid"], e["source"], e["error"], " ".join(e["uses"])])
    elif FAILED.exists():
        FAILED.unlink()
    print(f"[done] 成功 {len(ok)}，失敗 {len(bad)}")

    make_offline(imgs, covers)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
