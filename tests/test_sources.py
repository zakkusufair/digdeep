"""Offline checks of scripts/sources.py (no network). Run: python tests/test_sources.py [path/to/sources.py]

Covers comment-body clipping, GitHub comment selection, HTTP error classification,
the HTTPS/same-origin redirect guard, --max-body-chars validation and, from r6, obstacle classes with
next routes on Reddit failures, health content checks, the Reddit archive, Wayback and habr-thread
readers (on canned responses) and --after/--before validation; from r6.7, the archive 422 wait and report,
separate archive health lines and the routes printed when the archive search is refused; from r6.8, a reset
header alone gives no rate-limit label, while HTTP 429 and an exhausted quota do.
"""
import contextlib
import email.message
import json
import importlib.util
import io
import pathlib
import subprocess
import sys
import urllib.error
import urllib.request

DEFAULT = pathlib.Path(__file__).resolve().parent.parent / "digdeep" / "scripts" / "sources.py"
path = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT
spec = importlib.util.spec_from_file_location("sources", path)
src = importlib.util.module_from_spec(spec)
spec.loader.exec_module(src)
fails = []


def check(name, cond, info=""):
    print(("ok  " if cond else "FAIL") + f" {name} {info}")
    if not cond:
        fails.append(name)


# clip_text: keeps 65 % head and 35 % tail with an explicit marker
t = "A" * 3000 + "B" * 3000
c = src.clip_text(t, "https://x/1")
check("clip: short text untouched", src.clip_text("abc") == "abc")
check("clip: limit 0 means unlimited", src.clip_text(t, limit=0) == t)
check("clip: head is 2600 chars", c.startswith("A" * 2600) and not c.startswith("A" * 2601))
check("clip: tail is 1400 chars", c.endswith("B" * 1400) and not c.endswith("B" * 1401))
check("clip: marker counts 2000 omitted chars and links the item",
      "[truncated 2000 chars" in c and "inspect https://x/1" in c)
check("clip: text at exactly the limit untouched", src.clip_text("x" * 4000) == "x" * 4000)


# select_gh_comments: latest, first, substantive issue-author reply, top +1, then maintainers
def cm(i, user, assoc="NONE", plus=0, body="short"):
    return {"id": i, "created_at": f"2026-01-{i:02d}", "user": {"login": user},
            "author_association": assoc, "reactions": {"+1": plus}, "body": body}


long = "x" * 100
cs = [cm(1, "first"), cm(2, "op", body=long), cm(3, "m", "MEMBER", body=long),
      cm(4, "fan", plus=9), cm(5, "op", body="ok"), cm(6, "z"), cm(7, "last")]
sel = [x["id"] for x in src.select_gh_comments(cs, 4, "op")]
check("gh: limit 4 keeps latest, first, author, top +1", sel == [1, 2, 4, 7], str(sel))
sel = [x["id"] for x in src.select_gh_comments(cs, 5, "op")]
check("gh: limit 5 adds the substantive maintainer reply", sel == [1, 2, 3, 4, 7], str(sel))
sel = [x["id"] for x in src.select_gh_comments(cs, 100, "op")]
check("gh: output is chronological", sel == [1, 2, 3, 4, 5, 6, 7], str(sel))


# http_error_detail: (detail, retry delay or None)
def herr(code, body=b"err", **hdr):
    m = email.message.Message()
    for k, v in hdr.items():
        m[k.replace("_", "-")] = v
    return urllib.error.HTTPError("https://api.github.com/x", code, "m", m, io.BytesIO(body))


u = "https://api.github.com/x"
r = src.http_error_detail(herr(403, X_RateLimit_Remaining="0", X_RateLimit_Reset="123"), u)
check("http: exhausted GitHub quota stops and reports reset", r[1] is None and "Reset=123" in r[0], str(r))
check("http: plain 403 is not retried", src.http_error_detail(herr(403), u)[1] is None)
check("http: 429 with Retry-After 5 waits 5 s", src.http_error_detail(herr(429, Retry_After="5"), u)[1] == 5.0)
check("http: Retry-After above 30 s stops", src.http_error_detail(herr(429, Retry_After="120"), u)[1] is None)
check("http: 503 is retried", src.http_error_detail(herr(503), u)[1] == 0.0)

