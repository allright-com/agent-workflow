from __future__ import annotations

import base64
import copy
import fcntl
import hashlib
import json
import os
import stat
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path, PurePosixPath

from .documents import RecordError, check_document, lower_first, result, revision


METADATA = "records/.operations"
MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_ENTRIES = 100000
IO_SECONDS = 5
_WRITE_MODE = ContextVar("record_write_mode", default=None)
_DIR_FD_CALLS = (os.open, os.mkdir, os.stat, os.unlink, os.rename)
_SCANDIR = os.scandir


class ReadSizeError(RecordError):
    def __init__(self, size, limit):
        self.size = size
        super().__init__("Файл перевищує межу читання {} байтів.".format(limit), 2)


def _capabilities():
    if (not getattr(os, "O_NOFOLLOW", 0) or not getattr(os, "O_DIRECTORY", 0)
            or any(call not in os.supports_dir_fd for call in _DIR_FD_CALLS)
            or _SCANDIR not in os.supports_fd):
        raise RecordError("Платформа не підтримує безпечне відкриття відносно дескрипторів тек; дію відхилено.", 2)


@contextmanager
def parent_directory(path, create=False):
    _capabilities()
    path = Path(os.path.abspath(str(path)))
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:-1]:
            try:
                child = os.open(part, flags, dir_fd=descriptor)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, mode=0o777, dir_fd=descriptor)
                except FileExistsError:
                    pass
                child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        yield descriptor, path.name
    finally:
        os.close(descriptor)


@contextmanager
def open_file(path, directory=False):
    with parent_directory(path) as (parent, name):
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        if directory:
            flags |= os.O_DIRECTORY
        descriptor = os.open(name, flags, dir_fd=parent)
    try:
        info = os.fstat(descriptor)
        if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
            raise RecordError("Потрібна звичайна тека." if directory else "Потрібен звичайний файл.", 2)
        yield descriptor, info
    finally:
        os.close(descriptor)


def read_bytes(path, limit=MAX_DOCUMENT_BYTES):
    with open_file(path) as (descriptor, info):
        if info.st_size > limit:
            raise ReadSizeError(info.st_size, limit)
        chunks, size = [], 0
        deadline = time.monotonic() + IO_SECONDS
        while True:
            if time.monotonic() > deadline:
                raise RecordError("Перевищено межу часу читання файла.", 2)
            chunk = os.read(descriptor, min(65536, limit + 1 - size))
            if not chunk:
                return b"".join(chunks), info.st_mode & 0o777
            chunks.append(chunk)
            size += len(chunk)
            if size > limit:
                raise ReadSizeError(size, limit)


def list_names(path, limit=MAX_ENTRIES):
    with open_file(path, directory=True) as (descriptor, _):
        names = []
        deadline = time.monotonic() + IO_SECONDS
        with os.scandir(descriptor) as entries:
            for entry in entries:
                if len(names) >= limit or time.monotonic() > deadline:
                    raise RecordError("Перевищено межу кількості назв або часу читання теки.", 2)
                names.append(entry.name)
        return names


@contextmanager
def write_mode(mode):
    token = _WRITE_MODE.set(mode)
    try:
        yield
    finally:
        _WRITE_MODE.reset(token)


def local_path(root, relative):
    relative = PurePosixPath(relative)
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise RecordError("Потрібен відносний шлях усередині теми.")
    path = Path(root)
    for part in relative.parts:
        path = path / part
        if path.is_symlink():
            raise RecordError("Запис або читання через символічне посилання відхилено.")
    return path


def file_revision(path):
    try:
        with open_file(path) as (descriptor, info):
            if info.st_size > MAX_FILE_BYTES:
                raise RecordError("Файл перевищує межу читання {} байтів.".format(MAX_FILE_BYTES), 2)
            digest, size = hashlib.sha256(), 0
            deadline = time.monotonic() + IO_SECONDS
            while True:
                chunk = os.read(descriptor, 65536)
                if not chunk:
                    return digest.hexdigest()
                size += len(chunk)
                if size > MAX_FILE_BYTES or time.monotonic() > deadline:
                    raise RecordError("Перевищено межу розміру або часу читання файла.", 2)
                digest.update(chunk)
    except FileNotFoundError:
        return None


