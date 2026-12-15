"""Materializa o corpus sintético sem embutir o gabarito nos DOCX."""

import argparse
import json
from pathlib import Path
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

_CASES = (
    Path(__file__).resolve().parents[1]
    / 'tests/fixtures/review_evaluation/cases.json'
)
_CONTENT_TYPES = (
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/'
    'vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" ContentType="application/'
    'vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    '</Types>'
)
_RELATIONSHIPS = (
    '<Relationships xmlns="http://schemas.openxmlformats.org/'
    'package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
    'officeDocument/2006/relationships/officeDocument"'
    ' Target="word/document.xml"/>'
    '</Relationships>'
)


def _expand(entries: list[dict], padding: dict) -> tuple[list[str], dict]:
    paragraphs = []
    unit_paragraphs = {}
    ordinal = padding['ordinal_start']
    bodies = padding['bodies']
    for entry in entries:
        if entry.get('kind') == 'padding':
            for _ in range(entry['count']):
                paragraphs.append(
                    padding['format'].format(
                        suffix=entry['suffix'],
                        ordinal=str(ordinal).zfill(padding['ordinal_width']),
                        body=bodies[(ordinal - 1) % len(bodies)],
                    )
                )
                ordinal += 1
        else:
            paragraphs.append(entry['text'])
            unit_paragraphs[entry['id']] = len(paragraphs)
    return paragraphs, unit_paragraphs


def _write_docx(path: Path, paragraphs: list[str]) -> None:
    body = ''.join(
        f'<w:p><w:r><w:t xml:space="preserve">{escape(text)}</w:t></w:r></w:p>'
        for text in paragraphs
    )
    document = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/'
        f'wordprocessingml/2006/main"><w:body>{body}</w:body></w:document>'
    )
    parts = {
        '[Content_Types].xml': _CONTENT_TYPES,
        '_rels/.rels': _RELATIONSHIPS,
        'word/document.xml': document,
    }
    with ZipFile(path, 'x') as archive:
        for name, content in parts.items():
            archive.writestr(
                ZipInfo(name), content, compress_type=ZIP_DEFLATED
            )


def _write_case(
    directory: Path, case: dict, case_input: dict, manifest: dict
) -> None:
    directory.mkdir()
    documents = []
    for document in case_input['documents']:
        paragraphs, units = _expand(document['entries'], manifest['padding'])
        filename = f'{document["id"]}.docx'
        _write_docx(directory / filename, paragraphs)
        documents.append({
            'id': document['id'],
            'role': document['role'],
            'path': filename,
            'unit_paragraphs': units,
        })
    run_input = {
        'schema_version': manifest['schema_version'],
        'case_id': case['id'],
        'as_of': manifest['as_of'],
        'run': case['run'],
        'documents': documents,
        'rules': case_input['rules'],
        'sources': case_input['sources'],
    }
    (directory / 'input.json').write_text(
        json.dumps(run_input, ensure_ascii=False, indent=2) + '\n',
        encoding='utf-8',
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path, help='Caminho do diretório novo')
    args = parser.parse_args()

    fixture = json.loads(_CASES.read_text(encoding='utf-8'))
    cases = {case['id']: case for case in fixture['cases']}
    args.output.mkdir(parents=True)
    for case_id, case in cases.items():
        if base_id := case.get('inherits_input_from'):
            case_input = {**cases[base_id]['input'], **case['input_overrides']}
        else:
            case_input = case['input']
        _write_case(args.output / case_id, case, case_input, fixture)


if __name__ == '__main__':
    main()
