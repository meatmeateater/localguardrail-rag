"""Private child entrypoint; package is verified by the shared frozen worker."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
from threading import Thread

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.update(HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1', PYTHONDONTWRITEBYTECODE='1',
                  HF_HUB_DISABLE_TELEMETRY='1', TOKENIZERS_PARALLELISM='false')


def watch_windows_owner(owner_pid):
    """Keep the private worker alive only while its web server process exists."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL

    synchronize, infinite = 0x00100000, 0xFFFFFFFF
    handle = kernel.OpenProcess(synchronize, False, owner_pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())

    def exit_on_owner_stop():
        owner_exited = kernel.WaitForSingleObject(handle, infinite) == 0
        kernel.CloseHandle(handle)
        os._exit(0 if owner_exited else 1)

    Thread(target=exit_on_owner_stop, name='worker-owner-watch', daemon=True).start()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--package', type=Path, required=True)
    parser.add_argument('--token-file', type=Path, required=True)
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--device', choices=('cuda', 'cpu'), default='cuda')
    parser.add_argument('--owner-pid', type=int)
    args = parser.parse_args()
    if os.name == 'nt' and args.owner_pid is not None:
        watch_windows_owner(args.owner_pid)
    from secure_it.p8_worker import serve
    asyncio.run(serve(args.package, token=json.loads(args.token_file.read_text())['token'], port=args.port,
                      device=args.device, max_sequence_tokens=2048))