# HTTPSRedirectHandler: HTTPS only; an Authorization header never leaves its origin
h = src.HTTPSRedirectHandler()


class FP:
    def close(self):
        pass


def redir(url, new, auth):
    req = urllib.request.Request(url, headers={"Authorization": "Bearer t"} if auth else {})
    try:
        h.redirect_request(req, FP(), 302, "Found", {}, new)
        return "followed"
    except SystemExit as e:
        return str(e)


check("redirect: to http is refused", "non-https" in redir("https://a.com/x", "http://a.com/y", False))
check("redirect: authenticated cross-origin is refused",
      "cross-origin" in redir("https://api.github.com/x", "https://evil.example/", True))
check("redirect: authenticated same origin is followed",
      redir("https://api.github.com/x", "https://api.github.com/y", True) == "followed")
check("redirect: explicit :443 counts as the same origin",
      redir("https://api.github.com/x", "https://api.github.com:443/y", True) == "followed")
check("redirect: unauthenticated cross-origin is followed",
      redir("https://a.com/x", "https://b.com/y", False) == "followed")

# --max-body-chars bounds. An invalid --lang is checked afterwards, so its error proves the value passed
# validation without any network call.
for val, ok in (("0", True), ("500", True), ("499", False), ("100001", False)):
    p = subprocess.run([sys.executable, "-I", str(path), "hn-thread", "1", "--max-body-chars", val, "--lang", "!"],
                       capture_output=True, text=True, encoding="utf-8")
    passed = "--lang must be" in p.stderr
    rejected = "--max-body-chars must be" in p.stderr
    check(f"args: --max-body-chars {val} {'accepted' if ok else 'rejected'}",
          passed if ok else rejected, p.stderr.strip()[-80:])

# --after/--before: checked before --lang, so a --lang error proves the date passed
for val, ok in (("2026-11-21", True), ("2026/11/21", False), ("21.11.2026", False)):
    p = subprocess.run([sys.executable, "-I", str(path), "reddit-archive-search", "q", "--sub", "x", "--after", val,
                        "--lang", "!"], capture_output=True, text=True, encoding="utf-8")
    check(f"args: --after {val} {'accepted' if ok else 'rejected'}",
          ("--lang must be" if ok else "--after and --before must be") in p.stderr, p.stderr.strip()[-80:])


# r6: canned responses instead of the network
def fake(pages):
    """fetch() stand-in: the first key found in the URL gives its body, or raises it if it is an exception."""
    def fetch(url, agent, timeout=None, retries=None):
        for key, value in pages.items():
            if key in url:
                if isinstance(value, BaseException):
                    raise value
                return value
        raise SystemExit(f"fetch failed after 1 attempt(s): {url} (HTTP 404)")
    return fetch


def run(fn, *args, pages=None):
    """Run a command function on canned pages; return (stdout, failure text or '')."""
    real, src.fetch = src.fetch, fake(pages or {})
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            fn(*args)
        return out.getvalue(), ""
    except SystemExit as e:
        return out.getvalue(), str(e)
    finally:
        src.fetch = real


def http_exit(code):
    return SystemExit(f"fetch failed after 1 attempt(s): https://x/ (HTTP {code})")


# site_obstacle: names the class of what the site answered
check("obstacle: 403", "HTTP 403" in src.site_obstacle("fetch failed (HTTP 403)"))
check("obstacle: 429 is a rate limit", "rate limit" in src.site_obstacle("(HTTP 429)"))
check("obstacle: empty feed", "empty feed" in src.site_obstacle("Fallback .rss returned zero entries: x"))
check("obstacle: timeout is network", "network" in src.site_obstacle("URLError: <urlopen error timed out>"))
check("obstacle: unknown stays unknown", "unrecognized" in src.site_obstacle("odd failure"))
check("obstacle: 429 inside an ID is not a rate limit",
      "rate limit" not in src.site_obstacle("https://www.reddit.com/r/x/comments/1429ab/ (HTTP 404)"))

