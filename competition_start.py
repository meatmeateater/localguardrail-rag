"""Prepare the two independent Windows demonstration entry points."""

import argparse
from contextlib import contextmanager
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import platform
import shutil
import struct
import subprocess
import sys
import venv

from local_assets import import_assets, require_assets


ROOT = Path(__file__).resolve().parent
RAG = ROOT / 'rag'
MODEL = 'qwen3:4b'


def public_environment():
    env = {
        k: v for k, v in os.environ.items()
        if not k.upper().endswith(('_API_KEY', '_ACCESS_TOKEN'))
    }
    env.update(PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1',
               OLLAMA_HOST='127.0.0.1:11434')
    env.setdefault('OMP_NUM_THREADS', '4')
    env.setdefault('MKL_NUM_THREADS', '4')
    return env


def run(args, *, cwd=ROOT):
    subprocess.run([str(arg) for arg in args], cwd=cwd, env=public_environment(), check=True)


@contextmanager
def setup_lock(mode):
    import msvcrt

    with (ROOT / f'.setup-{mode}.lock').open('a+b') as stream:
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError('同一個展示環境正在準備，請使用已開啟的視窗。') from exc
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def prepare(mode):
    requirements = ROOT / f'requirements-{mode}-windows.txt'
    dependency_files = [requirements]
    if mode == 'rag':
        dependency_files.extend(RAG / 'app' / name for name in
                                ('requirements-retrieval.txt', 'requirements.txt'))
    fingerprint = hashlib.sha256(
        b'\n'.join(p.read_bytes() for p in dependency_files)
        + f'\n{sys.version}\n{sys.executable}'.encode()
    ).hexdigest()
    venv_dir = ROOT / f'.venv-{mode}'
    python = venv_dir / 'Scripts' / 'python.exe'
    marker = venv_dir / 'competition-environment.sha256'
    with setup_lock(mode):
        if python.is_file() and marker.is_file() and marker.read_text().strip() == fingerprint:
            return python
        print('首次啟動正在準備 Python 套件，請保持網路連線。', flush=True)
        if not python.is_file():
            venv.EnvBuilder(with_pip=True).create(venv_dir)
        run([python, '-m', 'pip', '--isolated', 'install', '--disable-pip-version-check',
             '--only-binary=:all:', '--no-cache-dir', '--index-url', 'https://pypi.org/simple',
             '-r', requirements])
        run([python, '-m', 'pip', 'check'])
        marker.write_text(fingerprint + '\n', encoding='ascii')
    return python


def available_models():
    connection = HTTPConnection('127.0.0.1', 11434, timeout=4)
    try:
        connection.request('GET', '/api/tags')
        reply = connection.getresponse()
        if reply.status != 200:
            raise RuntimeError('本機 Ollama 模型清單無法讀取。請確認 Ollama 正在執行。')
        record = json.load(reply)
        return {item['name'] for item in record['models']}
    except OSError as exc:
        raise RuntimeError('請先安裝並開啟 Ollama for Windows，再執行此入口。') from exc
    finally:
        connection.close()


def prepare_qwen():
    if MODEL in available_models():
        return
    path = shutil.which('ollama.exe')
    if path is None:
        path = Path(os.environ.get('LOCALAPPDATA', '')) / 'Programs' / 'Ollama' / 'ollama.exe'
        if not path.is_file():
            raise RuntimeError(f'請在 Ollama 安裝 {MODEL}，然後再執行此入口。')
    print(f'首次使用正在從 Ollama 下載 {MODEL}。', flush=True)
    run([path, 'pull', MODEL])
    if MODEL not in available_models():
        raise RuntimeError(f'找不到 {MODEL}。請確認 Ollama 的模型下載結果。')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=('rag', 'ollama'))
    parser.add_argument('--prepare-only', action='store_true')
    parser.add_argument('--assets-from', type=Path, help='Import pinned RAG assets from the original project ZIP.')
    parser.add_argument('--port', type=int, default=8912)
    parser.add_argument('--worker-port', type=int, default=8913)
    parser.add_argument('--document', type=Path)
    parser.add_argument('--task', default='摘要文件中的庫存盤點流程。')
    args = parser.parse_args()
    if (sys.platform != 'win32' or sys.version_info[:2] != (3, 11)
            or struct.calcsize('P') != 8 or platform.machine().lower() not in {'amd64', 'x86_64'}):
        raise RuntimeError('請用 Windows x64 的 Python 3.11 執行本套件。')
    if args.assets_from:
        if args.mode != 'rag' or args.prepare_only:
            parser.error('--assets-from is a standalone RAG setup action.')
        with setup_lock('rag'):
            import_assets(args.assets_from)
        return
    if args.mode == 'rag' and not args.prepare_only:
        require_assets()
    python = prepare(args.mode)
    if args.prepare_only:
        return
    if args.mode == 'rag':
        run([python, '-B', RAG / 'app' / 'scripts' / 'start_graduation.py',
             '--port', args.port, '--worker-port', args.worker_port], cwd=RAG / 'app')
        return
    prepare_qwen()
    sample = ['--file', args.document.resolve()] if args.document else [
        '--text', '操作人員先盤點現有存貨，記錄差異後送主管核對。'
    ]
    run([python, '-B', ROOT / 'tools' / 'check_document_llm.py',
         '--model', MODEL, '--task', args.task, *sample])


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        print(f'啟動中止。{exc}', file=sys.stderr)
        raise SystemExit(1)
