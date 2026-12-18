"""Single-line Chinese hard subtitle OCR. Run with the dedicated DirectML venv."""
import argparse
from collections import Counter
from difflib import SequenceMatcher
import hashlib
import json
import math
from pathlib import Path
import re
import sys
import tempfile
import time

import video_extract as workflow

MODEL = 'PP-OCRv5_mobile_rec'
FILES = {
    'inference.onnx': 'da72dc72ca4dc220df0dfde68c1dedc31c58d3e76a25871122e5056227d50092',
    'inference.yml': '5dfeb2777f6d0db8177d8128a8acfcf6e6276dc4ac73ea3bf0dc06d6a5e85d8e',
}


def similar(a, b):
    if a == b:
        return True
    # Require extra visual evidence for dates, counts and negations.
    if re.findall(r'\d+|[不没未无非]', a) != re.findall(r'\d+|[不没未无非]', b):
        return False
    return SequenceMatcher(None, a, b, autojunk=False).ratio() >= .81


def same_pixels(left, right):
    # Background map labels move, the bright strokes of a caption stay fixed.
    if left is None or right is None:
        return False
    shared = (left & right).sum()
    return shared >= 45 and shared > .5 * min(left.sum(), right.sum())


def merge(samples, step, duration):
    groups = []
    for t, text, score, mask in samples:
        if score < .65 or not re.search(r'[\u3400-\u9fff]', text):
            continue
        if (not groups or t - groups[-1][-1][0] > step * 2.25 or
                not (similar(groups[-1][0][1], text) or
                     (same_pixels(groups[-1][0][3], mask) and
                      SequenceMatcher(None, groups[-1][0][1], text).ratio() >= .5))):
            groups.append([])
        groups[-1].append((t, text, score, mask))
    # Compare the consensus, not just the often blurred first frame of a transition.
    consolidated = []
    for group in groups:
        if consolidated and group[0][0] - consolidated[-1][-1][0] <= min(step * 3.25, 1.0):
            prev = consolidated[-1]
            a, b = (Counter(s[1] for s in g).most_common(1)[0][0] for g in (prev, group))
            if similar(a, b):
                prev.extend(group)
                continue
        consolidated.append(group)
    cues = []
    for group in consolidated:
        votes = Counter()
        for _, text, score, _ in group:
            votes[text] += score
        winner = votes.most_common(1)[0][0]
        confidence = max(s for _, text, s, _ in group if text == winner)
        start = max(0, group[0][0] - step / 2)
        end = min(duration, group[-1][0] + step / 2)
        if cues and start - cues[-1]['end'] < step * .2:
            start = cues[-1]['end']
        if end <= start:
            continue
        disputed = [v for v in votes if not similar(winner, v)]
        cues.append(dict(start=round(start, 3), end=round(end, 3), text=winner,
                         confidence=round(confidence, 4), samples=len(group),
                         alternatives=disputed, review=bool(disputed) or len(group) < 2 or
                         confidence < .9 or votes[winner] < sum(votes.values()) * .6))
    return cues


def timestamp(seconds):
    minutes, ms = divmod(round(seconds * 1000), 60000)
    hours, minutes = divmod(minutes, 60)
    return f'{hours:02}:{minutes:02}:{ms//1000:02},{ms%1000:03}'


def dml_session(model, profile):
    import onnxruntime as ort
    device, desc = workflow.gpu_adapter()
    if 'DmlExecutionProvider' not in ort.get_available_providers():
        raise RuntimeError('Install onnxruntime-directml in the OCR environment')
    opts = ort.SessionOptions()
    opts.enable_mem_pattern = False
    opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    opts.log_severity_level = 3
    opts.enable_profiling = True
    opts.profile_file_prefix = str(profile)
    session = ort.InferenceSession(str(model), opts,
                                   providers=[('DmlExecutionProvider', {'device_id': device})])
    session.disable_fallback()
    if session.get_providers()[0] != 'DmlExecutionProvider':
        raise RuntimeError('DirectML initialization failed')
    return session, dict(gpu=desc.name, adapter=device, runtime=ort.__version__)


def gpu_nodes(session):
    events = json.loads(Path(session.end_profiling()).read_text(encoding='utf-8'))
    counts = Counter(e['args']['provider'] for e in events if e.get('args', {}).get('provider'))
    if not counts['DmlExecutionProvider']:
        raise RuntimeError('No GPU inference events')
    return dict(counts)


