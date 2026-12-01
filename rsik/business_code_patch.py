"""Exact-parent bounded expression and function-body patch authorization."""
from __future__ import annotations

import ast
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from types import MappingProxyType


RETRIEVAL_PATH = Path("backend/app/services/retrieval.py")
BOUNDED_BODY_COMPONENT = "retrieval_dedup"
POLICY_PATH = Path("backend/app/services/rsi_code_policy.py")
SEAMS = MappingProxyType({
    "query_processing": "order_query_processing",
    "vector_retrieval": "order_vector_retrieval",
    "bm25": "order_bm25",
    "hybrid_fusion": "order_hybrid_fusion",
    "rerank": "order_rerank",
    "parent_neighbor": "order_parent_neighbor",
    "context_builder": "order_context_builder",
    "grounded_generation": "order_grounded_generation",
})
_ALLOWED_EXPRESSIONS = frozenset(ast.dump(ast.parse(text, mode="eval").body)
                                 for text in (
    "list(range(size))",
    "list(reversed(range(size)))",
    "sorted(range(size), key=lambda index: priorities[index])",
    "sorted(range(size), key=lambda index: priorities[index], reverse=True)",
    "sorted(range(size), key=lambda index: (priorities[index], -index))",
    "sorted(range(size), key=lambda index: (priorities[index], -index), reverse=True)",
))


def _digest(data):
    return sha256(data).hexdigest()


@dataclass(frozen=True)
class PreparedBusinessPatch:
    component: str
    function: str
    path: str
    parent_sha256: str
    candidate_sha256: str
    source: bytes


def _expression(source):
    if (type(source) is not str or not 1 <= len(source) <= 160
            or "\\" in source or "\n" in source or "\r" in source):
        raise ValueError("INVALID_BOUNDED_POLICY_EXPRESSION")
    try:
        node = ast.parse(source.strip(), mode="eval").body
    except SyntaxError as exc:
        raise ValueError("INVALID_BOUNDED_POLICY_EXPRESSION") from exc
    if ast.dump(node) not in _ALLOWED_EXPRESSIONS:
        raise ValueError("DISALLOWED_BOUNDED_POLICY_EXPRESSION")
    return node


def _registered_path(proposal):
    if not isinstance(proposal, dict):
        raise ValueError("INVALID_BOUNDED_POLICY_PROPOSAL")
    common = {"component", "path", "parent_sha256"}
    if set(proposal) == common | {"body"}:
        if proposal["component"] != BOUNDED_BODY_COMPONENT or proposal["path"] != RETRIEVAL_PATH.as_posix():
            raise ValueError("OUT_OF_SCOPE_BUSINESS_POLICY")
        return RETRIEVAL_PATH
    if set(proposal) == common | {"expression"}:
        component = proposal["component"]
        if type(component) is not str or component not in SEAMS or proposal["path"] != POLICY_PATH.as_posix():
            raise ValueError("OUT_OF_SCOPE_BUSINESS_POLICY")
        return POLICY_PATH
    raise ValueError("INVALID_BOUNDED_POLICY_PROPOSAL")


def _bounded_body(body):
    """Validate a small, exhaustive, side-effect-free score decision tree."""
    if type(body) is not str or not body.strip() or len(body) > 2048 or len(body.splitlines()) > 24:
        raise ValueError("INVALID_BOUNDED_FUNCTION_BODY")
    try:
        tree = ast.parse(body)
    except (SyntaxError, ValueError) as exc:
        raise ValueError("INVALID_BOUNDED_FUNCTION_BODY") from exc
    if len(list(ast.walk(tree))) > 100:
        raise ValueError("INVALID_BOUNDED_FUNCTION_BODY")

    def argument(node):
        return isinstance(node, ast.Name) and node.id in {"text1", "text2"}

    def text_operand(node):
        if argument(node):
            return True
        # Line-ending normalization is the only admitted string operation.
        return (
            isinstance(node, ast.Call) and not node.keywords
            and isinstance(node.func, ast.Attribute) and node.func.attr == "replace"
            and argument(node.func.value)
            and len(node.args) == 2
            and [ast.dump(value) for value in node.args] == [
                ast.dump(ast.Constant("\r\n")), ast.dump(ast.Constant("\n")),
            ]
        )

    def condition(node):
        if argument(node):
            return True
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return condition(node.operand)
        if isinstance(node, ast.BoolOp) and isinstance(node.op, (ast.And, ast.Or)):
            return all(condition(value) for value in node.values)
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], (ast.Eq, ast.NotEq)):
            values = [node.left, node.comparators[0]]
            return (any(text_operand(value) for value in values)
                    and all(text_operand(value) or (isinstance(value, ast.Constant) and type(value.value) is str
                                               and len(value.value) <= 128) for value in values))
        return isinstance(node, ast.Constant) and type(node.value) is bool

    def statements(nodes, depth=0):
        if depth > 4:
            raise ValueError("DISALLOWED_BOUNDED_FUNCTION_BODY")
        total = False
        for node in nodes:
            if total:
                raise ValueError("UNREACHABLE_BOUNDED_FUNCTION_BODY")
            if isinstance(node, ast.Return):
                value = node.value
                if (not isinstance(value, ast.Constant) or type(value.value) not in (int, float)
                        or not 0 <= value.value <= 1):
                    raise ValueError("DISALLOWED_BOUNDED_FUNCTION_SCORE")
                total = True
            elif isinstance(node, ast.If) and condition(node.test):
                yes = statements(node.body, depth + 1)
                no = statements(node.orelse, depth + 1)
                total = yes and no
            else:
                raise ValueError("DISALLOWED_BOUNDED_FUNCTION_BODY")
        return total

    if not statements(tree.body):
        raise ValueError("NONEXHAUSTIVE_BOUNDED_FUNCTION_BODY")
    return tree.body


