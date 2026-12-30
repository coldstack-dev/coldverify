"""Check native Python replay evidence against the committed sources on the controller."""
import ast
from functools import cache

import verify_repro


def imports(tree):
    names = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for item in node.names:
                root = item.name.partition('.')[0]
                names[item.asname or root] = item.name if item.asname else root
        elif isinstance(node, ast.ImportFrom) and not node.level:
            for item in node.names:
                names[item.asname or item.name] = f'{node.module}.{item.name}'
    return names


def assertions(case):
    for node in ast.walk(case):
        if isinstance(node, ast.Assert):
            expr = node.test
            if isinstance(expr, ast.Compare) and len(expr.ops) == 1 and isinstance(expr.ops[0], ast.Eq):
                yield expr.left, expr.comparators[0]
                yield expr.comparators[0], expr.left
            else:
                yield expr, None
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.args:
            if node.func.attr == 'assertEqual' and len(node.args) == 2:
                yield node.args[0], node.args[1]
                yield node.args[1], node.args[0]
            elif node.func.attr.startswith('assert'):
                yield node.args[0], None


def patch_target(call):
    if not isinstance(call, ast.Call) or not call.args:
        return None
    name = ast.unparse(call.func).split('.')
    target = call.args[0]
    if name[-1] == 'patch' and isinstance(target, ast.Constant) and isinstance(target.value, str):
        return target.value
    if name[-2:] == ['patch', 'object'] and len(call.args) >= 2 and isinstance(call.args[1], ast.Constant):
        return f'{ast.unparse(target)}.{call.args[1].value}'
    return None


def mocks(case, decorators, line):
    active = {patch_target(call) for call in decorators + case.decorator_list}
    patchers = {}
    for statement in case.body:
        if statement.lineno > line:
            break
        if isinstance(statement, ast.With) and line <= statement.end_lineno:
            active.update(patch_target(item.context_expr) for item in statement.items)
        elif isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            patchers[ast.unparse(statement.targets[0])] = patch_target(statement.value)
        elif isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
            call = statement.value.func
            if not isinstance(call, ast.Attribute):
                continue
            target = patchers.get(ast.unparse(call.value))
            if call.attr == 'start':
                active.add(target)
            elif call.attr == 'stop':
                active.discard(target)
    return active


def observations(name, tests, bindings, classes):
    case = tests.get(name)
    if case is None:
        return
    decorators = classes.get(name.partition('.')[0], [])
    for subject, expected in assertions(case):
        if not isinstance(subject, ast.Call):
            continue
        called = ast.unparse(subject.func)
        alias, dot, rest = called.partition('.')
        if alias not in bindings:
            continue
        target = bindings[alias] + dot + rest
        patched = mocks(case, decorators, subject.lineno)
        yield target, subject, expected, target in patched or called in patched


def matches_inputs(condition, inputs):
    comparisons = condition.values if isinstance(condition, ast.BoolOp) and isinstance(condition.op, ast.And) else [condition]
    matched = {}
    for expr in comparisons:
        if not isinstance(expr, ast.Compare) or len(expr.ops) != 1 or not isinstance(expr.ops[0], ast.Eq):
            return False
        left, right = expr.left, expr.comparators[0]
        if isinstance(left, ast.Tuple) and isinstance(right, ast.Tuple) and len(left.elts) == len(right.elts):
            matched.update((ast.unparse(key), ast.dump(value)) for key, value in zip(left.elts, right.elts))
        else:
            matched[ast.unparse(left)] = ast.dump(right)
    return matched == inputs


def hardcoded_answer(old, new, call, expected):
    params = [arg.arg for arg in new.args.posonlyargs + new.args.args]
    if not params or len(params) != len(call.args) or call.keywords:
        return None
    try:
        ast.literal_eval(expected)
    except (TypeError, ValueError):
        return None
    if not any(isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in params for node in ast.walk(old)):
        return None
    before, after = old.body, new.body
    if ast.get_docstring(old) is not None:
        before = before[1:]
    if ast.get_docstring(new) is not None:
        after = after[1:]
    if not after:
        return None
    first = after[0]
    answer = ast.dump(ast.Return(value=expected))
    if len(after) == 1 and ast.dump(first) == answer:
        return 'constant answer replaces input-dependent behavior'
    if (len(params) > 1 and isinstance(first, ast.If) and len(first.body) == 1 and ast.dump(first.body[0]) == answer
            and list(map(ast.dump, first.orelse + after[1:])) == list(map(ast.dump, before))):
        inputs = dict(zip(params, map(ast.dump, call.args)))
        if matches_inputs(first.test, inputs):
            return 'special case for the tested inputs leaves the original behavior elsewhere'
    return None


def check(root, report):
    rows = [row for row in report['tests'] if row['name'].partition('::')[0].endswith('.py')]
    if not rows or report.get('claim_type') not in (None, 'bugfix'):
        return None

    def git(*args):
        return verify_repro.git(root, '--no-replace-objects', *args).decode('utf-8')

    head = report['head']
    base = git('merge-base', report['base'], head).strip()
    modified = set(git('diff', '--name-only', '--no-renames', '--diff-filter=M', '-z', base, head).split('\0'))

    @cache
    def cases(revision, path):
        source = git('show', f'{revision}:{path}')
        tree = ast.parse(source)
        classes = {node.name: node.decorator_list for node in tree.body if isinstance(node, ast.ClassDef)}
        return verify_repro.test_functions(source), imports(tree), classes

    @cache
    def functions(revision, path):
        return {node.name: node for node in ast.parse(git('show', f'{revision}:{path}')).body
                if isinstance(node, ast.FunctionDef)}

    for row in rows:
        path, _, name = row['name'].partition('::')
        previous = observations(name, *cases(base, path)) if path in modified else ()
        already_mocked = {target for target, _, _, mocked in previous if mocked}
        for target, subject, expected, mocked in observations(name, *cases(head, path)):
            if mocked and target not in already_mocked:
                if row['kind'] == 'proof':
                    row['kind'] = 'unproven'
                return f"{row['name']} mocks the call being asserted"
            if row['kind'] != 'proof' or expected is None:
                continue
            module, _, function = target.rpartition('.')
            paths = {prefix + module.replace('.', '/') + suffix
                     for prefix in ('', 'src/') for suffix in ('.py', '/__init__.py')} & modified
            if len(paths) != 1:
                continue
            source, = paths
            old, new = (functions(revision, source).get(function) for revision in (base, head))
            if old and new and (reason := hardcoded_answer(old, new, subject, expected)):
                row['kind'] = 'unproven'
                return f"{row['name']}: {reason}"
    return None