# Reddit failures print the obstacle and the remaining routes instead of a bare error
WELCOME = "<html><head><title>Welcome to Reddit</title></head><body>Log in</body></html>"
T = "https://www.reddit.com/r/LocalLLaMA/comments/18ny05c/slug/"
_, err = run(src.reddit_search, "voice clone", "LocalLLaMA", 5, pages={"search.rss": http_exit(403)})
check("reddit-search: 403 lists next routes", all(s in err for s in (
    "HTTP 403", "Next routes", "reddit-archive-search", "wayback", "signed-in browser")), err[-120:])
_, err = run(src.reddit_thread, T, 5, pages={"old.reddit.com": WELCOME, ".rss": http_exit(404)})
check("reddit-thread: login page + feed 404 named, routes listed", all(s in err for s in (
    "login or access page", "HTTP 404", "Next routes")), err[-160:])
_, err = run(src.reddit_thread, T, 5, pages={"old.reddit.com": http_exit(429)})
check("reddit-thread: 429 keeps backoff advice and routes", "rate limit" in err and "Next routes" in err)
_, err = run(src.reddit_thread, T, 5, pages={"old.reddit.com": WELCOME,
                                              ".rss": '<feed xmlns="http://www.w3.org/2005/Atom"></feed>'})
check("reddit-thread: empty feed is a failure with routes", "empty feed" in err and "Next routes" in err)

# health: a login page or an empty feed is not OK
src.resolve_ytdlp = lambda: None
out, _ = run(src.health, 12, pages={
    "old.reddit.com/r/modnews": WELCOME,
    "search.rss": '<feed xmlns="http://www.w3.org/2005/Atom"></feed>',
    "arctic-shift": '{"data": [{"id": "1wubgvt"}]}',
    "hn.algolia.com": '{"hits": []}'})
check("health: login page is UNAVAILABLE",
      "Reddit thread HTML: UNAVAILABLE: reachable, but without the expected content (title: Welcome to Reddit)" in out)
check("health: empty feed is UNAVAILABLE", "Reddit discovery RSS: UNAVAILABLE: reachable" in out)
check("health: expected content is OK", "Arctic Shift: post lookup by ID: OK" in out and "Hacker News API: OK" in out)
check("health: failed Reddit routes print the next routes", "# Reddit: This closes only this route" in out)

# Arctic Shift answers a throttle with 422 and a reset time; GitHub's 422 is not a throttle
a = src.ARCTIC + "/posts/search?q=x"
r = src.http_error_detail(herr(422, X_RateLimit_Reset="12"), a)
check("http: archive 422 throttle waits the reset", r[1] == 12.0 and "X-RateLimit-Reset=12 s" in r[0], str(r))
check("http: archive 422 reset up to 60 s is waited", src.http_error_detail(herr(422, X_RateLimit_Reset="53"), a)[1] == 53.0)
check("http: archive 422 with a reset over 60 s stops", src.http_error_detail(herr(422, X_RateLimit_Reset="75"), a)[1] is None)
check("hints: asking the user is an action with a deferred outcome",
      "ask the user now, in a separate direct question" in src.REDDIT_NEXT and "deferred" in src.REDDIT_NEXT)
r = src.http_error_detail(herr(422, X_RateLimit_Reset="12", X_RateLimit_Remaining="59"), u)
check("http: GitHub 422 is not an archive throttle", r[1] is None and "throttle" not in r[0], str(r))

# reddit_post_id
check("id: permalink", src.reddit_post_id(T) == "18ny05c")
check("id: fullname and case", src.reddit_post_id("t3_18NY05C") == "18ny05c")
for bad in ("https://example.com/r/x/comments/18ny05c/", "ab"):
    _, err = run(src.reddit_post_id, bad)
    check(f"id: rejects {bad}", bool(err), err[:60])

# reddit-archive-thread: dated copy label, siblings by score, replies indented, removed and collapsed handled
POST = {"data": [{"id": "18ny05c", "title": "Q &amp; A", "selftext": "body", "num_comments": 4,
                  "permalink": "/r/L/comments/18ny05c/s/", "retrieved_on": 1703194555,
                  "_meta": {"retrieved_2nd_on": 1703324154}}]}


