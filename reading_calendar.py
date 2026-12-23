"""Daily WeRead records for a linked Notion shelf. No content in logs."""
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.request

def fail(reason):
    print("::error::" + reason)
    sys.exit(1)

try:
    config = json.loads(os.environ.get("WEREAD_CONFIG") or "{}")
    if not isinstance(config, dict):
        config = {}
except ValueError:
    config = {}

notion = os.environ.get("NOTION_TOKEN")
if not notion:
    choices = {v.strip() for k,v in config.items()
               if "NOTION" in k.upper() and isinstance(v,str)
               and v.strip().startswith(("ntn_", "secret_"))}
    if len(choices) == 1:
        notion = choices.pop()
reader = os.environ.get("WEREAD_API_KEY") or config.get("WEREAD_API_KEY")
if not notion:
    fail("Configure READING_NOTION_TOKEN in Actions secrets.")
if not reader:
    fail("Configure READING_WEREAD_API_KEY in Actions secrets.")

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

opener = urllib.request.build_opener(NoRedirect)
def call(path, data=None, *, wr=False):
    base = "https://i.weread.qq.com/api/agent/gateway" if wr else "https://api.notion.com/v1/"
    name = "WeRead" if wr else "Notion"
    headers = {"Content-Type": "application/json", "Authorization": "Bearer " + (reader if wr else notion)}
    if wr:
        data = {"api_name": path, "skill_version": "1.0.7", **data}
    else:
        headers["Notion-Version"] = "2025-09-03"
    url = base if wr else base + path
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers=headers)
    for attempt in range(4):
        time.sleep(0.4)
        try:
            with opener.open(req, timeout=30) as resp:
                out = json.load(resp)
            if wr and out.get("errcode", 0) not in (None, 0, "0"):
                fail("WeRead rejected the request. Check the API connection.")
            return out
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(int(e.headers.get("Retry-After") or 10))
                continue
            if e.code < 500 or path == "pages":
                fail(name + " HTTP " + str(e.code) + " in " + path.split("/")[0])
        except (OSError, ValueError):
            if path == "pages":
                fail("Write outcome uncertain. Recheck on the next run.")
        time.sleep(2 ** attempt)
    fail(name + " unavailable. Retry later.")

def pages(path, **params):
    while True:
        result = call(path, params)
        yield from result["results"]
        if not result.get("has_more"):
            return
        params["start_cursor"] = result["next_cursor"]

def link(prop):
    return prop.get("relation", {}).get("data_source_id")

def schema():
    valid = []
    for src in pages("search", query="阅读记录", filter={"property":"object","value":"data_source"}):
        props = src.get("properties", {})
        if not all(props.get(k,{}).get("type") == t for k,t in (
            ("日期","date"),("时长","number"),("标题","title"),("书架","relation"),("Reading","relation"))):
            continue
        shelf, calendar = link(props["书架"]), link(props["Reading"])
        if not shelf or not calendar:
            continue
        book = call("data_sources/" + shelf)["properties"]
        cal = call("data_sources/" + calendar)["properties"]
        if ("BookId" in book and "最后阅读时间" in book and
            link(book.get("阅读记录", {})) == src["id"] == link(cal.get("阅读记录", {}))):
            valid.append((shelf,src["id"],calendar))
    if len(valid) != 1:
        fail("Expected one linked reading log, shelf and calendar. Check access or duplicate templates.")
    return valid[0]

ZONE = dt.timezone(dt.timedelta(hours=8))
def keyday(value):
    if len(value) == 10:
        return dt.date.fromisoformat(value)
    return dt.datetime.fromisoformat(value.replace("Z","+00:00")).astimezone(ZONE).date()

def query(source, name, start):
    return pages("data_sources/" + source + "/query",
                 filter={"property":name, "date":{"on_or_after": start.isoformat()}})

def by_book(shelf, start):
    found = {}
    for item in query(shelf, "最后阅读时间", start - dt.timedelta(days=1)):
        props = item["properties"]
        bid = "".join(t["plain_text"] for t in props["BookId"]["rich_text"]).strip()
        if bid:
            found.setdefault(bid, set()).add(item["id"])
    if any(len(ids) != 1 for ids in found.values()):
        fail("Duplicate book identifiers. Resolve shelf duplicates before writing.")
    return {bid:next(iter(ids)) for bid,ids in found.items()}

def collect(books, start, stop):
    result = {}
    for bid, book in books.items():
        data = call("/book/readinfo", {"bookId":bid}, wr=True)
        if data.get("showDetail") in (0,False,"0"):
            continue
        detail = data.get("readDetail") or {}
        if "data" not in detail:
            fail("Unexpected detail response. No totals will be allocated.")
        for entry in detail["data"]:
            day = dt.datetime.fromtimestamp(int(entry["readDate"]), ZONE).date()
            seconds = int(entry["readTime"])
            if not start <= day < stop or seconds <= 0:
                continue
            if seconds > 86400 or result.setdefault((book,day),seconds) != seconds:
                fail("Inconsistent daily data.")
    return result

def index(source, start):
    result = {}
    for page in query(source, "日期", start - dt.timedelta(days=1)):
        p = page["properties"]
        day = keyday(p["日期"]["date"]["start"])
        for ref in p["书架"]["relation"]:
            result.setdefault((ref["id"],day), []).append(page)
    return result

def append_record(source, book, day, seconds):
    iso = day.isoformat()
    props = {"标题":{"title":[{"text":{"content":iso}}]},
             "日期":{"date":{"start":iso}},
             "书架":{"relation":[{"id":book}]},
             "时长":{"number":seconds}}
    return call("pages",{"parent":{"type":"data_source_id","data_source_id":source},
                         "properties":props})["id"]

def run(write, today):
    shelf, log, calendar = schema()
    print("CHECK: linked Notion data sources verified.")
    start = today - dt.timedelta(days=7)
    expected = collect(by_book(shelf,start), start, today)
    print("CHECK: WeRead detail requests completed.")
    existing = index(log,start)
    new = [key for key in expected if key not in existing]
    if len(new) > 80:
        fail("Unexpected batch size. Check the destination.")
    if not write:
        print("CHECK: preview completed without writes.")
    elif new:
        # Recheck for a simultaneous upstream import before creating anything.
        current = index(log,start)
        for book, day in sorted(new):
            if (book,day) not in current:
                append_record(log, book, day, expected[book,day])
        time.sleep(12)
        existing = index(log,start)
    # The workspace automation maintains the calendar. Never duplicate its writes.
    missing = [k for k in expected if k not in existing]
    if missing and write:
        fail("Could not verify all inserts. Review the log before rerunning.")
    if missing:
        print("CHECK: daily records pending.")
    changed = False
    pending = False
    for k,v in expected.items():
        hits = existing.get(k,[])
        if not hits:
            continue
        if len(hits)!=1 or hits[0]["properties"]["时长"]["number"]!=v:
            changed = True
        if not any(h["properties"]["Reading"]["relation"] for h in hits):
            pending = True
    if changed:
        print("::warning::Existing entries differ or overlap. No edits applied to them.")
    if pending:
        print("::warning::Check the Notion calendar automation for pending links.")
    if not missing and not changed and not pending:
        print("CHECK: reconciliation passed.")
    return len(new)

if __name__ == "__main__":
    try:
        run(os.environ.get("MODE") == "apply", dt.datetime.now(ZONE).date())
    except Exception as e:
        fail("Sync stopped safely: " + type(e).__name__)
