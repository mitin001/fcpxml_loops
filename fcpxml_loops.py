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

Re-running only renders loops that are new or changed: each loop's recipe
(clips, frame ranges, direction, kind) is saved in OUTDIR/loops/.manifest.json
and an existing file with the same recipe is kept. Files from before the
manifest existed are kept if their frame count matches. --force re-renders
everything; -n/--dry-run only reports what would be rendered.

Media lookup: each asset's absolute path from the FCPXML is tried first;
if it doesn't exist, a file with the same name in the current directory,
then next to the FCPXML, is used.

Timing: an FCPXML source time t is the frame whose stream pts == t - asset
start. (Some files' first frame has pts 0.08s, so "frame t*fps" would be
2 frames late.)
"""
import argparse, html, json, os, shutil, subprocess, sys, tempfile
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path
from urllib.parse import unquote, urlparse


def rt(s):
    """FCPXML rational time '1234/2500s' -> Fraction seconds."""
    return Fraction(s[:-1]) if s else Fraction(0)


# Negative with "Linear Invert" on: out = (1 - in) ** NEGATIVE_GAMMA, on 0..1 RGB.
# Fitted against footage that exists both as a negative and as a positive in
# 005-...mp4 (source 2134.20 vs 2277.84): a plain invert comes out ~20 levels
# too bright in the shadows; this gamma matches within ~7 levels RMS.
NEGATIVE_GAMMA = 1.33


def video_filter(f, effects):
    """<filter-video> -> ffmpeg filter string, or None if it isn't supported."""
    eff = effects.get(f.get("ref"), {})
    params = {p.get("name"): p.get("value") for p in f.findall("param")}
    if eff.get("uid", "").endswith("/Negative.moef"):
        if params.get("Linear Invert", "0") in ("0", None):
            return "negate"
        inv = f"255*pow(max(0,1-val/255),{NEGATIVE_GAMMA})"
        return "lutrgb=" + ":".join(f"{c}='{inv}'" for c in "rgb")
    return None


def crop_filter(k, w, h):
    """<adjust-crop> -> ffmpeg filter string, or None if it isn't supported.

    crop-rect/trim-rect edges are in percent of the frame height (FCP's spatial
    unit), e.g. right="24.8106" on a 528-high frame = 131px.
    Crop mode: the remaining rectangle is scaled up evenly to fill the frame,
    as FCP does. If its aspect ratio differs from the frame's, FCP keeps the
    frame's and trims the excess equally from both sides of the long axis.
    Trim mode: the cut edges become black; the picture stays where it was."""
    mode = k.get("mode")
    rect = k.find({"crop": "crop-rect", "trim": "trim-rect"}.get(mode, "-"))
    if rect is None or not w or not h:
        return None
    l, t, r, b = (float(rect.get(s, 0)) * h / 100 for s in ("left", "top", "right", "bottom"))
    cw, ch = w - l - r, h - t - b
    if cw <= 0 or ch <= 0:
        return None
    if (l, t, r, b) == (0, 0, 0, 0):
        return "null"
    if mode == "trim":
        l, t, cw, ch = round(l), round(t), round(cw), round(ch)
        return f"crop={cw}:{ch}:{l}:{t}:exact=1,pad={w}:{h}:{l}:{t}:black"
    s = max(w / cw, h / ch)  # even scale that fills the frame
    vw, vh = w / s, h / s    # source area that ends up on screen
    x, y = l + (cw - vw) / 2, t + (ch - vh) / 2
    vw, vh, x, y = round(vw), round(vh), round(x), round(y)
    return (f"format=gbrp,crop={vw}:{vh}:{x}:{y}:exact=1,"
            f"scale={w}:{h}:flags={CROP_SCALER},setsar=1")


CROP_SCALER = "lanczos"


def find_media(src_url, fcpxml):
    p = Path(unquote(urlparse(src_url).path))
    for cand in (p, Path.cwd() / p.name, fcpxml.parent / p.name):
        if cand.is_file():
            return cand.resolve()
    return None


def parse(fcpxml):
    root = ET.parse(fcpxml).getroot()
    formats = {f.get("id"): f for f in root.iter("format")}
    effect_defs = {e.get("id"): dict(e.attrib) for e in root.iter("effect")}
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
        fx, unsupported = [], []
        for k in c:
            if not k.tag.startswith(("filter-", "adjust-")) or k.get("enabled") == "0":
                continue
            vf = (video_filter(k, effect_defs) if k.tag == "filter-video" else
                  crop_filter(k, a["w"], a["h"]) if k.tag == "adjust-crop" else None)
            if vf:
                fx.append(vf)
            else:
                unsupported.append(k.get("name") or k.tag)
        items.append(dict(fx=tuple(fx), unsupported=unsupported,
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


def extract(asset, first, n, dest, fx=()):
    """Dump source frames [first, first+n) (in fps units of pts) as PNGs,
    with ffmpeg filters fx applied."""
    fd = asset["fd"] or Fraction(1, 25)
    s = float(first * fd - fd / 2)
    e = float((first + n) * fd - fd / 2)
    dest.mkdir(parents=True)
    subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(0.0, s - 2):.3f}", "-copyts",
                    "-i", str(asset["path"]), "-an",
                    "-vf", ",".join([f"select='gte(t,{s:.5f})*lt(t,{e:.5f})'", *fx]),
                    "-fps_mode", "passthrough", str(dest / "%05d.png")], check=True)
    frames = sorted(dest.glob("*.png"))
    if len(frames) != n:
        sys.exit(f"expected {n} frames at {s:.2f}s in {asset['path']}, got {len(frames)}")
    return frames


