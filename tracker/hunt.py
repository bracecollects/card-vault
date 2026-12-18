#!/usr/bin/env python3
"""Card Vault Hunt List: searches eBay for the cards in targets.yml, scores each
listing, and writes data/hunt.json for hunt.html to display.

Needs two environment variables (GitHub Actions secrets):
  EBAY_CLIENT_ID      - your eBay developer App ID (Client ID), Production
  EBAY_CLIENT_SECRET  - your eBay developer Cert ID (Client Secret), Production

Run locally:  python tracker/hunt.py
Offline test: python tracker/hunt.py --mock tracker/mock_response.json
"""
import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "tracker" / "targets.yml"
OUT = ROOT / "data" / "hunt.json"

TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
DROP_AFTER = timedelta(days=2)  # forget listings not seen for this long


# ---------- eBay ----------

def get_token(client_id, client_secret):
    auth = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    body = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "scope": "https://api.ebay.com/oauth/api_scope",
    }).encode()
    req = urllib.request.Request(TOKEN_URL, data=body, headers={
        "Authorization": f"Basic {auth}",
        "Content-Type": "application/x-www-form-urlencoded",
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)["access_token"]


def search(token, query, marketplace, category_ids, limit=100, sort="newlyListed", auctions_only=False):
    params = {"q": query, "limit": str(limit), "sort": sort}
    if category_ids:
        params["category_ids"] = category_ids
    if auctions_only:
        params["filter"] = "buyingOptions:{AUCTION}"
    url = SEARCH_URL + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}",
        "X-EBAY-C-MARKETPLACE-ID": marketplace,
    })
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r).get("itemSummaries", [])
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503) and attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            print(f"  ! eBay error {e.code} for '{query}': {e.read()[:200]!r}", file=sys.stderr)
            return []
        except urllib.error.URLError as e:
            print(f"  ! network error for '{query}': {e}", file=sys.stderr)
            return []
    return []


# ---------- matching ----------

def norm(s):
    return " " + re.sub(r"\s+", " ", (s or "").lower()) + " "


def has(title_n, word):
    w = word.lower()
    # short alphanumeric words match on word boundaries; phrases / symbols match as substrings
    if re.fullmatch(r"[a-z0-9]{1,4}", w):
        return re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", title_n) is not None
    return w in title_n


def matches(title, target, global_excludes):
    t = norm(title)
    for group in target.get("must_have", []):
        if not any(has(t, str(w)) for w in group):
            return False
    for w in list(global_excludes) + list(target.get("exclude", []) or []):
        if has(t, str(w)):
            return False
    return True


def misspelled(title, target):
    spellings = target.get("spellings") or []
    if not spellings:
        return False
    t = norm(title)
    return not any(re.search(rf"(?<!\w){re.escape(s.lower())}(?!\w)", t) for s in spellings)


# ---------- scoring ----------

def money(obj):
    try:
        return float(obj["value"])
    except (TypeError, KeyError, ValueError):
        return None