def cmt(cid, score, body, replies=""):
    return {"kind": "t1", "data": {"id": cid, "score": score, "author": "u" + cid, "body": body,
                                   "created_utc": 1703195858, "permalink": f"/r/L/comments/18ny05c/s/{cid}/",
                                   "replies": replies}}


TREE = {"data": [cmt("low", 1, "first by time"),
                 cmt("top", 9, "best &gt; rest", {"kind": "Listing", "data": {"children": [
                     cmt("rep", 2, "a reply"), {"kind": "more", "data": {"children": ["m1", "m2"]}}]}}),
                 cmt("gone", 5, "[removed]")]}
out, err = run(src.reddit_archive_thread, "18ny05c", 10,
               pages={"posts/ids": json.dumps(POST), "comments/tree": json.dumps(TREE)})
check("archive-thread: labeled copy with capture date", "ARCHIVE COPY" in out and "captured 2023-12-23" in out, err)
check("archive-thread: siblings by score, reply indented",
      out.index("[9] utop") < out.index("  [2] urep") < out.index("[1] ulow"), out[-300:])
check("archive-thread: entities unescaped, removed skipped", "Q & A" in out and "best > rest" in out
      and "[removed]" not in out)
check("archive-thread: collapsed replies counted as partial", "collapsed, not fetched: 2" in out and "PARTIAL" in out)
_, err = run(src.reddit_archive_thread, "18ny05c", 10, pages={"posts/ids": '{"data": []}', "comments/tree": '{"data": []}'})
check("archive-thread: missing post names other routes", "not in the archive" in err and "wayback" in err)

# reddit-archive-search
_, err = run(src.reddit_archive_search, "q", None, None, None, 5)
check("archive-search: needs --sub", "needs --sub" in err)
SEARCH = {"data": [{"title": "Voice &amp; style", "created_utc": 1730764800, "score": 7, "num_comments": 3,
                    "permalink": "/r/L/comments/1gj14oa/s/"}]}
out, _ = run(src.reddit_archive_search, "voice", "L", "2024-01-01", None, 5, pages={"posts/search": json.dumps(SEARCH)})
check("archive-search: labeled copy with permalinks", "ARCHIVE COPY" in out and "Voice & style" in out
      and "https://www.reddit.com/r/L/comments/1gj14oa/s/" in out, out[-200:])
# r6.8: the r6.7 failure as Codex saw it live (2026-12-02); r6.7 called it a rate limit by the reset header alone
_, err = run(src.reddit_archive_search, "q", "L", None, None, 5, pages={"posts/search": SystemExit(
    'fetch failed after 2 attempt(s): x (HTTP 422; response: "{\\"data\\":null,\\"error\\":\\"Timeout. Maybe slow'
    ' down a bit\\"}"; X-RateLimit-Reset=60 s)')})
check("archive-search: 422 with a reset names no cause, keeps other routes", "rate limit" not in err
      and "X-RateLimit-Reset=60 s" in err and "Other routes" in err, err[:300])

# r6.7: Arctic Shift sends X-RateLimit-Reset with every answer, so a 422 is reported by what the server said
ARCTIC_422 = b'{"data":null,"error":"Timeout. Maybe slow down a bit"}'
r = src.http_error_detail(herr(422, body=ARCTIC_422, X_RateLimit_Reset="4"), a)
check("http: archive 422 gives status, server text and reset", r[1] == 4.0 and "throttle" not in r[0] and all(
    s in r[0] for s in ("HTTP 422", "Maybe slow down a bit", "X-RateLimit-Reset=4 s")), str(r))


class Resp:
    """A successful urlopen() answer."""
    def __init__(self, body):
        self.body, self.headers = body, email.message.Message()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.body


def fetch_with(answers, retries=3):
    """Run the real fetch() on queued answers (HTTPError or body bytes); return (body or failure, sleeps)."""
    sleeps, queue = [], list(answers)

    class Opener:
        def open(self, req, timeout=None):
            item = queue.pop(0)
            if isinstance(item, BaseException):
                raise item
            return Resp(item)

    real = src.urllib.request.build_opener, src.time.sleep
    src.urllib.request.build_opener, src.time.sleep = (lambda *handlers: Opener()), sleeps.append
    try:
        return src.fetch(a, src.UA_FEED, retries=retries), sleeps
    except SystemExit as e:
        return str(e), sleeps
    finally:
        src.urllib.request.build_opener, src.time.sleep = real


