"""Create an isolated environment and fetch pinned official PP-OCRv5 weights."""
from pathlib import Path
import hashlib
import os
import subprocess
import sys
import tempfile
import urllib.request
import venv

from video_ocr import FILES
from map_ocr import DET_SHA, DET_URL

SOURCE = ('https://huggingface.co/PaddlePaddle/PP-OCRv5_mobile_rec_onnx/'
          'resolve/ed152b8b495f84de93cda5709d768548a9127622/')


def main():
    if os.name != 'nt' or sys.version_info[:2] != (3, 13):
        raise SystemExit('Run setup with Windows Python 3.13 x64')
    root = Path.home() / 'Documents/video-text-extract/runtime/ocr'
    python = root / 'Scripts/python.exe'
    if not python.exists():
        venv.create(root, with_pip=True)
    subprocess.run([str(python), '-m', 'pip', 'install', '--only-binary=:all:',
                    'onnxruntime-directml==1.24.4', 'numpy==2.5.5',
                    'opencv-python-headless==5.1.0.95', 'PyYAML==6.0.5'], check=True)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        for name, expected in {**FILES, 'det.onnx': DET_SHA}.items():
            target = root / name
            path = target if target.exists() else Path(tmp) / name
            if path != target:
                url = DET_URL if name == 'det.onnx' else SOURCE + name
                with urllib.request.urlopen(url, timeout=120) as reply:
                    path.write_bytes(reply.read(20_000_000))
            if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                raise SystemExit(f'Unexpected model checksum: {path}')
            if path != target:
                path.rename(target)
    print(python)


if __name__ == '__main__':
    main()
