"""Pinned public ONNX data only. Never downloads at import or runtime inference."""
import hashlib
from pathlib import Path

MODEL_ID = "Xenova/multilingual-e5-small"
REVISION = "761b726dd34fb83930e26aab4e9ac3899aa1fa78"
FILES = {
    "onnx/model_quantized.onnx": (118308185, "f80102d3f2a1229f387d3c81909990d8945513e347b0eab049f7de3c6f98c193"),
    "tokenizer.json": (17082730, "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39"),
}
DEFAULT_DIRECTORY = Path(__file__).resolve().parents[1] / "runtime/models/e5-small-761b726"


def verify_assets(directory=DEFAULT_DIRECTORY):
    directory = Path(directory)
    for name, (size, expected) in FILES.items():
        path = directory / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size != size:
            raise ValueError("embedding_asset_missing_or_changed")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest() != expected:
            raise ValueError("embedding_asset_missing_or_changed")
    return directory
