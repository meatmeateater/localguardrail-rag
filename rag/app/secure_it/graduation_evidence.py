"""Load the official document snapshot and the two live demonstration inputs."""

import hashlib
import json
from pathlib import Path


class GraduationEvidence:
    def __init__(self, directory: Path):
        self.data = {}
        expected = json.loads((directory / 'manifest.json').read_text(encoding='utf-8'))
        for name in ('sources.json', 'examples.json'):
            raw = (directory / name).read_bytes()
            if hashlib.sha256(raw).hexdigest() != expected[name]:
                raise ValueError(f'demo_asset_changed:{name}')
            self.data[name] = json.loads(raw)
        cases = self.data.pop('examples.json')
        self.data['rag_sources'] = self.data.pop('sources.json')
        self.cases = {case['id']: case for case in cases}

    def overview(self):
        return {'document_model': 'LocalGuardrail V2'}

    def catalog(self):
        return [{key: case[key] for key in ('id', 'question_id', 'task', 'reference_label', 'display_name')}
                for case in self.cases.values()]

    def case(self, case_id):
        return self.cases[case_id]
