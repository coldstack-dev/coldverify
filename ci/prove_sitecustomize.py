"""Resolve Python imports inside the active prove checkout."""
import atexit
import json
import os
from pathlib import Path
import sys
import sysconfig


def isolate(checkout, worktrees, sentinel, support_files):
    checkout, sentinel = Path(checkout), Path(sentinel)
    foreign_roots = sorted(map(Path, worktrees), key=lambda root: len(root.parts), reverse=True)
    site_packages = {Path(sysconfig.get_path(kind)).resolve() for kind in ('purelib', 'platlib')}
    support = {Path(__file__).resolve(), *map(Path, support_files)}

    def foreign_relative(path):
        if not path.is_relative_to(checkout):
            for root in foreign_roots:
                if path.is_relative_to(root):
                    return path.relative_to(root)
        return None

    local = [checkout, checkout / 'src']
    project_paths = [folder for root in [checkout, *foreign_roots] for folder in (root, root / 'src')]
    remaining = []
    for entry in sys.path:
        path = Path(entry).resolve()
        relative = foreign_relative(path)
        if relative is None or path in site_packages:
            remaining.append(entry)
        else:
            project_paths.append(path)
            mapped = (checkout / relative).resolve()
            if mapped.is_relative_to(checkout) and mapped.exists():
                local.append(mapped)
                project_paths.append(mapped)

    def record_conflict():
        for name, module in tuple(sys.modules.items()):
            if module is None:
                continue
            attrs = getattr(module, '__dict__', {})
            spec_origin = getattr(attrs.get('__spec__'), 'origin', None)
            for origin in (attrs.get('__file__'), spec_origin, *(attrs.get('__path__') or ())):
                if not origin or origin in ('built-in', 'frozen'):
                    continue
                path = Path(origin).resolve()
                if path in support or foreign_relative(path) is None:
                    continue
                if any(path.is_relative_to(folder) for folder in site_packages):
                    top = name.split('.', 1)[0]
                    if not any((root / top).exists() or (root / (top + '.py')).exists() for root in project_paths):
                        continue
                with sentinel.open('a', encoding='utf-8') as stream:
                    print(name, file=stream)
                return

    record_conflict()
    local_paths = [str(path) for path in local if path.exists() and path.resolve().is_relative_to(checkout)]
    sys.path[:] = list(dict.fromkeys([*local_paths, *remaining]))
    atexit.register(record_conflict)


if configuration := os.environ.get('COLD_PROVE_PYTHON'):
    isolate(*json.loads(configuration))
