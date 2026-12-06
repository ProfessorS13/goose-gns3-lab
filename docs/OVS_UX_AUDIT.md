# Как оператор настраивает OVS в GOOSE Lab

**Состояние на 2 декабря 2026 года.** Оператор веб-панели применяет VLAN и зеркало сразу к одному мосту, выходной QoS — отдельно к выбранному порту. Повторить профиль НПС сразу на всех рабочих выходах проекта позволяет CLI. Сейчас у звезды пять выходов, у каскада семь. У трёх мостов совпадают настройки портов, которые проверяет независимый отчёт. [assets/panel/panel.js:4364](../assets/panel/panel.js#L4364) · [assets/panel/panel.js:4939](../assets/panel/panel.js#L4939) · [tools/nps_cascade_qos.py:104](../tools/nps_cascade_qos.py#L104) · [Снимки 12 портов](../../GOOSE-шаг3/qos-12.json)

**Главный риск ручной работы.** При редактировании только скорости просматриваемый план для `tap-bg-cascade` также включает GRO/GSO и снимает явное `priority-tags=always`. Сохранённая конфигурация после предпросмотра осталась на 100 Мбит/с. Ниже приведены исходный запрос, результат и место, где расширенная форма теряет поле измерительного профиля. [assets/panel/panel.js:3752](../assets/panel/panel.js#L3752) · [tools/ovs_tc.py:448](../tools/ovs_tc.py#L448) · [Реальный план](../../GOOSE-шаг3/ux-form-preview.json)

Подписи, условия доступности элементов и число действий установлены по обработчикам панели. Примеры GET, preview и идемпотентного применения взяты из журнала HTTP на выделенной ВМ. Положительные и отрицательные результаты калибровки вынесены в отдельную таблицу. [Обмен с API](../../GOOSE-шаг3/bg-http-qos-noop.json) · [Калибровка и A/B](../../GOOSE-шаг3/Калибровка-100М.md)

### Какие мосты выбирать на схеме

| Проект GNS3 | Надпись узла | Мост Linux | Выходы в проверенном профиле |
|---|---|---|---|
| `goose-demo-3uso-1kc` | `OVS` | `br-g868d722a` | `tap-868d722a0` … `tap-868d722a3`, `tap-bg-star` |
| `goose-nps-cascade-dev` | `OVS-far` | `br-s5e9197f58d` | `tap-s5e9197f500` (КЦ), `tap-s5e9197f501` (УСО-3), `tap-bg-cascade`, `tap-nps-far` |
| `goose-nps-cascade-dev` | `OVS` | `br-g0cb5c3a12e` | `tap-0cb5c3a12e0` (УСО-1), `tap-0cb5c3a12e1` (УСО-2), `tap-nps-near` |

При выборе узла `OVS` имя проекта различает звезду и ближний мост каскада. Имена обоих концов veth соответствуют портам разных мостов. [tools/nps_cascade_qos.py:14](../tools/nps_cascade_qos.py#L14) · [tools/background_node.py:15](../tools/background_node.py#L15) · [Снимок звезды](../../GOOSE-шаг3/bg-star-result.json) · [Снимок каскада](../../GOOSE-шаг3/bg-cascade-result.json)

## Как открыть инспектор и применить изменение

Разбор штатного веб-интерфейса по исходникам стенда. SHA-256 файла `assets/panel/panel.js` — `415ae3c41d33f064199769bc79363b902cbb25c7826df001a48af28287f896bc`. Числа ниже получены подсчётом действий в обработчиках интерфейса. Это оценка пути, а не хронометраж пользовательской сессии.

1. В GNS3 Web нажать **GOOSE Lab**, затем имя нужного проекта в окне **Проекты контроллера стенда**. Откроется схема по адресу `/static/web-ui/server/<server>/project/<project_id>`. Идентификатор сервера берётся из настроек текущего браузера. Если сервер ещё не зарегистрирован, каталог предлагает **Открыть контроллер стенда в GNS3**. Для уже открытого проекта начать со следующего действия. [assets/panel/application.js:33](../assets/panel/application.js#L33), [assets/panel/application.js:106](../assets/panel/application.js#L106), [assets/panel/application.js:239](../assets/panel/application.js#L239)
2. Обычным щелчком выбрать узел OVS на схеме при выключенном инструменте создания линии. Справа открывается **Инспектор схемы**, сразу в режиме редактирования. В новом инспекторе выбрана вкладка **Порты, VLAN и QoS**. Второй мост каскада выбирается на схеме или в списке **Элемент схемы**. Есть также двойной щелчок по узлу. [assets/panel/panel.js:4089](../assets/panel/panel.js#L4089), [assets/panel/panel.js:4611](../assets/panel/panel.js#L4611), [assets/panel/panel.js:5092](../assets/panel/panel.js#L5092), [assets/panel/panel.js:5124](../assets/panel/panel.js#L5124)
3. Для **выходного QoS** нажать имя нужного порта в таблице, в секции **Выходной QoS** изменить параметр, нажать **Проверить и показать изменения**, проверить порт и план, нажать **Применить QoS**. Повторить для каждого выхода. Выбор соседней строки меняет адресата формы. Панель может автоматически выбрать первый выход с действующей конфигурацией. [assets/panel/panel.js:3151](../assets/panel/panel.js#L3151), [assets/panel/panel.js:4381](../assets/panel/panel.js#L4381), [assets/panel/panel.js:4433](../assets/panel/panel.js#L4433), [assets/panel/panel.js:4549](../assets/panel/panel.js#L4549)
4. Для **VLAN, входного ограничения и зеркала** внести изменения на нужных строках одного моста, нажать **Просмотреть изменения OVS**, проверить список **Изменения OVS**, нажать **Применить к OVS**. Одна форма передаёт объект настроек моста. На втором мосту каскада требуется собственное подтверждение. [assets/panel/panel.js:3212](../assets/panel/panel.js#L3212), [assets/panel/panel.js:4240](../assets/panel/panel.js#L4240), [assets/panel/panel.js:4922](../assets/panel/panel.js#L4922), [assets/panel/panel.js:4961](../assets/panel/panel.js#L4961)

**Единица подсчёта** — одна осмысленная активация контрола или изменение значения одного поля. Ввод числа в поле считается одним действием. Просмотр результата и автоматическое обновление не добавляют действий. Пример для QoS предполагает уже действующий профиль и одно реальное изменение скорости на каждом из выбранных выходов. Для VLAN предполагается одно изменение видимого свойства в каждой строке. В обоих примерах оператор явно выбирает каждую строку. Формулы при старте с панели инструментов GNS3 Web — `2 + B + 4P` для QoS и `2 + 3B + 2P` для VLAN, где B — число мостов, P — число портов.

| Область | B / P | QoS от GNS3 Web / от открытого проекта | Пары preview + apply для QoS | VLAN от GNS3 Web / от открытого проекта | Пары preview + apply для VLAN |
|---|---:|---:|---:|---:|---:|
| Один порт одного моста | 1 / 1 | 7 / 5 | 1 | 7 / 5 | 1 |
| Все P выходов одного моста | 1 / P | 3 + 4P / 1 + 4P | P | 5 + 2P / 3 + 2P | 1 |
| Звезда, пять выходов | 1 / 5 | **23 / 21** | **5** | **15 / 13** | **1** |
| Каскад, семь выходов двух мостов | 2 / 7 | **32 / 30** | **7** | **22 / 20** | **2** |

Каждое дополнительное изменённое поле и каждое необходимое раскрытие секции добавляют по одному действию. Если автоматически выбран нужный порт, явный выбор можно опустить. Для уже совпадающего и подтверждённого QoS изменений к применению нет. Для разошедшегося профиля предпросмотр доступен даже без редактирования формы. Числа в таблице относятся к изменению значения, а полное ручное создание профиля с нуля требует заполнить дополнительные поля ниже. [assets/panel/panel.js:4443](../assets/panel/panel.js#L4443), [assets/panel/panel.js:4521](../assets/panel/panel.js#L4521)

Если начать с пустого порта и вручную воспроизвести **редактируемую часть** принятого профиля, для одного порта получается 18 действий после выбора моста. В расчёт входят выбор строки, включение Linux HTB / ETS, скорость, раскрытие настроек, выбор одной строгой полосы, четыре лимита FIFO, два изменённых кванта (третий уже 1514), карта PCP, default Q3, очистка начальной привязки нетегированного GOOSE к Q0, burst, cburst, preview и apply. Это **91 действие для звезды и 128 для каскада** от открытой схемы при тех же допущениях. Отдельно проверяются VLAN и скрытые от формы параметры модели и offload. [assets/panel/panel.js:3752](../assets/panel/panel.js#L3752), [assets/panel/panel.js:3838](../assets/panel/panel.js#L3838), [assets/panel/panel.js:4489](../assets/panel/panel.js#L4489)

## Карта элементов интерфейса OVS

### Навигация, состав портов, VLAN и зеркало

| Видимая подпись | Тип, начальное значение и действие | Где в исходниках |
|---|---|---|
| **Элемент схемы**. **Порты, VLAN и QoS** / **Зеркалирование** | Список узлов и две вкладки инспектора OVS. **← Состояние** возвращает к сводке, **Настроить** открывает форму из сводки. Для отдельной карточки надпись кнопки возврата — **← Схема**. **На полотно**, **Свернуть** / **Развернуть**, **Закрыть панель** управляют отображением. При закрытии с правками выводится подтверждение. | [assets/panel/panel.js:4076](../assets/panel/panel.js#L4076), [assets/panel/panel.js:4289](../assets/panel/panel.js#L4289), [assets/panel/panel.js:4611](../assets/panel/panel.js#L4611) |
| **Найти порт**. **Порт**, **Подключение**, **VLAN**, **QoS, кбит/с** | Поле поиска изначально пусто, подсказка **Имя, TAP или устройство**. Фильтруются имя, метка или имя соседа без учёта регистра. Порт выбирается кнопкой с названием. Если метка отличается, рядом выводится фактический TAP. При отсутствии соседа показывается **Свободен** или **Без привязки**. | [assets/panel/panel.js:3112](../assets/panel/panel.js#L3112), [assets/panel/panel.js:3141](../assets/panel/panel.js#L3141) |
| **+ Порт**, **Имя нового TAP**, **Создать порт** | Раскрываемая форма. Новое имя обязательно, до 15 символов, подсказка `tap-monitor`. Заданный шаблон требует `tap-`, затем строчную латинскую букву и до 10 букв, цифр, подчёркиваний или дефисов. Создание выполняется своим запросом. | [assets/panel/panel.js:3114](../assets/panel/panel.js#L3114), [assets/panel/panel.js:3125](../assets/panel/panel.js#L3125), [assets/panel/panel.js:4875](../assets/panel/panel.js#L4875) |
| **Имя порта и входное ограничение**, **Имя порта в GNS3**, **Переименовать**, **Удалить порт** | Детали выбранной строки. Метка порта Cloud предзаполнена текущим именем, обязательна, максимум 48 символов. Удаление предусмотрено для съёмного порта. При подключённой линии кнопка заблокирована с подсказкой **Сначала отсоедините линию от порта.** Есть подтверждение удаления. Состав портов меняется после применения или сброса черновика моста. | [assets/panel/panel.js:3184](../assets/panel/panel.js#L3184), [assets/panel/panel.js:3201](../assets/panel/panel.js#L3201), [assets/panel/panel.js:4877](../assets/panel/panel.js#L4877) |
| **Режим VLAN**, **VID**, **Trunk VID · пусто для всех**, **Priority tags на выходе (VID 0)** | Режим из текущей конфигурации, список `access / trunk / native-tagged / native-untagged` плюс неизвестный текущий режим. VID — число для всех режимов кроме trunk. Переход на trunk очищает VID, выход из trunk подставляет 1 при пустом VID. Список trunk VID доступен вне access, вход в access его очищает. Priority tags — `never / if-nonzero / always`, поле скрыто в native-tagged. Для VID форма не задаёт HTML-границы min/max. | [assets/panel/panel.js:3037](../assets/panel/panel.js#L3037), [assets/panel/panel.js:3215](../assets/panel/panel.js#L3215) |
| **Входной лимит, кбит/с · 0 без лимита**, **Допустимая пачка, кбит** | Два числовых поля входного policing, предзаполнены текущими значениями, появляются при `rate !== null`. У пачки единица **кбит**, у HTB на выходе единица **байт**. | [assets/panel/panel.js:3239](../assets/panel/panel.js#L3239) |
| **Зеркалирование**, **Порт назначения**, **Направление на порту** | Флажок отражает наличие зеркала. При включении нового зеркала выход пуст, приём и передача пусты. Выход выбирается из портов моста. Для каждого порта отдельный список **Выключено / Вход в OVS / Выход из OVS / Оба направления**. Выбор порта назначения убирает его из обоих списков источников и блокирует его направление. Подсказка **Порт назначения используется только для зеркалирования.** | [assets/panel/panel.js:3260](../assets/panel/panel.js#L3260), [assets/panel/panel.js:3276](../assets/panel/panel.js#L3276), [assets/panel/panel.js:3293](../assets/panel/panel.js#L3293) |
| **Редактировать JSON** / **Вернуться к форме**, **Проверить**, **Просмотреть изменения OVS**, **Перечитать OVS**, **Применить к OVS** | JSON содержит настройки VLAN, входного ограничения и зеркала. Собственное дерево QoS редактируется в соседней секции. Перечитывание спрашивает подтверждение на замену несохранённых параметров. В preview по мосту показаны старые и новые значения и отдельные направления зеркала. При пустом плане показывается **Изменений для применения нет.** | [assets/panel/panel.js:4223](../assets/panel/panel.js#L4223), [assets/panel/panel.js:4354](../assets/panel/panel.js#L4354), [assets/panel/panel.js:4922](../assets/panel/panel.js#L4922), [assets/panel/panel.js:4992](../assets/panel/panel.js#L4992) |

В каталоге также есть кнопки **Закрыть** и **Обновить список**. В режиме **← Состояние** карточка OVS показывает **Порты**, количество по каждому режиму VLAN, **Зеркало** при его наличии и **Карта портов** со статусом подключения, присутствием на мосту и состоянием интерфейса Linux. Боковую панель можно изменить за границу **Ширина инспектора**, перетаскиванием или стрелками. Двойной щелчок восстанавливает ширину. У вынесенной карточки отдельные кнопки **−**, процент масштаба, **+**, **Авто**, **▴** / **▾**, **×** и угловая ручка **◢**. [assets/panel/application.js:129](../assets/panel/application.js#L129), [assets/panel/panel.js:342](../assets/panel/panel.js#L342), [assets/panel/panel.js:3688](../assets/panel/panel.js#L3688), [assets/panel/panel.js:3931](../assets/panel/panel.js#L3931), [assets/panel/panel.js:4006](../assets/panel/panel.js#L4006)

### Выходной QoS, HTB и ETS

При открытии порта форма загружает его сохранённую конфигурацию. Значения для пустого порта и значения действующего профиля различаются. Для пустого порта исходный режим — **Выключен**, скорость не задана. Если включить **Linux HTB / ETS** при отсутствии сохранённых настроек, редактор подготовит четыре полосы по 16 384 байта, ноль строгих полос, кванты DRR по 1514 байт, PCP `[1,1,2,2,0,0,3,3]`, default Q1, нетегированный GOOSE в Q0, тегированный GOOSE по PCP, параметры HTB **Авто**. При открытии сохранённого профиля редактор подставляет прочитанные значения. [assets/panel/panel.js:3749](../assets/panel/panel.js#L3749), [assets/panel/panel.js:4387](../assets/panel/panel.js#L4387)

| Точная подпись | Тип, единицы, условия и ограничения |
|---|---|
| **Режим очереди** | Список. **Выключен** доступен всегда. **Linux HTB / ETS** появляется при поддержке tc или сохранённом tc-профиле и схеме версии ≥2. Для старой схемы tc варианты — **Linux ETS · четыре полосы DRR** и **Linux ETS · строгий приоритет полосы 0**. При ранее настроенном OVSDB QoS доступны **Общая очередь** и **Отдельная очередь GOOSE**. При выключении действующего tc-профиля план предусматривает снятие дерева. [assets/panel/panel.js:4387](../assets/panel/panel.js#L4387), [assets/panel/panel.js:4405](../assets/panel/panel.js#L4405), [assets/panel/panel.js:4489](../assets/panel/panel.js#L4489) |
| **Выход из OVS, кбит/с** | Обязательное целое при включённом режиме. Минимум 1 для расширенного tc и 2 в остальных режимах, максимум 10 000 000. Для профиля 100 Мбит/с вводится **100000**. Это шейпер выбранного выхода. При просмотре фактической скорости и потолка единица меняется на бит/с. [assets/panel/panel.js:4410](../assets/panel/panel.js#L4410), [assets/panel/panel.js:4464](../assets/panel/panel.js#L4464), [assets/panel/panel.js:3794](../assets/panel/panel.js#L3794) |
| **Гарантия GOOSE, кбит/с** | Только **Отдельная очередь GOOSE**. Целое от 1 до выходной скорости минус 1, обязательно, берётся из профиля или пусто. Подсказка **Гарантия выделяет полосу GOOSE при конкуренции за выход.** [assets/panel/panel.js:4414](../assets/panel/panel.js#L4414), [assets/panel/panel.js:4453](../assets/panel/panel.js#L4453), [assets/panel/panel.js:4478](../assets/panel/panel.js#L4478) |
| **Буфер каждой очереди, байт** | Только старый tc-редактор. Необязательное целое, 2048–16 777 216. Подсказка пустого поля **16384 · настройка стенда**. Если старый сервер поддерживает только четырёхполосный профиль, сообщение указывает, где смотреть карту PCP и параметры ядра. [assets/panel/panel.js:4418](../assets/panel/panel.js#L4418), [assets/panel/panel.js:4476](../assets/panel/panel.js#L4476) |
| **Полосы ETS, классификация и HTB**. **Количество полос**, **Строгих полос с номера 0** | Раскрываемая секция расширенного режима. Два списка, число полос N от 1 до 16, число строгих от 0 до N. Строгими становятся первые полосы начиная с Q0. При уменьшении N лишние очереди удаляются из формы, при увеличении добавляются FIFO по 16384 байта и недостающие DRR-кванты по 1514 байт. [assets/panel/panel.js:3829](../assets/panel/panel.js#L3829), [assets/panel/panel.js:3838](../assets/panel/panel.js#L3838) |
| **Полоса N · строгая** / **Полоса N · DRR**. **Лимит**, **Единица**, **Квант DRR, байт** | **Лимит** обязателен, целое 1–4 294 967 295. Список **байты / пакеты** выбирает размер FIFO в байтах или пакетах. При смене единицы число сохраняется без пересчёта. В профиле с bfifo нужна единица **байты** и значение **131072** отдельно в каждой полосе. **Квант DRR, байт** виден только для DRR, обязателен, в форме тот же диапазон. Подсказка предупреждает о диапазоне современных ядер 256–1 048 576 байт. Для Q1/Q2/Q3 используются **6056 / 3028 / 1514**, для строгой Q0 поле отсутствует. [assets/panel/panel.js:3897](../assets/panel/panel.js#L3897) |
| **Классификация на выходе**. **Полосы для PCP 0–7 по порядку, через запятую** | Текстовое поле. Парсер принимает десятичные целые через запятую, окружающие пробелы допустимы. Восемь значений, каждое от 0 до N−1. Сообщение при прочих значениях — **Укажите восемь номеров полос от 0 до …** Для принятой карты ввести **3, 2, 1, 1, 0, 0, 0, 0**. [assets/panel/panel.js:3078](../assets/panel/panel.js#L3078), [assets/panel/panel.js:3864](../assets/panel/panel.js#L3864) |
| **Полоса по умолчанию**, **Полоса для нетегированного GOOSE**, **Полоса для тегированного GOOSE** | Целые номера 0…N−1. Первая обязательна, в действующем плане Q3. Два переопределения необязательны, подсказки для пустого ввода **По умолчанию** и **По PCP** соответственно. Пустое поле сериализуется как `null`. Нетегированная классификация и PCP тегированного кадра задаются независимо. [assets/panel/panel.js:3760](../assets/panel/panel.js#L3760), [assets/panel/panel.js:3876](../assets/panel/panel.js#L3876) |
| **HTB**. **Burst, байт**, **Cburst, байт**, **Quantum, байт** | Три необязательных целых 1–4 294 967 295, пустое поле с подсказкой **Авто** удаляет соответствующий ключ. Профиль стенда задаёт **32768** для burst и cburst. Третий параметр относится к классу HTB. Кванты DRR задаются выше, по одной величине на полосу. Отдельных редактируемых `ceil`, classid и root default редактор не предоставляет. [assets/panel/panel.js:3835](../assets/panel/panel.js#L3835), [assets/panel/panel.js:3888](../assets/panel/panel.js#L3888), [assets/panel/panel.js:3913](../assets/panel/panel.js#L3913) |

### Проверка, расхождения и показания ядра

| Элемент | Что видит оператор |
|---|---|
| **Проверить и показать изменения**, **Применить QoS**, **Обновить счётчики** | Первое действие проверяет поле скорости, условные поля, все параметры расширенного редактора. При ошибке открывает секцию и показывает первое невалидное поле. Preview передаёт `revision`, порт и конфигурацию. Для tc панель сохраняет полученную `state_revision`, перечисляет операции, добавляет изменённые поля, раскрывает **Профиль до и после применения** с JSON. В числе известных операций — отвязка прежнего OVSDB QoS, запись профиля порта, применение или снятие дерева HTB/ETS/FIFO, изменение VLAN offload, снятие прежнего правила GOOSE. При пустом плане пишет **Изменений нет.** Любая правка сбрасывает предыдущий preview. Успешное применение перечитывает показания. Если чтение QoS завершилось ошибкой, есть кнопка **Повторить**. [assets/panel/panel.js:4447](../assets/panel/panel.js#L4447), [assets/panel/panel.js:4482](../assets/panel/panel.js#L4482), [assets/panel/panel.js:4501](../assets/panel/panel.js#L4501), [assets/panel/panel.js:4543](../assets/panel/panel.js#L4543), [assets/panel/panel.js:4605](../assets/panel/panel.js#L4605) |
| **Подтверждено ядром**, **Требуется сверка с ядром**, **Сохранено**, **Выходной лимит выключен.** | Краткий статус выбранного выхода. Для tc основан на `verified`, для OVSDB выводится **Сохранено**. Если порт отсутствует в списке разрешённых, появляется **Этот порт недоступен для выходного QoS.** При неподдерживаемом backend, блокирующей ошибке или активном запросе соответствующие действия блокируются. В таблице портов указана заданная скорость. Результат сверки каждой отдельной очереди смотрят в карточке конкретного порта. [assets/panel/panel.js:3160](../assets/panel/panel.js#L3160), [assets/panel/panel.js:4393](../assets/panel/panel.js#L4393), [assets/panel/panel.js:4453](../assets/panel/panel.js#L4453) |
| **Фактическое состояние Linux и OVS** | При активном tc и наличии статуса выводит **Расхождения · …** или **Полная сверка с ядром отсутствует.** при неподтверждённом состоянии. Показания при наличии данных — **Скорость HTB, бит/с**, **Потолок HTB, бит/с**, **Класс HTB**, **Класс HTB по умолчанию**, **Число полос ETS**, **Строгих полос**, **Резервная карта ETS**, **Кванты DRR, байт**, **Лимиты FIFO по полосам** или **Лимит каждой FIFO, байт**, **Полосы для PCP 0–7**, **Полоса по умолчанию** либо общие **Правила классификации**, **HTB burst, байт**, **HTB cburst, байт**, **HTB quantum, байт**, **RX VLAN offload**, **TX VLAN offload**, **OVS priority-tags**. Поля выводятся при наличии в ответе. По возможности указано происхождение значения — **параметр стенда**, **задано вручную**, **авто ядра**, **наблюдаемое значение**, **авто**, **считано**, **не поддерживается**. [assets/panel/panel.js:3788](../assets/panel/panel.js#L3788), [assets/panel/panel.js:3804](../assets/panel/panel.js#L3804), [assets/panel/panel.js:4565](../assets/panel/panel.js#L4565) |
| **Счётчики очередей** / **Счётчики · GOOSE … кадров** | Для очередей доступны **Очередь**, **Кадры**, **Байты**, **Сбросы tc** или **Ошибки OVS**. Показаны время снимка и помета **Накоплено**. При наличии данных отображаются суммарные drops и overlimits корня, для старого OpenFlow-классификатора — раскрываемое **Фактическое правило OpenFlow**. Это накопительные значения. Чтобы получить дельту опыта, нужны два снимка. [assets/panel/panel.js:4566](../assets/panel/panel.js#L4566), [assets/panel/panel.js:4582](../assets/panel/panel.js#L4582), [assets/panel/panel.js:4590](../assets/panel/panel.js#L4590) |

### Модель, шаблоны и ограничения ручного пути

| Возможность | Текущее поведение |
|---|---|
| Модель коммутатора и ручная настройка | В карточке существующего порта при наличии `profile_id` видна строка **Сохранённая модель · …**. Селекторов модели, среды или номинальной скорости в форме такого порта нет. Скорость шейпера вводится в кбит/с. Форма собирает только перечисленные параметры ETS, классификации и HTB. Для расширенного tc она не добавляет в POST паспортные `profile_id/media/speed_mbps` и `offload_profile`. Что сохраняет backend при такой записи, следует проверять по его нормализации и фактическому preview. [assets/panel/panel.js:3752](../assets/panel/panel.js#L3752), [assets/panel/panel.js:4489](../assets/panel/panel.js#L4489), [assets/panel/panel.js:4563](../assets/panel/panel.js#L4563) |
| **Сохранить как шаблон**, **Имя шаблона**, **Сохранить шаблон** | В инспекторе существующего OVS открыть секцию. Если имя пустое, при открытии подставляется заголовок текущего OVS. Имя обязательно, до 48 знаков. Подсказка **Сохраняются применённые настройки портов, VLAN, QoS и зеркала.** При несохранённых изменениях или активном запросе выводится **Сначала примените изменения портов и QoS.** После сохранения сообщаются название, число портов и доступность в **+ OVS**. [assets/panel/panel.js:4251](../assets/panel/panel.js#L4251), [assets/panel/panel.js:4320](../assets/panel/panel.js#L4320) |
| **+ OVS**, **Имя коммутатора**, **Как настроить**, **Число портов**, **Сохранённая конфигурация**, **Создать коммутатор** | Кнопка на схеме открывает форму создания нового коммутатора. Имя обязательно, пустое, до 48 символов, подсказка **Например, OVS‑2**. Список **Как настроить** открывается в режиме **Настроить вручную**. В нём число портов по умолчанию 4, целое 1–99. В режиме **Из сохранённой конфигурации** вместо числа появляется список с названием шаблона и числом портов. При пустом каталоге форма направляет к **Сохранить как шаблон**. Кнопка создания доступна после выбора шаблона. В существующем инспекторе шаблон можно сохранить. Команда переноса шаблона на другой уже созданный мост в этом интерфейсе отсутствует. [assets/panel/panel.js:2915](../assets/panel/panel.js#L2915), [assets/panel/panel.js:2931](../assets/panel/panel.js#L2931), [assets/panel/panel.js:2958](../assets/panel/panel.js#L2958) |
| Offload, OpenFlow, L2-мультикаст | В пользовательской форме нет флажков для `rxvlan/txvlan/gro/tso/gso`. В readback явно перечислены два VLAN offload. GRO, TSO, GSO и значение `Port.qos=[]` отдельными строками не показаны. Фактическое OpenFlow-правило при наличии доступно для чтения. Редактора правил, групп, multicast flooding, IGMP snooping или статических multicast-привязок форма OVS не содержит. Класс GOOSE, вес очереди и зеркало задаются отдельными контролами выше. [assets/panel/panel.js:3215](../assets/panel/panel.js#L3215), [assets/panel/panel.js:3793](../assets/panel/panel.js#L3793), [assets/panel/panel.js:3831](../assets/panel/panel.js#L3831), [assets/panel/panel.js:4596](../assets/panel/panel.js#L4596) |
| Серия измерений и повторное открытие | Редактор показывает один выбранный мост и один выходной QoS одновременно. Таблица портов помогает проверить назначенную скорость и привязку. Из неё нельзя подтвердить идентичность деревьев, offload и фильтров на всех 5 или 7 выходах, в том числе на обоих концах межмостового veth. При смене выбранного элемента с правками требуется подтверждение закрытия черновика. Очередное открытие заново запрашивает конфигурацию, а **Обновить счётчики** перечитывает QoS. Механизм восстановления ядра после перезапуска следует проверять отдельно от этого отображения. [assets/panel/panel.js:3141](../assets/panel/panel.js#L3141), [assets/panel/panel.js:4049](../assets/panel/panel.js#L4049), [assets/panel/panel.js:4364](../assets/panel/panel.js#L4364), [assets/panel/panel.js:4481](../assets/panel/panel.js#L4481), [assets/panel/panel.js:5063](../assets/panel/panel.js#L5063) |

## Настройка из командной строки

Для подготовленной звезды и каскада есть одна команда применения профиля на топологию — `tools/nps_cascade_qos.py --project <UUID> --rate-mbps 100 --apply`. Имя скрипта историческое. Он определяет рабочие выходы по связям GNS3, проверяет имена мостов и портов, для каждого порта обращается к HTTP API панели и читает результат обратно. На стенде шага 3 это **5 выходов звезды и 7 выходов каскада**, включая два конца межмостового veth и по одному TAP выделенного bg-01. Основные адреса по умолчанию — GNS3 `http://127.0.0.1`, панель `http://127.0.0.1:8089`, HTTP Origin `http://127.0.0.1:3181`; их можно задать флагами `--gns`, `--panel`, `--origin`. Прямое чтение OVSDB, Linux netlink и sysfs выполняется на машине запуска, поэтому команды ниже предназначены для Linux ВМ стенда. Источники — [tools/nps_cascade_qos.py:12](../tools/nps_cascade_qos.py#L12), [tools/nps_cascade_qos.py:44](../tools/nps_cascade_qos.py#L44), [tools/nps_cascade_qos.py:104](../tools/nps_cascade_qos.py#L104), [tools/nps_cascade_qos.py:165](../tools/nps_cascade_qos.py#L165), [tools/nps_cascade_qos.py:187](../tools/nps_cascade_qos.py#L187), [tools/background_node.py:15](../tools/background_node.py#L15), [tools/live_link_probe.py:51](../tools/live_link_probe.py#L51).

### Обе топологии по очереди

Пример из корня установленной рабочей копии применяет профиль и снимает независимый снимок под одной блокировкой проекта. Перед запуском должны существовать обе согласованные топологии, контексты панели и рабочие TAP/veth. Guard закрывает другие открытые проекты, открывает указанный, выбирает его watcher, приостанавливает polling и пишет отдельные квитанции до и после. Каждому проекту нужен свежий каталог квитанций. Сам `nps_cascade_qos.py` начинает с чтения узлов GNS3; выбор проекта выполняет внешняя команда. Команды приведены как инструкция оператора. Источники — [scripts/deploy_lab.py:25](../scripts/deploy_lab.py#L25), [tools/project_isolation.py:200](../tools/project_isolation.py#L200), [tools/project_isolation.py:251](../tools/project_isolation.py#L251), [tools/project_isolation.py:296](../tools/project_isolation.py#L296), [tools/project_isolation.py:307](../tools/project_isolation.py#L307), [tools/nps_cascade_qos.py:124](../tools/nps_cascade_qos.py#L124), [tools/nps_cascade_qos.py:195](../tools/nps_cascade_qos.py#L195), [tools/nps_qos_compare.py:374](../tools/nps_qos_compare.py#L374).

```sh
set -eu
cd /opt/gns3-lab-panel
star=70513301-9584-4153-8d63-efad9f24c7f8
cascade=0cb5c3a1-2e64-4c1a-96df-1f4ad795c15d
out=$(mktemp -d)
for project in "$star" "$cascade"; do
  sudo python3 tools/project_isolation.py run --project "$project" --evidence "$out/$project" -- \
    sh -ec '
      python3 tools/nps_cascade_qos.py --project "$1" --rate-mbps 100 --apply > "$2/applied.json"
      python3 tools/nps_qos_compare.py snapshot --project "$1" --out "$2/raw.json"
    ' _ "$project" "$out/$project"
done
sudo python3 tools/nps_qos_compare.py compare \
  "$out/$star/raw.json" "$out/$cascade/raw.json" --out "$out/comparison.json"
```

Для проверки уже применённого профиля опустите `--apply`. Этот вызов читает текущее состояние и завершится ошибкой при расхождении. Общего CLI-режима, который выдавал бы **план изменений всей топологии без записи**, у данного скрипта нет. В режиме применения он сначала запрашивает preview для всех выходов, затем последовательно перечитывает ревизию, повторяет preview и посылает POST при непустом diff. Запись по проекту неатомарна: при отказе на позднем порте уже применённые ранние порты сохраняют конфигурацию. Откат драйвера относится к изменяемому порту. Когда bg-01 отсутствует целиком, публичный CLI допускает прежнюю схему без него; независимый снимок текущей схемы v2 требует обоих дополнительных портов. Сравнение двух снимков проверяет также совпадение версии схемы и boot ID ВМ. Источники — [tools/nps_cascade_qos.py:116](../tools/nps_cascade_qos.py#L116), [tools/nps_cascade_qos.py:138](../tools/nps_cascade_qos.py#L138), [tools/nps_cascade_qos.py:149](../tools/nps_cascade_qos.py#L149), [tools/nps_cascade_qos.py:167](../tools/nps_cascade_qos.py#L167), [tools/nps_cascade_qos.py:191](../tools/nps_cascade_qos.py#L191), [tools/ovs_tc.py:549](../tools/ovs_tc.py#L549), [tools/nps_qos_compare.py:37](../tools/nps_qos_compare.py#L37), [tools/nps_qos_compare.py:313](../tools/nps_qos_compare.py#L313), [tools/nps_qos_compare.py:345](../tools/nps_qos_compare.py#L345).

### Один порт

`tools/ovs_tc.py` предоставляет `plan`, `apply`, `stats`, `restore`. Для первых трёх действий нужны `--bridge` и `--port`, для `plan/apply` также нужен файл JSON с самой конфигурацией. В файл передают содержимое поля HTTP `config`. Пример использует зарегистрированный порт звезды и экземпляр профиля, созданный общей фабрикой. Штатный сервисный пользователь должен иметь настроенный `sudo -n` для локальных OVS/tc/ethtool. Для конкретного контрольного прогона этот пример также можно вызвать внутри `project_isolation.py run`. Источники — [tools/ovs_tc.py:123](../tools/ovs_tc.py#L123), [tools/ovs_tc.py:578](../tools/ovs_tc.py#L578), [tools/ovs_tc.py:596](../tools/ovs_tc.py#L596), [tools/ovs_tc.py:605](../tools/ovs_tc.py#L605), [tools/ovs_profiles.py:25](../tools/ovs_profiles.py#L25), [tools/lab_ovs.py:21](../tools/lab_ovs.py#L21), [tools/nps_cascade_qos.py:18](../tools/nps_cascade_qos.py#L18).

```sh
set -eu
cd /opt/gns3-lab-panel
bridge=br-g868d722a
port=tap-868d722a0
work=$(mktemp -d)
python3 -c 'import json,sys; sys.path.insert(0,"tools"); from ovs_profiles import nps_egress_profile; print(json.dumps(nps_egress_profile(sys.argv[1])))' "$port" > "$work/port.json"
revision=$(python3 -c 'import sys; sys.path.insert(0,"tools"); from lab_qos import read_qos; print(read_qos(sys.argv[1]).public["revision"])' "$bridge")
python3 tools/ovs_tc.py plan --bridge "$bridge" --port "$port" --config "$work/port.json" \
  --revision "$revision" > "$work/plan.json"
state=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["state_revision"])' "$work/plan.json")
python3 tools/ovs_tc.py apply --bridge "$bridge" --port "$port" --config "$work/port.json" \
  --revision "$revision" --state-revision "$state"
python3 tools/ovs_tc.py stats --bridge "$bridge" --port "$port"
```

Здесь используются две ревизии. `revision` отражает состояние QoS моста и доступных портов; `state_revision` фиксирует Linux-состояние порта, в том числе ifindex, boot ID, фильтры, offload и дерево без статистических счётчиков. В CLI ответе `plan` есть `diff` и `state_revision`, а ревизию моста приходится получить отдельно. Без `--revision` CLI подставляет состояние на момент вызова. Без `--state-revision` проверка совпадения с ранее просмотренным планом Linux пропускается. Для восстановления маркированных портов команда имеет иной аргумент, например `python3 tools/ovs_tc.py restore --bridge br-g868d722a --managed-taps tap-868d722a0 tap-868d722a1`. Источники — [tools/lab_qos.py:147](../tools/lab_qos.py#L147), [tools/lab_qos.py:304](../tools/lab_qos.py#L304), [tools/ovs_tc.py:166](../tools/ovs_tc.py#L166), [tools/ovs_tc.py:429](../tools/ovs_tc.py#L429), [tools/ovs_tc.py:493](../tools/ovs_tc.py#L493), [tools/ovs_tc.py:591](../tools/ovs_tc.py#L591), [tools/ovs_tc.py:609](../tools/ovs_tc.py#L609).

### Что разделяют UI, CLI и проверочные инструменты

| Точка входа | Зона ответственности и ограничения | Код |
|---|---|---|
| HTTP контроллер панели и `ovs_tc.py` | HTTP POST и локальный CLI сходятся в `change_qos_locked` и `ovs_tc.apply`. При записи оба пути берут блокировку моста. Драйвер генерирует один набор команд HTB/ETS/bfifo/flower, читает Linux обратно, проверяет экземпляр интерфейса и отсутствие конкурирующего `Port.qos`, сохраняет профиль на строке Port. | [tools/lab_panel.py:302](../tools/lab_panel.py#L302), [tools/lab_panel.py:1268](../tools/lab_panel.py#L1268), [tools/lab_qos.py:294](../tools/lab_qos.py#L294), [tools/lab_qos.py:308](../tools/lab_qos.py#L308), [tools/ovs_tc.py:290](../tools/ovs_tc.py#L290), [tools/ovs_tc.py:521](../tools/ovs_tc.py#L521), [tools/ovs_tc.py:539](../tools/ovs_tc.py#L539) |
| `ovs_profiles.py`, `lab_ovs.py`, `lab_qos.py`, `ovs_templates.py` | Импортируемые модули. Первый содержит фабрику эталона и загрузку паспорта. Второй читает/меняет VLAN, priority-tags, policing и зеркало. Третий управляет политиками и legacy-ветвью OVSDB linux-htb. Последний хранит переносимые привязки шаблона по порядковому номеру порта. Параметры старой ветви `goose_min_kbps` и OpenFlow `set_queue` относятся к OVSDB QoS. | [tools/ovs_profiles.py:9](../tools/ovs_profiles.py#L9), [tools/ovs_profiles.py:25](../tools/ovs_profiles.py#L25), [tools/lab_ovs.py:109](../tools/lab_ovs.py#L109), [tools/lab_ovs.py:208](../tools/lab_ovs.py#L208), [tools/lab_qos.py:19](../tools/lab_qos.py#L19), [tools/lab_qos.py:277](../tools/lab_qos.py#L277), [tools/lab_qos.py:308](../tools/lab_qos.py#L308), [tools/ovs_templates.py:25](../tools/ovs_templates.py#L25) |
| `nps_cascade_qos.py` и `nps_qos_compare.py` | Первый вызывает HTTP API, проверяет связность и readback; второй отдельно читает OVSDB, потоки OpenFlow, ethtool и tc, сохраняет сырой JSON и сравнивает с собственными ожидаемыми значениями. Карта портов, quanta и PCP проверяются более чем в одном месте, поэтому изменение эталона требует сверить фабрику, оркестратор и независимый проверяющий код. `--legacy --rate-mbps 10` доступен только для исторического каскада и задаёт другие буферы, карту PCP и веса DRR. | [tools/nps_cascade_qos.py:25](../tools/nps_cascade_qos.py#L25), [tools/nps_cascade_qos.py:74](../tools/nps_cascade_qos.py#L74), [tools/nps_cascade_qos.py:104](../tools/nps_cascade_qos.py#L104), [tools/nps_qos_compare.py:16](../tools/nps_qos_compare.py#L16), [tools/nps_qos_compare.py:30](../tools/nps_qos_compare.py#L30), [tools/nps_qos_compare.py:72](../tools/nps_qos_compare.py#L72), [tools/nps_qos_compare.py:187](../tools/nps_qos_compare.py#L187), [tools/nps_qos_compare.py:274](../tools/nps_qos_compare.py#L274) |
| `nps_cascade_transit.py` и `ovs_acceptance.py` | У транзита есть самостоятельные `status/apply/undo`; восстановление veth использует общие `tree_commands/tree_diff` напрямую. Приёмочный скрипт создаёт временные мосты/TAP и для `cascade` отдельный veth; его A/B использует пресеты 03/04 при 2 Мбит/с и общий `change_qos`. `--check` с обязательным `--fixture-pcap` проверяет исходный пакет и варианты профилей. Для настройки именованных проектов используют топологический CLI выше. | [tools/nps_cascade_transit.py:122](../tools/nps_cascade_transit.py#L122), [tools/nps_cascade_transit.py:243](../tools/nps_cascade_transit.py#L243), [tools/nps_cascade_transit.py:265](../tools/nps_cascade_transit.py#L265), [tools/ovs_acceptance.py:100](../tools/ovs_acceptance.py#L100), [tools/ovs_acceptance.py:190](../tools/ovs_acceptance.py#L190), [tools/ovs_acceptance.py:425](../tools/ovs_acceptance.py#L425), [tools/ovs_acceptance.py:435](../tools/ovs_acceptance.py#L435), [tools/ovs_acceptance.py:457](../tools/ovs_acceptance.py#L457) |

### VLAN, multicast и восстановление

На измерительном выходе `priority-tags=always` — свойство строки **Port** в OVSDB. Драйвер обновляет его с проверкой предыдущего `other_config`. Offload меняется отдельно в Linux через ethtool с последующим readback. Независимая сверка требует все пять флагов `off`, пустой `Port.qos`, пустые `tag/trunks/cvlans`, обычный trunk или неявный режим и единственный OpenFlow-поток `table=0, priority=0, actions=NORMAL`. Общие параметры VLAN и зеркала проходят через другой маршрут панели `/ovs`; он проверяет свою ревизию и перечитывает мост после записи. Источники — [tools/ovs_tc.py:315](../tools/ovs_tc.py#L315), [tools/ovs_tc.py:330](../tools/ovs_tc.py#L330), [tools/ovs_tc.py:539](../tools/ovs_tc.py#L539), [tools/lab_ovs.py:141](../tools/lab_ovs.py#L141), [tools/lab_panel.py:1240](../tools/lab_panel.py#L1240), [tools/lab_panel.py:1260](../tools/lab_panel.py#L1260), [tools/nps_qos_compare.py:195](../tools/nps_qos_compare.py#L195).

В обычном режиме `NORMAL` кадр GOOSE с multicast MAC передаётся по разрешённым для flooding портам данного VLAN. IGMP/MLD snooping относится к IP multicast. PCP меняет выходную полосу Linux, а решение о подписке принимает приложение. Для диагностики есть чтение `sudo ovs-ofctl -O OpenFlow13 dump-flows br-g868d722a`, FDB и `ofproto/trace`. Произвольный внешний контроллер/правило блокирует применение управляемого QoS в панели; legacy-классификатор GOOSE имеет свой cookie и действие `set_queue`. Внутренний TBF `bg-01/eth0` задаёт отдельный предел источника, им управляет жизненный цикл выделенного узла. Источники — [docs/16_ovs_packet_path.md:23](../docs/16_ovs_packet_path.md#L23), [docs/16_ovs_packet_path.md:32](../docs/16_ovs_packet_path.md#L32), [docs/16_ovs_packet_path.md:55](../docs/16_ovs_packet_path.md#L55), [tools/lab_qos.py:19](../tools/lab_qos.py#L19), [tools/lab_qos.py:132](../tools/lab_qos.py#L132), [tools/lab_qos.py:255](../tools/lab_qos.py#L255), [tools/ovs_tc.py:185](../tools/ovs_tc.py#L185), [tools/background_node.py:50](../tools/background_node.py#L50), [tools/background_node.py:64](../tools/background_node.py#L64), [tools/background_tbf.py:13](../tools/background_tbf.py#L13).

После перезапуска ВМ проектный systemd-unit запускается вслед за Open vSwitch перед GNS3, создаёт недостающие мост/TAP и вызывает `ovs_tc.py restore` для известных ему портов. Восстановление опирается на `Port.external_ids["goose-lab-tc-ets"]`: если строки с меткой уже нет, у этого механизма нет сохранённой политики для данного имени. При старте панели отдельно восстанавливаются дополнительные порты из реестров проекта и принадлежащий каскаду veth, если его конфигурация отмечена в OVSDB. В этом пути ошибки отдельных мостов пишутся как предупреждения; признак запущенной панели сам по себе не подтверждает QoS. Простое переключение проекта в guard открывает/закрывает проекты и выбирает watcher. Повторный readback перед опытом показывает, какие выходы реально готовы. Источники — [scripts/deploy_lab.py:66](../scripts/deploy_lab.py#L66), [scripts/deploy_lab.py:82](../scripts/deploy_lab.py#L82), [scripts/deploy_lab.py:474](../scripts/deploy_lab.py#L474), [tools/ovs_tc.py:17](../tools/ovs_tc.py#L17), [tools/lab_qos.py:217](../tools/lab_qos.py#L217), [tools/lab_panel.py:193](../tools/lab_panel.py#L193), [tools/lab_panel.py:233](../tools/lab_panel.py#L233), [tools/lab_panel.py:258](../tools/lab_panel.py#L258), [tools/lab_panel.py:2154](../tools/lab_panel.py#L2154), [tools/nps_cascade_transit.py:114](../tools/nps_cascade_transit.py#L114), [tools/project_isolation.py:200](../tools/project_isolation.py#L200).

## Паспорт, конфигурация порта и условия опыта

| Что описывается | Где хранится и как этим пользуется панель |
|---|---|
| Паспорт оборудования | В репозитории есть паспорт **Cisco IE-4010-4S24P, IOS 15.2(4)EC**. В нём параметр имеет `status`, `value`, `source` и иногда `condition`. Например, указаны четыре выходные очереди. Для общего размера буфера, задержки и джиттера коммутационной матрицы и режима пересылки записаны `unknown` и `null`. Backend загружает паспорт из `configs/switches/cisco-ie-4010-4s24p.json` и возвращает его в `GET /qos → profiles[]`. Выбор модели для конкретного порта определяется его собственным `profile_id`. В проверенном запросе у `tap-bg-cascade` этого поля нет. [configs/switches/cisco-ie-4010-4s24p.json:65](../configs/switches/cisco-ie-4010-4s24p.json#L65) · [configs/switches/cisco-ie-4010-4s24p.json:107](../configs/switches/cisco-ie-4010-4s24p.json#L107) · [tools/ovs_profiles.py:9](../tools/ovs_profiles.py#L9) · [tools/lab_qos.py:150](../tools/lab_qos.py#L150) |
| Шаблон коммутатора | Пять поставляемых шаблонов лежат в `<root>/configs/switches/presets/<UUID>.json`. Пользовательская команда **«Сохранить как шаблон»** создаёт `<state>/ovs-templates/<новый UUID>.json`. Это общий каталог панели. Шаблон версии 1 хранит имя, упорядоченные по номерам порты с VLAN и QoS, источники настроек и зеркало, привязанное к номерам. **«+ OVS»** использует его при создании нового моста. При совпадении UUID загрузчик отдаёт поставляемый файл. [tools/lab_panel.py:193](../tools/lab_panel.py#L193) · [tools/lab_panel.py:331](../tools/lab_panel.py#L331) · [tools/ovs_templates.py:9](../tools/ovs_templates.py#L9) · [tools/ovs_templates.py:25](../tools/ovs_templates.py#L25) · [tools/lab_panel.py:1897](../tools/lab_panel.py#L1897) |
| Настроенный выход OVS | Профиль НПС на 100 Мбит/с строится для конкретного TAP/veth. После применения backend хранит версию, нормализованную конфигурацию, исходные offload/priority-tags и происхождение буфера и карты PCP в `OVSDB Port.external_ids["goose-lab-tc-ets"]`. Явным значениям буфера и карты соответствует `manual_override`, стандартным — `lab_assumption`. Если значения совпали с ранее сохранёнными, их происхождение сохраняется. Классы, qdisc и фильтры работают в Linux. При восстановлении зарегистрированных портов панель читает метку, применяет профиль и сверяет ядро. Живые счётчики принадлежат конкретному экземпляру интерфейса. [tools/ovs_profiles.py:25](../tools/ovs_profiles.py#L25) · [tools/ovs_tc.py:337](../tools/ovs_tc.py#L337) · [tools/ovs_tc.py:448](../tools/ovs_tc.py#L448) · [tools/lab_panel.py:233](../tools/lab_panel.py#L233) · [tools/lab_qos.py:217](../tools/lab_qos.py#L217) |
| Условия и результаты опыта | В форме сценария вводятся фон и сроки `max_late_us`, `max_skew_us`. Маршруты `POST /panel/<project>/scenarios/<id>/prepare` и `…/play` работают с ревизией сценария, а подготовленный прогон сверяет ещё и `preparation_revision`. Сценарий лежит в `<state>/<project>/scenarios/<UUID>.json`, материалы — в `<state>/<project>/scenario-runs/<run-id>/` и соседнем ZIP. В `switch-model-before.json` и `switch-model-after.json` раздельны `passports`, `virtual_switch.ports[port].configured/effective/verified` и `experiment`. У фоновой нагрузки и сроков источник `scenario_configuration`, у окна доставки 100 мс — `lab_assumption`. Первичные состояния и счётчики хранят `qos-before.json` и `qos-after.json`. [assets/panel/panel.js:1968](../assets/panel/panel.js#L1968) · [tools/lab_panel.py:1800](../tools/lab_panel.py#L1800) · [tools/lab_panel.py:1223](../tools/lab_panel.py#L1223) · [tools/ovs_profiles.py:44](../tools/ovs_profiles.py#L44) · [tools/scenario_lifecycle.py:995](../tools/scenario_lifecycle.py#L995) · [tools/scenario_lifecycle.py:1033](../tools/scenario_lifecycle.py#L1033) |

В поставляемой службе `<root>` равен `/opt/gns3-lab-panel`, `<state>` — `/var/lib/gns3-lab-panel`. Для проекта здесь же хранятся реестры `ovs-ports.json` и `ovs-switches.json`. Список доступных паспортов, каталог шаблонов и набор портов конкретного моста заполняются из разных источников. [scripts/gns3-lab-panel.service:12](../scripts/gns3-lab-panel.service#L12) · [tools/lab_panel.py:193](../tools/lab_panel.py#L193) · [tools/lab_panel.py:310](../tools/lab_panel.py#L310)

## Контракт QoS на примере порта фона каскада

Все четыре обращения в квитанции получили HTTP 200 по адресу `http://127.0.0.1:8089/panel/0cb5c3a1-2e64-4c1a-96df-1f4ad795c15d/node/5e9197f5-8d77-40c5-ac9c-532d8459bfc7/qos`. Заголовки запросов — `Content-Type: application/json` и `Origin: http://127.0.0.1:3181`. Проект — каскад, узел — коммутатор дальнего моста, порт — `tap-bg-cascade`. Это выход OVS в сторону контейнера фона. Собственный исходящий шейпер `eth0` контейнера — другая точка. [Полная HTTP-квитанция](../../GOOSE-шаг3/bg-http-qos-noop.json) · [tools/lab_panel.py:1922](../tools/lab_panel.py#L1922) · [tools/lab_panel.py:1268](../tools/lab_panel.py#L1268)

**GET, запрос без тела.** Ниже выборка настоящего ответа. Сохранены имена полей и вложенность. Верхний `config.port` указывает на `tap-nps-far`, первый порт в представлении совместимости. Чтобы получить профиль и фактическое состояние другого порта, клиент выбирает его явно в `port_configs` и `port_status`. [tools/lab_qos.py:147](../tools/lab_qos.py#L147) · [tools/lab_qos.py:176](../tools/lab_qos.py#L176)

```json
{
  "revision": "0ba4abd5d0a27af76010b489cd683374b4c1c3c8ef94025500ff17ff09fdd52e",
  "config": {
    "port": "tap-nps-far"
  },
  "port_configs": {
    "tap-bg-cascade": {
      "backend": "tc-ets",
      "port": "tap-bg-cascade",
      "limit_kbps": 100000,
      "offload_profile": "measurement",
      "pcp_to_queue": [3, 2, 1, 1, 0, 0, 0, 0]
    }
  },
  "port_status": {
    "tap-bg-cascade": {
      "verified": true,
      "drift": [],
      "state_revision": "d71b0a835ba552f682ac0be74bfdc35f332381657b81e394c7aff94850f467bb",
      "effective": {
        "ovs_priority_tags": {"value": "always", "source": "readback"},
        "rate_bps": {"value": 100000000, "source": "manual_override"},
        "ceil_bps": {"value": 100000000, "source": "readback"},
        "htb_quantum_bytes": {"value": 200000, "source": "auto"}
      }
    }
  }
}
```

**POST preview, полное тело запроса из квитанции.** `limit_kbps` задан в десятичных кбит/с. `burst_bytes` и `cburst_bytes` относятся к HTB, `queue_limits` — к каждой из четырёх FIFO. Строгая Q0 принимает PCP 4–7, DRR Q1 — PCP 2 и 3, Q2 — PCP 1, Q3 — PCP 0 и остальной трафик. Кванты DRR в байтах перечислены в порядке Q1, Q2, Q3. Оба специальных правила по EtherType GOOSE отключены. [tools/ovs_tc.py:185](../tools/ovs_tc.py#L185) · [tools/ovs_tc.py:300](../tools/ovs_tc.py#L300)

```json
{
  "port": "tap-bg-cascade",
  "config": {
    "backend": "tc-ets",
    "port": "tap-bg-cascade",
    "limit_kbps": 100000,
    "htb": {"burst_bytes": 32768, "cburst_bytes": 32768},
    "queue_limits": [{"unit": "bytes", "limit": 131072}, {"unit": "bytes", "limit": 131072}, {"unit": "bytes", "limit": 131072}, {"unit": "bytes", "limit": 131072}],
    "strict_bands": 1,
    "ets_quanta_bytes": [6056, 3028, 1514],
    "pcp_to_queue": [3, 2, 1, 1, 0, 0, 0, 0],
    "default_queue": 3,
    "tagged_goose_queue": null,
    "untagged_goose_queue": null,
    "offload_profile": "measurement"
  },
  "revision": "0ba4abd5d0a27af76010b489cd683374b4c1c3c8ef94025500ff17ff09fdd52e",
  "preview": true
}
```

**POST apply, полное тело запроса из квитанции.** Значение `revision` относится к конфигурации моста. Значение `state_revision` взято из preview выбранного порта. Оно связывает подтверждение с экземпляром интерфейса и структурой настроек ядра. Смена счётчика пакетов сама по себе не меняет этот токен. Backend проверяет переданный токен, а при устаревшей ревизии запрашивает повторное чтение. В схеме POST поле `state_revision` необязательно, штатный UI для Linux ETS его передаёт. [tools/lab_qos.py:304](../tools/lab_qos.py#L304) · [tools/ovs_tc.py:166](../tools/ovs_tc.py#L166) · [tools/ovs_tc.py:429](../tools/ovs_tc.py#L429) · [assets/panel/panel.js:4506](../assets/panel/panel.js#L4506)

```json
{
  "port": "tap-bg-cascade",
  "config": {
    "backend": "tc-ets",
    "port": "tap-bg-cascade",
    "limit_kbps": 100000,
    "htb": {"burst_bytes": 32768, "cburst_bytes": 32768},
    "queue_limits": [{"unit": "bytes", "limit": 131072}, {"unit": "bytes", "limit": 131072}, {"unit": "bytes", "limit": 131072}, {"unit": "bytes", "limit": 131072}],
    "strict_bands": 1,
    "ets_quanta_bytes": [6056, 3028, 1514],
    "pcp_to_queue": [3, 2, 1, 1, 0, 0, 0, 0],
    "default_queue": 3,
    "tagged_goose_queue": null,
    "untagged_goose_queue": null,
    "offload_profile": "measurement"
  },
  "revision": "0ba4abd5d0a27af76010b489cd683374b4c1c3c8ef94025500ff17ff09fdd52e",
  "state_revision": "d71b0a835ba552f682ac0be74bfdc35f332381657b81e394c7aff94850f467bb"
}
```

**Ответы preview и apply.** Приведён один фрагмент, одинаковый для обоих ответов. Полные тела также совпали, их SHA-256 — `a83a9e4b1ff68bc5da39e4c5e64a594f60d619257cfc32e5246728506f5b0243`.

```json
{
  "backend": "tc-ets",
  "port": "tap-bg-cascade",
  "diff": [],
  "state_revision": "d71b0a835ba552f682ac0be74bfdc35f332381657b81e394c7aff94850f467bb",
  "ovs": {"type": "tc-ets", "max_rate_bps": 100000000}
}
```

Поле `diff` — предлагаемые операции. В этом примере список пуст, нормализованные `before` и `desired` равны, драйвер завершил вызов до изменения настроек. Повторный GET подтвердил прежние обе ревизии выбранного объекта, тот же `port_configs`, `verified: true`, `drift: []`, скорость 100 000 000 бит/с, `priority-tags=always` и отключённые rxvlan, txvlan, gro, tso, gso. Квитанция содержит GET → preview → apply → GET. В текущем API функцию предварительного заключения выполняет `preview`. [Исходные ответы](../../GOOSE-шаг3/bg-http-qos-noop.json) · [tools/ovs_tc.py:469](../tools/ovs_tc.py#L469) · [tools/lab_panel.py:1273](../tools/lab_panel.py#L1273)

**Что подтверждено для интерфейса.** В форме порта панель читает `verified`, показывает результат сверки и происхождение значений. После preview с пустым `diff` она показывает **«Изменений нет»** и снимает разрешение на apply. Идемпотентный POST выше проверен прямым HTTP-запросом. [assets/panel/panel.js:4393](../assets/panel/panel.js#L4393) · [assets/panel/panel.js:4528](../assets/panel/panel.js#L4528)

**При редактировании скорости предварительный план меняет ещё три настройки порта.** На том же `tap-bg-cascade` отдельно воспроизвели тело расширенной формы, как при замене одного числа с 100 000 на 99 000 кбит/с. Серия GET → POST с `preview: true` → GET показала четыре операции. План снимал `offload_profile: "measurement"`, менял скорость HTB на 99 000 000 бит/с, включал GRO и GSO, а `priority-tags` возвращал с `always` к отсутствующему ключу (`null`). RX VLAN, TX VLAN и TSO оставались выключенными. Причина видна в коде. Расширенная форма отправляет полный `queue_limits`, а `etsSettings()` пропускает `offload_profile`. При переданном `queue_limits` драйвер использует структурные поля запроса. Apply для этой проверки не вызывали. Завершающий GET подтвердил прежний профиль на 100 000 кбит/с, прежние ревизии и `verified: true`. [Квитанция предварительного плана](../../GOOSE-шаг3/ux-form-preview.json) · [assets/panel/panel.js:3752](../assets/panel/panel.js#L3752) · [assets/panel/panel.js:4489](../assets/panel/panel.js#L4489) · [tools/ovs_tc.py:408](../tools/ovs_tc.py#L408) · [tools/ovs_tc.py:442](../tools/ovs_tc.py#L442)

## Что затрудняет проведение серии опытов

| Действие оператора | Что может пойти иначе, чем он ожидает | Основание |
|---|---|---|
| Изменить скорость одного выхода | Расширенная форма отправляет видимую структуру очередей и теряет скрытый `offload_profile`. При предпросмотре 100 → 99 Мбит/с появились четыре операции, включая восстановление GRO/GSO и снятие явного режима priority-tags. Порт сохранил прежнюю конфигурацию после preview. | [assets/panel/panel.js:4489](../assets/panel/panel.js#L4489) · [tools/ovs_tc.py:408](../tools/ovs_tc.py#L408) · [JSON плана](../../GOOSE-шаг3/ux-form-preview.json) |
| Перенести профиль на все выходы | В интерфейсе легко пропустить участника пути, особенно один конец межмостового veth. У каждого порта свой preview и apply. Топологический CLI перечисляет порты и перечитывает их по одному. Ошибка на последнем порту может оставить ранее обработанные порты уже изменёнными. | [assets/panel/panel.js:4381](../assets/panel/panel.js#L4381) · [tools/nps_cascade_qos.py:145](../tools/nps_cascade_qos.py#L145) · [tools/nps_qos_compare.py:334](../tools/nps_qos_compare.py#L334) |
| Воспроизвести 100 Мбит/с из чистой формы | Лимит выхода вводится в кбит/с, readback скорости HTB отображается в бит/с, пачка входного policing задаётся в кбит, параметры HTB и кванты DRR — в байтах. У каждой FIFO отдельно выбираются пакеты или байты. Добавленная полоса получает 16 384 Б и новый квант DRR 1514 Б. Профиль НПС задаёт 131 072 Б и три разных кванта. | [assets/panel/panel.js:3239](../assets/panel/panel.js#L3239) · [assets/panel/panel.js:3794](../assets/panel/panel.js#L3794) · [assets/panel/panel.js:3842](../assets/panel/panel.js#L3842) · [tools/ovs_profiles.py:25](../tools/ovs_profiles.py#L25) |
| Перенести модель между проектами | Паспорт Cisco, сохранённый шаблон нового моста и программный профиль 100 Мбит/с имеют разный состав и жизненный цикл. Загрузка шаблона создаёт новый коммутатор. Для сверки уже существующей схемы требуется сопоставить зарегистрированные порты и их фактические режимы. | [assets/panel/panel.js:2915](../assets/panel/panel.js#L2915) · [tools/ovs_templates.py:25](../tools/ovs_templates.py#L25) · [tools/ovs_profiles.py:9](../tools/ovs_profiles.py#L9) |
| Продолжить серию после переключения или перезапуска | Восстановление зависит от записей OVSDB, проектного реестра TAP и восстановления veth. Один зелёный статус выбранного порта описывает один выход. Для утверждения об эквивалентности схем требуется сравнение снимков всех выходов, OpenFlow и пяти offload-флагов. | [tools/lab_qos.py:217](../tools/lab_qos.py#L217) · [tools/lab_panel.py:233](../tools/lab_panel.py#L233) · [tools/nps_qos_compare.py:187](../tools/nps_qos_compare.py#L187) |
