"""CLEAR annotator: player boxes (MOT ground truth) and court homography for a video clip.

Usage (from the repo root):
    .venv/bin/python tools/annotator/annotate.py --video ~/Downloads/IMG_0310.mov \
        --start-sec 30 --seconds 20 --step 2 --prelabel

Then open http://127.0.0.1:8765 in a browser.

Outputs, in data/annotations/<name>/:
    frames/NNNNNN.jpg   extracted frames (NNNNNN = original 0-based frame index)
    manifest.json       clip info and the list of extracted frame indices
    prelabels.json      YOLO person boxes (suggestions only, never ground truth)
    players.json        confirmed player boxes per frame, plus which frames are done
    gt.txt              MOT 1.1 ground truth for the done frames (frame = index + 1)
    calibration.json    anchor clicks, fitted homography, residuals, check-point errors
    probes.json         any extra image points with their court coordinates
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from src.calibration.court_geometry import ANCHOR_COORDS_M, COURT_LINES_M  # noqa: E402
from src.annotation import fit_calibration, mot_rows  # noqa: E402

HERE = Path(__file__).resolve().parent
LOCK = threading.Lock()


# --------------------------------------------------------------------------- preparation


def extract_frames(video: Path, out_dir: Path, start_sec: float, seconds: float, step: int) -> dict:
    cap = cv2.VideoCapture(str(video))
    if not cap.isOpened():
        raise SystemExit(f"Cannot open video: {video}")
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    first = max(0, int(round(start_sec * fps)))
    last = min(total - 1, first + int(round(seconds * fps)) - 1)
    if first > last:
        raise SystemExit(f"Start {start_sec}s is past the end of the clip ({total / fps:.1f}s)")

    frames_dir = out_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    cap.set(cv2.CAP_PROP_POS_FRAMES, first)
    indices = []
    idx = first
    while idx <= last:
        ok, frame = cap.read()
        if not ok:
            break
        if (idx - first) % step == 0:
            cv2.imwrite(str(frames_dir / f"{idx:06d}.jpg"), frame, [cv2.IMWRITE_JPEG_QUALITY, 92])
            indices.append(idx)
        idx += 1
    cap.release()
    print(f"Extracted {len(indices)} frames ({first}..{last}, step {step}) to {frames_dir}")
    return {
        "video": str(video),
        "fps": fps,
        "width": width,
        "height": height,
        "total_frames": total,
        "start_frame": first,
        "end_frame": last,
        "step": step,
        "frames": indices,
    }


def run_prelabels(out_dir: Path, manifest: dict, weights: str, imgsz: int) -> None:
    from ultralytics import YOLO

    model = YOLO(weights)
    pre = {}
    for n, idx in enumerate(manifest["frames"]):
        img = cv2.imread(str(out_dir / "frames" / f"{idx:06d}.jpg"))
        res = model.predict(img, classes=[0], conf=0.25, imgsz=imgsz, verbose=False)
        pre[str(idx)] = [
            {"bbox": [round(v, 1) for v in b.xyxy[0].tolist()], "conf": round(float(b.conf[0]), 3)}
            for b in res[0].boxes
        ]
        if n % 25 == 0:
            print(f"  prelabel {n + 1}/{len(manifest['frames'])}")
    (out_dir / "prelabels.json").write_text(json.dumps({"weights": weights, "imgsz": imgsz, "boxes": pre}))
    print(f"Wrote prelabels from {weights} (imgsz {imgsz})")


# --------------------------------------------------------------------------- persistence


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_players(out_dir: Path, data: dict) -> int:
    """Save players.json and regenerate gt.txt (MOT 1.1) for frames marked done."""
    (out_dir / "players.json").write_text(json.dumps(data, indent=1))
    rows = mot_rows(data.get("boxes", {}), data.get("done", []))
    (out_dir / "gt.txt").write_text("\n".join(rows) + ("\n" if rows else ""))
    return len(rows)


# --------------------------------------------------------------------------- server


def make_handler(out_dir: Path):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # keep the terminal quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code: int = 200) -> None:
            self._send(code, json.dumps(obj).encode(), "application/json")

        def _body(self):
            n = int(self.headers.get("Content-Length", 0))
            return json.loads(self.rfile.read(n) or b"{}")

        def do_GET(self):
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                return self._send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
            if path.startswith("/frames/"):
                name = Path(path).name
                f = out_dir / "frames" / name
                if f.suffix == ".jpg" and f.is_file():
                    return self._send(200, f.read_bytes(), "image/jpeg")
                return self._send(404, b"not found", "text/plain")
            if path == "/api/state":
                return self._json(
                    {
                        "name": out_dir.name,
                        "manifest": read_json(out_dir / "manifest.json", {}),
                        "prelabels": read_json(out_dir / "prelabels.json", {}).get("boxes", {}),
                        "players": read_json(out_dir / "players.json", {"boxes": {}, "done": []}),
                        "calibration": read_json(out_dir / "calibration.json", {}),
                        "probes": read_json(out_dir / "probes.json", []),
                        "anchors_m": ANCHOR_COORDS_M,
                        "court_lines_m": [[n, a, b] for n, a, b, _ in COURT_LINES_M],
                    }
                )
            return self._send(404, b"not found", "text/plain")

        def do_POST(self):
            path = urlparse(self.path).path
            try:
                body = self._body()
            except json.JSONDecodeError:
                return self._json({"error": "bad json"}, 400)
            with LOCK:
                if path == "/api/players":
                    n = write_players(out_dir, body)
                    return self._json({"ok": True, "gt_rows": n})
                if path == "/api/calibration":
                    res = fit_calibration(body.get("anchors_px", {}), body.get("checks_px", {}))
                    (out_dir / "calibration.json").write_text(json.dumps(res, indent=1))
                    return self._json(res)
                if path == "/api/probes":
                    (out_dir / "probes.json").write_text(json.dumps(body, indent=1))
                    return self._json({"ok": True})
            return self._json({"error": "not found"}, 404)

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--video", type=Path, help="Video to annotate (needed the first time)")
    ap.add_argument("--name", help="Annotation folder name (default: video file stem)")
    ap.add_argument("--start-sec", type=float, default=0.0)
    ap.add_argument("--seconds", type=float, default=20.0)
    ap.add_argument("--step", type=int, default=2, help="Keep every Nth frame")
    ap.add_argument("--prelabel", action="store_true", help="Run YOLO person detection for suggestions")
    ap.add_argument("--weights", default="yolov8s.pt")
    ap.add_argument("--imgsz", type=int, default=1280)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--reextract", action="store_true", help="Re-extract frames even if they exist")
    args = ap.parse_args()

    if not args.name and not args.video:
        ap.error("give --video (first run) or --name (existing annotation folder)")
    name = args.name or args.video.stem
    out_dir = ROOT / "data" / "annotations" / name
    out_dir.mkdir(parents=True, exist_ok=True)

    manifest_path = out_dir / "manifest.json"
    if args.video and (args.reextract or not manifest_path.exists()):
        manifest = extract_frames(args.video.expanduser(), out_dir, args.start_sec, args.seconds, args.step)
        manifest_path.write_text(json.dumps(manifest, indent=1))
    manifest = read_json(manifest_path, None)
    if not manifest:
        raise SystemExit(f"No manifest in {out_dir}; run once with --video")

    if args.prelabel and not (out_dir / "prelabels.json").exists():
        run_prelabels(out_dir, manifest, args.weights, args.imgsz)

    server = ThreadingHTTPServer((args.host, args.port), make_handler(out_dir))
    print(flush=True)
    print(f"Annotating '{name}' ({len(manifest['frames'])} frames). Open http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
