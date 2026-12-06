"""Read-only D1 exporter. Only the private workflow publishes the verified snapshot."""
import argparse
import collections
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
import urllib.error
import urllib.request

UTC = dt.timezone.utc
JST = dt.timezone(dt.timedelta(hours=9))
DAY = dt.timedelta(days=1)
FIELDS = ("id", "url", "title", "description", "source", "category", "topic_type",
          "conversation_topic", "published_at", "collected_at", "source_id")
COLUMNS = ",".join(FIELDS)
DATEFILE = re.compile(r"daily/(\d{4}-\d{2}-\d{2})\.json")
ALIASES = ("today.json", "yesterday.json", "latest.json")
RUN = """SELECT h.id,h.started_at,h.completed_at,h.success_count,h.failure_count,
h.saved_count,c.planned FROM rss_collection_cycles c JOIN collection_runs h
ON h.id=c.run_id WHERE c.cycle_at=?"""
HIGH = "SELECT COALESCE(MAX(id),0) AS high FROM news_articles WHERE collected_at<=?"
NEW = f"""SELECT {COLUMNS} FROM news_articles
WHERE id>? AND id<=? AND collected_at<=? ORDER BY id LIMIT ?"""
PRED = """id<=? AND collected_at<=? AND ((published_at>=? AND published_at<?)
OR (published_at IS NULL AND collected_at>=? AND collected_at<?))"""
FETCH = f"SELECT {COLUMNS} FROM news_articles WHERE {PRED} AND id>? ORDER BY id LIMIT ?"
COUNT = f"SELECT COUNT(*) AS n FROM news_articles WHERE {PRED}"
SQL_ONLY = {RUN, HIGH, NEW, FETCH, COUNT}


class ExportError(RuntimeError):
    pass


def utciso(value):
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def iso_jst(value):
    return value.astimezone(JST).isoformat(timespec="milliseconds")


def date_of(value):
    value = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ExportError("Timestamp without a timezone")
    return value


def midnight(day):
    return dt.datetime.combine(day, dt.time(), tzinfo=JST)


def encode(obj):
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode()


def sha(b):
    return hashlib.sha256(b).hexdigest()


class RejectRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class D1:
    def __init__(self, account, database, token, row_budget):
        if not re.fullmatch(r"[0-9a-fA-F]{32}", account):
            raise ExportError("Invalid CF_ACCOUNT_ID")
        if not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", database):
            raise ExportError("Invalid CF_D1_DATABASE_ID")
        if not token:
            raise ExportError("CF_D1_READ_TOKEN is missing")
        self.url = f"https://api.cloudflare.com/client/v4/accounts/{account}/d1/database/{database}/query"
        self.token, self.budget, self.rows, self.calls = token, row_budget, 0, 0
        self.opener = urllib.request.build_opener(RejectRedirect())

    def __call__(self, sql, params=()):
        if sql not in SQL_ONLY:
            raise ExportError("Only the allowlisted SELECT statements are supported")
        if self.calls >= 1200 or self.rows >= self.budget:
            raise ExportError("Export read budget reached before query")
        req = urllib.request.Request(self.url, data=encode({"sql": sql, "params": list(params)}),
              headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"},
              method="POST")
        for attempt in range(3):
            try:
                self.calls += 1
                with self.opener.open(req, timeout=20) as r:
                    raw = r.read(16 * 1024 * 1024 + 1)
                if len(raw) > 16 * 1024 * 1024:
                    raise ExportError("D1 response exceeded the safe read size")
                obj = json.loads(raw)
                result = obj.get("result") or []
                if obj.get("success") is not True or len(result) != 1 or result[0].get("success") is not True:
                    raise ExportError("D1 rejected the read query; check token/scope and schema")
                meta = result[0].get("meta") or {}
                if meta.get("rows_written") != 0 or type(meta.get("rows_read")) is not int:
                    raise ExportError("D1 did not report safe read-only metrics")
                self.rows += meta["rows_read"]
                if self.rows > self.budget:
                    raise ExportError("Export row budget exceeded; snapshot withheld")
                return result[0]["results"]
            except urllib.error.HTTPError as err:
                if err.code not in (429, 500, 502, 503, 504) or attempt == 2:
                    raise ExportError(f"D1 HTTP {err.code}; snapshot withheld") from None
                retry = err.headers.get("Retry-After")
                if retry and (not retry.isdigit() or int(retry) > 20):
                    raise ExportError("D1 requests a longer backoff; snapshot withheld") from None
                time.sleep(max(2**attempt, int(retry or 0)))
            except (urllib.error.URLError, TimeoutError):
                if attempt == 2:
                    raise ExportError("D1 connection failed; snapshot withheld") from None
                time.sleep(2**attempt)