got, sleeps = fetch_with([herr(422, body=ARCTIC_422, X_RateLimit_Reset="12"), b'{"data": []}'])
check("fetch: archive 422 with a reset waits it, then retries", got == '{"data": []}' and sleeps == [12.0],
      f"{got[-120:]} {sleeps}")
got, sleeps = fetch_with([herr(422, body=ARCTIC_422, X_RateLimit_Reset="25"),
                          herr(422, body=ARCTIC_422, X_RateLimit_Reset="25"), b'{"data": []}'])
check("fetch: a second named wait is not grown by the backoff", got == '{"data": []}' and sleeps == [25.0, 25.0],
      f"{got[-120:]} {sleeps}")
got, sleeps = fetch_with([herr(422, body=ARCTIC_422, X_RateLimit_Reset="40"),
                          herr(422, body=ARCTIC_422, X_RateLimit_Reset="40"), b'{"data": []}'])
check("fetch: named waits stay within 60 s per call", "after 2 attempt(s)" in got and sleeps == [40.0],
      f"{got[-120:]} {sleeps}")
got, sleeps = fetch_with([herr(422, body=ARCTIC_422, X_RateLimit_Reset="12")], retries=1)
check("fetch: the wait stays within --retries", "after 1 attempt(s)" in got and sleeps == [], f"{got[-120:]} {sleeps}")
got, sleeps = fetch_with([herr(422, body=ARCTIC_422) for _ in range(3)])
check("fetch: archive 422 without a reset is not retried", "after 1 attempt(s)" in got and sleeps == [], str(sleeps))
check("fetch: that failure gives status and the server's text", all(s in got for s in (
    "HTTP 422", "Timeout. Maybe slow down a bit", "no reset header")), got[-160:])
seen = src.site_obstacle(got)
check("obstacle: no reset header, no invented cause",
      "unrecognized" in seen and "rate limit" not in seen and "network" not in seen, seen)

# r6.8: a reset header alone names no cause; HTTP 429 and an exhausted quota (X-RateLimit-Remaining: 0) do
got, sleeps = fetch_with([herr(422, body=ARCTIC_422, X_RateLimit_Reset="60") for _ in range(2)])
seen = src.site_obstacle(got)
check("obstacle: archive 422 with a reset is no rate limit", "X-RateLimit-Reset=60 s" in got and sleeps == [60.0]
      and "rate limit" not in seen and "unrecognized" in seen, f"{got[-120:]} {sleeps} {seen}")
got, sleeps = fetch_with([herr(429, X_RateLimit_Reset="60") for _ in range(3)])
check("obstacle: archive 429 is a rate limit", "HTTP 429" in got and "rate limit" in src.site_obstacle(got),
      f"{got[-120:]} {sleeps}")
check("obstacle: exhausted quota is a rate limit", "rate limit" in src.site_obstacle(src.http_error_detail(
    herr(403, X_RateLimit_Remaining="0", X_RateLimit_Reset="123"), u)[0]))

# health: the archive's lookup by ID and its search are separate lines; a failed one alone prints the next routes
out, _ = run(src.health, 12, pages={
    "search.rss": "<feed><entry/></feed>", "old.reddit.com": "id-t3_", "1wubgvt/.rss": "<feed><entry/></feed>",
    "posts/ids": '{"data": [{"id": "1wubgvt"}]}', "posts/search": http_exit(422)})
check("health: archive lookup and search reported separately",
      "Arctic Shift: post lookup by ID: OK" in out and "Arctic Shift: search: UNAVAILABLE" in out, out[-400:])
check("health: a failed archive line alone prints the Reddit next routes",
      "Reddit thread HTML: OK" in out and "# Reddit: This closes only this route" in out)

