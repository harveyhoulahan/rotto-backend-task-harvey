"""Second Indeed probe: which detail path works logged-out? Budget 7 requests, all logged."""
import json
import re
import sys
import os

sys.path.insert(0, os.path.dirname(__file__))
import probe as P  # noqa: E402

cfg = P.load_proxy()
if cfg is None:
    sys.exit("no proxy env")
from curl_cffi import requests as cr  # noqa: E402

sess = cr.Session(impersonate="chrome")
tag = P.new_sessid()
q = "https://uk.indeed.com/jobs?q=&l=Manchester&sort=date"
rec, body = P.fetch(cfg, "indeed", "d2_sticky_search_manchester", q, sessid=tag, session=sess, max_per_board=40)
m = re.search(r'window\.mosaic\.providerData\["mosaic-provider-jobcards"\]\s*=\s*', body or "")
cards = []
if m:
    obj, _ = json.JSONDecoder().raw_decode(body, m.end())
    cards = obj["metaData"]["mosaicProviderJobCardsModel"]["results"]
print("cards", len(cards))
if not cards:
    sys.exit(1)
jk = cards[1]["jobkey"]
vjl = cards[1].get("viewJobLink") or f"/viewjob?jk={jk}"
hdr = {"Referer": q}
tests = [
    ("d2_viewJobLink_embedded_sticky", "https://uk.indeed.com" + vjl, hdr, sess, tag),
    ("d2_search_vjk_sticky", q + "&vjk=" + jk, hdr, sess, tag),
    ("d2_viewjob_vjs3_sticky", f"https://uk.indeed.com/viewjob?jk={jk}&vjs=3", hdr, sess, tag),
    ("d2_m_viewjob_sticky", f"https://uk.indeed.com/m/viewjob?jk={jk}", hdr, sess, tag),
    ("d2_rpc_jobdescs_sticky", f"https://uk.indeed.com/rpc/jobdescs?jks={jk}", hdr, sess, tag),
    ("d2_search_vjk_fresh", q + "&vjk=" + jk, None, None, None),
]
for label, url, h, s, t in tests:
    P.pause()
    rec, b = P.fetch(cfg, "indeed", label, url, headers=h, session=s, sessid=t, max_per_board=40)
    has_desc = bool(re.search(r"sanitizedJobDescription|jobDescriptionText", b or ""))
    vjk_match = (jk in (b or "")) and bool(re.search(r'"autoOpenTwoPaneJobKey"\s*:\s*"' + jk, b or ""))
    print(f"   -> has_description={has_desc} embedded_vjk_matches={vjk_match} cl={rec.get('content_length_header')} enc={rec.get('content_encoding')}")
print("requests this probe:", P.COUNTS)
