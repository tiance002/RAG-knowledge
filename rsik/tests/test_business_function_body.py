from hashlib import sha256
import ast
from pathlib import Path

import pytest

from rsik.business_code_patch import RETRIEVAL_PATH, prepare_business_patch, stage_business_patch

BODY = 'if not text1 or not text2:\n    return 0.0\nif text1 == text2:\n    return 1.0\nreturn 0.0'
PREFIX = '# 中文前缀\r\nFLAG = 7\r\n\r\ndef same_source_duplicate_score(text1: str, text2: str) -> float:\r\n    """原始文档保留。"""\r\n    # leading comment retained\r\n'.encode()
OLD = b'    return 0.5'
SUFFIX = b'  # trailing retained\r\n\r\ndef other():\r\n    return FLAG\r\n'
PARENT = PREFIX + OLD + SUFFIX


def proposal(parent=PARENT, body=BODY):
    return {'component': 'retrieval_dedup', 'path': RETRIEVAL_PATH.as_posix(),
            'parent_sha256': sha256(parent).hexdigest(), 'body': body}


def test_multistatement_body_preserves_surrounding_bytes_and_signature():
    prepared = prepare_business_patch(PARENT, proposal())
    assert prepared.source.startswith(PREFIX)
    assert prepared.source.endswith(SUFFIX)
    assert prepared.source.count(b'\n') == prepared.source.count(b'\r\n')
    namespace = {}
    exec(prepared.source, namespace)
    function = namespace['same_source_duplicate_score']
    assert [function('', ''), function('a', ''), function('a', 'a'), function('a', 'b')] == [0, 0, 1, 0]
    assert function.__doc__ == '原始文档保留。'
    assert namespace['other']() == 7
    assert prepared.function == 'same_source_duplicate_score'
    assert prepared.candidate_sha256 == sha256(prepared.source).hexdigest()
    with pytest.raises(ValueError, match='NO_BUSINESS_POLICY_CHANGE'):
        prepare_business_patch(prepared.source, proposal(prepared.source))


@pytest.mark.parametrize('body', [
    '', '  ', '# no statements', 'pass', 'return', 'return True', 'return -0.1', 'return 1.1',
    'return 1e999', 'return text1', 'return float(0)', 'return text1.value',
    'import os\nreturn 0.0', 'global text1\nreturn 0.0', 'text1 = "changed"\nreturn 0.0',
    'while True:\n    return 0.0', 'if text1:\n    return 0.0',
    'if len(text1):\n    return 0.0\nreturn 1.0',
    'if text1.__class__:\n    return 0.0\nreturn 1.0',
    'if text1 == 1:\n    return 0.0\nreturn 1.0',
    'return 0.0\nraise Exception()', 'def injected():\n    pass\nreturn 0.0',
    'try:\n    return 0.0\nfinally:\n    print(1)',
])
def test_reject_unsafe_nonexhaustive_or_empty_body(body):
    with pytest.raises(ValueError):
        prepare_business_patch(PARENT, proposal(body=body))


@pytest.mark.parametrize('change', [
    {'component': 'rerank'}, {'path': '../retrieval.py'}, {'path': 'backend/app/services/chat.py'},
    {'parent_sha256': '0' * 64}, {'expression': 'list(range(size))'}, {'extra': 1},
])
def test_body_envelope_is_exact_and_parent_bound(change):
    with pytest.raises(ValueError):
        prepare_business_patch(PARENT, {**proposal(), **change})


@pytest.mark.parametrize('parent', [
    PARENT.replace(b'text1: str', b'text1'),
    PARENT.replace(b'-> float', b'-> int'),
    PARENT.replace(b' -> float', b''),
    PARENT.replace(b'def same_source_duplicate_score', b'async def same_source_duplicate_score'),
    PARENT.replace(b'def same_source_duplicate_score', b'@decorator\r\ndef same_source_duplicate_score'),
    PARENT + b'\r\ndef same_source_duplicate_score(text1: str, text2: str) -> float:\r\n    return 0.0\r\n',
    PARENT.replace(b'text2: str', b'text2: str = ""'),
    b'',
])
def test_frozen_signature_and_unique_declaration(parent):
    with pytest.raises(ValueError):
        prepare_business_patch(parent, proposal(parent))


def test_nested_if_else_and_string_comparison():
    body = 'if text1 != "":\n    if text2:\n        return 0.25\n    else:\n        return 0.5\nelse:\n    return 0.0'
    result = prepare_business_patch(PARENT, proposal(body=body))
    namespace = {}
    exec(result.source, namespace)
    assert namespace['same_source_duplicate_score']('a', 'b') == 0.25


def test_stage_registered_retrieval_only_without_policy_file(tmp_path):
    parent = tmp_path / 'parent'
    source = parent / RETRIEVAL_PATH
    source.parent.mkdir(parents=True)
    source.write_bytes(PARENT)
    other = source.with_name('other.py')
    other.write_bytes(b'# keep\n')
    child = tmp_path / 'child'
    manifest = stage_business_patch(parent, child, proposal())
    assert source.read_bytes() == PARENT
    assert (child / RETRIEVAL_PATH).read_bytes() != PARENT
    assert (child / other.relative_to(parent)).read_bytes() == other.read_bytes()
    assert [name for name in manifest['parent_files']
            if manifest['parent_files'][name] != manifest['candidate_files'][name]] == [RETRIEVAL_PATH.as_posix()]
    assert (child / 'rsi-business-patch.json').is_file()
    with pytest.raises(ValueError):
        stage_business_patch(parent, parent / 'unsafe', proposal())
    denied = tmp_path / 'denied'
    with pytest.raises(ValueError):
        stage_business_patch(parent, denied, proposal(body='print(text1)\nreturn 0.0'))
    assert not denied.exists()
    assert source.read_bytes() == PARENT


def test_actual_exact_parent_accepts_without_editing_source():
    path = Path(__file__).resolve().parents[2] / RETRIEVAL_PATH
    before = path.read_bytes()
    result = prepare_business_patch(before, proposal(before))
    old_tree = ast.parse(before)
    new_tree = ast.parse(result.source)
    old_function = next(node for node in old_tree.body if getattr(node, 'name', '') == 'same_source_duplicate_score')
    new_function = next(node for node in new_tree.body if getattr(node, 'name', '') == 'same_source_duplicate_score')
    assert ast.get_docstring(old_function) == ast.get_docstring(new_function)
    old_function.body = new_function.body
    assert ast.dump(old_tree) == ast.dump(new_tree)
    assert path.read_bytes() == before