def safe_article(row):
    if set(row) != set(FIELDS) or type(row["id"]) is not int or row["id"] <= 0:
        raise ExportError("Unexpected article schema")
    for name in ("url", "title", "source", "category", "topic_type", "collected_at"):
        if not isinstance(row[name], str) or not row[name]:
            raise ExportError("Required article value missing")
    for key in ("published_at", "collected_at"):
        if row[key] is not None:
            if not isinstance(row[key], str) or utciso(date_of(row[key])) != row[key]:
                raise ExportError("Noncanonical D1 timestamp; do not export ambiguous time ranges")
    if any(row[k] is not None and not isinstance(row[k], str)
           for k in ("description", "conversation_topic")):
        raise ExportError("Unexpected article value type")
    if row["source_id"] is not None and type(row["source_id"]) is not int:
        raise ExportError("Unexpected source_id type")
    return {f: row[f] for f in FIELDS}


def effective(row):
    return date_of(row["published_at"] or row["collected_at"])


def pages(query, sql, prefix, start=0, size=250):
    cursor = start
    while True:
        batch = query(sql, (*prefix, cursor, size)) if sql == FETCH else query(sql, (cursor, *prefix, size))
        if len(batch) > size:
            raise ExportError("Unexpected batch size")
        for row in batch:
            row = safe_article(row)
            if row["id"] <= cursor:
                raise ExportError("Duplicate or out-of-order cursor")
            cursor = row["id"]
            yield row
        if len(batch) < size:
            return


def verified_window(query, high, cutoff, begin, end):
    b, e = utciso(begin), utciso(end)
    params = (high, utciso(cutoff), b, e, b, e)
    count = query(COUNT, params)[0]["n"]
    rows = list(pages(query, FETCH, params))
    if len(rows) != count or len({r["url"] for r in rows}) != count:
        raise ExportError("Article count or URL uniqueness check failed")
    if any(not begin <= effective(row) < end for row in rows):
        raise ExportError("Article outside the requested period")
    return sorted(rows, key=lambda r: (effective(r), r["id"]), reverse=True)


def read_previous(root):
    f = root / "manifest.json"
    if not f.exists():
        if root.exists() and any(root.iterdir()):
            raise ExportError("Output directory is not empty but has no manifest")
        return {}
    m = json.loads(f.read_bytes())
    if m.get("schema_version") != 1:
        raise ExportError("Unsupported previous snapshot")
    for name, meta in m["files"].items():
        if name not in ALIASES and not DATEFILE.fullmatch(name):
            raise ExportError("Unexpected path in manifest")
        if sha((root / name).read_bytes()) != meta["sha256"]:
            raise ExportError("Previous manifest does not match saved files")
    return m


