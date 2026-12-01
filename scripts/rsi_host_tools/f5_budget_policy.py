"""Reviewed cumulative budget policy; no ledger writes or network access."""
from decimal import Decimal
from pathlib import Path
import os
import json
from hashlib import sha256

DEFAULT_CAPS = {'gpt_judge': Decimal('8'), 'glm': Decimal('8')}
# Preserve the reviewed cumulative ledger identity when code moves.
UPLIFT_LEDGER = Path('C:/Users/22088/.codex/worktrees/rsi-s2/RAG knowledge/var/rsi-first-stage/f5/f5-live-openai-judge.sqlite3')
UPLIFT_CONFIG = '10050c4a8ca033b543b65e806587f214905e3dd12cb790f0e46bfbbf6936183c'
UPLIFT_POLICY = 'f5-existing-gpt-cumulative-usd28-20261121'
ADDITIONAL_UPLIFT_POLICY = 'f5-existing-shared-model-cumulative-usd38-20261122'
ADDITIONAL_UPLIFT_MARKER = Path('D:/RSI-local/runs/dev60-native-r1/shared-model-budget-uplift-usd38.json'
    if os.name == 'nt' else '/mnt/d/RSI-local/runs/dev60-native-r1/shared-model-budget-uplift-usd38.json')
ADDITIONAL_UPLIFT_SHA256 = '6a2e96ef21eea2c9441801f538802d31aa75c464dfea25127e2debd72079e2c9'


def canonical_ledger_path(path):
    supplied = str(path).replace('\\', '/')
    value = supplied if len(supplied) > 2 and supplied[1:3] == ':/' else str(Path(path).resolve()).replace('\\', '/')
    if value.startswith('/mnt/') and len(value) > 7 and value[6] == '/':
        value = value[5].upper() + ':' + value[6:]
    return value.casefold()


def bound_run_ledger(run, *, expected_config_sha256=None):
    """Resolve the existing cumulative ledger identified by the frozen run."""
    run = Path(run)
    config = json.loads((run / "local-config.json").read_bytes())
    saved = (run / "local-config.sha256").read_text().strip()
    raw = json.dumps(config, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    if sha256(raw).hexdigest() != saved or (expected_config_sha256 is not None and saved != expected_config_sha256):
        raise ValueError("Local configuration changed")
    path = Path(config["judge_ledger"])
    if (not path.is_absolute() or path.is_symlink() or not path.is_file()
            or path.resolve() != UPLIFT_LEDGER.resolve()):
        raise ValueError("Existing direct reviewed cumulative ledger required")
    return path.resolve()

def additional_uplift_authorized(path, config):
    marker = ADDITIONAL_UPLIFT_MARKER
    if not marker.exists():
        return False
    if marker.is_symlink() or sha256(marker.read_bytes()).hexdigest() != ADDITIONAL_UPLIFT_SHA256:
        raise ValueError('Additional USD10 approval marker integrity mismatch')
    approval = json.loads(marker.read_bytes())
    if (approval.get('schema') != 'F5_LOCAL_SHARED_MODEL_BUDGET_UPLIFT_V1'
            or approval.get('previous_usd') != '28' or approval.get('additional_usd') != '10'
            or approval.get('new_usd') != '38' or approval.get('glm_cny') != '8'
            or approval.get('config_sha256') != config
            or canonical_ledger_path(approval['ledger_path']) != canonical_ledger_path(path)
            or approval.get('ledger_file_ids', {}).get(os.name) != str(Path(path).stat().st_ino)):
        raise ValueError('Additional USD10 approval does not bind existing native ledger')
    return True


def caps_for(path, config):
    """Only the reviewed original ledger receives cumulative approved uplifts."""
    path = Path(path)
    caps = dict(DEFAULT_CAPS)
    if path.resolve() == UPLIFT_LEDGER:
        if path.is_symlink() or not path.is_file() or config != UPLIFT_CONFIG:
            raise ValueError('Existing direct reviewed uplift ledger required')
        caps['gpt_judge'] = Decimal('38') if additional_uplift_authorized(path, config) else Decimal('28')
    return caps


def observation_policy(path, config):
    caps = caps_for(path, config)
    return {'ledger_path': str(Path(path).resolve()),
            'budget_caps': {key: str(value) for key, value in caps.items()},
            'budget_policy': (ADDITIONAL_UPLIFT_POLICY if caps['gpt_judge'] == 38 else
                              UPLIFT_POLICY if caps['gpt_judge'] == 28 else 'default-usd8-cny8')}


def caps_from_observation(frame):
    """Reject mixed policy samples; legacy default-cap samples remain conservative."""
    keys = {'ledger_path', 'budget_caps', 'budget_policy'}
    present = keys.intersection(frame)
    if not present:
        if frame.get('config_sha256') == UPLIFT_CONFIG:
            raise ValueError('Reviewed uplift sample requires explicit ledger policy')
        return dict(DEFAULT_CAPS)
    if present != keys:
        raise ValueError('Incomplete ledger budget policy')
    # Historical USD28 samples keep their original meaning after the new uplift.
    if (frame['budget_policy'] == UPLIFT_POLICY
            and frame['budget_caps'] == {'gpt_judge': '28', 'glm': '8'}
            and Path(frame['ledger_path']).resolve() == UPLIFT_LEDGER
            and frame['config_sha256'] == UPLIFT_CONFIG):
        path = Path(frame['ledger_path'])
        if path.is_symlink() or not path.is_file():
            raise ValueError('Existing direct reviewed uplift ledger required')
        return {'gpt_judge': Decimal('28'), 'glm': Decimal('8')}
    expected = observation_policy(frame['ledger_path'], frame['config_sha256'])
    if any(frame[key] != expected[key] for key in keys):
        raise ValueError('Incompatible ledger budget policy sample')
    return caps_for(frame['ledger_path'], frame['config_sha256'])
