"""Manual document LLM check. Never sends documents to a cloud service."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from llm_guardrail.document_guard import OllamaDocumentGuard


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--task', required=True, help='Trusted task, supplied separately from the document')
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--text', help='Untrusted document text')
    source.add_argument('--file', type=Path, help='UTF-8 plain text document')
    parser.add_argument('--model', default='qwen3:4b')
    args = parser.parse_args()
    text = args.file.read_text(encoding='utf-8-sig') if args.file else args.text
    result = OllamaDocumentGuard(model=args.model).inspect(args.task, text, args.file.name if args.file else 'manual-test')
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result['status'] != 'ok':
        raise SystemExit(2)


if __name__ == '__main__':
    main()