def parse_dt(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def build_item(raw, target, now):
    buying = raw.get("buyingOptions", []) or []
    is_auction = "AUCTION" in buying
    price = money(raw.get("currentBidPrice")) if is_auction else None
    if price is None:
        price = money(raw.get("price"))
    ship = None
    for opt in raw.get("shippingOptions", []) or []:
        c = money(opt.get("shippingCost"))
        if c is not None:
            ship = c if ship is None else min(ship, c)
    total = round(price + (ship or 0), 2) if price is not None else None

    seller = raw.get("seller", {}) or {}
    return {
        "id": raw.get("itemId"),
        "target": target["id"],
        "title": raw.get("title", ""),
        "url": raw.get("itemWebUrl"),
        "image": (raw.get("image") or {}).get("imageUrl")
                 or ((raw.get("thumbnailImages") or [{}])[0]).get("imageUrl"),
        "price": price,
        "shipping": ship,
        "total": total,
        "currency": (raw.get("price") or {}).get("currency", "USD"),
        "auction": is_auction,
        "best_offer": "BEST_OFFER" in buying,
        "bids": raw.get("bidCount"),
        "ends": raw.get("itemEndDate"),
        "listed": raw.get("itemCreationDate"),
        "condition": raw.get("condition"),
        "seller_feedback": seller.get("feedbackPercentage"),
        "misspelled": misspelled(raw.get("title", ""), target),
    }


def score(item, target, now):
    s, reasons = 40, []
    if item["misspelled"]:
        s += 20; reasons.append("Misspelled title")

    max_price = target.get("max_price")
    if max_price and item["total"] is not None:
        if item["total"] <= max_price:
            s += 15; reasons.append(f"Under your ${max_price:g}")
        elif item["total"] > max_price * 1.5:
            s -= 20; reasons.append("Well over your price")

    ends = parse_dt(item["ends"])
    if item["auction"] and ends:
        hours = (ends - now).total_seconds() / 3600
        bids = item["bids"] or 0
        if 0 < hours <= 24 and bids == 0:
            s += 15; reasons.append("No bids, ends < 24h")
        elif 0 < hours <= 6 and bids <= 2:
            s += 10; reasons.append("Few bids, ends soon")

    listed = parse_dt(item["listed"])
    if listed and now - listed <= timedelta(hours=24):
        s += 10; reasons.append("Listed today")

    # serial numbers look like "/25", "#/25", "12/25" (card numbers like "#45" don't count)
    m = re.search(r"(?:^|[\s#\d(])/\s?(\d{1,4})(?!\d)", item["title"])
    if m and 0 < int(m.group(1)) <= 50:
        s += 10; reasons.append(f"Numbered /{m.group(1)}")

    if item["best_offer"]:
        s += 5; reasons.append("Best Offer")

    try:
        fb = float(item["seller_feedback"]) if item["seller_feedback"] else None
    except ValueError:
        fb = None
    if fb is not None and fb < 97:
        s -= 10; reasons.append(f"Seller {fb:g}% feedback")

    return max(0, min(100, s)), reasons


# ---------- main ----------

def load_previous():
    if OUT.exists():
        try:
            return {i["id"]: i for i in json.loads(OUT.read_text()).get("items", [])}
        except (ValueError, KeyError):
            pass
    return {}


def run(mock_path=None):
    cfg = yaml.safe_load(CONFIG.read_text())
    now = datetime.now(timezone.utc)
    now_s = now.isoformat(timespec="seconds")
    excludes = cfg.get("exclude_words", []) or []
    ignored = {str(i) for i in (cfg.get("ignore_item_ids") or [])}
    previous = load_previous()

    if mock_path:
        mock = json.loads(Path(mock_path).read_text())
        fetch = lambda q: mock.get(q, mock.get("*", []))
    else:
        cid, secret = os.environ.get("EBAY_CLIENT_ID"), os.environ.get("EBAY_CLIENT_SECRET")
        if not cid or not secret:
            sys.exit("Missing EBAY_CLIENT_ID / EBAY_CLIENT_SECRET")
        token = get_token(cid, secret)
        mkt, cats = cfg.get("marketplace", "EBAY_US"), cfg.get("category_ids")
        # two passes per query: the newest listings (mostly Buy It Now), plus live auctions
        # ending soonest, so auctions don't get crowded out of the newest-100
        fetch = lambda q: (search(token, q, mkt, cats)
                           + search(token, q, mkt, cats, limit=100, sort="endingSoonest", auctions_only=True))

    found = {}
    for target in cfg["targets"]:
        print(f"{target['name']}")
        n = 0
        for q in target["queries"]:
            for raw in fetch(q):
                iid = raw.get("itemId")
                if not iid or iid in ignored or iid in found:
                    continue
                if not matches(raw.get("title", ""), target, excludes):
                    continue
                item = build_item(raw, target, now)
                ends = parse_dt(item["ends"])
                if ends and ends < now:
                    continue
                item["score"], item["reasons"] = score(item, target, now)
                prev = previous.get(iid)
                item["first_seen"] = prev["first_seen"] if prev else now_s
                item["last_seen"] = now_s
                found[iid] = item
                n += 1
        print(f"  {n} matches")

    # keep recently seen listings that didn't come back this run (search results shift)
    by_id = {t["id"]: t for t in cfg["targets"]}
    for iid, prev in previous.items():
        if iid in found or iid in ignored:
            continue
        tgt = by_id.get(prev.get("target"))
        if not tgt or not matches(prev.get("title", ""), tgt, excludes):
            continue  # search was removed or tightened since this listing was found
        last = parse_dt(prev.get("last_seen"))
        ends = parse_dt(prev.get("ends"))
        if last and now - last <= DROP_AFTER and not (ends and ends < now):
            found[iid] = prev

    items = sorted(found.values(), key=lambda i: (-i["score"], i.get("total") or 1e9))
    out = {
        "updated": now_s,
        "targets": [{"id": t["id"], "name": t["name"], "sport": t.get("sport", "other")} for t in cfg["targets"]],
        "items": items,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, indent=1, ensure_ascii=False))
    print(f"Wrote {len(items)} listings to {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mock", help="JSON file of fake eBay results keyed by query (offline test)")
    run(ap.parse_args().mock)
