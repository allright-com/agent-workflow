from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from ..paths import valid_task_id
from .criteria import check_brief, check_delivery, criterion_warnings, run_criterion
from .documents import (IDENTIFIER, RecordError, check_document, lower_first, render_template,
                        replace_fields, result, revision, task_index)
from .review import check_review_rounds
from .storage import (METADATA, ReadSizeError, Snapshot, _journal, execute, list_names, local_path,
                      read_bytes, read_document, read_relative)


TEMPLATES = Path(__file__).resolve().parents[3] / "templates"
TASK_ID = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*-[1-9][0-9]*\Z")
PREFIX = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*\Z")
STATUS_WORDS = {"ready": "готове до видачі", "running": "у роботі", "submitted": "здачу подано", "closed": "прийнято",
                "cancelled": "скасовано"}
TRANSITIONS = {
    "start": {"ready": "running"},
    "submit": {"ready": "submitted", "running": "submitted"},
    "accept": {"submitted": "closed"},
    "return": {"submitted": "running"},
    "cancel": {"ready": "cancelled", "running": "cancelled", "submitted": "cancelled"},
}


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _template(name):
    return (TEMPLATES / (name + ".md")).read_text(encoding="utf-8")


def _required(value, name, single_line=False):
    if not isinstance(value, str) or not value.strip() or (single_line and any(ord(c) < 32 for c in value)):
        raise RecordError("Заповни {} непорожнім текстом{}.".format(name, " в одному рядку" if single_line else ""), 2)
    return value.strip()


def _expect(document, expected):
    if expected is not None and document["revision"] != expected:
        raise RecordError("Поточна редакція відрізняється від --expect-rev: файл змінили після читання, нічого не записано.")


def _topic(snapshot):
    topic = snapshot.read("topic.md", "topic")
    if topic["header"]["status"] != "active":
        raise RecordError("Тема не активна (status у topic.md не active): нових записів у ній не роблять. Якщо тему "
                          "відновили, зміни status на active.")
    return topic


def _fields(kind, identifier, owner, status):
    return {"kind": kind, "format": "1", "id": identifier, "owner": owner, "status": status}


def _call(operation):
    try:
        return operation()
    except RecordError as exc:
        return result(exc.code, str(exc))
    except (OSError, UnicodeError, MemoryError) as exc:
        return result(2, "Не вдалося прочитати документи: {}.".format(exc))


def topic_init(root, title, owner, prefix="task", op_id=None, expect_rev=None):
    try:
        _required(title, "--title", True)
        _required(owner, "--owner", True)
        if not isinstance(prefix, str) or not PREFIX.fullmatch(prefix):
            raise RecordError("Префікс може містити лише малі латинські літери, цифри й одинарні дефіси, починатися з "
                              "літери й не закінчуватися дефісом.", 2)
    except RecordError as exc:
        return result(exc.code, str(exc))
    def plan(snapshot, expected):
        if snapshot.exists("topic.md"):
            existing = snapshot.read("topic.md", "topic")
            _expect(existing, expected)
            raise RecordError("Тема вже є: topic.md не змінено.")
        if expected is not None:
            raise RecordError("topic.md ще немає, тож --expect-rev не відповідає жодній редакції.")
        identifier = "topic-" + uuid.uuid4().hex
        fields = _fields("topic", identifier, owner, "active")
        fields["task-prefix"] = prefix
        text = render_template(_template("topic"), fields,
                               {"<Назва теми>": title, "<тека теми>": "ця тека"}, template_name="templates/topic.md")
        snapshot.write("topic.md", text, document=True)
        for directory in ("current", "records", "work", "input"):
            snapshot.mkdir(directory)
        return result(message="Тему «{}» створено.".format(title.strip()), topic_id=identifier, revision=revision(text),
                      next_step="впиши в topic.md мету, людей і межі, тоді створи доручення: agent-workflow task new \"<назва>\".")
    return execute(root, "topic.init", {"title": title, "owner": owner, "prefix": prefix}, plan,
                   op_id, expect_rev, initializing=True)