def recognizer(root, profile, max_width=1536):
    import cv2
    import numpy as np
    import yaml

    for name, sha in FILES.items():
        if hashlib.sha256((root / name).read_bytes()).hexdigest() != sha:
            raise RuntimeError('Model checksum mismatch: ' + name)
    session, metadata = dml_session(root / 'inference.onnx', profile)
    config = yaml.safe_load((root / 'inference.yml').read_text(encoding='utf-8'))
    chars = [''] + config['PostProcess']['character_dict'] + [' ']
    metadata['model'] = MODEL
    x = np.zeros((1, 3, 48, max_width), np.float32)

    def predict(row):
        width = min(x.shape[3], max(1, round(row.shape[1] * 48 / len(row))))
        image = cv2.resize(row, (width, 48), interpolation=cv2.INTER_CUBIC)
        x.fill(0)
        x[0, :, :, :width] = image.transpose(2, 0, 1) / 127.5 - 1
        probs = session.run(None, {'x': x})[0][0]
        if 'first_pass_nodes' not in metadata:
            metadata['first_pass_nodes'] = gpu_nodes(session)
            workflow.emit('ocr_ready', **metadata)
        ids = probs.argmax(1)
        keep = (ids != 0) & np.r_[True, ids[1:] != ids[:-1]]
        if not keep.any():
            return '', 0.
        return ''.join(chars[i] for i in ids[keep]).strip(), float(probs.max(1)[keep].mean())
    return predict, metadata


def read_line(frame, band, predict, cards):
    import cv2
    import numpy as np
    top, bottom = (round(y * len(frame)) for y in band)
    if bottom - top < 4:
        raise RuntimeError('Subtitle band too short')
    row = cv2.resize(frame[top:bottom], (640, 20), interpolation=cv2.INTER_AREA)
    if cards:
        # Some bilingual videos replace the subtitle with a cream quotation panel.
        footer = cv2.resize(frame[round(len(frame)*.8):], (640, 72))
        strip = footer[1:4].min(2).min(0)
        if strip[205:435].min() > 195 and footer[34:38, 235:405].mean() > 200:
            left = np.flatnonzero(strip[:320] < 190)
            half = 320 - (left[-1] if len(left) else 0)
            if 115 < half < 290:
                quote, score = predict(footer[2:24, 320-half:320+half])
                sub = footer[38:52]
                ink = np.flatnonzero(sub[:, 320-half+8:320+half-8].mean(2).min(0) < 150)
                byline = ''
                if len(ink):
                    x = 320-half+8
                    byline, quality = predict(sub[:, x+ink[0]-4:x+ink[-1]+5])
                    score = min(score, max(.66, quality))
                if len(quote) > 5:
                    return quote + ('（' + byline + '）' if byline else ''), score, None
    low = row.min(2)
    contrast = low - cv2.erode(low, np.ones((5, 5), np.uint8))
    mask = (low > 185) & (contrast > 42)
    cols = np.flatnonzero(mask.any(0))
    if len(cols) < 8:
        return '', 0., None
    # A solid blank gap separates centered subtitles from labels near the edges.
    runs = np.split(cols, np.flatnonzero(np.diff(cols) > 27) + 1)
    for run in runs:
        if run[0] < 320 < run[-1] and len(run) >= 12:
            half = min(320, min(320 - run[0], run[-1] - 320) + 5)
            if half > 10:
                text, score = predict(row[:, 320-half:320+half])
                if score < .91 or half < 50:
                    broad = np.flatnonzero(low.max(0) > 198)
                    if len(broad):
                        alt, prob = predict(row[:, max(0, broad[0]-4):broad[-1]+5])
                        if prob > score or (len(alt) > len(text) + 3 and prob > .85):
                            text, score = alt, prob
                return text, score, mask
    return '', 0., None


def scan(path, args, scratch, expected=None, runner=None):
    import cv2
    import map_ocr
    predict, meta = recognizer(args.models, scratch / 'profile')
    if args.map_labels:
        add_labels, finish_labels = map_ocr.scanner(args.models, scratch)
        next_label = 0
    cap = cv2.VideoCapture(str(path))
    samples = []
    step = 1 / args.fps
    try:
        if not cap.isOpened():
            raise RuntimeError('Cannot open video')
        fps = cap.get(cv2.CAP_PROP_FPS)
        if not math.isfinite(fps) or fps <= 0:
            raise RuntimeError('Invalid frame rate')
        duration = cap.get(cv2.CAP_PROP_FRAME_COUNT) / fps
        if expected and abs(duration - expected) > 1:
            raise RuntimeError('Video duration differs from player duration')
        index = 0
        while cap.grab():
            t = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000
            if not math.isfinite(t) or t < 0:
                raise RuntimeError('Invalid frame timestamp')
            if t + .0001 >= index * step:
                if runner:
                    runner.check_cancel()
                ok, frame = cap.retrieve()
                if not ok:
                    raise RuntimeError('Video decode failure')
                samples.append((t, *read_line(frame, args.band, predict, args.cards)))
                if args.map_labels and t + .0001 >= next_label * args.map_interval:
                    add_labels(t, frame)
                    next_label = math.floor((t + .0001) / args.map_interval) + 1
                index = math.floor((t + .0001) / step) + 1
                if len(samples) % 300 == 0:
                    workflow.emit('ocr_progress', seconds=round(t, 2))
        if not samples or abs(samples[-1][0] - duration) > step + .25:
            raise RuntimeError('Incomplete video timeline')
    finally:
        cap.release()
    cues = merge(samples, step, duration)
    if not cues:
        raise RuntimeError('No Chinese captions recognized. Check --band.')
    gaps = [[round(a, 3), round(b, 3)] for a, b in zip([0]+[c['end'] for c in cues],
            [c['start'] for c in cues]+[duration]) if b-a >= 1]
    if args.map_labels:
        meta['map'] = finish_labels(args.map_interval, duration)
    return dict(**meta, duration=duration, fps=args.fps, band=args.band, cards=args.cards, frames=len(samples),
                gaps=gaps, cues=cues)