#!/usr/bin/env python3
"""Card Vault Hunt List: searches eBay for the cards in targets.yml, scores each
listing, and writes data/hunt.json for hunt.html to display.

Needs two environment variables (GitHub Actions secrets):
  EBAY_CLIENT_ID      - your eBay developer App ID (Client ID), Production
  EBAY_CLIENT_SECRET  - your eBay developer Cert ID (Client Secret), Production

Run locally:  python tracker/hunt.py
Offline test: python tracker/hunt.py --mock tracker/mock_response.json
"""
import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "tracker" / "targets.yml"
OUT = ROOT / "data" / "hunt.json"

TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
DROP_AFTER = timedelta(days=2)  # forget listings not seen for this long


# ---------- eBay ----------

def get_token(client_id, client_secret):
    auth = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    body = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "scope": "https://api.ebay.com/oauth/api_scope",
    }).encode()
    req = urllib.request.Request(TOKEN_URL, data=body, headers={
        "Authorization": f"Basic {auth}",
        "Content-Type": "application/x-www-form-urlencoded",
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)["access_token"]


def search(token, query, marketplace, category_ids, limit=100, sort="newlyListed", auctions_only=False):
    params = {"q": query, "limit": str(limit), "sort": sort}
    if category_ids:
        params["category_ids"] = category_ids
    if auctions_only:
        params["filter"] = "buyingOptions:{AUCTION}"
    url = SEARCH_URL + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}",
        "X-EBAY-C-MARKETPLACE-ID": marketplace,
    })
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r).get("itemSummaries", [])
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503) and attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            print(f"  ! eBay error {e.code} for '{query}': {e.read()[:200]!r}", file=sys.stderr)
            return []
        except urllib.error.URLError as e:
            print(f"  ! network error for '{query}': {e}", file=sys.stderr)
            return []
    return []


# ---------- matching ----------

def norm(s):
    return " " + re.sub(r"\s+", " ", (s or "").lower()) + " "


def has(title_n, word):
    w = word.lower()
    # short alphanumeric words match on word boundaries; phrases / symbols match as substrings
    if re.fullmatch(r"[a-z0-9]{1,4}", w):
        return re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", title_n) is not None
    return w in title_n


def matches(title, target, global_excludes):
    t = norm(title)
    for group in target.get("must_have", []):
        if not any(has(t, str(w)) for w in group):
            return False
    for w in list(global_excludes) + list(target.get("exclude", []) or []):
        if has(t, str(w)):
            return False
    return True


def misspelled(title, target):
    spellings = target.get("spellings") or []
    if not spellings:
        return False
    t = norm(title)
    return not any(re.search(rf"(?<!\w){re.escape(s.lower())}(?!\w)", t) for s in spellings)


# ---------- scoring ----------

def money(obj):
    try:
        return float(obj["value"])
    except (TypeError, KeyError, ValueError):
        return None