def read_document(path, kind=None, document_id=None):
    try:
        content, mode = read_bytes(path)
        text = content.decode("utf-8")
    except FileNotFoundError:
        raise RecordError("Файла {} немає.".format(Path(path).name))
    except UnicodeError:
        raise RecordError("Документ має бути в UTF-8.")
    checked = check_document(text, kind, document_id)
    if checked["code"]:
        raise RecordError(checked["message"], checked["code"])
    checked["revision"] = revision(content)
    checked["mode"] = mode
    return checked


def read_relative(root, relative, kind=None, document_id=None):
    """read_document whose error names the file inside the topic, so the reader knows which one to fix."""
    try:
        return read_document(local_path(root, relative), kind, document_id)
    except RecordError as exc:
        message = str(exc)
        if message.startswith("Файла "):
            message = "Файла {} немає.".format(relative)
        else:
            message = "{}: {}".format(relative, lower_first(message))
        raise RecordError(message, exc.code)


def _default_mode():
    """The mode a plain open() gives a new file: 0o666 without the process umask."""
    mask = os.umask(0)
    os.umask(mask)
    return 0o666 & ~mask


def atomic_write(path, content, expected_revision):
    path = Path(path)
    raw = content.encode("utf-8") if isinstance(content, str) else content
    with parent_directory(path) as (parent, name):
        temporary = ".{}-{}.tmp".format(name, uuid.uuid4().hex)
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        try:
            try:
                existing = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if not stat.S_ISREG(existing.st_mode):
                    raise RecordError("Запис через посилання або у незвичайний файл відхилено.", 2)
                mode = existing.st_mode & 0o777
            except FileNotFoundError:
                mode = _default_mode()
            forced_mode = _WRITE_MODE.get()
            os.fchmod(descriptor, mode if forced_mode is None else forced_mode)
            with os.fdopen(descriptor, "wb") as stream:
                descriptor = None
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            # Reopen the target under the held parent, even if its pathname was replaced.
            try:
                target = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            except FileNotFoundError:
                current = None
            else:
                try:
                    if not stat.S_ISREG(os.fstat(target).st_mode):
                        raise RecordError("Потрібен звичайний файл.", 2)
                    digest, size = hashlib.sha256(), 0
                    deadline = time.monotonic() + IO_SECONDS
                    while True:
                        chunk = os.read(target, 65536)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > MAX_FILE_BYTES or time.monotonic() > deadline:
                            raise RecordError("Перевищено межу розміру або часу звірення файла.", 2)
                        digest.update(chunk)
                    current = digest.hexdigest()
                finally:
                    os.close(target)
            if current != expected_revision:
                raise RecordError("Файл {} змінився після читання: цього файла не змінено.".format(path.name))
            try:
                os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
            except (NotImplementedError, TypeError):
                raise RecordError("Платформа не підтримує заміну відносно дескрипторів тек; запис відхилено.", 2)
            os.fsync(parent)
        finally:
            if descriptor is not None:
                os.close(descriptor)
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass


class Snapshot:
    def __init__(self, root):
        self.root = Path(root)
        self.observed = {}
        self.files = {}
        self.directories = set()
        self.modes = {}

    def path(self, relative):
        return local_path(self.root, relative)

    def exists(self, relative):
        path = self.path(relative)
        value = file_revision(path)
        self.observed.setdefault(relative, value)
        return value is not None

    def read(self, relative, kind=None, document_id=None):
        checked = read_relative(self.root, relative, kind, document_id)
        self.observed.setdefault(relative, checked["revision"])
        return checked

    def read_json(self, relative):
        document, read_revision = read_json(self.path(relative))
        self.observed.setdefault(relative, read_revision)
        return document

    def raw(self, relative):
        raw, mode = read_bytes(self.path(relative))
        self.observed.setdefault(relative, revision(raw))
        return raw, mode

    def names(self, relative):
        try:
            return list_names(self.path(relative))
        except FileNotFoundError:
            return []

    def write(self, relative, text, document=False, mode=None):
        if document or PurePosixPath(relative).suffix == ".md":
            size = len(text if isinstance(text, bytes) else text.encode("utf-8"))
            if size > MAX_DOCUMENT_BYTES:
                raise RecordError("Документ {} перевищує межу читання {} байтів: запис відхилено.".format(
                    relative, MAX_DOCUMENT_BYTES), 2)
        if document:
            checked = check_document(text)
            if checked["code"]:
                raise RecordError(checked["message"], checked["code"])
        path = self.path(relative)
        self.observed.setdefault(relative, file_revision(path))
        self.files[relative] = text
        self.modes[relative] = mode

    def mkdir(self, relative):
        path = self.path(relative)
        if path.exists() and not path.is_dir():
            raise RecordError("Замість теки існує файл: {}.".format(relative))
        self.directories.add(relative)

    def plan(self, operation_id, fingerprint, outcome):
        files = []
        for path, text in self.files.items():
            binary = isinstance(text, bytes)
            files.append({"path": path, "before": self.observed[path], "after": revision(text),
                          "text": base64.b64encode(text).decode("ascii") if binary else text,
                          "encoding": "base64" if binary else "utf-8", "mode": self.modes[path]})
        return {"op_id": operation_id, "fingerprint": fingerprint,
                "observed": self.observed, "directories": sorted(self.directories),
                "files": files, "result": outcome}