def task_new(root, title, owner=None, op_id=None, expect_rev=None):
    def plan(snapshot, expected):
        _required(title, "назву доручення", True)
        topic = _topic(snapshot)
        _expect(topic, expected)
        responsible = topic["header"]["owner"] if owner is None else _required(owner, "--owner", True)
        prefix = topic["header"].get("task-prefix", "task")
        if not PREFIX.fullmatch(prefix):
            raise RecordError("Поле task-prefix у topic.md має недійсне значення.", 2)
        counter_path = METADATA + "/counters.json"
        counters = snapshot.read_json(counter_path) if snapshot.exists(counter_path) else {"format": 1, "tasks": {}}
        if not isinstance(counters.get("tasks"), dict) or any(
                not PREFIX.fullmatch(key) or type(value) is not int or value < 0 for key, value in counters["tasks"].items()):
            raise RecordError("Лічильник ID робіт у records/.operations/counters.json має невідомий формат: нічого не записано.", 2)
        largest = counters["tasks"].get(prefix, 0)
        for directory in ("records", "work"):
            path = snapshot.path(directory)
            if path.exists():
                for name in snapshot.names(directory):
                    match = re.fullmatch(re.escape(prefix) + r"-([1-9][0-9]*)", name)
                    if match:
                        largest = max(largest, int(match.group(1)))
        task_id = "{}-{}".format(prefix, largest + 1)
        counters["tasks"][prefix] = largest + 1
        relative = "records/{}/brief.md".format(task_id)
        if snapshot.exists(relative):
            raise RecordError("ID {} уже зайнятий: нічого не записано.".format(task_id))
        fields = _fields("brief", task_id + "-brief", responsible, "ready")
        fields["created-at"] = utc_now()
        text = render_template(_template("brief"), fields, {
            "<task-id>": task_id, "<topic-id і посилання>": "[{}](../../topic.md)".format(topic["header"]["id"]),
            "<тека теми>": "../..", "<тека виконавця та дозволені ресурси>": "work/{}/; інші ресурси не дозволені".format(task_id),
            "<єдиний шлях>": "records/{}/delivery.md".format(task_id),
        }, template_name="templates/brief.md")
        text = text.replace("# Доручення `{}`".format(task_id), "# Доручення `{}`: {}".format(task_id, title), 1)
        snapshot.write(counter_path, json.dumps(counters, sort_keys=True, indent=2) + "\n")
        snapshot.write(relative, text, document=True)
        snapshot.mkdir("work/" + task_id)
        snapshot.write("topic.md", task_index(topic["text"], task_id, STATUS_WORDS["ready"]), document=True)
        return result(message="Доручення {} створено.".format(task_id), task_id=task_id, revision=revision(text),
                      next_step="заповни його й перевір форму: agent-workflow task check {}.".format(task_id))
    return execute(root, "task.new", {"title": title, "owner": owner}, plan, op_id, expect_rev,
                   json_documents=(METADATA + "/counters.json",))


def _task_id(task_id):
    if not TASK_ID.fullmatch(task_id):
        raise RecordError("ID роботи «{}» не підходить: потрібен вигляд <префікс>-<номер>, наприклад report-3.".format(
            task_id), 2)


def _brief(root, task_id):
    _task_id(task_id)
    relative = "records/{}/brief.md".format(task_id)
    if not local_path(root, relative).exists():
        raise RecordError("Доручення {} немає: не знайдено {}.".format(task_id, relative))
    return read_relative(root, relative, "brief", task_id + "-brief")


def task_review_check(root, task_id):
    """Read-only review gate for launchers; briefs without review fields skip it."""
    def check():
        if not valid_task_id(task_id):
            return result(2, "Для перевірки кіл ревʼю потрібен чинний ID доручення.")
        snapshot = Snapshot(root)
        relative = f"records/{task_id}/brief.md"
        try:
            raw, _ = snapshot.raw(relative)
        except FileNotFoundError:
            return result(1, f"Доручення {task_id} немає: не знайдено {relative}.")
        return check_review_rounds(snapshot, task_id, raw.decode("utf-8"))
    return _call(check)


