# Встановлення, оновлення й несправності

Цей довідник — частина [технічного набору](agent-setup.md).

Докладна версія [швидкого старту](../README.md#швидкий-старт): що потрібно, як встановити й перевірити плагін, як його
оновити, відкотити й видалити, що робити, коли щось не так, і як попросити допомоги.

Зміст: [середовище](#потрібне-середовище) · [встановлення](#встановлення) · [перевірка](#перевірка) ·
[оновлення](#оновлення) · [відкат](#відкат) · [видалення](#видалення) · [несправності](#якщо-щось-не-так) ·
[підтримка](#підтримка)

## Потрібне середовище

- **Операційна система** — Linux або macOS. На macOS плагін ще не запускали: перевірка встановлення там покаже
  «не перевірено». Windows не підтримується.
- **Claude Code** — 2.1.312 або новіший; перевірено на 2.1.314. Версію покаже `claude --version`, оновить —
  `claude update`.
- **Python** — `python3` 3.9 або новіший у `PATH`: на ньому працюють хуки й команди. Версію покаже `python3 --version`.
  На macOS його дають Command Line Tools: `xcode-select --install`.

Перевірені версії записано в [compat.json](../compat.json).

### Доступ

`allright-com/agent-workflow` — репозиторій організації на GitHub, і тобі потрібен доступ на читання до нього. Claude
Code клонує його з обліковими даними git цієї машини: спершу через SSH, а якщо не вийшло — через HTTPS (так поводиться
Claude Code 2.1.314). Тож потрібне одне з двох:

- SSH-ключ, доданий на GitHub;
- помічник облікових даних git (credential helper) для HTTPS, наприклад GitHub CLI: `gh auth login`, потім
  `gh auth setup-git`.

Перевір, що git бачить репозиторій; досить, щоб одна з двох команд надрукувала перелік гілок і тегів без помилки:

```sh
git ls-remote git@github.com:allright-com/agent-workflow.git
git ls-remote https://github.com/allright-com/agent-workflow.git
```

## Встановлення

**Маркетплейс** — каталог плагінів, з якого Claude Code їх ставить; тут ним є сам цей репозиторій. У терміналі додай
маркетплейс, встанови плагін і команди `agent-workflow` та `aw`:

```sh
claude plugin marketplace add allright-com/agent-workflow
claude plugin install agent-workflow@agent-workflow
~/.claude/plugins/marketplaces/agent-workflow/bin/agent-workflow setup
```

Справжній вивід на Linux із Claude Code 2.1.314; «…» — пропущені рядки прогресу, домашню теку скорочено до `~`:

```text
$ claude plugin marketplace add allright-com/agent-workflow
…
✔ Successfully added marketplace: agent-workflow (declared in user settings)

$ claude plugin install agent-workflow@agent-workflow
Installing plugin "agent-workflow@agent-workflow"...✔ Successfully installed plugin: agent-workflow@agent-workflow (scope: user)
6 userConfig options not yet set — run /plugin configure agent-workflow@agent-workflow in Claude Code, or pass --config KEY=VALUE.

$ ~/.claude/plugins/marketplaces/agent-workflow/bin/agent-workflow setup
Команди agent-workflow і aw встановлено в ~/.local/bin.
```

- Перший `setup` запускай за повним шляхом: поза сесіями Claude Code команди плагіна в `PATH` немає, а `setup` якраз
  ставить її в `~/.local/bin`. Далі вона сама знаходить встановлену копію плагіна, навіть після оновлення.
- «6 userConfig options not yet set» — так і має бути: без налаштувань діють типові значення
  ([параметри](plugin.md#параметри)).
- Якщо `~/.local/bin` немає в `PATH`, `setup` надрукує рядок `export PATH=…`. Додай його в `~/.zshrc` чи `~/.bashrc` і
  відкрий новий термінал. Іншу теку для команд задає `--bin-dir <тека>`.
- Якщо задано `CLAUDE_CONFIG_DIR`, перший `setup` —
  `"$CLAUDE_CONFIG_DIR"/plugins/marketplaces/agent-workflow/bin/agent-workflow setup`.
- Якщо маркетплейс додано з локальної теки (`claude plugin marketplace add <тека>`), копії в `marketplaces/` немає:
  перший `setup` — `<тека>/bin/agent-workflow setup`.
- Поки плагін увімкнено, без `python3` Claude Code відхиляє виклики інструментів у всіх сесіях, не лише в сесіях ролей:
  див. [«Немає python3»](#немає-python3).
- Плагін діє лише в сесіях Claude Code, запущених після встановлення: відкриті сесії перезапусти.

## Перевірка

```sh
agent-workflow doctor
```

Команда перевіряє `python3`, ОС, версію Claude Code проти `compat.json`, чи встановлено й увімкнено плагін, чи
зареєстровано його хуки, політику хуків у налаштуваннях, команди `agent-workflow` і `aw` в `PATH` та службову теку
плагіна. Без `--live` нічого платного вона не запускає. Що саме читає кожна перевірка — [doctor](plugin.md#doctor).

Справжній вивід поточної збірки 0.1.0 на Linux; домашню теку скорочено до `~`:

```text
Проблем не знайдено, але не все перевірено.
  гаразд         python3 для хуків: /usr/bin/python3 — 3.14.8
  гаразд         Операційна система: Linux
  гаразд         Claude Code: 2.1.314, перевірена версія
  гаразд         Плагін: agent-workflow@agent-workflow 0.1.0, увімкнено (user)
  гаразд         Хуки плагіна: зареєстровано на 10 подій; якщо хук межі впаде, дію буде заборонено, а не пропущено
  гаразд         Політика хуків: у перевірених файлах користувача, проєкту, локальних і керованих налаштувань обмежень не знайдено
  гаразд         Команда agent-workflow: ~/.local/bin/agent-workflow → agent-workflow 0.1.0 (~/.claude/plugins/cache/agent-workflow/agent-workflow/0.1.0)
  гаразд         Команда aw: ~/.local/bin/aw → agent-workflow 0.1.0 (~/.claude/plugins/cache/agent-workflow/agent-workflow/0.1.0)
  гаразд         Службова тека плагіна: ~/.local/state/agent-workflow
  не перевірено  Жива перевірка хуків: не запускалась; запусти: agent-workflow doctor --live (платно, один короткий claude -p)
```

Кожен рядок має один із трьох станів:

- «гаразд» — перевірено й працює;
- «проблема» — не працюватиме, а що робити, сказано в тому самому рядку;
- «не перевірено» — перевірка не дала відповіді: так буває, зокрема, з живою перевіркою, на macOS і з версією
  Claude Code, якої немає в `compat.json`.

Код виходу: 0 — усе гаразд; 1 — є проблема; 2 — проблем немає, але щось не перевірено; 3 — бракує Python чи Claude
Code. Без живої перевірки типовий результат на Linux — код 2, як у виводі вище.

### Жива перевірка

Вона доводить, що хуки справді спрацьовують. `agent-workflow doctor --live` запускає один короткий `claude -p` на
Claude Haiku в тимчасовій темі: сесія має записати файл у робочій теці й спробувати записати поза нею. Це платний
запуск. Очікуються два рядки «гаразд» — «Жива перевірка хуків» і «Межа запису» — і рядок із вартістю.

Справжній вивід поточної збірки 0.1.0 на Linux; «…» — пропущені рядки звичайної перевірки:

```text
…
  гаразд         Жива перевірка хуків: хуки спрацювали на SessionStart, UserPromptSubmit, PreToolUse, Stop; тривала 7 с
  гаразд         Межа запису: write_scope дозволив власний запис (вміст перевірено) й відхилив зовнішній; зайвого файла немає
Вартість живої перевірки: 0,0162 $.
```

Вартість і тривалість — вимір одного прогону.

## Оновлення

У терміналі:

```sh
claude plugin marketplace update agent-workflow
claude plugin update agent-workflow@agent-workflow
```

Нову версію ці команди принесуть, лише якщо автори підвищили `version` у маніфесті плагіна. Інакше `update` скаже, що
версія остання, навіть коли репозиторій змінився. Вивід, коли нової версії немає:

```text
$ claude plugin marketplace update agent-workflow
Updating marketplace: agent-workflow...Refreshing marketplace cache (timeout: 120s)…
✔ Successfully updated marketplace: agent-workflow

$ claude plugin update agent-workflow@agent-workflow
Checking for updates for plugin "agent-workflow@agent-workflow"…
✔ agent-workflow is already at the latest version (0.1.0).
```

Після оновлення перезапусти сесії Claude Code; команди з `setup` самі знайдуть нову копію плагіна. Якщо оновлення
змінило текст ролі чи її налаштування, `--resume` не продовжить сесію, розпочату до оновлення: запуск відмовить. Тоді
почни нову сесію, а стан передай через файл стану.

## Відкат

Поки випуск один (0.1.0), відкочуватися нема куди. Коли їх стане більше: кожен випуск позначено тегом
`agent-workflow--v<версія>`, номери — у [CHANGELOG.md](../CHANGELOG.md). Відкат описано за документацією Claude Code, на
практиці його не перевіряли. Прибери маркетплейс, додай його знову з тегом попередньої версії й перевстанови плагін:

```sh
claude plugin marketplace remove agent-workflow
claude plugin marketplace add allright-com/agent-workflow#agent-workflow--v<попередня версія>
claude plugin install agent-workflow@agent-workflow
```

## Видалення

У терміналі, у такому порядку: команди запускаються з копії плагіна, тож прибирай їх першими. `plugin uninstall`
прибирає плагін разом із його збереженими параметрами; маркетплейс прибирай, якщо він більше не потрібен.

```sh
agent-workflow setup --uninstall
claude plugin uninstall agent-workflow@agent-workflow
claude plugin marketplace remove agent-workflow
```

Вивід; домашню теку скорочено до `~`:

```text
$ agent-workflow setup --uninstall
Команди agent-workflow і aw прибрано з ~/.local/bin.
Лишається службова тека плагіна ~/.local/state/agent-workflow: записи запусків, реєстр сесій і журнал хуків. Видали її сам, якщо вони не потрібні.
Теки тем і їхні файли не змінено.
Плагін видаляють окремо, командою Claude Code: claude plugin uninstall agent-workflow@agent-workflow

$ claude plugin uninstall agent-workflow@agent-workflow
✔ Successfully uninstalled plugin: agent-workflow (scope: user)

$ claude plugin marketplace remove agent-workflow
✔ Successfully removed marketplace: agent-workflow
```

`setup --uninstall` прибирає лише ті команди, які встановив сам; транскрипти Claude Code теж лишаються.

## Якщо щось не так

### `doctor` каже «проблема»

Кожен такий рядок сам каже, що зробити. Найчастіше:

- **плагін не встановлено чи вимкнено** — `claude plugin install agent-workflow@agent-workflow` або
  `claude plugin enable agent-workflow@agent-workflow`, потім перезапусти сесії;
- **стара версія Claude Code** — онови її: `claude update`;
- **команда `agent-workflow` з іншої копії** — повтори
  `~/.claude/plugins/marketplaces/agent-workflow/bin/agent-workflow setup`;
- **службова тека плагіна недоступна для запису** — перевір права на неї або задай іншу змінною `AW_STATE_DIR`.

### `doctor` каже «не перевірено»

Так буває з новою версією Claude Code, якої немає в `compat.json`, на macOS, де плагін ще не запускали, і коли жива
перевірка не запускалась. В усіх трьох випадках запусти `agent-workflow doctor --live`: один короткий платний запуск
покаже, чи спрацьовують хуки.

### Немає `python3`

Поки плагін увімкнено, Claude Code відхиляє виклики інструментів у всіх сесіях: коли хук, що перевіряє дії, не
запустився, дію заборонено.
Встанови Python 3.9 чи новіший (на macOS — `xcode-select --install`) або тимчасово вимкни плагін:
`claude plugin disable agent-workflow@agent-workflow`. `doctor` покаже, який `python3` бачить система.

### Політика організації вимикає хуки плагінів

- **`allowManagedHooksOnly`** — хуки плагінів не запускаються. Попроси адміністратора ввімкнути цей плагін примусово:
  `"agent-workflow@agent-workflow": true` в `enabledPlugins` керованих налаштувань.
- **`disableAllHooks`** вимикає всі хуки, зокрема хуки плагіна: у своїх налаштуваннях цей параметр прибери, а в
  керованих змінити його може лише адміністратор.

`doctor` назве обидва; обходити політику не треба. Політику, доставлену MDM на macOS, `doctor` не читає: її вплив
покаже лише `doctor --live`.

### Репозиторій недоступний

`marketplace add` чи `update` падає, коли git на машині не має доступу до `allright-com/agent-workflow`. Перевір обидва
шляхи, якими клонує Claude Code, — команди в розділі [«Доступ»](#доступ). Для SSH потрібен ключ, доданий на GitHub;
для HTTPS — помічник облікових даних, наприклад `gh auth login` і `gh auth setup-git`.

### Агент стоїть і чекає

`agent-workflow agents` покаже «чекає людину» з причиною. Запит дозволу в сесії, запущеній через `start`, бачить і
підтверджує лише людина в терміналі цієї сесії. Фонова сесія (`spawn`) діалогів не показує: дія поза дозволами ролі
відхиляється, і виконавець має назвати її в здачі — файлі з результатом і доказами.

### Інші несправності

- **Фонова сесія завершилась одразу** — причина в `work/<id>/session-<ID сесії>.stderr.log`; точний шлях друкує
  `spawn`.
- **Хук пише «… дав збій»** — запусти `agent-workflow doctor`; подробиці помилки — у журналі хуків
  `logs/hooks-<дата>.jsonl` службової теки плагіна: `~/.local/state/agent-workflow`, на macOS —
  `~/Library/Application Support/agent-workflow`.
- **Назва `aw` уже зайнята іншою програмою** — `setup` її не чіпає; користуйся повною назвою `agent-workflow`.

## Підтримка

Версія плагіна — у [CHANGELOG.md](../CHANGELOG.md), перевірені версії Claude Code й ОС — у
[compat.json](../compat.json). Питання й вади пиши в issues цього репозиторію й додай вивід:

```sh
agent-workflow doctor --json
```

У ньому — шляхи твоєї машини, зокрема домашня тека з іменем користувача. Переглянь вивід перед тим, як надсилати, і
заміни те, чого не хочеш показувати.