def _prepare_function_body(parent, proposal):
    if _digest(parent) != proposal["parent_sha256"]:
        raise ValueError("BUSINESS_POLICY_PARENT_SHA_MISMATCH")
    statements = _bounded_body(proposal["body"])
    try:
        tree = ast.parse(parent.decode("utf-8"), type_comments=True)
    except (UnicodeError, SyntaxError, ValueError) as exc:
        raise ValueError("INVALID_BOUNDED_FUNCTION_PARENT") from exc
    name = "same_source_duplicate_score"
    definitions = [node for node in ast.walk(tree)
                   if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name]
    if len(definitions) != 1 or definitions[0] not in tree.body or not isinstance(definitions[0], ast.FunctionDef):
        raise ValueError("INVALID_BOUNDED_FUNCTION_DECLARATION")
    definition = definitions[0]
    frozen = ast.parse("def same_source_duplicate_score(text1: str, text2: str) -> float: pass").body[0]
    if (definition.decorator_list or ast.dump(definition.args) != ast.dump(frozen.args)
            or definition.returns is None or ast.dump(definition.returns) != ast.dump(frozen.returns)
            or getattr(definition, "type_params", []) or definition.type_comment):
        raise ValueError("INVALID_BOUNDED_FUNCTION_DECLARATION")
    old = definition.body
    if isinstance(old[0], ast.Expr) and isinstance(old[0].value, ast.Constant) and type(old[0].value.value) is str:
        old = old[1:]
    if not old or old[0].lineno <= definition.lineno or old[0].col_offset != 4:
        raise ValueError("INVALID_BOUNDED_FUNCTION_DECLARATION")
    if [ast.dump(node) for node in old] == [ast.dump(node) for node in statements]:
        raise ValueError("NO_BUSINESS_POLICY_CHANGE")
    rows = parent.splitlines(keepends=True)
    start = sum(map(len, rows[:old[0].lineno - 1])) + old[0].col_offset
    end = sum(map(len, rows[:old[-1].end_lineno - 1])) + old[-1].end_col_offset
    newline = "\r\n" if rows[old[0].lineno - 1].endswith(b"\r\n") else "\n"
    replacement = ast.unparse(ast.Module(body=statements, type_ignores=[]))
    replacement = replacement.replace("\n", newline + "    ").encode("utf-8")
    candidate = parent[:start] + replacement + parent[end:]
    compile(candidate, RETRIEVAL_PATH.as_posix(), "exec")
    return PreparedBusinessPatch(BOUNDED_BODY_COMPONENT, name, RETRIEVAL_PATH.as_posix(),
                                 proposal["parent_sha256"], _digest(candidate), candidate)


def prepare_business_patch(parent: bytes, proposal: dict) -> PreparedBusinessPatch:
    """Accept a real change in a registered expression or bounded function body."""
    if _registered_path(proposal) == RETRIEVAL_PATH:
        return _prepare_function_body(parent, proposal)
    if not isinstance(proposal, dict) or set(proposal) != {"component", "path", "parent_sha256", "expression"}:
        raise ValueError("INVALID_BOUNDED_POLICY_PROPOSAL")
    component = proposal["component"]
    if type(component) is not str or component not in SEAMS or proposal["path"] != POLICY_PATH.as_posix():
        raise ValueError("OUT_OF_SCOPE_BUSINESS_POLICY")
    if _digest(parent) != proposal["parent_sha256"]:
        raise ValueError("BUSINESS_POLICY_PARENT_SHA_MISMATCH")
    expression = _expression(proposal["expression"])
    source = parent.decode("utf-8")
    tree = ast.parse(source)
    name = SEAMS[component]
    definitions = [node for node in tree.body if getattr(node, "name", None) == name]
    if len(definitions) != 1 or not isinstance(definitions[0], ast.FunctionDef):
        raise ValueError("INVALID_BOUNDED_POLICY_DECLARATION")
    definition = definitions[0]
    signature = definition.args
    if (definition.decorator_list or definition.returns is not None
            or ast.dump(signature) != ast.dump(ast.parse("def f(size, priorities): pass").body[0].args)
            or len(definition.body) != 1 or not isinstance(definition.body[0], ast.Return)):
        raise ValueError("INVALID_BOUNDED_POLICY_DECLARATION")
    old = definition.body[0].value
    if old is None or old.lineno != old.end_lineno or ast.dump(old) not in _ALLOWED_EXPRESSIONS:
        raise ValueError("DISALLOWED_BOUNDED_POLICY_PARENT")
    if ast.dump(old) == ast.dump(expression):
        raise ValueError("NO_BUSINESS_POLICY_CHANGE")
    rows = source.splitlines(keepends=True)
    index = old.lineno - 1
    # Both allowed expressions and indentation use ASCII, matching AST byte offsets.
    rows[index] = rows[index][:old.col_offset] + ast.unparse(expression) + rows[index][old.end_col_offset:]
    candidate = "".join(rows)
    compile(candidate, str(POLICY_PATH), "exec")
    return PreparedBusinessPatch(component, name, POLICY_PATH.as_posix(),
                                 proposal["parent_sha256"], _digest(candidate.encode("utf-8")),
                                 candidate.encode("utf-8"))