def parse_dt(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def build_item(raw, target, now):
    buying = raw.get("buyingOptions", []) or []
    is_auction = "AUCTION" in buying
    price = money(raw.get("currentBidPrice")) if is_auction else None
    if price is None:
        price = money(raw.get("price"))
    ship = None
    for opt in raw.get("shippingOptions", []) or []:
        c = money(opt.get("shippingCost"))
        if c is not None:
            ship = c if ship is None else min(ship, c)
    total = round(price + (ship or 0), 2) if price is not None else None

    seller = raw.get("seller", {}) or {}
    return {
        "id": raw.get("itemId"),
        "target": target["id"],
        "title": raw.get("title", ""),
        "url": raw.get("itemWebUrl"),
        "image": (raw.get("image") or {}).get("imageUrl")
                 or ((raw.get("thumbnailImages") or [{}])[0]).get("imageUrl"),
        "price": price,
        "shipping": ship,
        "total": total,
        "currency": (raw.get("price") or {}).get("currency", "USD"),
        "auction": is_auction,
        "best_offer": "BEST_OFFER" in buying,
        "bids": raw.get("bidCount"),
        "ends": raw.get("itemEndDate"),
        "listed": raw.get("itemCreationDate"),
        "condition": raw.get("condition"),
        "seller_feedback": seller.get("feedbackPercentage"),
        "misspelled": misspelled(raw.get("title", ""), target),
    }


def score(item, target, now):
    s, reasons = 40, []
    if item["misspelled"]:
        s += 20; reasons.append("Misspelled title")

    max_price = target.get("max_price")
    if max_price and item["total"] is not None:
        if item["total"] <= max_price:
            s += 15; reasons.append(f"Under your ${max_price:g}")
        elif item["total"] > max_price * 1.5:
            s -= 20; reasons.append("Well over your price")

    ends = parse_dt(item["ends"])
    if item["auction"] and ends:
        hours = (ends - now).total_seconds() / 3600
        bids = item["bids"] or 0
        if 0 < hours <= 24 and bids == 0:
            s += 15; reasons.append("No bids, ends < 24h")
        elif 0 < hours <= 6 and bids <= 2:
            s += 10; reasons.append("Few bids, ends soon")

    listed = parse_dt(item["listed"])
    if listed and now - listed <= timedelta(hours=24):
        s += 10; reasons.append("Listed today")

    # serial numbers look like "/25", "#/25", "12/25" (card numbers like "#45" don't count)
    m = re.search(r"(?:^|[\s#\d(])/\s?(\d{1,4})(?!\d)", item["title"])
    if m and 0 < int(m.group(1)) <= 50:
        s += 10; reasons.append(f"Numbered /{m.group(1)}")

    if item["best_offer"]:
        s += 5; reasons.append("Best Offer")

    try:
        fb = float(item["seller_feedback"]) if item["seller_feedback"] else None
    except ValueError:
        fb = None
    if fb is not None and fb < 97:
        s -= 10; reasons.append(f"Seller {fb:g}% feedback")

    return max(0, min(100, s)), reasons


# ---------- main ----------

def load_previous():
    if OUT.exists():
        try:
            return {i["id"]: i for i in json.loads(OUT.read_text()).get("items", [])}
        except (ValueError, KeyError):
            pass
    return {}


def run(mock_path=None):
    cfg = yaml.safe_load(CONFIG.read_text())
    now = datetime.now(timezone.utc)
    now_s = now.isoformat(timespec="seconds")
    excludes = cfg.get("exclude_words", []) or []
    ignored = {str(i) for i in (cfg.get("ignore_item_ids") or [])}
    previous = load_previous()

    if mock_path:
        mock = json.loads(Path(mock_path).read_text())
        fetch = lambda q: mock.get(q, mock.get("*", []))
    else:
        cid, secret = os.environ.get("EBAY_CLIENT_ID"), os.environ.get("EBAY_CLIENT_SECRET")
        if not cid or not secret:
            sys.exit("Missing EBAY_CLIENT_ID / EBAY_CLIENT_SECRET")
        token = get_token(cid, secret)
        mkt, cats = cfg.get("marketplace", "EBAY_US"), cfg.get("category_ids")
        # two passes per query: the newest listings (mostly Buy It Now), plus live auctions
        # ending soonest, so auctions don't get crowded out of the newest-100
        fetch = lambda q: (search(token, q, mkt, cats)
                           + search(token, q, mkt, cats, limit=100, sort="endingSoonest", auctions_only=True))

    found = {}
    for target in cfg["targets"]:
        print(f"{target['name']}")
        n = 0
        for q in target["queries"]:
            for raw in fetch(q):
                iid = raw.get("itemId")
                if not iid or iid in ignored or iid in found:
                    continue
                if not matches(raw.get("title", ""), target, excludes):
                    continue
                item = build_item(raw, target, now)
                ends = parse_dt(item["ends"])
                if ends and ends < now:
                    continue
                item["score"], item["reasons"] = score(item, target, now)
                prev = previous.get(iid)
                item["first_seen"] = prev["first_seen"] if prev else now_s
                item["last_seen"] = now_s
                found[iid] = item
                n += 1
        print(f"  {n} matches")

    # keep recently seen listings that didn't come back this run (search results shift)
    for iid, prev in previous.items():
        if iid in found or iid in ignored:
            continue
        last = parse_dt(prev.get("last_seen"))
        ends = parse_dt(prev.get("ends"))
        if last and now - last <= DROP_AFTER and not (ends and ends < now):
            found[iid] = prev

    items = sorted(found.values(), key=lambda i: (-i["score"], i.get("total") or 1e9))
    out = {
        "updated": now_s,
        "targets": [{"id": t["id"], "name": t["name"], "sport": t.get("sport", "other")} for t in cfg["targets"]],
        "items": items,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, indent=1, ensure_ascii=False))
    print(f"Wrote {len(items)} listings to {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mock", help="JSON file of fake eBay results keyed by query (offline test)")
    run(ap.parse_args().mock)