def task_check(root, task_id, delivery=False, run=False):
    def check():
        brief = _brief(root, task_id)
        if delivery:
            submitted = read_relative(root, "records/{}/delivery.md".format(task_id), "delivery", task_id + "-delivery")
            checked = check_delivery(submitted["text"], brief["text"], task_id + "-delivery")
        else:
            checked = check_brief(brief["text"], task_id + "-brief")
        if not checked["code"]:
            review = check_review_rounds(Snapshot(root), task_id, brief["text"])
            if review["code"]:
                checked.update(code=review["code"], message=review["message"])
        checked["task_id"] = task_id
        checked["scope"] = "Це перевірка форми: правдивість доказів і користь результату звіряє той, хто приймає."
        if not run:
            checked["warnings"] = criterion_warnings(checked.get("criteria", []), root)
        if checked["code"] or not run:
            return checked
        measurements = [run_criterion(item, root, Path(root) / "records" / task_id) for item in checked["criteria"]]
        checked["checks"] = measurements
        checked["code"] = 1 if any(item["code"] == 1 for item in measurements) else (2 if any(item["code"] == 2 for item in measurements) else 0)
        checked["message"] = {0: "Усі критерії звірено командою.", 1: "Не всі критерії пройдено:",
                              2: "Частину критеріїв команда не звірила:"}[checked["code"]]
        return checked
    return _call(check)


def _rejected_delivery(snapshot, task_id):
    path = "records/{}/delivery.md".format(task_id)
    try:
        raw, mode = snapshot.raw(path)
    except FileNotFoundError:
        snapshot.observed.setdefault(path, None)
        return None
    except ReadSizeError as exc:
        return {"invalid": True, "unarchived": True, "defect": str(exc), "bytes_at_least": exc.size}
    try:
        checked = check_document(raw.decode("utf-8"), "delivery", task_id + "-delivery")
        if checked["code"]:
            raise RecordError(checked["message"], checked["code"])
    except (RecordError, UnicodeError) as exc:
        checked = {"revision": revision(raw), "invalid": True, "defect": str(exc)}
    return dict(checked, raw=raw, mode=mode)