def read_application_sources(root: Path) -> dict[str, bytes]:
    """Read the exact Python inventory used for candidate materialization."""
    root = Path(root).resolve(strict=True)
    app_root = root / "backend/app"
    if app_root.resolve(strict=True) != app_root or not app_root.is_dir():
        raise ValueError("BUSINESS_POLICY_SOURCE_OUTSIDE_PARENT")
    entries = {}
    for path in sorted(app_root.rglob("*.py")):
        if path.is_symlink() or not path.resolve().is_relative_to(app_root):
            raise ValueError("BUSINESS_POLICY_SOURCE_OUTSIDE_PARENT")
        entries[path.relative_to(root).as_posix()] = path.read_bytes()
    return entries


def stage_business_patch(parent_root: Path, destination: Path, proposal: dict) -> dict:
    """Stage an independent Python source candidate; retain exact parent/child manifests."""
    parent_root = Path(parent_root).resolve(strict=True)
    destination = Path(destination).resolve()
    if destination.exists() or destination.is_relative_to(parent_root) or parent_root.is_relative_to(destination):
        raise ValueError("BUSINESS_POLICY_ISOLATION_REQUIRED")
    registered_path = _registered_path(proposal)
    if not (parent_root / registered_path).is_file():
        raise ValueError("BUSINESS_POLICY_FILE_MISSING")
    entries = read_application_sources(parent_root)
    path = registered_path.as_posix()
    if not entries.get(path):
        raise ValueError("BUSINESS_POLICY_FILE_MISSING")
    prepared = prepare_business_patch(entries[path], proposal)
    before = {name: _digest(data) for name, data in entries.items()}
    entries[path] = prepared.source
    after = {name: _digest(data) for name, data in entries.items()}
    if [name for name in before if before[name] != after[name]] != [path]:
        raise ValueError("BUSINESS_POLICY_UNEXPECTED_SOURCE_DIFF")
    result = {
        "schema": "rsi-bounded-business-patch/v1",
        "component": prepared.component,
        "function": prepared.function,
        "path": path,
        "parent_sha256": prepared.parent_sha256,
        "candidate_sha256": prepared.candidate_sha256,
        "parent_files": before,
        "candidate_files": after,
    }
    canonical = json.dumps(result, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    result["candidate_id"] = "RSI-BOUNDED-CODE-" + _digest(canonical)[:20]
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Leave the final path absent until the source and receipt are both ready.
    with TemporaryDirectory(prefix=".rsi-stage-", dir=destination.parent) as temporary:
        staged = Path(temporary) / "candidate"
        staged.mkdir()
        for name, data in entries.items():
            output = staged / name
            output.parent.mkdir(parents=True, exist_ok=True)
            with output.open("xb") as writer:
                writer.write(data)
        (staged / "rsi-business-patch.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        if destination.exists():
            raise ValueError("BUSINESS_POLICY_ISOLATION_REQUIRED")
        staged.rename(destination)
    return result

def main():
    """Execute one validated patch. This command stages source; eligibility is decided elsewhere."""
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parent-root", type=Path, required=True)
    parser.add_argument("--candidate-root", type=Path, required=True)
    parser.add_argument("--proposal", type=Path, required=True)
    args = parser.parse_args()
    proposal = json.loads(args.proposal.read_text(encoding="utf-8-sig"))
    manifest = stage_business_patch(args.parent_root, args.candidate_root, proposal)
    print(json.dumps({
        "candidate_id": manifest["candidate_id"],
        "component": manifest["component"],
        "manifest": str(args.candidate_root.resolve() / "rsi-business-patch.json"),
        "status": "STAGED",
    }))


if __name__ == "__main__":
    main()