def read_json(path):
    try:
        raw, _ = read_bytes(path, MAX_FILE_BYTES)
        document = json.loads(raw)
        if not isinstance(document, dict) or type(document.get("format")) is not int or document["format"] != 1:
            raise ValueError()
        return document, revision(raw)
    except (ValueError, UnicodeError):
        raise RecordError("Файл {} має невідомий формат; його не змінено.".format(Path(path).name), 2)


def _journal(path):
    if not path.exists():
        return {"format": 1, "completed": {}, "pending": None, "_revision": None}
    try:
        journal, read_revision = read_json(path)
        if not isinstance(journal.get("completed"), dict) or "pending" not in journal:
            raise ValueError()
        if journal["pending"] is not None and (not isinstance(journal["pending"], dict) or
                any(key not in journal["pending"] for key in ("op_id", "fingerprint", "observed", "directories", "files", "result"))):
            raise ValueError()
        for item in journal["completed"].values():
            if not isinstance(item, dict) or not isinstance(item.get("fingerprint"), str) or not isinstance(item.get("result"), dict):
                raise ValueError()
        journal["_revision"] = read_revision
        return journal
    except (ValueError, AttributeError, UnicodeError):
        raise RecordError("Журнал операцій має невідомий формат; його не змінено.", 2)


def _save_journal(path, journal):
    stored = {key: value for key, value in journal.items() if key != "_revision"}
    text = json.dumps(stored, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    if len(text.encode("utf-8")) > MAX_FILE_BYTES:
        raise RecordError("Журнал перевищує межу розміру; запис відхилено.", 2)
    with write_mode(0o600):
        atomic_write(path, text, journal["_revision"])
    journal["_revision"] = revision(text)


def _content(item):
    encoding = item.get("encoding", "utf-8")
    if encoding == "utf-8" and isinstance(item["text"], str):
        return item["text"]
    if encoding == "base64":
        return base64.b64decode(item["text"], validate=True)
    raise ValueError()


def _verify_plan(root, pending, check_current=True):
    try:
        if not isinstance(pending["observed"], dict) or not isinstance(pending["files"], list) or not isinstance(pending["directories"], list):
            raise ValueError()
        if pending["op_id"] is not None and not isinstance(pending["op_id"], str):
            raise ValueError()
        files = {item["path"]: item for item in pending["files"]}
        if len(files) != len(pending["files"]):
            raise ValueError()
        for relative in pending["directories"]:
            relative_path = PurePosixPath(relative)
            if relative_path.is_absolute() or ".." in relative_path.parts or not relative_path.parts:
                raise ValueError()
            path = local_path(root, relative) if check_current else None
            if check_current and path.exists() and not path.is_dir():
                raise RecordError("Відновлення зупинено: замість теки існує файл.")
        for relative, old in pending["observed"].items():
            relative_path = PurePosixPath(relative)
            if relative_path.is_absolute() or ".." in relative_path.parts or not relative_path.parts:
                raise ValueError()
            if not check_current:
                continue
            current = file_revision(local_path(root, relative))
            allowed = (old, files[relative]["after"]) if relative in files else (old,)
            if check_current and current not in allowed:
                raise RecordError("Файл {} змінився після читання; відновлення зупинено.".format(relative))
        for item in files.values():
            mode = item.get("mode")
            if mode is not None and (type(mode) is not int or not 0 <= mode <= 0o777):
                raise ValueError()
            if revision(_content(item)) != item["after"] or item["before"] != pending["observed"][item["path"]]:
                raise ValueError()
            if check_current:
                local_path(root, item["path"])
        if not isinstance(pending["result"], dict) or not isinstance(pending["fingerprint"], str):
            raise ValueError()
    except (KeyError, TypeError, ValueError, AttributeError):
        raise RecordError("Незавершена операція має невідомий формат; журнал не змінено.", 2)


def _finish(root, journal_path, journal):
    pending = journal["pending"]
    if not pending:
        return journal
    _verify_plan(root, pending)
    for relative in pending["directories"]:
        path = local_path(root, relative)
        with parent_directory(path / ".entry", create=True):
            pass
    for item in pending["files"]:
        path = local_path(root, item["path"])
        with parent_directory(path, create=True):
            pass
        if file_revision(path) != item["after"]:
            with write_mode(item.get("mode")):
                atomic_write(path, _content(item), item["before"])
    completed = copy.deepcopy(journal)
    if pending["op_id"] is not None:
        completed["completed"][pending["op_id"]] = {
            "fingerprint": pending["fingerprint"], "result": pending["result"]}
    completed["pending"] = None
    _save_journal(journal_path, completed)
    return completed


@contextmanager
def _lock(root):
    lock_path = local_path(root, METADATA + "/lock")
    with parent_directory(lock_path, create=True) as (parent, name):
        descriptor = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            os.close(descriptor)
            raise RecordError("Файл блокування має бути звичайним файлом.", 2)
    with os.fdopen(descriptor, "a+b") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _partial(root, journal_path, journal, code, message):
    pending = journal.get("pending") if journal else None
    if not pending:
        return result(code, message)
    try:
        _verify_plan(root, pending, check_current=False)
    except RecordError:
        return result(code, message)
    written, conflicts = [], []
    files = {item["path"]: item for item in pending["files"]}
    for relative, before in pending["observed"].items():
        try:
            current = file_revision(local_path(root, relative))
            if relative in files and current == files[relative]["after"]:
                written.append(relative)
            elif current != before:
                conflicts.append(relative)
        except (RecordError, OSError):
            conflicts.append(relative)
    try:
        journal_revision = file_revision(journal_path)
    except (RecordError, OSError):
        journal_revision = None
    return result(code, "Операцію перервано; уже записані файли збережено. " + message,
                  written=written, conflicts=conflicts, pending_op_id=pending["op_id"],
                  journal_revision=journal_revision,
                  next_step="повтори початкову команду; при конфлікті прочитай записані файли й журнал, тоді "
                            "виконай agent-workflow task recover --abandon --reason \"причина\" "
                            "--expect-rev {}{}; це збереже зроблене й припинить решту запису.".format(
                                journal_revision, " --op-id " + json.dumps(pending["op_id"]) if pending["op_id"] else ""))


def recover(root, reason, op_id=None, expect_rev=None):
    root = Path(root).resolve()
    try:
        if not isinstance(reason, str) or not reason.strip() or expect_rev is None:
            raise RecordError("Для припинення запису потрібні --reason і --expect-rev журналу.", 2)
        with _lock(root):
            path = local_path(root, METADATA + "/journal.json")
            journal = _journal(path)
            if journal["_revision"] != expect_rev:
                raise RecordError("Редакція журналу змінилася; прочитай його знову, нічого не записано.")
            pending = journal["pending"]
            if not pending or pending["op_id"] != op_id:
                raise RecordError("Незавершена операція не відповідає --op-id; журнал не змінено.")
            _verify_plan(root, pending, check_current=False)
            state = _partial(root, path, journal, 1, "Решту запису припинено за рішенням людини.")
            archive = METADATA + "/recovery-" + uuid.uuid4().hex + ".json"
            payload = {"format": 1, "reason": reason, "pending": pending,
                       "written": state["written"], "conflicts": state["conflicts"]}
            with write_mode(0o600):
                atomic_write(local_path(root, archive), json.dumps(payload, ensure_ascii=False, indent=2) + "\n", None)
            abandoned = result(1, "Решту запису припинено; зроблене збережено.", recovery="abandoned",
                               written=state["written"], archive=archive,
                               next_step="звір стан теми й індекс topic.md; для нової спроби використай інший --op-id.")
            if op_id is not None:
                journal["completed"][op_id] = {"fingerprint": pending["fingerprint"], "result": abandoned}
            journal["pending"] = None
            _save_journal(path, journal)
            return dict(abandoned, code=0)
    except RecordError as exc:
        return result(exc.code, str(exc))
    except (OSError, UnicodeError, MemoryError) as exc:
        return result(2, "Не вдалося припинити запис: {}.".format(exc))


def execute(root, operation, arguments, planner, op_id=None, expect_rev=None, initializing=False,
            documents=(), primary="topic.md", json_documents=()):
    root = Path(root).resolve()
    if op_id is not None and (not op_id.strip() or len(op_id) > 200 or any(ord(c) < 32 for c in op_id)):
        return result(2, "--op-id має бути непорожнім рядком до 200 знаків без керувальних символів.")
    if expect_rev is not None and (len(expect_rev) != 64 or any(c not in "0123456789abcdef" for c in expect_rev)):
        return result(2, "--expect-rev має бути sha256: 64 малі шістнадцяткові знаки.")
    fingerprint = revision(json.dumps({"operation": operation, "arguments": arguments, "expect_rev": expect_rev},
                                     ensure_ascii=False, sort_keys=True))
    journal = None
    journal_path = root / METADATA / "journal.json"
    try:
        topic_path = local_path(root, "topic.md")
        if topic_path.exists():
            read_relative(root, "topic.md", "topic")
        elif not initializing and not local_path(root, METADATA + "/journal.json").exists():
            raise RecordError("Тему не знайдено: тут немає topic.md з kind: topic у шапці. Перейди в теку теми, вкажи "
                              "--topic <тека> або створи тему: agent-workflow topic init.", 3)
        for relative in documents:
            path = local_path(root, relative)
            if path.exists():
                read_relative(root, relative)
        for relative in json_documents:
            path = local_path(root, relative)
            if path.exists():
                read_json(path)
        existing_journal = local_path(root, METADATA + "/journal.json")
        if existing_journal.exists():
            _journal(existing_journal)
        metadata = local_path(root, METADATA)
        if not metadata.exists() and expect_rev is not None and file_revision(local_path(root, primary)) != expect_rev:
            raise RecordError("Поточна редакція відрізняється від --expect-rev: файл змінили після читання, нічого не записано.")
        if not root.exists():
            with parent_directory(root / ".entry", create=True):
                pass
        with _lock(root):
            journal_path = local_path(root, METADATA + "/journal.json")
            journal = _journal(journal_path)
            journal = _finish(root, journal_path, journal)
            if op_id is not None and op_id in journal["completed"]:
                previous = journal["completed"][op_id]
                if previous["fingerprint"] != fingerprint:
                    return result(1, "Цей --op-id уже використано з іншими аргументами.")
                return copy.deepcopy(previous["result"])
            snapshot = Snapshot(root)
            outcome = planner(snapshot, expect_rev)
            if outcome["code"]:
                return outcome
            outcome["written"] = sorted(snapshot.files)
            pending = snapshot.plan(op_id, fingerprint, outcome)
            # Check every observed input before committing the recovery record.
            for relative, expected in snapshot.observed.items():
                if file_revision(snapshot.path(relative)) != expected:
                    raise RecordError("Файл {} змінився після читання: нічого не записано.".format(relative))
            journal["pending"] = pending
            _save_journal(journal_path, journal)
            _finish(root, journal_path, journal)
            return outcome
    except RecordError as exc:
        return _partial(root, journal_path, journal, exc.code, str(exc))
    except (OSError, UnicodeError, MemoryError) as exc:
        return _partial(root, journal_path, journal, 2, "Не вдалося прочитати або записати файли: {}.".format(exc))


def discover_topic(start, explicit=None):
    start = Path(explicit if explicit is not None else start).resolve()
    candidates = (start,) if explicit is not None else (start,) + tuple(start.parents)
    for candidate in candidates:
        path = candidate / "topic.md"
        if path.exists():
            try:
                checked = read_document(path, "topic")
                return result(root=str(candidate), topic_id=checked["header"]["id"], revision=checked["revision"])
            except RecordError as exc:
                return result(exc.code, str(exc))
            except OSError:
                return result(2, "Не вдалося прочитати найближчу тему.")
    return result(3, "Тему не знайдено: ні тут, ні вище немає topic.md з kind: topic у шапці. Перейди в теку теми, вкажи "
                     "--topic <тека> або створи тему: agent-workflow topic init.")
