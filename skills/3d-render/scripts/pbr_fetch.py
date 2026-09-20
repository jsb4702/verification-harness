#!/usr/bin/env python3
"""Fetch CC0 PBR texture set. WHITELIST: ambientCG, Poly Haven ONLY (license-verified CC0).
Usage: pbr_fetch.py "wood" [--source acg|ph] [--res 2K] [--cache DIR]
Prints the extracted folder path (Color/Roughness/NormalGL maps) on success.

The whitelist is ENFORCED IN CODE (see ALLOWED_HOSTS), not just documented:
every request URL and every redirect hop is checked before any byte is read.
"""
import sys, os, json, argparse, urllib.request, urllib.parse, zipfile, re
from urllib.parse import urlparse

UA={"User-Agent":"3d-render-skill/1.0 (Claude Code local render pipeline; personal use)"}

# Hosts observed 2026-09-04 by probing both APIs. ambientCG's /get endpoint
# 302-redirects to its download CDN, so that host must be listed too.
ALLOWED_HOSTS={
    "ambientcg.com",                            # acg API + /get entry point
    "acg-download.struffelproductions.com",     # acg download CDN (302 target)
    "api.polyhaven.com",                        # ph API
    "dl.polyhaven.org",                         # ph file CDN
}
MAX_DOWNLOAD  = 256*1024*1024   # a 2K set is ~13 MB; 8K sets stay well under this
MAX_EXTRACT   = 512*1024*1024   # total uncompressed size ceiling (zip bomb guard)

def _check_url(url, what="request"):
    """Reject anything not https on an allow-listed host. Raises ValueError."""
    p=urlparse(url)
    if p.scheme!="https":
        raise ValueError(f"blocked {what}: scheme {p.scheme!r} (https only) -> {url[:120]}")
    if p.hostname not in ALLOWED_HOSTS:
        raise ValueError(f"blocked {what}: host {p.hostname!r} not in whitelist -> {url[:120]}")
    return url

class _AllowlistRedirect(urllib.request.HTTPRedirectHandler):
    """Validate every redirect hop; urllib follows them silently otherwise."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_url(newurl, "redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)

_OPENER=urllib.request.build_opener(_AllowlistRedirect)

def get(url, binary=False, max_bytes=MAX_DOWNLOAD):
    _check_url(url)
    req=urllib.request.Request(url, headers=UA)
    with _OPENER.open(req, timeout=60) as r:
        _check_url(r.url, "final url")          # belt-and-braces after redirects
        declared=r.headers.get("Content-Length")
        if declared and int(declared)>max_bytes:
            raise ValueError(f"blocked: Content-Length {int(declared)} > cap {max_bytes}")
        data=r.read(max_bytes+1)                # read one past the cap to detect overrun
        if len(data)>max_bytes:
            raise ValueError(f"blocked: body exceeded cap {max_bytes} bytes")
    return data if binary else json.loads(data.decode())

def _safe_extract(zip_path, out_dir, max_total=MAX_EXTRACT):
    """Extract with a total-uncompressed-size ceiling.

    Path traversal is already neutralised by zipfile.extractall itself (it strips
    leading separators, drive letters and '..' components); verified on CPython
    3.13. The ceiling here is the part extractall does NOT provide.
    """
    with zipfile.ZipFile(zip_path) as z:
        total=sum(i.file_size for i in z.infolist())
        if total>max_total:
            raise ValueError(f"blocked: uncompressed size {total} > cap {max_total}")
        z.extractall(out_dir)

def fetch_acg(q, res, cache):
    d=get(f"https://ambientcg.com/api/v2/full_json?q={urllib.parse.quote(q)}&type=Material&limit=5&include=downloadData")
    for a in d.get("foundAssets",[]):
        aid=a.get("assetId")
        try:
            dls=a["downloadFolders"]["default"]["downloadFiletypeCategories"]["zip"]["downloads"]
        except (KeyError,TypeError): continue
        want=f"{res}-JPG"
        for dl in dls:
            if dl.get("attribute")==want:
                out=os.path.join(cache,f"{aid}_{res}")
                if os.path.isdir(out) and os.listdir(out): return out
                zp=os.path.join(cache,f"{aid}_{res}.zip")
                data=get(dl.get("downloadLink") or dl.get("fullDownloadPath"), binary=True)
                os.makedirs(cache,exist_ok=True); open(zp,"wb").write(data)
                try:
                    _safe_extract(zp, out)
                finally:
                    os.remove(zp)
                return out
    return None

def fetch_ph(q, res, cache):
    assets=get("https://api.polyhaven.com/assets?type=textures")
    ql=q.lower()
    cand=[k for k,v in assets.items() if ql in k.lower() or any(ql in t for t in v.get("tags",[]))]
    if not cand: return None
    aid=sorted(cand, key=lambda k:-assets[k].get("download_count",0))[0]
    files=get(f"https://api.polyhaven.com/files/{aid}")
    r=res.lower().replace("k","k")
    out=os.path.join(cache,f"ph_{aid}_{res}")
    if os.path.isdir(out) and os.listdir(out): return out
    os.makedirs(out,exist_ok=True)
    picks={"Diffuse":"_Color","Rough":"_Roughness","nor_gl":"_NormalGL"}
    got=0
    for key,sfx in picks.items():
        node=files.get(key,{}).get(r) or files.get(key,{}).get("2k")
        if not node: continue
        fmt=node.get("jpg") or node.get("png")
        if not fmt: continue
        data=get(fmt["url"], binary=True)
        ext=".jpg" if "jpg" in (fmt["url"])[-5:] else ".png"
        open(os.path.join(out,f"{aid}{sfx}{ext}"),"wb").write(data); got+=1
    return out if got>=2 else None

ap=argparse.ArgumentParser()
ap.add_argument("query"); ap.add_argument("--source",choices=["acg","ph","auto"],default="auto")
ap.add_argument("--res",default="2K"); ap.add_argument("--cache",default=os.path.expanduser("~/.cache/pbr-textures"))
a=ap.parse_args()
res=None
if a.source in ("acg","auto"):
    try: res=fetch_acg(a.query,a.res,a.cache)
    except Exception as e: print(f"acg fail: {e}", file=sys.stderr)
if res is None and a.source in ("ph","auto"):
    try: res=fetch_ph(a.query,a.res,a.cache)
    except Exception as e: print(f"ph fail: {e}", file=sys.stderr)
if res: print(res)
else: print("NOT_FOUND", file=sys.stderr); sys.exit(1)