# A refused archive search keeps the thread reader and names other ways to the permalink
_, err = run(src.reddit_archive_search, "q", "L", None, None, 5, pages={"posts/search": http_exit(422)})
check("archive-search: refusal keeps the thread reader and lists permalink routes", all(s in err for s in (
    "narrower date window", "closes only the archive's search", "reddit-archive-thread <permalink or post-id> still",
    "restricted to reddit.com", "exact title", "HN, forums or blogs")), err[-300:])

# wayback: latest thread-level capture (not a single-comment page); old.reddit markup parsed into comments
CDX = json.dumps([["timestamp", "original"],
                  ["20231231102619", "https://old.reddit.com/r/L/comments/18ny05c/slug/"],
                  ["20240108161321", "https://old.reddit.com/r/L/comments/18ny05c/slug/?sort=new"],
                  ["20250101000000", "https://old.reddit.com/r/L/comments/18ny05c/slug/kedtkmj/"]])
OLD = ('<html><title>Thread : L</title><div class=" thing id-t3_18ny05c"><div class="md">post text</div></div>'
       '<div class=" thing id-t1_abc" data-author="u1"><div class="md">archived reply</div></div></html>')
out, err = run(src.wayback, T, 5, pages={"cdx/search": CDX, "id_/": OLD})
check("wayback: latest thread capture chosen", "capture 2024-01-08" in out and "20250101" not in out, err or out[:200])
check("wayback: old.reddit snapshot parsed", "archived reply" in out and "u1" in out)
_, err = run(src.wayback, "https://example.com/a", 5, pages={"cdx/search": "[]"})
check("wayback: no capture names other routes", "No successful Web Archive capture" in err and "Other routes" in err)
_, err = run(src.wayback, "https://example.com/a", 5,
             pages={"cdx/search": "<html><title>Temporarily Offline</title></html>"})
check("wayback: outage page is not a lookup result", "Expected JSON" in err and "Temporarily Offline" in err, err[:160])

# habr-thread: IDs from URLs; article, then comments in thread order with replies indented
check("habr id: company article URL", src.habr_article_id("https://habr.com/ru/companies/mts_ai/articles/780404/") == "780404")
check("habr id: old post URL and bare ID", src.habr_article_id("https://habr.com/ru/post/757086/") == "757086"
      and src.habr_article_id("974582") == "974582")
_, err = run(src.habr_article_id, "https://example.com/articles/1/")
check("habr id: other host rejected", "expected a Habr article" in err)
ART = {"titleHtml": "T &amp; T", "textHtml": "<p>article body</p>", "timePublished": "2023-12-13T13:10:02+00:00",
       "author": {"alias": "a"}, "statistics": {"commentsCount": 3}}
COM = {"threads": ["1", "3"], "comments": {
    "1": {"id": "1", "level": 0, "score": 6, "message": "<p>root one</p>", "author": {"alias": "r1"},
          "timePublished": "2023-12-13T13:30:05+00:00", "children": ["2"]},
    "2": {"id": "2", "level": 1, "score": 1, "message": "<p>reply</p>", "author": {"alias": "r2"}, "children": []},
    "3": {"id": "3", "level": 0, "score": 0, "message": "", "author": {"alias": "r3"}, "children": []}}}
out, err = run(src.habr_thread, "780404", 1, pages={"/comments/": json.dumps(COM), "kek/v2": json.dumps(ART)})
check("habr-thread: article and counts", "# T & T" in out and "article body" in out
      and "reported=3, readable=2, shown=1" in out, err or out[:300])
check("habr-thread: partial when limited", "PARTIAL" in out and "root one" in out and "reply" not in out.split("## comments")[1])
out, _ = run(src.habr_thread, "780404", 5, pages={"/comments/": json.dumps(COM), "kek/v2": json.dumps(ART)})
check("habr-thread: reply indented under its root", "\n  [1] r2" in out and out.index("root one") < out.index("reply"))
_, err = run(src.habr_thread, "780404", 5, pages={"kek/v2": "<html><title>Habr</title></html>"})
check("habr-thread: non-JSON answer is unread content", "Expected JSON" in err)

print("FAILED:", fails if fails else "none")
sys.exit(1 if fails else 0)
