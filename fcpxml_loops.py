#!/usr/bin/env python3
"""Turn repeat-marked clips in an FCPXML timeline into looping MP4s + index.html.

Usage:  python3 fcpxml_loops.py Info.fcpxml [-o OUTDIR]

How repeats are read from the main timeline (the spine):
  A A           -> loop of A
  A B A B       -> loop of A then B (any block length, repeated 2+ times)
  A rev(A) A rev(A)  -> boomerang: A forward, then backward, without
                    repeating the frames at each turnaround

Writes OUTDIR/loops/<source-time>_<kind>.mp4 and OUTDIR/index.html, where
<source-time> is where the loop's first frame sits in its media file (seconds).
Loops made of several clips list every clip's source time, in timeline order:
<time1>_<time2>_..._<kind>.mp4.
OUTDIR defaults to the current directory.

Media lookup: each asset's absolute path from the FCPXML is tried first;
if it doesn't exist, a file with the same name in the current directory,
then next to the FCPXML, is used.

Timing: an FCPXML source time t is the frame whose stream pts == t - asset
start. (Some files' first frame has pts 0.08s, so "frame t*fps" would be
2 frames late.)
"""
import argparse, html, os, shutil, subprocess, sys, tempfile
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path
from urllib.parse import unquote, urlparse


def rt(s):
    """FCPXML rational time '1234/2500s' -> Fraction seconds."""
    return Fraction(s[:-1]) if s else Fraction(0)


def find_media(src_url, fcpxml):
    p = Path(unquote(urlparse(src_url).path))
    for cand in (p, Path.cwd() / p.name, fcpxml.parent / p.name):
        if cand.is_file():
            return cand.resolve()
    return None


def parse(fcpxml):
    root = ET.parse(fcpxml).getroot()
    formats = {f.get("id"): f for f in root.iter("format")}
    assets = {}
    for a in root.iter("asset"):
        rep = a.find("media-rep")
        src = rep.get("src") if rep is not None else a.get("src")
        fmt = formats.get(a.get("format"), {})
        assets[a.get("id")] = dict(
            name=a.get("name"), src=src, start=rt(a.get("start")),
            fd=rt(fmt.get("frameDuration")) if fmt.get("frameDuration") else None,
            w=int(fmt.get("width", 0)), h=int(fmt.get("height", 0)), path=None)

    spine = root.find(".//sequence/spine")
    if spine is None:
        sys.exit("no <sequence><spine> in " + str(fcpxml))
    items = []
    for c in spine:
        if c.tag != "asset-clip" or c.get("ref") not in assets:
            items.append(dict(key=("other", id(c)), offset=rt(c.get("offset"))))
            continue
        a = assets[c.get("ref")]
        st, du = rt(c.get("start")), rt(c.get("duration"))
        rev = False
        tm = c.find("timeMap")
        if tm is not None:
            pts = [(rt(p.get("time")), rt(p.get("value"))) for p in tm.findall("timept")]
            (t0, v0), (t1, v1) = pts[0], pts[-1]
            slope = (v1 - v0) / (t1 - t0)
            if len(pts) != 2 or abs(abs(slope) - 1) > Fraction(1, 1000):
                items.append(dict(key=("other", id(c)), offset=rt(c.get("offset"))))
                continue  # speed changes aren't handled; never part of a loop
            m = lambda x: v0 + (x - t0) * slope
            x0, x1 = m(st), m(st + du)
            rev = x1 < x0
            st, du = min(x0, x1), abs(x1 - x0)
        fd = a["fd"] or Fraction(1, 25)
        effects = tuple(ET.tostring(k, encoding="unicode") for k in c
                        if k.tag.startswith(("filter-", "adjust-")))
        items.append(dict(
            key=(c.get("ref"), round((st - a["start"]) / fd), round(du / fd), rev, effects),
            ref=c.get("ref"), first=round((st - a["start"]) / fd), n=round(du / fd),
            rev=rev, effects=effects, offset=rt(c.get("offset")), src=st - a["start"]))
    return assets, items


def find_loops(items):
    """Greedy left-to-right: smallest block that repeats back-to-back."""
    loops, i = [], 0
    keys = [it["key"] for it in items]
    while i < len(items):
        for k in range(1, (len(items) - i) // 2 + 1):
            block = keys[i:i + k]
            if keys[i + k:i + 2 * k] == block and all(b[0] != "other" for b in block):
                reps = 2
                while keys[i + reps * k:i + (reps + 1) * k] == block:
                    reps += 1
                blk = items[i:i + k]
                half = k // 2
                boomerang = k % 2 == 0 and all(
                    blk[half + j]["key"][:3] == blk[half - 1 - j]["key"][:3]
                    and blk[half + j]["rev"] != blk[half - 1 - j]["rev"]
                    and blk[half + j]["effects"] == blk[half - 1 - j]["effects"]
                    for j in range(half))
                kind = "boomerang" if boomerang else ("loop" if k == 1 else "sequence")
                loops.append(dict(offset=items[i]["offset"], kind=kind,
                                  parts=blk[:half] if boomerang else blk))
                i += k * reps
                break
        else:
            i += 1
    return loops


def extract(asset, first, n, dest):
    """Dump source frames [first, first+n) (in fps units of pts) as PNGs."""
    fd = asset["fd"] or Fraction(1, 25)
    s = float(first * fd - fd / 2)
    e = float((first + n) * fd - fd / 2)
    dest.mkdir(parents=True)
    subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(0.0, s - 2):.3f}", "-copyts",
                    "-i", str(asset["path"]), "-an",
                    "-vf", f"select='gte(t,{s:.5f})*lt(t,{e:.5f})'",
                    "-fps_mode", "passthrough", str(dest / "%05d.png")], check=True)
    frames = sorted(dest.glob("*.png"))
    if len(frames) != n:
        sys.exit(f"expected {n} frames at {s:.2f}s in {asset['path']}, got {len(frames)}")
    return frames


