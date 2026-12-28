"""Persist first-call observations without storing transcript text or paths."""
import hashlib
import json
import os
import time
import uuid
from pathlib import Path

from . import first_call_context, setup_step


class Cache:
    NAME = 'setup-observations-v1.json'
    keep_gone = False

    def __init__(self, data_dir):
        self.path = Path(data_dir) / self.NAME
        self.entries = {}
        self.dirty = False
        self.pending = 0
        try:
            self.version = self.stamp()
        except OSError:
            self.version = None
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            if self.version is not None and data.get('version') == self.version and isinstance(data.get('entries'), dict):
                self.entries = data.get('entries', {})
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        try:
            for tmp in self.path.parent.glob('.%s.*.tmp' % self.NAME):
                if time.time() - tmp.stat().st_mtime > 86400:
                    tmp.unlink()
        except OSError:
            pass

    def read(self, path):
        return setup_step.observe_step(first_call_context.transcript(path), lambda v: round(len(v) / 4))

    @staticmethod
    def valid(observation):
        return _valid(observation)

    @staticmethod
    def stamp():
        return _version()

    @staticmethod
    def key(path):
        return hashlib.sha256(os.fsencode(str(path))).hexdigest()

    def observe(self, path):
        path = Path(path)
        key = self.key(path)
        try:
            stat = path.stat()
            signature = [stat.st_size, stat.st_mtime_ns]
            entry = self.entries.get(key)
            if isinstance(entry, dict) and 'observation' in entry and entry.get('signature') == signature and self.valid(entry['observation']):
                return entry.get('observation')
            observation = self.read(path)
            after = path.stat()
            if signature == [after.st_size, after.st_mtime_ns] and time.time_ns() - after.st_mtime_ns >= 2_000_000_000:
                self.entries[key] = {'signature': signature, 'observation': observation}
                self.dirty = True
                self.pending += 1
                if self.pending >= 200:
                    self.save()
            return observation
        except (OSError, ValueError, TypeError) as error:
            entry = self.entries.get(key)
            if self.keep_gone and isinstance(error, FileNotFoundError) and isinstance(entry, dict) and self.valid(entry.get('observation')):
                return entry.get('observation')
            if key in self.entries:
                del self.entries[key]
                self.dirty = True
            return None

    def save(self):
        if not self.dirty or self.version is None:
            return
        tmp = self.path.with_name('.%s.%s.tmp' % (self.path.name, uuid.uuid4().hex))
        try:
            tmp.write_text(json.dumps({'version': self.version, 'entries': self.entries}), encoding='utf-8')
            for attempt in range(3):
                try:
                    os.replace(tmp, self.path)
                    break
                except PermissionError:
                    if attempt == 2:
                        raise
                    time.sleep(.02 * (attempt + 1))
            self.dirty = False
            self.pending = 0
        except OSError:
            pass
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def _valid(observation):
    if observation is None:
        return True
    return (isinstance(observation, dict) and isinstance(observation.get('month'), str)
            and isinstance(observation.get('total'), int) and isinstance(observation.get('components'), dict)
            and all(isinstance(k, str) and isinstance(v, int) for k, v in observation['components'].items())
            and isinstance(observation.get('ts'), str)
            and (observation.get('model') is None or isinstance(observation.get('model'), str)))


def code_hash(name):
    return hashlib.sha256(Path(name).read_bytes()).hexdigest()


def _version():
    stamps = [code_hash(first_call_context.__file__), code_hash(setup_step.__file__)]
    commands = sorted(first_call_context._optimizer_commands())
    digest = hashlib.sha256(json.dumps(commands).encode('utf-8')).hexdigest()
    return {'schema': 1, 'estimator': 'round(len/4)', 'commands': digest, 'code': stamps}