def _history(snapshot, task_id, action, topic, brief, details, delivery):
    base = "records/" + task_id
    history = snapshot.path(base + "/history")
    sequence = 1
    if history.exists():
        sequence = 1 + max([int(name.split("-", 1)[0]) for name in snapshot.names(base + "/history")
                            if re.match(r"[0-9]+-.*\.json\Z", name)] or [0])
    stem = "{}/history/{:04d}-{}".format(base, sequence, action)
    event = {"format": 1, "task_id": task_id, "action": action, "at": utc_now(),
             "actor": topic["header"]["owner"], "brief_revision": brief["revision"], **details}
    for name in ("brief", "delivery", "acceptance"):
        path = base + "/" + name + ".md"
        if name == "delivery" and action in ("return", "cancel"):
            if not delivery:
                continue
            if delivery.get("invalid"):
                event["delivery_defect"] = delivery["defect"]
            if delivery.get("unarchived"):
                event.update(delivery_archived=False, delivery_bytes_at_least=delivery["bytes_at_least"])
                continue
            raw, mode = delivery["raw"], delivery["mode"]
        else:
            if not snapshot.exists(path):
                continue
            raw, mode = snapshot.raw(path)
            checked = check_document(raw.decode("utf-8"), name, task_id + "-" + name)
            if checked["code"]:
                raise RecordError(checked["message"], checked["code"])
        snapshot.write(stem + "-" + name + ".md", raw, mode=mode)
        event[name + "_revision"] = revision(raw)
    snapshot.write(stem + ".json", json.dumps(event, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
    return stem, event


def _last_submission(snapshot, task_id):
    history = snapshot.path("records/{}/history".format(task_id))
    if not history.exists():
        return None
    submissions = sorted(name for name in snapshot.names("records/{}/history".format(task_id))
                         if name.endswith("-submit.json"))
    if not submissions:
        return None
    relative = "records/{}/history/{}".format(task_id, submissions[-1])
    path = snapshot.path(relative)
    raw, _ = read_bytes(path)
    snapshot.observed[relative] = revision(raw)
    try:
        data = json.loads(raw)
        if data.get("format") != 1 or data.get("task_id") != task_id or data.get("action") != "submit":
            raise ValueError()
        return data
    except (ValueError, AttributeError):
        raise RecordError("Запис подання в history/ має невідомий формат: приймання відхилено.", 2)


def _acceptance(task_id, owner, status, reason, evidence, updated, brief, delivery, authority):
    # The delivery is not the artifact: the act points to the artifact the delivery names and pins the delivery revision.
    unarchived = delivery and delivery.get("unarchived")
    if unarchived:
        artifact = "здача непридатна за розміром; джерельний файл залишено на місці; копії здачі в history/ немає"
        read = "не прочитано: щонайменше {} байтів; sha256 не обчислено".format(delivery["bytes_at_least"])
        delivery_read = "; здачу не прочитано через перевищення межі розміру"
    else:
        artifact = ("здача непридатна; байти й опис вади збережено в history/" if delivery and delivery.get("invalid") else
                    "як у рядку «Артефакт:» здачі" if delivery else "здачі немає")
        read = "sha256 {}".format(delivery["revision"]) if delivery else "здачі немає"
        delivery_read = " і здачі (sha256 {})".format(delivery["revision"]) if delivery else ""
    return render_template(_template("acceptance"), _fields("acceptance", task_id + "-acceptance", owner, status), {
        "<прийнято або повернуто; причина за критеріями>": reason,
        "<task-id>": task_id, "<посилання>": "[доручення](brief.md)", "<єдине посилання>": "[здача](delivery.md)",
        "<тека теми>": "../..", "<що саме приймають і його версія>": artifact,
        "<контрольна сума прочитаної здачі>": read,
        "<хто дозволив приймати й у яких межах; локальне джерело>": authority,
        "<ціле доручення й здача, артефакт, версії, джерела; межа вибірки>":
            "Команда звірила редакції доручення (sha256 {}){}; зміст читає той, хто приймає.".format(
                brief["revision"], delivery_read),
        "<кожен критерій: крок, вивід і наслідок; позитивний контроль; неповторене з причиною>": evidence,
        "<як названий читач скористався результатом; або що такої перевірки не було>":
            "Чи скористався читач результатом, команда не бачить: це окремий доказ того, хто приймає.",
        "<сторінка предмета й перша сторінка після приймання; або чому не оновлено при поверненні>": updated,
        "<прочитана перед записом редакція, перевірка відсутності конфлікту>":
            "Перед записом звірено sha256 прочитаних файлів; конфлікт зупиняє запис.",
        "<що доведено; що лишилося невідомим; випуск і використання — окремі події>":
            "Підтверджено форму документів. Готовності для людей акт не доводить. "
            "Зміст доказів, повноваження, випуск і використання перевіряють окремо.",
        "<що, хто, де буде видно; закриття роботи, сесії й прибирання ресурсів — окремі рішення>":
            "Доручення переведено в closed; закриття сесії й прибирання робочої теки вирішують окремо." if status == "accepted" else
            "Виконавець виправляє названі вади й повторно подає здачу; " +
            ("копії здачі в history/ немає через перевищення межі розміру." if unarchived else
             "попередні редакції збережено в history/."),
    }, template_name="templates/acceptance.md")


def task_transition(root, task_id, action, evidence=None, reason=None, authority=None,
                    updated=None, op_id=None, expect_rev=None):
    if not isinstance(task_id, str) or not TASK_ID.fullmatch(task_id):
        return result(2, "ID роботи «{}» не підходить: потрібен вигляд <префікс>-<номер>, наприклад report-3.".format(task_id))
    def plan(snapshot, expected):
        _task_id(task_id)
        if action not in TRANSITIONS:
            raise RecordError("Невідома дія: {}.".format(action), 2)
        topic = _topic(snapshot)
        base = "records/" + task_id
        brief = snapshot.read(base + "/brief.md", "brief", task_id + "-brief")
        _expect(brief, expected)
        status = brief["header"]["status"]
        target = TRANSITIONS[action].get(status)
        if target is None:
            allowed = list(TRANSITIONS[action])
            raise RecordError("Доручення {} у стані {}, а команда task {} можлива лише {} {}.".format(
                task_id, status, action, "зі стану" if len(allowed) == 1 else "зі станів", ", ".join(allowed)))
        submitted = None
        if action in ("return", "cancel"):
            submitted = _rejected_delivery(snapshot, task_id)
        elif snapshot.exists(base + "/delivery.md"):
            submitted = snapshot.read(base + "/delivery.md", "delivery", task_id + "-delivery")
        if action == "start":
            checked = check_brief(brief["text"], task_id + "-brief")
            if checked["code"]:
                return checked
        if action in ("submit", "accept"):
            if submitted is None:
                raise RecordError("Здачі ще немає: запиши records/{}/delivery.md за шаблоном templates/delivery.md з теки "
                                  "плагіна й повтори.".format(task_id))
            checked = check_delivery(submitted["text"], brief["text"], task_id + "-delivery")
            if checked["code"]:
                return checked
        if action in ("start", "submit", "accept"):
            review = check_review_rounds(snapshot, task_id, brief["text"])
            if review["code"]:
                return review
        if action in ("return", "cancel"):
            _required(reason, "--reason")
        if action == "cancel":
            _required(authority, "--authority")
        update_note = ("Сторінку предмета не названо: чи її оновити, вирішує господар предмета. "
                       "На першій сторінці оновлено стан роботи.")
        if action == "accept":
            _required(evidence, "--evidence")
            previous = _last_submission(snapshot, task_id)
            if previous and previous.get("delivery_revision") != submitted["revision"]:
                raise RecordError("Здачу змінено після подання: поверни роботу й подай звірену редакцію знову.")
            if previous and previous.get("submitted_brief_revision") != brief["revision"]:
                raise RecordError("Доручення змінено після подання: поверни роботу й звір критерії перед повторним поданням.")
            if updated:
                relative = Path(updated).as_posix()
                if not relative.startswith("current/") or not relative.endswith(".md"):
                    raise RecordError("--updated має вказувати на сторінку предмета current/<назва>.md.", 2)
                page = snapshot.read(relative, "subject")
                if page["header"]["status"] != "active":
                    raise RecordError("Сторінка предмета {} не активна (status не active): вкажи в --updated чинну "
                                      "сторінку предмета (status: active).".format(relative))
                update_note = ("Той, хто приймає, назвав сторінку предмета [{}](../../{}), sha256 {}. "
                               "На першій сторінці оновлено стан роботи.").format(relative, relative, page["revision"])
        new_brief = replace_fields(brief["text"], status=target)
        details = {key: value for key, value in {"reason": reason, "evidence": evidence, "authority": authority,
                                                 "updated": updated, "from": status, "to": target}.items() if value is not None}
        if action == "submit":
            details["submitted_brief_revision"] = revision(new_brief)
        stem, event = _history(snapshot, task_id, action, topic, brief, details, submitted)
        if action in ("accept", "return"):
            accepted = action == "accept"
            text = _acceptance(task_id, topic["header"]["owner"], "accepted" if accepted else "returned",
                               "прийнято за названими доказами: " + lower_first(evidence) if accepted else
                               "повернуто: " + lower_first(reason) + ("; здача непридатна: " + submitted["defect"]
                                                                     if submitted and submitted.get("invalid") else ""),
                               evidence if accepted else "Перевірки не повторено командою повернення; причина: " + reason,
                               update_note if accepted else
                               "Сторінку предмета не оновлювали: роботу повернуто. На першій сторінці оновлено стан роботи.",
                               brief, submitted, ("Рішення записано командою від імені господаря теми ({}); його право "
                                                  "приймати звіряють із першою сторінкою теми.").format(topic["header"]["owner"]))
            snapshot.write(base + "/acceptance.md", text, document=True)
            if accepted:
                new_brief = new_brief.rstrip() + "\n\nЗакриття: [акт приймання](acceptance.md).\n"
        if action == "cancel":
            note = "# Рішення про скасування {}\n\nЗаписано від імені господаря теми: {}.\nЧас: {}.\nПричина: {}\nПовноваження: {}\n\nЗбережено [робочу теку](../../../work/{}/) і попередні редакції поряд із цим рішенням.\nПриймання не було. Чи потрібна нова робота, вирішує господар теми; робочу теку не видалено.\n".format(
                task_id, topic["header"]["owner"], event["at"], reason, authority, task_id)
            snapshot.write(stem + "-cancel.md", note)
            new_brief = new_brief.rstrip() + "\n\nСкасування: [рішення]({}); [збережена робота](../../work/{}/).\n".format(
                stem[len(base) + 1:] + "-cancel.md", task_id)
        snapshot.write(base + "/brief.md", new_brief, document=True)
        snapshot.write("topic.md", task_index(topic["text"], task_id, STATUS_WORDS[target]), document=True)
        next_step = {
            "start": "виконай доручення й запиши здачу в records/{}/delivery.md.".format(task_id),
            "submit": ("той, хто приймає, читає здачу й докази, тоді — agent-workflow task accept {0} --evidence \"…\" "
                       "чи agent-workflow task return {0} --reason \"…\".").format(task_id),
            "return": ("виправ названі вади, перевір здачу (agent-workflow task check {0} --delivery) і подай знову "
                       "(agent-workflow task submit {0}).").format(task_id),
            "accept": ("" if updated else "сторінку предмета оновлює її господар; ") +
                      "випуск, закриття сесії й прибирання робочої теки вирішують окремо.",
            "cancel": "зроблене лишилось у work/{}/; чи потрібна нова робота, вирішує господар теми.".format(task_id),
        }[action]
        return result(message="Доручення {}: {} ({}).".format(task_id, STATUS_WORDS[target], target), task_id=task_id,
                      status=target, revision=revision(new_brief), next_step=next_step)
    documents = ["records/{}/{}.md".format(task_id, kind) for kind in ("brief", "delivery", "acceptance")
                 if kind != "delivery" or action not in ("return", "cancel")]
    if updated:
        documents.append(updated)
    return execute(root, "task." + action, {"task_id": task_id, "evidence": evidence, "reason": reason,
                                            "authority": authority, "updated": updated}, plan, op_id, expect_rev,
                   documents=documents, primary="records/{}/brief.md".format(task_id))


def doc_check(paths):
    def check():
        documents = []
        codes = []
        for path in paths:
            try:
                checked = read_document(path)
                documents.append({"path": str(path), "code": 0, "kind": checked["header"]["kind"],
                                  "id": checked["header"]["id"], "status": checked["header"]["status"],
                                  "revision": checked["revision"]})
            except (RecordError, OSError) as exc:
                code = exc.code if isinstance(exc, RecordError) else 2
                codes.append(code)
                documents.append({"path": str(path), "code": code, "message": str(exc)})
        code = 2 if 2 in codes else (1 if codes else 0)
        return result(code, "Шапки всіх документів дійсні." if not code else "Є вади шапки чи невідомий формат:", documents=documents)
    return _call(check)


def topic_status(root):
    def inspect():
        topic = read_relative(root, "topic.md", "topic")
        tasks, states, errors = [], [], []
        journal_path = local_path(root, METADATA + "/journal.json")
        if journal_path.exists():
            try:
                if _journal(journal_path)["pending"]:
                    errors.append({"path": METADATA + "/journal.json", "code": 2,
                                   "message": "є незавершений запис; повтори початкову команду. При конфлікті прочитай "
                                              "журнал і припини решту запису через task recover --abandon."})
            except RecordError as exc:
                errors.append({"path": METADATA + "/journal.json", "code": exc.code, "message": str(exc)})
        records = local_path(root, "records")
        if records.exists():
            for name in sorted(list_names(records)):
                entry = records / name
                if entry.name.startswith(".") or entry.name == "state" or not entry.is_dir():
                    continue
                if not TASK_ID.fullmatch(entry.name):
                    continue
                try:
                    brief = _brief(root, entry.name)
                    delivery_path = local_path(root, "records/{}/delivery.md".format(entry.name))
                    acceptance_path = local_path(root, "records/{}/acceptance.md".format(entry.name))
                    returned = False
                    if acceptance_path.exists():
                        act = read_document(acceptance_path, "acceptance", entry.name + "-acceptance")
                        returned = act["header"]["status"] == "returned" and brief["header"]["status"] == "running"
                    tasks.append({"task_id": entry.name, "status": brief["header"]["status"], "owner": brief["header"]["owner"],
                                  "delivery": delivery_path.is_file(), "returned": returned, "revision": brief["revision"]})
                except RecordError as exc:
                    errors.append({"path": str(entry / "brief.md"), "code": exc.code, "message": str(exc)})
        state_dir = local_path(root, "records/state")
        if state_dir.exists():
            for name in sorted(list_names(state_dir)):
                if not name.endswith(".md"):
                    continue
                path = state_dir / name
                try:
                    doc = read_document(local_path(root, "records/state/" + path.name), "state")
                    states.append({"path": str(path), "id": doc["header"]["id"], "status": doc["header"]["status"], "revision": doc["revision"]})
                except RecordError as exc:
                    errors.append({"path": str(path), "code": exc.code, "message": str(exc)})
        groups = {status: [item["task_id"] for item in tasks if item["status"] == status]
                  for status in ("ready", "running", "submitted", "closed", "cancelled")}
        return result(2 if errors else 0, "Стан теми:" if not errors else "Стан теми визначено не повністю:",
                      topic_id=topic["header"]["id"], revision=topic["revision"], tasks=tasks, by_status=groups,
                      returned=[item["task_id"] for item in tasks if item["returned"]],
                      without_delivery=[item["task_id"] for item in tasks if item["status"] in ("running", "submitted") and not item["delivery"]],
                      states=states, errors=errors)
    return _call(inspect)


def state_new(root, name="session", op_id=None, expect_rev=None):
    if not isinstance(name, str) or not IDENTIFIER.fullmatch(name):
        return result(2, "Імʼя файла стану може містити лише латинські літери, цифри, крапку, дефіс і підкреслення й має "
                         "починатися з літери чи цифри.")
    def plan(snapshot, expected):
        topic = _topic(snapshot)
        _expect(topic, expected)
        relative = "records/state/" + name + ".md"
        if snapshot.exists(relative):
            snapshot.read(relative, "state")
            raise RecordError("Файл стану {} уже є: його не змінено.".format(relative))
        identifier = "state-" + uuid.uuid4().hex
        text = render_template(_template("session-state"), _fields("state", identifier, topic["header"]["owner"], "active"),
                               {"<тека теми>": "../.."}, template_name="templates/session-state.md")
        snapshot.write(relative, text, document=True)
        return result(message="Файл стану створено.", path=relative, id=identifier,
                      revision=revision(text), next_step="запиши в нього факти з джерелом і часом та наступний крок.")
    return execute(root, "state.new", {"name": name}, plan, op_id, expect_rev,
                   documents=("records/state/" + name + ".md",))


def state_path(root, name="session"):
    def locate():
        if not IDENTIFIER.fullmatch(name):
            raise RecordError("Імʼя файла стану може містити лише латинські літери, цифри, крапку, дефіс і підкреслення й "
                              "має починатися з літери чи цифри.", 2)
        read_relative(root, "topic.md", "topic")
        relative = "records/state/" + name + ".md"
        path = local_path(root, relative)
        if not path.exists():
            return result(2, "Файла стану {} ще немає.".format(relative), path=str(path),
                          next_step="створи його: agent-workflow state new --name {}.".format(name))
        checked = read_relative(root, relative, "state")
        return result(message=str(path), path=str(path), id=checked["header"]["id"], revision=checked["revision"])
    return _call(locate)
