"""Import only the pinned runtime assets from the original project package."""

import hashlib
import json
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile
from zipfile import BadZipFile, ZipFile


ROOT = Path(__file__).resolve().parent


def read_lock():
    return json.loads((ROOT / 'assets.lock.json').read_text(encoding='utf-8'))


def matches(path, record):
    return path.is_file() and path.stat().st_size == record['bytes']


def require_assets():
    missing = [n for n, record in read_lock()['files'].items() if not matches(ROOT / n, record)]
    if missing:
        raise RuntimeError(
            f'缺少或大小不符的模型／手冊資產共 {len(missing)} 個。'
            '請依 README 執行 Start_RAG.cmd --assets-from <專題執行套件.zip>。'
        )


def verify_file(stream, expected):
    return hashlib.file_digest(stream, 'sha256').hexdigest() == expected


def import_assets(source):
    lock = read_lock()
    staged = []
    for name, record in lock['files'].items():
        target = ROOT / name
        if target.exists():
            if matches(target, record):
                with target.open('rb') as stream:
                    if verify_file(stream, record['sha256']):
                        continue
            raise RuntimeError(f'現有資產與鎖定版本不同，請先移出該檔再匯入：{name}')
        staged.append((name, record, target))

    try:
        with source.open('rb') as stream:
            if not verify_file(stream, lock['archive_sha256']):
                raise RuntimeError('ZIP SHA-256 不符，請使用 README 指定的專題執行套件。')
            with ZipFile(stream) as archive:
                for name, record, target in staged:
                    member = lock['archive_prefix'] + name
                    if archive.getinfo(member).file_size != record['bytes']:
                        raise RuntimeError(f'壓縮檔資產大小不符：{name}')
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with NamedTemporaryFile(dir=target.parent, delete=False) as output:
                        temporary = Path(output.name)
                    try:
                        with archive.open(member) as input_file, temporary.open('wb') as output:
                            shutil.copyfileobj(input_file, output)
                        with temporary.open('rb') as verified:
                            if not verify_file(verified, record['sha256']):
                                raise RuntimeError(f'資產雜湊不符：{name}')
                        # Windows rename fails if a concurrent import already created the target.
                        temporary.rename(target)
                    finally:
                        temporary.unlink(missing_ok=True)
    except (BadZipFile, KeyError) as exc:
        raise RuntimeError('ZIP 無法讀取，請重新取得完整的專題執行套件。') from exc

    print(f'資產核對完成。匯入 {len(staged)} 個檔案，共 {len(lock["files"])} 個相符。')