def render(loop, assets, tmp, cache, out_mp4):
    seq = []
    for p in loop["parts"]:
        k = (p["ref"], p["first"], p["n"])
        if k not in cache:
            cache[k] = extract(assets[p["ref"]], p["first"], p["n"], tmp / f"seg{len(cache)}")
        seq += cache[k][::-1] if p["rev"] else cache[k]
    if loop["kind"] == "boomerang":
        seq = seq + seq[-2:0:-1]  # back again, skipping both turnaround frames
    d = tmp / f"seq{out_mp4.stem}"
    d.mkdir()
    for i, f in enumerate(seq):
        (d / f"{i:05d}.png").symlink_to(f)
    fd = assets[loop["parts"][0]["ref"]]["fd"] or Fraction(1, 25)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-framerate", str(1 / fd),
                    "-i", str(d / "%05d.png"), "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2",
                    "-c:v", "libx264", "-preset", "veryslow", "-crf", "16",
                    "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out_mp4)], check=True)
    return len(seq)


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{title}</title>
<style>
  body {{ margin: 0; padding: 16px; background: #111; color: #ccc; font: 13px/1.4 -apple-system, system-ui, sans-serif; }}
  h1 {{ font-size: 15px; font-weight: 600; color: #eee; margin: 0 0 8px; }}
  .grid {{ display: flex; flex-wrap: wrap; align-items: flex-start; }}
  figure {{ margin: 0; padding: 16px; }}
  video {{ display: block; height: auto; background: #000; }}
  figcaption {{ padding-top: 6px; color: #888; }}
  figcaption b {{ color: #eee; font-weight: 600; }}
</style>
</head>
<body>
<h1>{title}</h1>
<div class="grid">
{figures}
</div>
<script>
// Wait until every video can play through, then start them all on the same tick.
const vids = [...document.querySelectorAll("video")];
Promise.all(vids.map(v => new Promise(res => {{
  if (v.readyState >= 4) return res();
  v.addEventListener("canplaythrough", res, {{ once: true }});
  v.addEventListener("error", res, {{ once: true }});
}}))).then(() => vids.forEach(v => {{ v.currentTime = 0; v.play(); }}));
</script>
</body>
</html>
"""

FIGURE = """<figure>
  <video src="{src}" width="{w}" height="{h}" muted loop playsinline preload="auto"></video>
  <figcaption><b>{time}</b> · {kind} · {frames} frames · {size}</figcaption>
</figure>"""


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("fcpxml", type=Path)
    ap.add_argument("-o", "--out", type=Path, default=Path.cwd(),
                    help="output directory (default: current directory)")
    args = ap.parse_args()
    for tool in ("ffmpeg",):
        if not shutil.which(tool):
            sys.exit(f"{tool} not found on PATH")

    assets, items = parse(args.fcpxml)
    loops = find_loops(items)
    if not loops:
        sys.exit("no repeated clips found on the main timeline")

    for ref in {p["ref"] for l in loops for p in l["parts"]}:
        a = assets[ref]
        a["path"] = find_media(a["src"], args.fcpxml)
        if a["path"] is None:
            sys.exit(f"media not found: {Path(unquote(urlparse(a['src']).path)).name} "
                     f"(tried {a['src']}, the current dir and {args.fcpxml.parent})")
        print(f"media {a['name']}: {a['path']}")

    outdir = args.out / "loops"
    outdir.mkdir(parents=True, exist_ok=True)
    figures = []
    with tempfile.TemporaryDirectory() as t:
        tmp, cache = Path(t), {}
        used = set()
        for l in loops:
            srcs = [float(p["src"]) for p in l["parts"]]
            base = "_".join(f"{t:07.2f}" for t in srcs) + f"_{l['kind']}"
            name, n = f"{base}.mp4", 2
            while name in used:  # same source frames reused for another loop
                name, n = f"{base}_{n}.mp4", n + 1
            used.add(name)
            if any(p["effects"] for p in l["parts"]):
                print(f"  warning: {name} has effects/crop in the timeline; they are not applied")
            frames = render(l, assets, tmp, cache, outdir / name)
            a = assets[l["parts"][0]["ref"]]
            size = (outdir / name).stat().st_size
            print(f"  {name}: {frames} frames, {size / 1024:.0f} KB")
            figures.append(FIGURE.format(
                src=html.escape(f"loops/{name}"), w=a["w"] // 2 or 352, h=a["h"] // 2 or 264,
                time=", ".join(f"{t:.2f}" for t in srcs), kind=l["kind"], frames=frames,
                size=f"{size / 1024:.0f} KB"))
    page = PAGE.format(title=html.escape(args.fcpxml.name), figures="\n".join(figures))
    (args.out / "index.html").write_text(page)
    print(f"{len(loops)} loops -> {outdir}, {args.out / 'index.html'}")


if __name__ == "__main__":
    main()
