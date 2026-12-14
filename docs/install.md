# Встановлення, оновлення й несправності

Цей довідник — частина [технічного набору](agent-setup.md).

Докладна версія [швидкого старту](../README.md#швидкий-старт): що потрібно, як встановити й перевірити плагін, як його
оновити, відкотити й видалити, що робити, коли щось не так, і як попросити допомоги.

Зміст: [Windows](#windows) · [середовище](#потрібне-середовище) · [встановлення](#встановлення) · [перевірка](#перевірка) ·
[оновлення](#оновлення) · [відкат](#відкат) · [видалення](#видалення) · [несправності](#якщо-щось-не-так) ·
[підтримка](#підтримка)

## Windows

На Windows пропусти встановлення повного плагіна `agent-workflow`. Він зроблений для Linux і macOS, а на Windows його
хуки можуть заблокувати інструменти Claude. Вибери, де працюватимеш у застосунку Claude.

- **Вкладка "Code".** На [GitHub](https://github.com/allright-com/agent-workflow) натисни зелену кнопку "Code" →
  "Download ZIP" і розпакуй архів. Скопіюй із нього папку `starter/` і назви копію за своєю справою. У новій розмові
  у вкладці "Code" вибери локальне середовище, натисни "Open folder…" і відкрий саме копію: оригінал знадобиться для
  наступних справ. У копії вже є інструкція та навички. [Як відкрити папку в Code](https://code.claude.com/docs/en/desktop-quickstart).
- **Cowork.** Відкрий "Customize" → "Plugins" (у новішому оформленні — одразу "Plugins") → "Add marketplace" і введи
  `allright-com/agent-workflow`. У "Discover" вибери `agent-workflow-kit` і натисни "Install". Репозиторій публічний,
  тож SSH-ключ і `gh auth` не потрібні. [Як додати маркетплейс у Cowork](https://claude.com/docs/cowork/guide/plugins#use-a-git-repository-as-a-marketplace).

Першу справу налаштуй за [посібником роботи в застосунку Claude](app.md).

### Якщо повний плагін заблокував інструменти

У локальній розмові у вкладці "Code" відкрий "+" біля поля вводу → "Plugins" → "Manage plugins". Вибери
`agent-workflow` і натисни "Disable plugin". Якщо меню показує "Add plugins", відкрий "Customize" або "Plugins"
у бічній панелі. Якщо плагін є в Cowork, відкрий "Customize" → "Plugins" → `agent-workflow` → "Disable plugin".
[Керування плагінами у вкладці Code](https://code.claude.com/docs/en/desktop#install-plugins).

Якщо в тебе є Claude Code у терміналі, вимкни плагін із PowerShell:

```powershell
claude plugin disable agent-workflow@agent-workflow
```

Вимкни всі увімкнені копії. Для кожної області можна повторити команду з відповідним `--scope user`,
`--scope project` або `--scope local`. Для `project` і `local` відкрий PowerShell у папці проєкту. Якщо плагін
обовʼязковий для організації, звернись до адміністратора. Відкрий нову розмову після вимкнення.
[Керування плагінами з термінала](https://code.claude.com/docs/en/plugins/install#manage-plugins-from-your-shell).

## Потрібне середовище

Ці вимоги стосуються повного плагіна `agent-workflow`.

- **Операційна система** — Linux; macOS передбачено й перевірено модульними тестами в CI, але живцем плагін там ще не
  запускали: перевірка встановлення там покаже «не перевірено».
- **Claude Code** — 2.1.312 або новіший; перевірено на 2.1.314. Версію покаже `claude --version`, оновить —
  `claude update`.
- **Python** — `python3` 3.9 або новіший у `PATH`: на ньому працюють хуки й команди. Версію покаже `python3 --version`.
  На macOS його дають Command Line Tools: `xcode-select --install`.

Перевірені версії записано в [compat.json](../compat.json).

### Доступ

`allright-com/agent-workflow` — публічний репозиторій на GitHub. Додавай його за HTTPS-адресою, для якої не потрібні
SSH-ключ чи `gh auth`. Ця команда має надрукувати перелік гілок і тегів:

```sh
git ls-remote https://github.com/allright-com/agent-workflow.git
```

## Встановлення

**Маркетплейс** — каталог плагінів, з якого Claude Code їх ставить; тут ним є сам цей репозиторій. У терміналі додай
маркетплейс, встанови плагін і команди `agent-workflow` та `aw`:

```sh
claude plugin marketplace add https://github.com/allright-com/agent-workflow.git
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
…

$ ~/.claude/plugins/marketplaces/agent-workflow/bin/agent-workflow setup
Команди agent-workflow і aw встановлено в ~/.local/bin.
```

- Перший `setup` запускай за повним шляхом: поза сесіями Claude Code команди плагіна в `PATH` немає, а `setup` якраз
  ставить її в `~/.local/bin`. Далі вона сама знаходить встановлену копію плагіна, навіть після оновлення.
- Без налаштувань діють типові значення. Щоб їх змінити, додай `--config KEY=VALUE` до `claude plugin install`
  або виконай `/plugin configure agent-workflow@agent-workflow` у відкритій сесії ([параметри](plugin.md#параметри)).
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

Після встановлення випуску 0.4.0 `doctor` має показати цю версію для плагіна й команди.

Історичний вивід збірки 0.1.0 на Linux; домашню теку скорочено до `~`:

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

Історичний вивід збірки 0.1.0 на Linux; «…» — пропущені рядки звичайної перевірки:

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
версія остання, навіть коли репозиторій змінився. Історичний вивід для 0.1.0, коли нової версії ще не було:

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

### Перехід з 0.3.0

1. Збережи стан незакінченої роботи й шляхи до доказів перед оновленням. Через зміну профілів менеджера, виконавця
   й дослідника `--resume` відхилить старі сесії.
2. Обери крок для свого способу встановлення.
   - **Повний плагін у терміналі.** Виконай `claude plugin marketplace update agent-workflow`, потім
     `claude plugin update agent-workflow@agent-workflow`.
   - **Набір у терміналі.** Виконай `claude plugin marketplace update agent-workflow`, потім
     `claude plugin update agent-workflow-kit@agent-workflow`.
   - **Набір у Cowork.** Кроки наживо не перевіряли, тож звір у своєму застосунку. Відкрий "Customize" → "Plugins"
     (або одразу "Plugins") і знайди `agent-workflow-kit` у маркетплейсі `allright-com/agent-workflow` за
     [кроками встановлення](app.md#15-cowork). Якщо доступна версія 0.4.0, встанови її. Якщо версії немає або її
     не видно, скористайся шляхом для ZIP плагіна.
   - **Плагін із ZIP у Cowork.** Спершу збережи окремо власні копії `SKILL.md` навичок `verify-result` і `work-journal`.
     Візьми ZIP зі [списку тегів](https://github.com/allright-com/agent-workflow/tags). Натисни "zip" біля тегу
     `agent-workflow--v0.4.0` й розпакуй архів. Звір поле `version` у `kit/.claude-plugin/plugin.json`. Коли значення
     дорівнює `0.4.0`, перенеси свої зміни в нові файли `kit/skills/` й запакуй вміст `kit/`.
     Звір у своєму застосунку, чи можна завантажити цей ZIP на сторінці "Plugins" за
     [кроками встановлення](app.md#15-cowork). Цей шлях наживо не перевіряли.
   - **Копія `starter/` або ZIP репозиторію.** Спершу збережи окремо власні копії `SKILL.md` навичок `verify-result` і
     `work-journal`. [Завантаж ZIP](https://github.com/allright-com/agent-workflow/tags) біля тегу `agent-workflow--v0.4.0` й
     розпакуй архів. У корені розпакованого репозиторію звір поле `version` у `.claude-plugin/plugin.json`. Коли значення
     дорівнює `0.4.0`, заміни два файли в `.claude/skills/` своєї робочої теки копіями з нового `starter/` і
     перенеси свої зміни зі збережених копій.
3. Перезапусти Claude. Для повного плагіна виконай `agent-workflow doctor` і звір [ліміт менеджера](plugin.md#спершу-відповідь-userpromptsubmit-pretooluse)
   (типово 5 хвилин, `0` вимикає), [дозволи MCP](plugin.md#дії-конекторів-pretooluse-mcp),
   [`commit_author`](plugin.md#атрибуція-комітів-pretooluse-bash) і [моделі `spawn`](plugin.md#spawn)
   (`opus` для виконавця, `sonnet` для дослідника). У `mcp_allow` тепер діють лише точні повні назви.
   Заміни шаблони з `*` та інші шаблони окремими значеннями у форматі `mcp__<сервер>__<дія>` для кожної
   перевіреної дії. Почни нову сесію зі збереженого стану.

## Відкат

Кожен опублікований випуск позначено тегом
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

Для Windows дивись [як вимкнути повний плагін](#якщо-повний-плагін-заблокував-інструменти).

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

Якщо `marketplace add` чи `update` повертає помилку, перевір HTTPS-доступ командою з розділу [Доступ](#доступ).
Коли додаєш маркетплейс у терміналі, вкажи повну HTTPS-адресу з розділу [Встановлення](#встановлення).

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
