"""Map annotations, independent of the caption timeline."""
import hashlib
import re

DETECTOR = 'PP-OCRv5_mobile_det'
DET_SHA = 'a431985659dc921974177a95adcfbb90fd9e51989a5e04d70d0b75f597b6e61d'
DET_URL = ('https://huggingface.co/PaddlePaddle/PP-OCRv5_mobile_det_onnx/'
           'resolve/e6f4fa85f00e168c862bc462aebca69eef9b3d3d/inference.onnx')


def detector(root, profile):
    import cv2
    import numpy as np
    from video_ocr import dml_session, gpu_nodes

    model = root / 'det.onnx'
    if hashlib.sha256(model.read_bytes()).hexdigest() != DET_SHA:
        raise RuntimeError('Invalid PP-OCRv5 detector')
    session, meta = dml_session(model, profile)
    meta['model'] = DETECTOR
    mean = np.array([.485, .456, .406], np.float32)
    std = np.array([.229, .224, .225], np.float32)

    def detect(frame):
        image = cv2.resize(frame, (1280, 736), interpolation=cv2.INTER_CUBIC)
        x = (image.astype(np.float32) / 255 - mean) / std
        heat = session.run(None, {session.get_inputs()[0].name: x.transpose(2, 0, 1)[None]})[0][0, 0]
        if 'first_pass_nodes' not in meta:
            meta['first_pass_nodes'] = gpu_nodes(session)
        contours, _ = cv2.findContours((heat > .3).astype('uint8'), cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        for c in contours:
            x, y, w, h = cv2.boundingRect(c)
            if h < 5 or w < 10 or w < h or w > 520 or h > 70:
                continue
            if (x < 180 and y < 210) or (x > 1020 and y < 80) or y > 609:
                continue
            if heat[y:y+h, x:x+w].mean() < .42:
                continue
            pad = round(.65 * h)
            left, right = max(0, x-pad), min(1280, x+w+pad)
            top, bottom = max(0, y-pad), min(736, y+h+pad)
            yield (left, top, right, bottom), image[top:bottom, left:right]
    return detect, meta


def calendar(frame, read):
    """Read the red year header, one/two date lines and optional clock at 640x360."""
    header = frame[18:32, 23:90]
    if header[:, :, 0].mean() > 105 or header[:, :, 2].mean() - header[:, :, 0].mean() < 38:
        return
    year, score = read(frame[19:32, 36:76])
    if not re.fullmatch(r'(?:19|20)\d{2}', year):
        return
    if frame[34:40, 24:87].mean() < 175:
        if score > .93:
            return year + '年', score
        return
    ink = frame[34:64, 23:90].mean(2).min(1) < 130
    if ink[9:12].any() and not ink[18] and ink[26:29].any():
        start, a = read(frame[40:53, 22:91])
        wide = (frame[54:62, 24:38].mean(2) < 140).any()
        end, b = read(frame[51:64, 29:84] if wide else frame[51:64, 38:74])
        date, prob = start.rstrip('一-—–') + '—' + end, min(a, b)
    else:
        date, prob = read(frame[43:62, 22:91])
        if re.match('[春夏秋冬]', date):
            date, prob = read(frame[39:63, 41:72])
    date = re.sub(r'(?<=[日月\d])[-一–~](?=\d)', '—', date.replace(' ', ''))
    clock = ''
    if frame[84:99, 37:75].mean() > 152:
        value, _ = read(frame[83:101, 33:79])
        if re.fullmatch(r'\d{1,2}[:：]\d{2}|黄昏|夜|凌晨|清晨|正午|傍晚|深夜|上午|下午|中午', value):
            clock = value
    if date and re.search('[月日春夏秋冬]', date):
        return year + '年' + date + (' ' + clock if clock else ''), min(score, prob)


def kind(text):
    if re.search('战役|阻击战|战斗$|反击战|保卫战|登陆$', text):
        return '战役'
    if re.search('军|师|团|旅|营|[0-9一二三四五六七八九十]连|连长|部队|司令|舰队|纵队|总队|阵地|特遣队', text):
        return '部队'
    return '地名及其他'


def collect(frame, detect, read):
    import cv2
    frame = cv2.resize(frame, (640, 360), interpolation=cv2.INTER_AREA)
    result = []
    date = calendar(frame, read)
    if date:
        result.append(('日期', *date, [20, 17, 93, 102]))
    for (x, y, right, bottom), crop in detect(frame):
        text, score = read(crop)
        text = text.strip(' -·。●◆，：:丨,|')
        if (score < .68 or len(re.findall(r'[\u3400-\u9fff]', text)) < 2
                or re.search('[A-Za-z]{3}', text) or len(text) > 25):
            continue
        box = [round(x/2), round(y*360/736), round(right/2), round(bottom*360/736)]
        result.append((kind(text), text, score, box))
    return result


def intervals(frames, step, duration):
    """Keep exact spellings, leave simultaneous labels separate and split long absences."""
    latest, records = {}, []
    for t, labels in frames:
        seen = set()
        for category, text, score, box in sorted(labels, key=lambda item: -item[2]):
            key = category, text
            if key in seen:
                continue
            seen.add(key)
            item = latest.get(key)
            if item is None or t - item['last'] > step * (1.1 if category == '日期' else 2.1):
                item = dict(category=category, text=text, start=round(t, 3), samples=0, score=-1)
                latest[key] = item
                records.append(item)
            item['last'] = t
            item['samples'] += 1
            if score > item['score']:
                item.update(score=score, box=box, sample=round(t, 3))
    for item in records:
        item['end'] = round(min(duration, item.pop('last') + step), 3)
        item['score'] = round(item['score'], 4)
        item['review'] = item['samples'] < 2 or item['score'] < .92
    return records


def scanner(root, scratch):
    from video_ocr import recognizer
    detect, det_info = detector(root, scratch / 'det')
    read, rec_info = recognizer(root, scratch / 'labels', 512)
    frames = []

    def add(t, frame):
        frames.append((t, collect(frame, detect, read)))

    def finish(step, duration):
        return dict(detector=det_info, recognizer=rec_info, frames=len(frames), coordinates=[640, 360],
                    interval=step, labels=intervals(frames, step, duration))
    return add, finish


def thumbnails(source, labels):
    """One linear pass. Keep only the best local crop per interval in the offline page."""
    import base64
    import cv2
    from collections import defaultdict
    pending = defaultdict(list)
    for i, row in enumerate(labels):
        pending[round(row['sample'] * 1000)].append(i)
    images = [''] * len(labels)
    cap = cv2.VideoCapture(str(source))
    try:
        while pending and cap.grab():
            ids = pending.pop(round(cap.get(cv2.CAP_PROP_POS_MSEC)), [])
            if not ids:
                continue
            ok, frame = cap.retrieve()
            if not ok:
                raise RuntimeError('Cannot retrieve label evidence')
            frame = cv2.resize(frame, (640, 360), interpolation=cv2.INTER_AREA)
            for i in ids:
                x, y, right, bottom = labels[i]['box']
                crop = frame[max(0, y-6):bottom+7, max(0, x-12):right+12]
                images[i] = base64.b64encode(cv2.imencode('.png', crop)[1]).decode('ascii')
    finally:
        cap.release()
    if pending:
        raise RuntimeError('Frame timestamps do not match label samples')
    return images


def render_index(source, report, title):
    import json
    from pathlib import Path
    payload = dict(title=title, cues=report['cues'], labels=report['map']['labels'],
                   duration=report['duration'], interval=report['map']['interval'])
    payload['images'] = thumbnails(source, payload['labels'])
    data = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).replace('<', r'\u003c')
    return Path(__file__).with_name('map_index.html').read_text(encoding='utf-8').replace('__DATA__', data)