def plan(query, root, slot, now, expected=60, bootstrap=7, retention=90, max_file=20_000_000,
         wait=0, sleeper=time.sleep):
    prior = read_previous(root)
    cutoff_time = time.monotonic() + wait
    while True:
        rr = query(RUN, (int(slot.timestamp() * 1000),))
        if len(rr) == 1 and rr[0]["completed_at"]:
            break
        if time.monotonic() >= cutoff_time:
            raise ExportError("Scheduled collection not complete; retaining previous snapshot")
        sleeper(min(cutoff_time - time.monotonic(), 15))
    run = rr[0]
    run_id = run["id"]
    if run["planned"] != expected or run["success_count"] + run["failure_count"] != expected or run["success_count"] <= 0:
        raise ExportError("Inconsistent feed counts or all feeds failed; retaining previous snapshot")
    if run_id <= prior.get("collection", {}).get("id", 0):
        return {}, set(), None
    cutoff = date_of(run["completed_at"])
    if cutoff < slot or cutoff > now + dt.timedelta(minutes=15):
        raise ExportError("Unexpected collection completion time")
    high = query(HIGH, (utciso(cutoff),))[0]["high"]
    current_day = cutoff.astimezone(JST).date()
    keep_from = current_day - DAY * (retention - 1)
    previous_high = prior.get("snapshot_max_id", 0)
    if high < previous_high:
        raise ExportError("D1 high-water ID went backwards")
    days = {current_day - DAY * i for i in range(3 if prior else bootstrap)}
    if prior and high > previous_high:
        for row in pages(query, NEW, (high, utciso(cutoff)), start=previous_high):
            day = effective(row).astimezone(JST).date()
            if keep_from <= day <= current_day:
                days.add(day)
    days = {d for d in days if keep_from <= d <= current_day}
    oldfiles = prior.get("files", {})
    files = {}
    to_write, expired = {}, set()
    for name, info in oldfiles.items():
        z = DATEFILE.fullmatch(name)
        if z:
            if dt.date.fromisoformat(z[1]) < keep_from:
                expired.add(name)
            else:
                files[name] = info

    def save(name, begin, end, articles):
        article_hash = sha(encode(articles))
        fallback = [a["id"] for a in articles if a["published_at"] is None]
        bare = dict(schema_version=1, period_start_jst=iso_jst(begin),
                    period_end_exclusive_jst=iso_jst(end), count=len(articles),
                    date_fallback_article_ids=fallback, articles_sha256=article_hash)
        old = oldfiles.get(name, {})
        if old.get("articles_sha256") == article_hash and old.get("period_start_jst") == bare["period_start_jst"] and old.get("period_end_exclusive_jst") == bare["period_end_exclusive_jst"]:
            files[name] = old
            return
        blob = encode(dict(bare, generated_at_jst=iso_jst(now), articles=articles))
        if len(blob) > max_file:
            raise ExportError(f"Safety size limit exceeded for {name}; snapshot withheld")
        if json.loads(blob)["articles"] != articles:
            raise ExportError("Serialization validation failed")
        files[name] = dict(bare, bytes=len(blob), sha256=sha(blob),
                           generated_at_jst=iso_jst(now),
                           category_counts=dict(sorted(collections.Counter(a["category"] for a in articles).items())))
        to_write[name] = blob

    recent = {}
    for day in sorted(days):
        begin, end = midnight(day), midnight(day+DAY)
        rows = verified_window(query, high, cutoff, begin, end)
        save(f"daily/{day}.json", begin, end, rows)
        if current_day-day < 3*DAY:
            recent[day] = rows
    begin = midnight(current_day)
    save("today.json", begin, begin+DAY, recent[current_day])
    save("yesterday.json", begin-DAY, begin, recent[current_day-DAY])
    end = cutoff + dt.timedelta(milliseconds=1)
    begin = cutoff - 2*DAY
    latest = [x for rows in recent.values() for x in rows if begin <= effective(x) < end]
    if len({x["id"] for x in latest}) != len(latest):
        raise ExportError("Duplicate across latest date files")
    latest.sort(key=lambda a: (effective(a), a["id"]), reverse=True)
    save("latest.json", begin, end, latest)
    manifest = dict(schema_version=1, timezone="Asia/Tokyo", generated_at_jst=iso_jst(now),
                    snapshot_cutoff_jst=iso_jst(cutoff), snapshot_max_id=high,
                    collection=dict(run, partial=run["failure_count"]>0), retention_days=retention,
                    initial_backfill_days=prior.get("initial_backfill_days", bootstrap), files=files)
    to_write["manifest.json"] = encode(manifest)
    return to_write, expired, manifest


def apply(root, writes, expired):
    # Until the Git commit is pushed, no readers see this checkout's changes.
    root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root.parent, prefix=".export-") as d:
        staged = Path(d)
        for name, b in writes.items():
            p = staged / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b)
        for name in sorted(writes, key=lambda n:n=="manifest.json"):
            p = root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staged / name, p)
        for name in expired:
            (root / name).unlink()


def main():
    arg = argparse.ArgumentParser()
    arg.add_argument("--dry-run", action="store_true")
    arg.add_argument("--probe", action="store_true")
    arg.add_argument("--wait-seconds", type=int, default=90)
    opts = arg.parse_args()
    cfg = lambda k, v: int(os.getenv(k) or v)
    now = dt.datetime.now(UTC)
    expected = cfg("EXPECTED_FEEDS", 60)
    retention, bootstrap = cfg("RETENTION_DAYS", 90), cfg("BOOTSTRAP_DAYS", 7)
    if not 3 <= bootstrap <= retention <= 90 or not 1 <= expected or not 0 <= opts.wait_seconds <= 180:
        raise ExportError("Invalid configuration")
    slot = now.replace(hour=now.hour-now.hour%3, minute=0, second=0, microsecond=0)
    api = D1(os.getenv("CF_ACCOUNT_ID", ""), os.getenv("CF_D1_DATABASE_ID", ""),
             os.getenv("CF_D1_READ_TOKEN", ""), cfg("MAX_D1_ROWS_PER_EXPORT", 150000))
    if opts.probe:
        api(HIGH, (utciso(now),))
        print("D1 read-only probe succeeded; nothing saved.")
        return
    out = Path("data")
    writes, expired, manifest = plan(api, out, slot, now, expected, bootstrap, retention,
                                     cfg("MAX_FILE_BYTES", 20000000), opts.wait_seconds)
    if not writes:
        print("Collection was already exported.")
        return
    print(f"run={manifest['collection']['id']} reads={api.rows} calls={api.calls} files={len(writes)} expired={len(expired)}")
    if not opts.dry_run:
        apply(out, writes, expired)


if __name__ == "__main__":
    try:
        main()
    except (ExportError, OSError, ValueError, KeyError, TypeError) as exc:
        raise SystemExit(f"Export stopped: {exc}") from None