RENDER_VERSION = 1  # bump when encoding settings change, to re-render everything


def recipe(loop, assets):
    """Everything that determines a loop's output frames."""
    return dict(v=RENDER_VERSION, kind=loop["kind"], parts=[
        dict(media=assets[p["ref"]]["name"] or assets[p["ref"]]["src"],
             first=p["first"], n=p["n"], rev=p["rev"], **({"fx": list(p["fx"])} if p["fx"] else {}))
        for p in loop["parts"]])


def frame_count(loop):
    n = sum(p["n"] for p in loop["parts"])
    return 2 * n - 2 if loop["kind"] == "boomerang" else n


def mp4_frames(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
                        "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True)
    try:
        return int(r.stdout.strip())
    except ValueError:
        return None


def render(loop, assets, tmp, cache, out_mp4):
    seq = []
    for p in loop["parts"]:
        k = (p["ref"], p["first"], p["n"], p["fx"])
        if k not in cache:
            cache[k] = extract(assets[p["ref"]], p["first"], p["n"], tmp / f"seg{len(cache)}",
                               p["fx"])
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

def mmss(t):
    """Seconds -> MM:SS.cc (e.g. 60.4 -> 01:00.40)."""
    cs = round(t * 100)
    return f"{cs // 6000:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


FIGURE = """<figure>
  <video src="{src}" width="{w}" height="{h}" muted loop playsinline preload="auto"></video>
  <figcaption><b>{time}</b> · {kind} · {frames} frames · {size}</figcaption>
</figure>"""


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("fcpxml", type=Path)
    ap.add_argument("-o", "--out", type=Path, default=Path.cwd(),
                    help="output directory (default: current directory)")
    ap.add_argument("-f", "--force", action="store_true",
                    help="re-render every loop, even unchanged ones")
    ap.add_argument("-n", "--dry-run", action="store_true",
                    help="only report which loops would be rendered or kept")
    args = ap.parse_args()
    for tool in ("ffmpeg", "ffprobe"):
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
    manifest_path = outdir / ".manifest.json"
    try:
        old = json.loads(manifest_path.read_text())
    except (FileNotFoundError, ValueError):
        old = {}
    manifest, figures, rendered, kept = {}, [], 0, 0
    with tempfile.TemporaryDirectory() as t:
        tmp, cache = Path(t), {}
        for l in loops:
            srcs = [float(p["src"]) for p in l["parts"]]
            base = "_".join(f"{t:07.2f}" for t in srcs) + f"_{l['kind']}"
            name, n = f"{base}.mp4", 2
            while name in manifest:  # same source frames reused for another loop
                name, n = f"{base}_{n}.mp4", n + 1
            rec, out = recipe(l, assets), outdir / name
            frames = frame_count(l)
            if args.force or not out.is_file():
                why = "new"
            elif name in old:
                why = None if old[name].get("recipe") == rec else "changed"
            else:  # rendered before the manifest existed: trust a matching length
                why = None if mp4_frames(out) == frames else "changed"
            if why is None:
                kept += 1
                print(f"  {name}: unchanged, kept")
            elif args.dry_run:
                rendered += 1
                print(f"  {name}: {why}, would render")
            else:
                skipped = sorted({u for p in l["parts"] for u in p["unsupported"]})
                if skipped:
                    print(f"  warning: {name}: not applied: {', '.join(skipped)}")
                frames = render(l, assets, tmp, cache, out)
                rendered += 1
                print(f"  {name}: {why}, {frames} frames, {out.stat().st_size / 1024:.0f} KB")
            manifest[name] = dict(recipe=rec, frames=frames)
            if not args.dry_run:  # save as we go so an interrupted run keeps its progress
                manifest_path.write_text(json.dumps({**old, **manifest}, indent=1))
            a = assets[l["parts"][0]["ref"]]
            size = out.stat().st_size if out.is_file() else 0
            figures.append(FIGURE.format(
                src=html.escape(f"loops/{name}"), w=a["w"] // 2 or 352, h=a["h"] // 2 or 264,
                time=", ".join(mmss(t) for t in srcs), kind=l["kind"], frames=frames,
                size=f"{size / 1024:.0f} KB"))
    stale = sorted(p.name for p in outdir.glob("*.mp4") if p.name not in manifest)
    if stale:
        print(f"no longer in the timeline (left in place): {', '.join(stale)}")
    print(f"{rendered} {'to render' if args.dry_run else 'rendered'}, {kept} unchanged")
    if args.dry_run:
        return
    manifest_path.write_text(json.dumps(manifest, indent=1))
    page = PAGE.format(title=html.escape(args.fcpxml.name), figures="\n".join(figures))
    (args.out / "index.html").write_text(page)
    print(f"{len(loops)} loops -> {outdir}, {args.out / 'index.html'}")


if __name__ == "__main__":
    main()