def publish(report, output, title, source=None):
    output.mkdir(parents=True, exist_ok=True)
    cues = report['cues']
    texts = {'txt': ''.join(c['text'] + '\n' for c in cues),
             'srt': ''.join(f"{i}\n{timestamp(c['start'])} --> {timestamp(c['end'])}\n{c['text']}\n\n"
                            for i, c in enumerate(cues, 1)),
             'json': json.dumps(report, ensure_ascii=False, indent=2)}
    base = workflow.title_filename(title)[:-4]
    if 'map' in report:
        from map_ocr import render_index
        texts['html'] = render_index(source, report, title)
    with tempfile.TemporaryDirectory(dir=output) as tmp:
        created = []
        try:
            for ext, body in texts.items():
                target = output / (base + '.' + ext)
                staged = Path(tmp) / ext
                staged.write_text(body, encoding='utf-8')
                target.hardlink_to(staged)
                created.append(target)
        except BaseException:
            for target in created:
                target.unlink(missing_ok=True)
            raise
    labels = report.get('map', {}).get('labels', [])
    workflow.emit('ocr_complete', files=list(map(str, created)), cues=len(cues),
                  map_labels=len(labels), map_review=sum(c['review'] for c in labels),
                  review=sum(c['review'] for c in cues), gaps=report['gaps'])


def extract(args, settings, scratch, runner):
    source = Path(args.source)
    duration = None
    title = args.title or source.stem
    if workflow.bili_page(args.source):
        workflow.validate_url(args.source)
        source = scratch / 'video.m4s'
        script = Path(__file__).with_name('playback_audio.mjs')
        result = json.loads(runner.run(['node', str(script), str(settings.cat), args.source,
                                        'auto-video', str(source)], scratch / 'playback.log', 3600))
        if source.stat().st_size != result['bytes']:
            raise RuntimeError('Incomplete video data')
        duration = result['duration']
    elif not source.is_file():
        raise workflow.WorkflowError('Expected a local video or public Bilibili video URL')
    settings.home.mkdir(parents=True, exist_ok=True)
    with workflow.runtime_gpu_lock(settings, runner):
        report = scan(source, args, scratch, duration, runner)
    return report, source, title


def review_pipeline(job, args, runner):
    from ocr_review import prepare
    job.update(mode='ocr', state='scanning')
    report, source, title = extract(args, job.settings, job.path, runner)
    return prepare(job, args, runner, report, source, title, publish)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source')
    parser.add_argument('--models', type=Path, default=Path(sys.prefix))
    parser.add_argument('--fps', type=float, default=4)
    parser.add_argument('--band', type=float, nargs=2, default=[302/360, 322/360])
    parser.add_argument('--title')
    parser.add_argument('--map-labels', action='store_true', help='Detect map labels and top-left calendar')
    parser.add_argument('--map-interval', type=float, default=.5, help='Seconds between map samples')
    parser.add_argument('--cards', action='store_true', help='Include light quotation panels in the lower fifth')
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--ocr-only', action='store_true', help='Skip Qwen and Luna, publish raw OCR')
    parser.add_argument('--glossary', default='')
    parser.add_argument('--review-timeout', type=float, default=3600)
    args = parser.parse_args()
    if not (0 < args.fps <= 30 and 0 <= args.band[0] < args.band[1] <= 1):
        parser.error('Use 0 < fps <= 30 and 0 <= top < bottom <= 1')
    settings = workflow.Settings()
    if args.map_labels and not 1 / args.fps <= args.map_interval <= 30:
        parser.error('Use 1/fps <= map-interval <= 30')
    if not math.isfinite(args.review_timeout) or args.review_timeout <= 0:
        parser.error('Review timeout must be positive')
    if not args.ocr_only:
        return workflow.execute(args, settings, ocr_pipeline=review_pipeline)
    output = args.output_dir or settings.home / 'outputs' / time.strftime('ocr-%Y%m%d-%H%M%S')
    with tempfile.TemporaryDirectory(prefix='video-ocr-') as tmp, workflow.ProcessRunner() as runner:
        report, source, title = extract(args, settings, Path(tmp), runner)
        report['review_pipeline'] = {'mode': 'ocr-only'}
        publish(report, output, title, source)


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (workflow.WorkflowError, OSError, ValueError, KeyError) as exc:
        workflow.emit('error', detail=workflow.safe_error(str(exc)))
        raise SystemExit(1) from None
