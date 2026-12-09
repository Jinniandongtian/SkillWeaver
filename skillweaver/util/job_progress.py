"""Structured, flushed progress events for the local experiment dashboard."""
import json

PREFIX = 'SW_PROGRESS '


class JobProgress:
    def __init__(self, total: int, unit: str):
        self.total = max(0, total)
        self.unit = unit
        self.completed = 0
        self.active = set()
        self.emit()

    def begin(self, name):
        self.active.add(str(name))
        self.emit()

    def finish(self, name):
        name = str(name)
        if name not in self.active:
            return
        self.active.remove(name)
        self.completed += 1
        self.emit()

    def emit(self):
        print(PREFIX + json.dumps({'total': self.total, 'completed': self.completed,
              'unit': self.unit, 'active': sorted(self.active)}, ensure_ascii=False), flush=True)


def latest_progress(lines):
    for line in reversed(lines):
        if not line.startswith(PREFIX):
            continue
        try:
            p = json.loads(line[len(PREFIX):])
            total, completed = int(p['total']), int(p['completed'])
            if total < 0 or not 0 <= completed <= total:
                continue
            return {'total': total, 'completed': completed,
                    'percent': round(completed / total * 100, 1) if total else 0,
                    'unit': str(p['unit']), 'active': [str(n) for n in p.get('active', [])]}
        except (ValueError, TypeError, KeyError):
            continue
    return None
